"""Mirror approved Terraform/OpenTofu registry modules into an S3 bucket laid out as a module registry.

    MIRROR_BUCKET=<bucket> uv run mirror.py [mirror.yaml]

Every approved version is published in two trees, and consumers choose one in their CLI config:
  github/  points clients at the exact GitHub commit the registries named for that version,
  mirror/  serves a zip of that commit from the bucket, so installs need neither the registries nor GitHub.

For each module version in the config that the bucket doesn't fully have yet:
  1. ask each registry without a record for it where the version lives. Only a GitHub repo at a full SHA is
     accepted, the SHA must lead to a commit in a plain clone of the repo, and every answer must lead to the same one,
  2. check that the registry's own CLI (`terraform` or `tofu`) installs it with its children from what the bucket
     serves plus this version, and from nothing else,
  3. upload its zip (mirror/ only), then its write-once <version>/download record, then the module's `versions` list.

The records are the only state, and once written they never change. See plan.md for the design.
"""

import atexit
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from functools import cache, partial
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

import boto3
import yaml
from botocore.exceptions import BotoCoreError, ClientError

TREES = ("github", "mirror")  # in publishing order: a mirror/ record is made from the github/ one
LOCATION = re.compile(r"git::https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?\?ref=([0-9a-f]{40})")
# Git attributes that make a checkout differ from the stored blobs, which a zip of the blobs then couldn't match.
CHECKOUT_ATTRIBUTES = {"filter", "ident", "working-tree-encoding", "crlf"}
# Keep this machine's git config out of it (no URL rewrites, credential helpers or prompts), and give up on a stalled
# transfer rather than hang.
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_HTTP_LOW_SPEED_LIMIT": "1000", "GIT_HTTP_LOW_SPEED_TIME": "60"}
TIMEOUT = 300  # seconds, for a clone or an install check
# The CLI whose default registry each host is, which is the one its users install with.
CLIS = {"registry.terraform.io": "terraform", "registry.opentofu.org": "tofu"}


def main(config_path="mirror.yaml"):
    cfg = load_config(config_path)
    s3 = boto3.client("s3")
    bucket = cfg["bucket"]
    root = cfg.get("prefix", "").strip("/")
    registries = [h.lower() for h in cfg.get("registries") or []]

    # Approvals grouped by module and version however they were written, so that every registry's answer for a
    # version is compared with every other's, and with everything already in the bucket.
    wanted = {}  # module: {version: [hosts]}
    for source, versions in cfg["modules"].items():
        parts = source.lower().split("/")
        for version in versions:
            hosts = wanted.setdefault("/".join(parts[-3:]), {}).setdefault(version, [])
            hosts += [h for h in parts[:-3] or registries if h not in hosts]  # with a hostname: that registry only
    known = sorted({*CLIS, *registries, *(h for vs in wanted.values() for hosts in vs.values() for h in hosts)})

    records, todo, problems = {}, [], []
    for module, versions in wanted.items():
        # Checked before anything is written or anyone upstream is asked. Then the lists are repaired, so one that a
        # failed run left incomplete gets fixed regardless, but never to advertise something inconsistent.
        records |= load_records(s3, bucket, root, module, known)
        for tree in TREES:
            for host in known:
                write_versions(s3, bucket, key_prefix(root, tree, host, module), records[tree, host, module])
        for version, hosts in versions.items():
            answers, problem = resolve(hosts, module, version, records)
            if problem:
                problems.append(f"{module} {version}: {problem}")
            todo += [(tree, host, module, version, answer) for tree in TREES for host, answer in answers.items()
                     if version not in records[tree, host, module]]

    # A version is published only once it installs with its children, so a parent waits for children approved in
    # the same run: retry whatever is blocked for as long as something new gets published.
    blocked = []
    while todo:
        blocked = [(item, problem) for item in todo if (problem := publish(s3, bucket, root, *item, records))]
        if len(blocked) == len(todo):
            break
        todo = [item for item, _ in blocked]
    problems += [f"{tree}/{host}/{module} {version}: {problem}" for (tree, host, module, version, _), problem in blocked]

    if problems:
        sys.exit("Not mirrored:\n  " + "\n  ".join(problems))


