"""Mirror Terraform/OpenTofu providers into an S3 bucket laid out as a provider network mirror.

    MIRROR_BUCKET=<bucket> uv run mirror.py [mirror.yaml]

For each provider version in the config that isn't in the bucket yet:
  1. stock `terraform providers mirror` downloads it into a temp folder
     (registry lookups, GPG and checksum verification, h1 hashes),
  2. we upload its zips, then its <version>.json,
  3. we rewrite the provider's index.json to list every version in the bucket.

The bucket is the only state. A version is mirrored once and its bytes never change afterwards:
published x.y.z releases are immutable, so different bytes for one would mean tampering.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from functools import cache
from pathlib import Path

import boto3
import yaml
from botocore.exceptions import BotoCoreError, ClientError


def main(config_path="mirror.yaml"):
    cfg = load_config(config_path)
    s3 = boto3.client("s3")
    bucket = cfg["bucket"]
    root = cfg.get("prefix", "").strip("/")
    not_mirrored = []

    for source, versions in cfg["providers"].items():
        versions = list(dict.fromkeys(versions))  # a version listed twice would otherwise be downloaded twice
        parts = source.lower().split("/")
        namespace, name = parts[-2:]
        hosts = parts[:-2] or cfg["registries"]  # a source with a hostname comes from that registry only
        unseen = set(versions)

        for host in hosts:
            address = f"{host}/{namespace}/{name}"
            prefix = "/".join(filter(None, [root, address]))
            # Before contacting the registry, so an index a failed run left incomplete gets repaired regardless.
            mirrored = update_index(s3, bucket, prefix)
            unseen -= mirrored
            missing = [v for v in versions if v not in mirrored]
            if not missing:
                continue

            published = published_platforms(host, namespace, name)
            for version in missing:
                platforms = set(cfg["platforms"]) & published.get(version, set())
                if not platforms:
                    print(f"{address} {version}: not published there for any of our platforms, skipping")
                    continue
                if skipped := set(cfg["platforms"]) - platforms:
                    # Published versions never change, so make a missing platform visible (it could be a typo).
                    print(f"{address} {version}: not published for {' '.join(sorted(skipped))}")
                unseen.discard(version)
                mirror_version(s3, bucket, prefix, address, version, platforms)
                update_index(s3, bucket, prefix)  # right away, so a later failure can't keep this version hidden

        not_mirrored += [f"{source} {v}" for v in sorted(unseen)]

    if not_mirrored:
        sys.exit("Not available from any registry for our platforms:\n  " + "\n  ".join(not_mirrored))


def load_config(path):
    """Read mirror.yaml, stopping on mistakes before anything touches a registry or the bucket.

    Mirrored versions are permanent, so a typo must not get as far as publishing something.
    """
    cfg = yaml.safe_load(Path(path).read_text())

    def require(ok, problem):
        if not ok:
            sys.exit(f"{path}: {problem}")

    # Otherwise ignored: a misspelt prefx: would publish at the bucket's root, permanently.
    unknown = ", ".join(map(str, set(cfg) - {"prefix", "registries", "platforms", "providers"}))
    require(not unknown, f"unknown {unknown}: the keys are prefix, registries, platforms and providers (the bucket comes from MIRROR_BUCKET)")
    # The bucket name stays out of the repo, which may be public.
    cfg["bucket"] = os.environ.get("MIRROR_BUCKET")
    require(cfg["bucket"], "set the MIRROR_BUCKET environment variable to the bucket's name")
    # Unquoted, YAML reads 0 or off as a number or false, which must not silently mean "no prefix".
    require(isinstance(cfg.get("prefix", ""), str), "quote 'prefix', like prefix: \"team\" (or prefix: \"\" for none)")
    platforms = cfg.get("platforms")
    require(
        strings(platforms) and all(re.fullmatch(r"[a-z0-9]+_[a-z0-9]+", p) for p in platforms),
        "'platforms' should be a list like [linux_amd64, darwin_arm64]",
    )
    for source, versions in cfg["providers"].items():
        parts = source.split("/")
        require(len(parts) in (2, 3) and all(parts), f"{source!r} should look like hashicorp/aws or registry.terraform.io/hashicorp/aws")
        require(strings(versions), f'list the versions of {source} as strings, like {source}: ["1.2.3"]')
        require(len(parts) == 3 or strings(cfg.get("registries")), f"{source} has no hostname, so 'registries' must list hostnames")
    return cfg


def strings(value):
    """True for a non-empty list of non-empty strings without surrounding whitespace."""
    return isinstance(value, list) and value and all(isinstance(v, str) and v and v == v.strip() for v in value)


def published_platforms(host, namespace, name):
    """{version: {"os_arch", ...}} for every version of a provider the registry publishes."""
    api = providers_api(host)  # outside the try: a missing discovery document is an error, not "no such provider"
    try:
        data = get_json(f"{api}{namespace}/{name}/versions")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        raise
    # "platforms" is optional in the registry protocol.
    return {v["version"]: {f"{p['os']}_{p['arch']}" for p in v.get("platforms", [])} for v in data["versions"]}


@cache
def providers_api(host):
    """Base URL of a registry's provider API, found through service discovery."""
    url = f"https://{host}/.well-known/terraform.json"
    return urllib.parse.urljoin(url, get_json(url)["providers.v1"])


