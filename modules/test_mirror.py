"""End-to-end against a fake S3 (moto). Needs terraform, tofu, git and internet access (the registries and GitHub)."""

import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import boto3
import pytest
import yaml
from moto import mock_aws

import mirror

HOSTS = ["registry.terraform.io", "registry.opentofu.org"]
KMS = "terraform-aws-modules/kms/aws"  # small, with no registry children
KMS_SOURCE = "git::https://github.com/terraform-aws-modules/terraform-aws-kms?ref=5508c9cdd6fdb0ed4dcf399f54ba02fb8c31bd4b"


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("MIRROR_BUCKET", "mirror")
    with mock_aws():
        client = boto3.client("s3")
        client.create_bucket(Bucket="mirror")
        yield client


def run(tmp_path, modules, **overrides):
    config = {"prefix": "team", "registries": HOSTS, "modules": modules}
    path = tmp_path / "mirror.yaml"
    path.write_text(yaml.safe_dump(config | overrides, sort_keys=False))  # keep modules in the order given
    mirror.main(path)


def key(tree, host, module, name):
    return f"team/modules/{tree}/{host}/{module}/{name}"


def record(s3, tree, host, module, version):
    obj = s3.get_object(Bucket="mirror", Key=key(tree, host, module, f"{version}/download"))
    return json.load(obj["Body"]), obj["Metadata"]


def listed(s3, tree, host, module):
    body = json.load(s3.get_object(Bucket="mirror", Key=key(tree, host, module, "versions"))["Body"])
    return [v["version"] for v in body["modules"][0]["versions"]]


def bucket_state(s3):
    return {obj["Key"]: obj["ETag"] for obj in s3.list_objects_v2(Bucket="mirror").get("Contents", [])}


def test_publishes_both_trees_from_both_registries_once(s3, tmp_path, capsys, monkeypatch):
    run(tmp_path, {KMS: ["2.1.0", "2.1.0"]})  # repeated on purpose: must be handled once

    for host in HOSTS:
        github, metadata = record(s3, "github", host, KMS, "2.1.0")
        assert github["source"] == github["location"] == metadata["terraform-get"] == KMS_SOURCE
        mirrored, metadata = record(s3, "mirror", host, KMS, "2.1.0")
        assert mirrored["source"] == KMS_SOURCE
        assert mirrored["location"] == metadata["terraform-get"] == "./module.zip"
        archive = s3.get_object(Bucket="mirror", Key=key("mirror", host, KMS, "2.1.0/module.zip"))["Body"].read()
        assert hashlib.sha256(archive).hexdigest() == mirrored["sha256"]
        assert listed(s3, "github", host, KMS) == listed(s3, "mirror", host, KMS) == ["2.1.0"]
    assert capsys.readouterr().out.count("→") == 4

    # A rerun with nothing new contacts nothing upstream, runs nothing and writes nothing.
    def unreachable(*args, **kwargs):
        raise AssertionError("contacted something")

    before = bucket_state(s3)
    monkeypatch.setattr(mirror.urllib.request, "urlopen", unreachable)
    monkeypatch.setattr(mirror.subprocess, "run", unreachable)
    run(tmp_path, {KMS: ["2.1.0"]})
    assert capsys.readouterr().out == ""
    assert bucket_state(s3) == before


def test_follows_an_annotated_tag_to_its_commit(s3, tmp_path):
    # For this version registry.opentofu.org names the tag object, and registry.terraform.io the commit it points to.
    run(tmp_path, {"hashicorp/subnets/cidr": ["1.0.0"]})
    from_terraform, _ = record(s3, "github", HOSTS[0], "hashicorp/subnets/cidr", "1.0.0")
    from_opentofu, _ = record(s3, "github", HOSTS[1], "hashicorp/subnets/cidr", "1.0.0")
    assert from_terraform["source"] == from_opentofu["source"]
    assert from_opentofu["source"].endswith("?ref=52ca061aaea2e8f58c91ac03ca1fae45e44c28bf")
    assert from_opentofu["advertised"].endswith("?ref=beecd22f4a686b0ffc847229168d7d19aae647c9")


def test_a_parent_waits_for_its_children(s3, tmp_path, monkeypatch):
    parent, child = "terraform-aws-modules/apigateway-v2/aws", "terraform-aws-modules/acm/aws"
    monkeypatch.setenv("CI", "true")  # and what the CLI says about it stays out of public logs
    with pytest.raises(SystemExit, match="apigateway-v2") as failure:
        run(tmp_path, {parent: ["5.2.1"]}, registries=HOSTS[:1])
    assert "details hidden" in str(failure.value) and "acm" not in str(failure.value)
    assert bucket_state(s3) == {}
    monkeypatch.delenv("CI")

    # Listed after its parent on purpose: the same run publishes the child first, then the parent.
    run(tmp_path, {parent: ["5.2.1"], child: ["5.0.1"]}, registries=HOSTS[:1])
    for tree in mirror.TREES:
        assert listed(s3, tree, HOSTS[0], parent) == ["5.2.1"]