def load_config(path):
    """Read mirror.yaml, stopping on mistakes before anything touches a registry or the bucket.

    Mirrored versions are permanent, so a typo must not get as far as publishing something.
    """
    cfg = yaml.safe_load(Path(path).read_text()) or {}

    def require(ok, problem):
        if not ok:
            sys.exit(f"{path}: {problem}")

    # Otherwise ignored: a misspelt prefx: would publish at the bucket's root, permanently.
    unknown = ", ".join(map(str, set(cfg) - {"prefix", "registries", "modules"}))
    require(not unknown, f"unknown {unknown}: the keys are prefix, registries and modules (the bucket comes from MIRROR_BUCKET)")
    # The bucket name stays out of the repo, which may be public.
    cfg["bucket"] = os.environ.get("MIRROR_BUCKET")
    require(cfg["bucket"], "set the MIRROR_BUCKET environment variable to the bucket's name")
    # Unquoted, YAML reads 0 or off as a number or false, which must not silently mean "no prefix".
    require(isinstance(cfg.get("prefix", ""), str), "quote 'prefix', like prefix: \"team\" (or prefix: \"\" for none)")
    require(isinstance(cfg.get("modules"), dict), "list the approved modules under 'modules' (modules: {} for none)")
    for source, versions in cfg["modules"].items():
        parts = source.split("/")
        require(len(parts) in (3, 4) and all(parts),
                f"{source!r} should look like terraform-aws-modules/vpc/aws or registry.terraform.io/terraform-aws-modules/vpc/aws")
        require(strings(versions) and all(re.fullmatch(r"\d+\.\d+\.\d+([-+][0-9A-Za-z.+-]+)?", v) for v in versions),
                f'list exact versions of {source} as strings, like {source}: ["1.2.3"]')
        require(len(parts) == 4 or strings(cfg.get("registries")), f"{source} has no hostname, so 'registries' must list hostnames")
    return cfg


def strings(value):
    """True for a non-empty list of non-empty strings without surrounding whitespace."""
    return isinstance(value, list) and value and all(isinstance(v, str) and v and v == v.strip() for v in value)


def key_prefix(root, tree, host="", module=""):
    return "/".join(filter(None, [root, "modules", tree, host, module]))


def resolve(hosts, module, version, records):
    """({host: (source, advertised)}, problem) for the requested registries that have the version.

    `source` names the commit itself; `advertised` is what the registry said. A registry with a record isn't asked
    again: its first answer is frozen. Fresh answers must lead to the same commit as each other, and as every record of
    the version in the bucket, whichever tree or registry it's under. If they don't, something upstream has changed,
    so stop rather than pick one.
    """
    answers = {}
    sources = {r["source"] for (_, _, m), found in records.items() if m == module and (r := found.get(version))}
    for host in hosts:
        if github := records["github", host, module].get(version):
            answers[host] = github["source"], github.get("advertised")
            continue
        advertised = registry_location(host, module, version)
        if advertised is None:
            # Logged even if another registry has it: OpenTofu users of short addresses can't use that one's copy.
            print(f"{host}/{module} {version}: not published there", flush=True)
            continue
        source, problem = pin(advertised)
        if problem:
            return {}, f"{host} {problem}"
        answers[host] = source, advertised
        sources.add(source)
    if len({source.lower() for source in sources}) > 1:  # GitHub ignores case in owner and repo names
        sys.exit(f"{module} {version}: the registries' answers lead to different commits ({', '.join(sorted(sources))}); refusing to publish")
    return answers, None if answers else "not published by any registry"


