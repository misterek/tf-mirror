# Module mirror

Copies the community registry modules listed in [`mirror.yaml`](mirror.yaml) into an S3 bucket, laid out as a
[module registry](https://developer.hashicorp.com/terraform/internals/module-registry-protocol), so Terraform and
OpenTofu users can install them without changing their `source` addresses. Read
[Before you use it](../README.md#before-you-use-it) first. For the bucket's permissions and write-once policy, see
[Bucket setup](../README.md#bucket-setup). The design, and what it was checked against, is in [`plan.md`](plan.md).
Run every command below from this folder.

Every approved version is published in two trees, and consumers pick one in their CLI config:

- `github/` sends clients to the exact GitHub commit the registries named for that version. Installs survive a
  registry outage but not a GitHub outage, and clients need git.
- `mirror/` serves a zip of that commit from the bucket. Installs need neither the registries nor GitHub.

## Running it

Needs [`uv`](https://docs.astral.sh/uv/), `git` and `terraform` on the PATH, plus `tofu` if anything is mirrored from
registry.opentofu.org. It also needs AWS credentials (environment or `AWS_PROFILE`) that can list, read and write the
bucket. The bucket's name comes from `MIRROR_BUCKET`, so nothing account-specific lives in this repo:

```sh
MIRROR_BUCKET=<bucket> uv run mirror.py     # reads mirror.yaml
```

- **Only exact versions, approved by a person.** Modules have no lock files, so this approval and the write-once
  records are the only check consumers get.
- **Each version is frozen at first mirror.** The run asks each registry where the version lives and accepts only a
  GitHub repo at a full SHA. It follows that SHA to its commit in a plain clone of the repo, and every registry has to
  lead to the same commit. That commit is recorded and never looked up again, so a tag moved later changes nothing.
- **A version is published only once it installs, children included.** The registry's own CLI has to install it
  from what the bucket already serves: `terraform` for registry.terraform.io, `tofu` for registry.opentofu.org. So a
  module's registry children need approving too, and a parent waits until they're in; children approved in the same
  run go first. The check runs with no credentials, a time limit, and a dead proxy that leaves only loopback (plus
  GitHub for `github/`). Both CLIs honour the proxy on every path tried, but it isn't a sandbox. Only the registry's
  own CLI is checked, so a Terraform user installing a registry.opentofu.org module by its full address isn't
  covered.
- **Left out of both trees:** a registry answer that isn't a GitHub repo at a full SHA (a tag name, a short SHA, an
  archive, another host, a `//subdir`), and a version that would install anything from outside the mirror.
- **Left out of `mirror/` only**, while `github/` still gets it: repos with symlinks, submodules or Git LFS files, or
  git attributes that change what a checkout gets (`eol=crlf`, filters).
- Only versions the bucket doesn't have yet are looked up, so re-running is cheap. Nothing is ever deleted.
- Problems with one version (not published, unsupported, blocked by the check) are reported, everything else is
  still mirrored, and the run exits 1 with a list. A registry that doesn't publish a version is logged on each run,
  even if another registry has it. Some things stop the run at once instead: registries that lead to different
  commits, a record in the bucket that is inconsistent or has changed, and network errors. In CI, text that comes
  from upstream (registry answers, CLI and git errors) is replaced by a note to run it locally.
- Run one copy at a time per bucket. The module folders in the bucket belong to this tool.

## Using the mirror

Serve the bucket over HTTPS:

- **OpenTofu** works straight from S3's own HTTPS endpoint, because it reads the download location from the JSON
  file. Checked against a real bucket.
- **Terraform** needs CloudFront (or another proxy) in front. It reads the location only from the
  `X-Terraform-Get` header, which S3 can't send. Each download file carries the location in its
  `x-amz-meta-terraform-get` metadata, and a viewer-response CloudFront Function, on a cache behaviour for
  `<prefix>/modules/*/download`, copies it into the header. It accepts only what the publisher writes for that
  tree, and answers 502 otherwise. Its logic was run in Node, not yet in CloudFront:

  ```js
  function handler(event) {
    var response = event.response;
    if (response.statusCode !== 200) return response;
    // .../modules/<tree>/<host>/<namespace>/<name>/<system>/<version>/download
    var parts = event.request.uri.split('/');
    var tree = parts[parts.length - 8] === 'modules' ? parts[parts.length - 7] : '';
    var header = response.headers['x-amz-meta-terraform-get'];
    var value = header && !header.multiValue ? header.value : '';
    var ok = tree === 'mirror' ? value === './module.zip'
      : tree === 'github' && /^git::https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\?ref=[0-9a-f]{40}$/.test(value);
    if (!ok) return { statusCode: 502, statusDescription: 'Bad Gateway' };
    response.headers['x-terraform-get'] = { value: value };
    return response;
  }
  ```

  Cache `versions` and errors briefly or not at all, and everything else for long.

Then add this to `~/.terraformrc`, `~/.tofurc` or a shared file chosen with `TF_CLI_CONFIG_FILE`. Set `<root>` to
`github` or `mirror`, the same in both blocks, and leave out `<prefix>/` if there is none:

```hcl
host "registry.terraform.io" {
  services = {
    "modules.v1" = "https://<mirror host>/<prefix>/modules/<root>/registry.terraform.io/"
  }
}

host "registry.opentofu.org" {
  services = {
    "modules.v1" = "https://<mirror host>/<prefix>/modules/<root>/registry.opentofu.org/"
  }
}
```

- This leaves provider installation alone: keep the provider mirror's `provider_installation` block as it is.
- **Credentials:** both CLIs send any token they hold for `registry.terraform.io` or `registry.opentofu.org` (from the
  CLI config, a `TF_TOKEN_*` variable or a credentials helper) to these URLs. Remove them, or don't point these
  overrides at a host you don't trust with them.
- Switching between `github/` and `mirror/` can change which child version a fresh install picks, if the two trees
  hold different versions. A changed URL doesn't replace modules already installed, so check a switch in a clean
  working directory.
- Anyone who controls their own CLI config can bypass these overrides, and so can modules written with direct Git or
  HTTP sources. Tooling meant to reach the real registries needs its own CLI config.

## Tests

```sh
uv run pytest
```

S3 is faked with moto, but the real registries, GitHub, `terraform` and `tofu` are used, so this needs internet access
(about 20 seconds).
