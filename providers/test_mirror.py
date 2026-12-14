"""End-to-end against a fake S3 (moto). Needs terraform and internet access for the real registries."""

import json
import os
import subprocess
import sys
from pathlib import Path

import boto3
import pytest
import yaml
from moto import mock_aws

import mirror

HOSTS = ["registry.terraform.io", "registry.opentofu.org"]
RANDOM = "registry.terraform.io/hashicorp/random"


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("MIRROR_BUCKET", "mirror")
    with mock_aws():
        client = boto3.client("s3")
        client.create_bucket(Bucket="mirror")
        yield client


def run(tmp_path, providers, **overrides):
    config = {"registries": HOSTS, "platforms": ["linux_amd64", "darwin_arm64"], "providers": providers}
    path = tmp_path / "mirror.yaml"
    path.write_text(yaml.safe_dump(config | overrides, sort_keys=False))  # keep providers in the order given
    mirror.main(path)


def index(s3, prefix=RANDOM):
    return set(json.load(s3.get_object(Bucket="mirror", Key=f"{prefix}/index.json")["Body"])["versions"])


def test_adds_new_versions_and_skips_mirrored_ones(s3, tmp_path, capsys):
    run(tmp_path, {"hashicorp/random": ["3.6.2", "3.6.2"]})  # repeated on purpose: must download once
    run(tmp_path, {"hashicorp/random": ["3.6.2", "3.6.3"]})

    log = capsys.readouterr().out
    for host in HOSTS:
        prefix = f"{host}/hashicorp/random"
        assert log.count(f"→ {prefix} 3.6.2") == 1
        assert log.count(f"→ {prefix} 3.6.3") == 1
        assert index(s3, prefix) == {"3.6.2", "3.6.3"}
        assert s3.get_object(Bucket="mirror", Key=f"{prefix}/index.json")["ContentType"] == "application/json"

        version = json.load(s3.get_object(Bucket="mirror", Key=f"{prefix}/3.6.3.json")["Body"])
        assert set(version["archives"]) == {"linux_amd64", "darwin_arm64"}
        for archive in version["archives"].values():
            s3.head_object(Bucket="mirror", Key=f"{prefix}/{archive['url']}")


@pytest.mark.parametrize(
    "providers, overrides, error",
    [
        ({"registry.terraform.io/registry.opentofu.org/hashicorp/random": ["3.6.3"]}, {}, "should look like"),
        ({"hashicorp/random": "3.6.3"}, {}, "as strings"),
        ({"hashicorp/random": ["3.6.3"]}, {"platforms": ["linux_amd64", "darwin-arm64"]}, "'platforms'"),
        # The valid, fully qualified provider comes first: nothing may be published before the error.
        ({RANDOM: ["3.6.3"], "hashicorp/time": ["0.12.1"]}, {"registries": "registry.terraform.io"}, "'registries'"),
        ({"hashicorp/random": ["3.6.3"]}, {"prefix": 0}, "'prefix'"),  # unquoted 0 or off must not mean "no prefix"
        ({"hashicorp/random": ["3.6.3"]}, {"prefx": "team"}, "prefx"),  # ignored, it would publish at the root
    ],
)
def test_rejects_a_malformed_config_before_doing_anything(s3, tmp_path, providers, overrides, error):
    with pytest.raises(SystemExit, match=error):
        run(tmp_path, providers, **overrides)
    assert "Contents" not in s3.list_objects_v2(Bucket="mirror")


def test_ci_output_hides_aws_messages(tmp_path):
    # CI logs may be public, and AWS's messages name the bucket and the account. Real process: the handler is in __main__.
    config = tmp_path / "mirror.yaml"
    config.write_text(yaml.safe_dump({"platforms": ["linux_amd64"], "providers": {RANDOM: ["3.6.3"]}}))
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


def test_fails_on_a_version_no_registry_publishes(s3, tmp_path):
    with pytest.raises(SystemExit, match="hashicorp/random 9.9.9"):
        run(tmp_path, {"hashicorp/random": ["9.9.9"]})


def test_leftover_zips_are_reused_only_if_identical(s3, tmp_path):
    def run_once():
        run(tmp_path, {"hashicorp/random": ["3.6.3"]}, registries=HOSTS[:1], platforms=["linux_amd64"])

    zip_key = f"{RANDOM}/terraform-provider-random_3.6.3_linux_amd64.zip"
    run_once()

    # A run that died after uploading the zip: the retry reuses the identical zip and publishes.
    s3.delete_object(Bucket="mirror", Key=f"{RANDOM}/3.6.3.json")
    run_once()
    s3.head_object(Bucket="mirror", Key=f"{RANDOM}/3.6.3.json")

    # Different bytes under the same key: stop, and leave everything as it was.
    s3.delete_object(Bucket="mirror", Key=f"{RANDOM}/3.6.3.json")
    s3.put_object(Bucket="mirror", Key=zip_key, Body=b"not the real zip")
    with pytest.raises(SystemExit, match="different contents"):
        run_once()
    assert s3.get_object(Bucket="mirror", Key=zip_key)["Body"].read() == b"not the real zip"
    with pytest.raises(s3.exceptions.ClientError):
        s3.head_object(Bucket="mirror", Key=f"{RANDOM}/3.6.3.json")


def test_a_failed_version_does_not_hide_earlier_ones(s3, tmp_path, monkeypatch):
    real_run = subprocess.run

    def fail_on_363(cmd, **kwargs):
        if "3.6.3" in Path(kwargs["cwd"], "main.tf.json").read_text():
            raise subprocess.CalledProcessError(1, cmd)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(mirror.subprocess, "run", fail_on_363)
    for _ in range(2):  # the retry fails the same way
        with pytest.raises(subprocess.CalledProcessError):
            run(tmp_path, {"hashicorp/random": ["3.6.2", "3.6.3"]}, registries=HOSTS[:1], platforms=["linux_amd64"])
        assert index(s3) == {"3.6.2"}