def pin(advertised):
    """(The location rewritten to name its commit, None), or (None, why it can't be mirrored).

    A registry may name an annotated tag object instead of its commit (registry.opentofu.org does for some modules),
    and clients follow the tag, so the commit is what gets compared and frozen. It must be in a plain clone, because
    that's where clients look for it: GitHub would serve a commit from a fork to a direct fetch.
    """
    match = LOCATION.fullmatch(advertised)
    if not match:
        return None, f"gives {upstream(repr(advertised))}; only git::https://github.com/<owner>/<repo>?ref=<full SHA> is supported"
    owner, repo, ref = match.groups()
    repo_dir = clone(f"https://github.com/{owner}/{repo}")
    if not isinstance(repo_dir, Path):
        return None, repo_dir
    commit = git(repo_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).strip().decode()
    if not commit:
        return None, f"names {ref}, which doesn't lead to a commit in a clone of github.com/{owner}/{repo}"
    return f"git::https://github.com/{owner}/{repo}?ref={commit}", None


@cache
def clone(url):
    """A bare clone of a repo, made once per run, or why there isn't one."""
    repo_dir = Path(tempfile.mkdtemp(prefix="module-mirror-"))
    atexit.register(shutil.rmtree, repo_dir, ignore_errors=True)
    try:
        result = subprocess.run(["git", "clone", "--bare", "--quiet", url, repo_dir], env=minimal_env(),
                                capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"cloning {url} took over {TIMEOUT} s"
    return f"can't clone {url}: {upstream(' '.join(result.stderr.split()))}" if result.returncode else repo_dir


def git(repo_dir, *args, data=None, check=True):
    return subprocess.run(["git", "-C", repo_dir, *args], env=minimal_env(), input=data, capture_output=True,
                          check=check).stdout


def minimal_env(home=os.devnull, **extra):
    """The environment for git and the CLIs: nothing of this one's beyond PATH. No credentials, tokens or settings.

    Module sources choose where the CLIs connect and how (s3::, gcs::, ...), so they mustn't find the writer's keys.
    """
    return {"PATH": os.environ["PATH"], "HOME": home, **GIT_ENV, **extra}


def upstream(text):
    """Text that came from upstream (a registry, git or a CLI). Not ours to print in public CI logs."""
    return "(details hidden because CI logs may be public; run it locally to see them)" if os.environ.get("CI") else text


def registry_location(host, module, version):
    """Where a registry says a module version's source is ("" if it doesn't say), or None if it hasn't got it."""
    request = urllib.request.Request(f"{modules_api(host)}{module}/{version}/download", headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body, header = response.read(), response.headers.get("X-Terraform-Get")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    # registry.terraform.io answers with the header, registry.opentofu.org with a JSON body. Two different answers
    # come back joined, and fail the format check like any other unexpected answer.
    answers = {json.loads(body).get("location") if body.strip() else None, header} - {None, ""}
    return " | ".join(sorted(answers))


@cache
def modules_api(host):
    """Base URL of a registry's module API, found through service discovery."""
    url = f"https://{host}/.well-known/terraform.json"
    return urllib.parse.urljoin(url, get_json(url)["modules.v1"])


# registry.opentofu.org answers 403 to urllib's default User-Agent.
HEADERS = {"User-Agent": "terraform-module-mirror"}


def get_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=60) as response:
        return json.load(response)


def publish(s3, bucket, root, tree, host, module, version, answer, records):
    """Publish one version in one tree. Returns why it can't be published yet, or None once it is."""
    prefix = key_prefix(root, tree, host, module)
    source, advertised = answer
    record = {"module": f"{host}/{module}", "version": version, "source": source}
    files = {}  # key: (body, metadata), in upload order
    if tree == "github":
        record |= {"advertised": advertised, "location": source}
    else:
        github = records["github", host, module].get(version)
        if not github:
            return "waiting for its github/ record"
        record["source"] = github["source"]  # always the frozen commit, never a fresh answer
        archive = snapshot(record["source"])
        if isinstance(archive, str):
            return archive
        files[f"{prefix}/{version}/module.zip"] = (archive, {})
        record |= {"location": "./module.zip", "sha256": hashlib.sha256(archive).hexdigest()}
    # The location twice: in the body for OpenTofu, and as metadata for CloudFront to send as Terraform's header.
    files[f"{prefix}/{version}/download"] = (json.dumps(record, indent=2, sort_keys=True).encode(),
                                             {"terraform-get": record["location"]})

    print(f"→ {tree}/{host}/{module} {version}", flush=True)
    versions = (versions_body([*records[tree, host, module], version]).encode(), {})
    if problem := check_install(s3, bucket, root, tree, host, module, version, files | {f"{prefix}/versions": versions}):
        print(f"  not yet: {problem}", flush=True)
        return problem
    # The zip first: once the record exists the version is published, and its zip must already be there.
    for key, (body, metadata) in files.items():
        put_once(s3, bucket, key, body, "application/zip" if key.endswith(".zip") else "application/json", metadata)
    records[tree, host, module][version] = record
    write_versions(s3, bucket, prefix, records[tree, host, module])  # right away, so it's never left hidden


@cache
def snapshot(source):
    """A zip of the commit's tracked files, read from git's own objects, or why there can't be one.

    Reading blobs rather than checking out keeps this machine's git settings out of the bytes. Anything a client's
    checkout would get differently is refused for now.
    """
    owner, repo, commit = LOCATION.fullmatch(source).groups()
    repo_dir = clone(f"https://github.com/{owner}/{repo}")
    if not isinstance(repo_dir, Path):
        return repo_dir
    if not git(repo_dir, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", check=False).strip():
        return f"commit {commit} isn't in a clone of github.com/{owner}/{repo}"

    files = []
    for entry in git(repo_dir, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0")[:-1]:
        info, path = entry.split(b"\t", 1)
        mode, _, oid = info.decode().split()
        path = path.decode()
        if mode not in ("100644", "100755"):
            return f"{path} has git mode {mode}; symlinks and submodules aren't supported"
        if any(part in ("", ".", "..") or part.lower() == ".git" for part in path.split("/")):
            return f"unsafe path {path!r}"
        data = git(repo_dir, "cat-file", "blob", oid)
        if data.startswith(b"version https://git-lfs.github.com/spec/"):
            return f"{path} is a Git LFS pointer; LFS isn't supported"
        files.append((path, mode, data))
    if len({path.lower() for path, _, _ in files}) < len(files):
        return "has paths that differ only in case, which collide on case-insensitive filesystems"

    paths = b"".join(path.encode() + b"\0" for path, _, _ in files)
    attributes = git(repo_dir, "check-attr", f"--source={commit}", "--all", "-z", "--stdin", data=paths)
    for path, name, value in zip(*[iter(attributes.decode().split("\0"))] * 3):
        if (name in CHECKOUT_ATTRIBUTES and value != "unset") or (name == "eol" and value == "crlf"):
            return f"{path} has the git attribute {name}={value}, which changes the bytes a checkout gets"

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:  # stored, not deflated: zlib versions differ, and a retry must match
        for path, mode, data in sorted(files):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3  # Unix, so that the mode below counts
            info.external_attr = int(mode, 8) << 16
            archive.writestr(info, data)
    return out.getvalue()


def check_install(s3, bucket, root, tree, host, module, version, overlay):
    """Why the version doesn't install from what the bucket serves plus `overlay`, or None if it does.

    It runs the CLI whose default registry the host is, as its users would, with both registries pointed at this tree,
    so children resolve exactly as they will for clients. A dead proxy leaves only loopback, plus GitHub for github/,
    and git may use only https. That isn't a sandbox, so the CLI also gets no credentials and a time limit.
    """
    cli = CLIS.get(host, "terraform")
    if not shutil.which(cli):
        sys.exit(f"{cli} isn't on the PATH; it's needed to check modules from {host}")
    served = partial(serve, s3, bucket, f"{key_prefix(root, tree)}/", overlay)
    server = make_server("127.0.0.1", 0, served, handler_class=QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base, hosts = f"http://127.0.0.1:{server.server_port}", sorted({host, *CLIS})
    cli_config = "".join(f'host "{h}" {{\n  services = {{ "modules.v1" = "{base}/{key_prefix(root, tree, h)}/" }}\n}}\n'
                         for h in hosts)
    no_proxy = "127.0.0.1,localhost" + (",github.com" if tree == "github" else "")
    offline = {name: "http://127.0.0.1:9" for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
    offline |= {"no_proxy": no_proxy, "NO_PROXY": no_proxy, "GIT_ALLOW_PROTOCOL": "https", "CHECKPOINT_DISABLE": "1"}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "cli.tfrc").write_text(cli_config)
            main_tf = {"module": {"m": {"source": f"{host}/{module}", "version": version}}}
            Path(tmp, "main.tf.json").write_text(json.dumps(main_tf))
            Path(tmp, "home").mkdir()
            env = minimal_env(str(Path(tmp, "home")), TF_CLI_CONFIG_FILE=str(Path(tmp, "cli.tfrc")), **offline)
            try:
                result = subprocess.run([cli, "get", "-no-color"], cwd=tmp, env=env, capture_output=True, text=True,
                                        timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                return f"{cli} get took over {TIMEOUT} s"
            if result.returncode:
                return f"{cli} get fails: " + upstream(" ".join(result.stderr.split())[:500])
            installed = json.loads(Path(tmp, ".terraform/modules/modules.json").read_text())["Modules"]
    finally:
        server.shutdown()
        server.server_close()
    outside = sorted({m["Source"] for m in installed if m["Key"] and not from_mirror(m, hosts)})
    if outside:
        return "would install from outside the mirror: " + upstream(", ".join(outside))


def from_mirror(installed, hosts):
    """Whether a module in modules.json came through the mirror: a relative path, or a module from the hosts served."""
    source = installed["Source"].split("//")[0]
    return source.startswith(("./", "../")) or ("Version" in installed and source.split("/")[0] in hosts)


def serve(s3, bucket, tree_prefix, overlay, environ, start_response):
    """WSGI app: the tree being checked, read-only, plus `overlay`, adding X-Terraform-Get from metadata like CloudFront.

    Only reads, and only that tree: the server runs with the writer's keys, and anything on this machine can reach it.
    """
    key = environ["PATH_INFO"].lstrip("/")
    if environ["REQUEST_METHOD"] not in ("GET", "HEAD") or not key.startswith(tree_prefix):
        start_response("404 Not Found", [("Content-Length", "0")])
        return [b""]
    try:
        body, metadata = overlay.get(key) or fetch(s3, bucket, key)
    except (BotoCoreError, ClientError) as e:
        missing = isinstance(e, ClientError) and e.response["Error"]["Code"] == "NoSuchKey"
        start_response("404 Not Found" if missing else "502 Bad Gateway", [("Content-Length", "0")])
        return [b""]
    headers = [("Content-Length", str(len(body)))]
    if "terraform-get" in metadata:
        headers.append(("X-Terraform-Get", metadata["terraform-get"]))
    start_response("200 OK", headers)
    return [b""] if environ["REQUEST_METHOD"] == "HEAD" else [body]


def fetch(s3, bucket, key):
    obj = s3.get_object(Bucket=bucket, Key=key)
    return obj["Body"].read(), obj["Metadata"]


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):  # a line per request would bury the run's own output
        pass


def put_once(s3, bucket, key, body, content_type, metadata):
    """Write a key that must never change. If it already exists, it has to hold exactly these bytes and metadata.

    A leftover from a run that died part-way, or a run that overlapped this one, matches and is fine. Anything else
    means something changed, so stop rather than replace what's there. The metadata counts because it's what
    Terraform installs from.
    """
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type, Metadata=metadata, IfNoneMatch="*")
    except ClientError as e:
        if e.response["Error"]["Code"] != "PreconditionFailed":
            raise
        existing = s3.get_object(Bucket=bucket, Key=key)
        if existing["Body"].read() != body or existing["Metadata"] != metadata:
            sys.exit(f"{key} is already in the bucket with different contents; refusing to replace it")


def load_records(s3, bucket, root, module, hosts):
    """{(tree, host, module): {version: record}} for every record of the module, all checked before anything else.

    Each must be well-formed and agree with its own metadata. A mirror/ record needs its zip and a github/ record
    beside it. All records of a version, in both trees and from every registry, must name the same commit. Anything
    else means something in the bucket was changed, so stop before writing anything and let a person look.
    """
    found, sources = {}, {}
    for tree in TREES:  # github/ first, so that each mirror/ record can be checked against it
        for host in hosts:
            prefix = key_prefix(root, tree, host, module)
            pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{prefix}/")
            keys = {obj["Key"] for page in pages for obj in page.get("Contents", [])}
            found[tree, host, module] = versions = {}
            for key in sorted(keys):
                version, _, name = key.removeprefix(f"{prefix}/").partition("/")
                if name != "download":
                    continue
                record = read_record(s3, bucket, key, f"{host}/{module}", tree, version)
                if tree == "mirror" and (f"{prefix}/{version}/module.zip" not in keys
                                         or version not in found["github", host, module]):
                    sys.exit(f"{key} has no zip or no github/ record beside it; refusing to publish anything until a person has looked")
                versions[version] = record
                sources.setdefault(version, set()).add(record["source"].lower())  # GitHub ignores case
    if mixed := sorted(version for version, names in sources.items() if len(names) > 1):
        sys.exit(f"{module}: the bucket's records name different commits for {', '.join(mixed)}; refusing to publish anything until a person has looked")
    return found


def read_record(s3, bucket, key, address, tree, version):
    """A download record, checked on its own. What Terraform installs (the metadata) must be what OpenTofu installs
    (the body's location)."""
    obj = s3.get_object(Bucket=bucket, Key=key)
    try:
        record = json.loads(obj["Body"].read())
    except ValueError:
        record = None
    record = record if isinstance(record, dict) else {}
    source = record.get("source")
    expected = {"module": address, "version": version, "location": "./module.zip" if tree == "mirror" else source}
    # Exactly the fields this script writes: a foreign one could change an installer (OpenTofu's
    # use_registry_credentials does, even when false).
    fields = {"module", "version", "source", "location", "advertised" if tree == "github" else "sha256"}
    if not (set(record) == fields and isinstance(source, str) and LOCATION.fullmatch(source)
            and all(record.get(name) == value for name, value in expected.items())
            and obj["Metadata"].get("terraform-get") == expected["location"]
            and (tree == "github" or re.fullmatch(r"[0-9a-f]{64}", str(record.get("sha256"))))):
        sys.exit(f"{key} doesn't hold a consistent record; refusing to publish anything until a person has looked")
    return record


def write_versions(s3, bucket, prefix, records):
    """Make `versions` list exactly the versions that have records.

    Written only if it differs, and created only once there's something to list. An existing list is kept in step
    even when nothing is left, so it never offers a version without a record.
    """
    body, current = versions_body(records), read(s3, bucket, f"{prefix}/versions")
    if body != current and (records or current is not None):
        s3.put_object(Bucket=bucket, Key=f"{prefix}/versions", Body=body, ContentType="application/json")


def versions_body(versions):
    return json.dumps({"modules": [{"versions": [{"version": v} for v in sorted(versions)]}]}, indent=2)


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