def get_json(url):
    # registry.opentofu.org answers 403 to urllib's default User-Agent.
    request = urllib.request.Request(url, headers={"User-Agent": "terraform-provider-mirror"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def mirror_version(s3, bucket, prefix, address, version, platforms):
    print(f"→ {address} {version}: {' '.join(sorted(platforms))}", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        config = {"terraform": {"required_providers": {"p": {"source": address, "version": f"= {version}"}}}}
        Path(tmp, "main.tf.json").write_text(json.dumps(config))
        subprocess.run(
            ["terraform", "providers", "mirror", *(f"-platform={p}" for p in sorted(platforms)), "out"],
            cwd=tmp,
            # Ignore this machine's CLI config: it may point at this very mirror.
            env={**os.environ, "TF_CLI_CONFIG_FILE": os.devnull},
            # Terraform checks each zip's checksum and GPG signature and exits non-zero on failure;
            # check=True makes that raise before anything below is uploaded.
            check=True,
        )

        out = Path(tmp, "out", address)
        version_json = (out / f"{version}.json").read_bytes()
        for archive in json.loads(version_json)["archives"].values():
            put_once(s3, bucket, f"{prefix}/{archive['url']}", (out / archive["url"]).read_bytes(), "application/zip")
        # Last: once <version>.json exists the version is published, and every zip it names is already there.
        put_once(s3, bucket, f"{prefix}/{version}.json", version_json, "application/json")


def put_once(s3, bucket, key, body, content_type):
    """Write a key that must never change. If it already exists, it has to hold exactly these bytes.

    A leftover from a run that died part-way, or a run that overlapped this one, holds identical bytes and is fine.
    Anything else means a release changed upstream, so stop rather than replace what's there.
    """
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type, IfNoneMatch="*")
    except ClientError as e:
        if e.response["Error"]["Code"] != "PreconditionFailed":
            raise
        if s3.get_object(Bucket=bucket, Key=key)["Body"].read() != body:
            sys.exit(f"{key} is already in the bucket with different contents; refusing to replace it")


def update_index(s3, bucket, prefix):
    """Make index.json list every version with a <version>.json in the bucket, and return those versions.

    Built from the bucket, never taken from Terraform: its index.json only knows its own temp folder.
    """
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{prefix}/", Delimiter="/")
    names = [obj["Key"].removeprefix(f"{prefix}/") for page in pages for obj in page.get("Contents", [])]
    versions = {n.removesuffix(".json") for n in names if n.endswith(".json") and n != "index.json"}

    key = f"{prefix}/index.json"
    body = json.dumps({"versions": {v: {} for v in versions}}, indent=2, sort_keys=True)
    if versions and body != read(s3, bucket, key):
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
    return versions


def read(s3, bucket, key):
    try:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
    except s3.exceptions.NoSuchKey:
        return None


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (BotoCoreError, ClientError) as e:
        if not os.environ.get("CI"):
            raise
        # CI logs may be public, and AWS's own messages name the bucket, the account and the role.
        what = f"{e.operation_name}: {e.response['Error']['Code']}" if isinstance(e, ClientError) else type(e).__name__
        sys.exit(f"AWS error ({what}). Details are hidden because CI logs may be public; run it locally to see them.")