def test_stops_when_the_bucket_disagrees_with_itself_or_upstream(s3, tmp_path):
    def run_once():
        run(tmp_path, {KMS: ["2.1.0"]}, registries=HOSTS[:1])

    run_once()
    github, mirrored = (key(tree, HOSTS[0], KMS, "2.1.0/download") for tree in mirror.TREES)
    archive = key("mirror", HOSTS[0], KMS, "2.1.0/module.zip")
    saved = {k: (o["Body"].read(), o["Metadata"]) for k in (github, mirrored) if (o := s3.get_object(Bucket="mirror", Key=k))}

    def restore(k):
        s3.put_object(Bucket="mirror", Key=k, Body=saved[k][0], Metadata=saved[k][1])

    # What Terraform installs (the metadata) no longer matches what OpenTofu installs (the body).
    other = KMS_SOURCE.replace("terraform-aws-kms", "lookalike")
    s3.put_object(Bucket="mirror", Key=github, Body=saved[github][0], Metadata={"terraform-get": other})
    with pytest.raises(SystemExit, match="consistent record"):
        run_once()

    # A commit stored for one registry that the other doesn't give is caught, even when the config row names only
    # the other registry. Nothing is published for it.
    s3.delete_object(Bucket="mirror", Key=mirrored)
    record = json.loads(saved[github][0]) | {"source": other, "location": other}
    s3.put_object(Bucket="mirror", Key=github, Body=json.dumps(record), Metadata={"terraform-get": other})
    with pytest.raises(SystemExit, match="different commits"):
        run(tmp_path, {f"{HOSTS[1]}/{KMS}": ["2.1.0"]})
    assert not [k for k in bucket_state(s3) if HOSTS[1] in k]

    # A mirror/ record whose zip has gone: stop before advertising anything.
    restore(github)
    restore(mirrored)
    s3.delete_object(Bucket="mirror", Key=archive)
    before = bucket_state(s3)
    with pytest.raises(SystemExit, match="no zip"):
        run_once()
    assert bucket_state(s3) == before

    # A leftover zip that differs from the snapshot: stop rather than replace it.
    s3.delete_object(Bucket="mirror", Key=mirrored)
    s3.put_object(Bucket="mirror", Key=archive, Body=b"not the snapshot")
    with pytest.raises(SystemExit, match="different contents"):
        run_once()


def test_snapshot_is_reproducible_and_refuses_what_a_checkout_would_change(tmp_path, monkeypatch):
    repo = tmp_path / "repo"

    def git(*args):
        return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True,
                              env={**os.environ, **mirror.GIT_ENV, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()

    def commit(**files):
        for name, content in files.items():
            Path(repo, name).write_text(content)
        git("add", "-A")
        git("commit", "-q", "-m", "x")
        return mirror.snapshot.__wrapped__(f"git::https://github.com/test/repo?ref={git('rev-parse', 'HEAD')}")

    def bare_clone(url):  # what mirror.clone makes, from the local repo instead of GitHub
        target = tmp_path / f"clone{len(list(tmp_path.glob('clone*')))}"
        subprocess.run(["git", "clone", "--bare", "--quiet", repo, target], check=True)
        return target

    repo.mkdir()
    git("init", "-q")
    monkeypatch.setattr(mirror, "clone", bare_clone)
    Path(repo, "run.sh").write_text("#!/bin/sh\n")
    Path(repo, "run.sh").chmod(0o755)
    archive = commit(**{"main.tf": "# crlf stays\r\n", ".gitattributes": "*.md text\n"})
    assert archive == mirror.snapshot.__wrapped__(f"git::https://github.com/test/repo?ref={git('rev-parse', 'HEAD')}")
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        assert z.namelist() == [".gitattributes", "main.tf", "run.sh"]
        assert z.read("main.tf") == b"# crlf stays\r\n"
        assert z.getinfo("run.sh").external_attr >> 16 == 0o100755

    assert "eol=crlf" in commit(**{".gitattributes": "*.tf eol=crlf\n"})
    Path(repo, ".gitattributes").unlink()
    os.symlink("main.tf", repo / "link.tf")
    assert "120000" in commit()


@pytest.mark.parametrize(
    "modules, overrides, error",
    [
        ({"registry.terraform.io/x/terraform-aws-modules/kms/aws": ["2.1.0"]}, {}, "should look like"),
        ({KMS: "2.1.0"}, {}, "exact versions"),
        ({KMS: ["~> 2.1"]}, {}, "exact versions"),
        ({KMS: ["2.1.0"]}, {"registries": "registry.terraform.io"}, "'registries'"),
        ({KMS: ["2.1.0"]}, {"prefix": 0}, "'prefix'"),  # unquoted 0 or off must not mean "no prefix"
        ({KMS: ["2.1.0"]}, {"prefx": "team"}, "prefx"),  # ignored, it would publish at the root
    ],
)
def test_rejects_a_malformed_config_before_doing_anything(s3, tmp_path, modules, overrides, error):
    with pytest.raises(SystemExit, match=error):
        run(tmp_path, modules, **overrides)
    assert bucket_state(s3) == {}


def test_ci_output_hides_aws_messages(tmp_path):
    # CI logs may be public, and AWS's messages name the bucket and the account. Real process: the handler is in __main__.
    config = tmp_path / "mirror.yaml"
    config.write_text(yaml.safe_dump({"modules": {f"{HOSTS[0]}/{KMS}": ["2.1.0"]}}))
    env = {
        "PATH": os.environ["PATH"], "CI": "true", "MIRROR_BUCKET": "secret-bucket-name",
        "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9", "AWS_MAX_ATTEMPTS": "1",  # nothing listens there
    }
    result = subprocess.run([sys.executable, Path(mirror.__file__), config], env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "EndpointConnectionError" in result.stderr
    assert "secret-bucket-name" not in result.stdout + result.stderr
