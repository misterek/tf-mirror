# Module mirror: design

Updated 2026-12-13. Built as `mirror.py`; see `README.md` for running and using it. Read the top-level
[README.md](../README.md) first.

Let Terraform and OpenTofu users install approved community module versions through the mirror, during a registry
outage too, without changing their registry `source` addresses. A version becomes available only after someone lists
it in `modules/mirror.yaml`. Keep the provider mirror working unchanged.

Modules have no lock file. For providers, consumers' committed lock files are a second check. For modules, approval
and write-once records are the only protection.

## Decisions

- **Approvals list exact versions only**, as for providers. The first mirror run resolves each version to a commit
  and freezes it in a write-once record. Later tag moves or registry changes can't affect it.
- **Two roots in the bucket**, and consumers choose one in their CLI config:
  - `github/` hands clients a Git location, `git::https://github.com/<owner>/<repo>?ref=<full commit>`, and they
    clone from GitHub. This survives a registry outage but not a GitHub outage, and clients need git.
  - `mirror/` serves a zip of that same commit from the bucket, so clients need neither git nor GitHub. It survives
    both outages for a module whose registry children are in `mirror/` too. Direct Git or HTTP sources inside a module
    still go to their own hosts.
  Build `github/` first and `mirror/` second. Each root serves on its own, but the `mirror/` publisher snapshots the
  commit from the `github/` record, and adding `mirror/` rewrites nothing. There's no automatic fallback between them.
  The default is decided later; `mirror/` is the likely choice once proven. The folder names become permanent once
  something is written under them.
- **Raw S3 is enough for OpenTofu. Terraform needs an endpoint that adds a header**, planned as CloudFront, which is
  optional and only for Terraform consumers. Raw S3 still serves providers, and zips to both CLIs. See "Serving".
- **Own folder:** `modules/mirror.py`, `modules/mirror.yaml` and `modules/test_mirror.py`, as its own uv project,
  with its own copies of `put_once`, `MIRROR_BUCKET` handling and the `CI` error handling.

## What we know

Checked by reading the source of Terraform 1.16.3 and OpenTofu 1.13.9, and by live registry requests. Re-check on
CLI upgrades.

- For `terraform-aws-modules/vpc/aws` 5.21.0, registry.terraform.io answers `204` with
  `X-Terraform-Get: git::https://github.com/terraform-aws-modules/terraform-aws-vpc?ref=7c1f791efd61f326ed6102d564d1a65d1eceedf0`.
  registry.opentofu.org answers `200` with the same address in a JSON body: `{"location": "..."}`. `git ls-remote`
  gives the same commit for `refs/tags/v5.21.0`. That's one example; inspect each upstream response before trusting it.
- Terraform accepts `200` or `204` from `<version>/download` but takes the location only from the `X-Terraform-Get`
  header. S3 can't send that header: user metadata keeps its `x-amz-meta-` prefix, and S3's HTTPS endpoint doesn't
  redirect. So Terraform can't install modules from raw S3. It lists versions, then fails at the download step.
  Its error includes the response body, so the body must be safe for public logs.
- On a `200`, OpenTofu reads the body as JSON. A non-empty `location` wins; an empty or missing one falls back to the
  header; invalid JSON is an error. Never set `use_registry_credentials`: even `false` selects a different install
  path.
- Both resolve a location starting with `./` or `../` against the download URL, so stored records need no hostname.
- A full 40-hex `ref` works in both (go-getter 1.8.6 in Terraform, 1.8.8 in OpenTofu). A fresh install clones the
  whole repo, then checks out the commit. Freezing the location doesn't keep it reachable: a deleted repo fails during
  the clone, and a commit missing from an otherwise successful clone fails with `invalid ref`. Neither picks anything
  else. Both initialise submodules recursively, which may contact other hosts.
- Both CLIs send credentials for the original registry hosts (`registry.terraform.io`, `registry.opentofu.org`) to
  the override URL, whether they come from the CLI config, `TF_TOKEN_*` variables or a credentials helper. Consumer
  docs must say so.
- Earlier, a local synthetic registry served a module to both CLIs. With a CLI `host` override, both kept the short
  source address and requested the version list, the download endpoint and the archive, in that order. Later tests
  with the real binaries resolved a relative `./module.zip` and installed from both trees.

## Consumer configuration

Keep the `provider_installation` block unchanged. Add these to `~/.terraformrc`, `~/.tofurc` or a shared file chosen
with `TF_CLI_CONFIG_FILE`, with `<root>` set to `github` or `mirror` in both:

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

- Leave out `<prefix>/` if there is none, and keep the trailing slashes. Each override replaces service discovery for
  that host. A modules-only map has no `providers.v1`, so test the provider network mirror alongside it.
- Change both blocks together. Switching roots can change which child version a fresh install picks if the roots'
  catalogs differ. A changed URL doesn't replace a module that is already installed, so verify a switch in a clean
  working directory.
- Managed CI should supply this file, start from a clean working directory and keep registry credentials out: no
  tokens in the CLI config, no `TF_TOKEN_*` variables for either registry host, and no credentials helper. Anyone
  controlling their own CLI config can bypass the overrides. So can direct Git and HTTP module sources.
- Tooling that is meant to contact the real registries needs its own CLI config.

## Bucket layout

```
<prefix>/modules/<root>/<host>/<namespace>/<name>/<system>/versions              recomputed each run, written if changed
                                                           <version>/download    write-once
                                                           <version>/module.zip  write-once, mirror/ only
```

- `versions` holds `{"modules":[{"versions":[{"version":"5.21.0"}]}]}`. It is a literal key, so nothing has to
  rewrite the URL. The bucket policy's write-once statement exempts it. It is rebuilt only from completed
  `<version>/download` records; the providers' delimiter listing would miss these nested keys. A zip without a
  record never makes a version visible.
- `<version>/download` holds the location twice, generated from one value in one conditional PUT: as `location` in
  the JSON body (for OpenTofu), and as the metadata `terraform-get` (for CloudFront to turn into Terraform's header).
  The body also records `module` (registry and address), `version`, and `source`, the GitHub location at the commit.
  `github/` records also keep `advertised`, the registry's own answer, which may name an annotated tag object.
  `mirror/` records also keep the zip's `sha256`. The location is:
  - `github/`: `source`, so `git::https://github.com/<owner>/<repo>?ref=<40-hex commit>`
  - `mirror/`: `./module.zip`
- `put_once` must compare the metadata as well as the bytes, both on a 412 and when repairing the index. Missing or
  different metadata stops the run.

## Serving

- **Raw S3** (its own HTTPS endpoint): works for OpenTofu with either root, checked against a real bucket.
  Terraform fails at the download step and installs nothing.
- **CloudFront**, for Terraform: a viewer-response function on `<prefix>/modules/*/download`. On a 200 it requires
  exactly one valid `x-amz-meta-terraform-get`, copies it into `X-Terraform-Get`, and fails closed if the metadata is
  bad. It leaves errors untouched. No response-headers policy may strip that metadata. Cache `versions` and 404s
  briefly or not at all, and write-once files for long. CloudFront can cache an S3 error for at least a second even
  with a TTL of zero. Verify the status, body and header on a cold miss, a confirmed cache hit and a 404.

## Publisher

For each newly approved version. Skip finished versions before contacting anything upstream, and rebuild `versions`
from the records before contacting upstream and after each success. A `download` record is what makes a version
visible (the next run's repair lists it), so every check happens before the record is written.

1. **Resolve.** For each registry the version is wanted from that has no record yet, discover `modules.v1` and request
   `<version>/download`. A missing discovery document, a timeout or a 5xx is an error and stops the run. A 404 means
   that registry doesn't have the version. Log that registry and version even when another registry has it,
   because OpenTofu users with short addresses can't fall back to the Terraform registry's copy. Then mirror it from
   the others, and fail the run at the end only if no registry has it, as for providers. Accept only
   `git::https://github.com/<owner>/<repo>?ref=<40-hex>`, with no other query options and, at first, no
   registry-supplied `//subdir`. Report anything else and leave the version out: a tag name, a short SHA, an archive
   URL or another host. Follow the SHA to its commit (`rev-parse <sha>^{commit}`) in a plain bare clone. A registry
   may name an annotated tag object, which clients follow too. A SHA that isn't in the clone, such as a commit only in
   a fork, is refused.
2. **Cross-check.** Repo and commit must match across registries; if they don't, the run stops. When several are new, compare them before
   writing any record. A registry added later is resolved once and compared against the stored record; the first
   registry isn't asked again.
3. **Check dependencies** for the root about to be written (see "Child modules"). This gates publishing: a version
   whose registry children aren't available in that root gets no record, and the run reports why. Each candidate is
   checked against what the bucket already serves plus itself. Blocked candidates are retried for as long as the run
   publishes something new, so children approved in the same run go first, whatever the config's order.
4. **`github/`.** Write the `download` record, then rebuild `versions`.
5. **`mirror/`.** Snapshot the commit from the `github/` record, and never pick a replacement. Fetch it with git and
   read the tracked tree with `ls-tree` and `cat-file`, with no checkout, no filters and no `.git`. At first, refuse
   symlinks (mode 120000), submodules (160000), LFS pointers and attributes that change checkout bytes. Zip
   deterministically, with sorted entries, fixed timestamps and Unix modes 100644/100755 from the tree, so a retry
   produces identical bytes. Write the zip, then the `download` record, then rebuild `versions`. A `mirror/` parent
   needs its children in `mirror/`; a child that is only in `github/` doesn't count. A version without a snapshot
   stays usable through `github/`, is reported, and is retried from the saved record on every run.

Example config only. Keep these out of the live approval list unless they are approved separately:

```yaml
prefix: ""
registries:
  - registry.terraform.io
  - registry.opentofu.org
modules:
  terraform-aws-modules/vpc/aws: ["5.21.0"]
  terraform-aws-modules/eks/aws: ["20.31.6"]
  terraform-aws-modules/kms/aws: ["2.1.0"]
```

A three-part address is mirrored from every listed registry; a four-part one, with a hostname, only from that
registry. Lint for duplicate YAML keys before publishing.

## Child modules

- Relative paths such as `./modules/eks-managed-node-group`, and subdirectories that consumers select with `//`, come
  from the same package.
- A registry child is looked up separately, through the same override and root. For example,
  [EKS 20.31.6](https://github.com/terraform-aws-modules/terraform-aws-eks/blob/v20.31.6/main.tf#L276-L278) requests
  KMS 2.1.0. Both need approval; approving a parent never approves a child. Publish children before parents.
- A short child address (`namespace/name/system`) uses the CLI's default registry, `registry.terraform.io` for
  Terraform and `registry.opentofu.org` for OpenTofu, even inside a fully qualified parent from the other registry.
- A child with a range picks the newest matching version published in that root on a clean install or
  `init -upgrade`. Approving a newer child can change fresh installs even while the parent stays pinned. That is
  intended; show the impact during approval.
- To check dependencies, `mirror.py` serves the bucket plus the candidate from a local HTTP server, adding the
  header as CloudFront would. It runs `get` with the host's own CLI (`terraform` or `tofu`) in a clean directory, with
  a CLI config pointing both registries at that tree. The CLI must be the host's own, because short child addresses
  depend on it. Only loopback is reachable, plus GitHub for `github/`: a dead proxy and `GIT_ALLOW_PROTOCOL=https`
  block the rest. Afterwards, anything in `modules.json` that isn't a relative path or a module from our registries
  blocks the version. Direct Git and HTTP sources would bypass the mirror and its approval.
- This proves only the root entry point. An untested `//subdir` isn't covered. Don't use upstream `terraform get`: it
  fetches children from upstream and can't enforce approval. Don't parse HCL with regular expressions.

## Build and acceptance order

1. **Local fixture.** A static file server with the layout above, plus a shim that adds the header. Run both CLIs
   with unchanged short addresses and a non-empty prefix, and check the request log. Cover:
   - Header only (a 204, or a 200 with valid JSON such as `{}`; an empty 200 with a header fails for OpenTofu), body
     only, conflicting header and body, and a 404 with a header (no archive request).
   - A missing child fails, with no public fallback.
   - A fresh install, an already-installed directory, and `init -upgrade` after approving a newer child.
   - The provider network mirror in the same CLI config.
   - A relative child, and a consumer selecting a `//subdir`.
   - The children each root selects, including catalogs that differ between the roots.
   - A cached child miss, followed by the child being published.
2. **Publisher with moto.** Use a real small module from each registry. Interrupt between writes; retry with
   different bytes or metadata; repair a missing `versions` offline; fail the dependency check and confirm the next
   run's repair publishes nothing. Once every requested registry/version pair and snapshot is
   complete, a rerun must make zero upstream requests and zero writes. A registry that lacked a version is asked
   again on each run.
3. **Real bucket**, under a `review/` prefix: OpenTofu from raw S3, Terraform once CloudFront exists, with the public
   registries blocked, and GitHub blocked too for `mirror/`. Test a GitHub outage separately.

## Still open

- Which root is the default.
- Withdrawing a compromised version. Removing it from `mirror.yaml` doesn't remove it from the bucket, and the
  writer can't delete. Any procedure has to: reconcile the version lists explicitly (a removed module may never be
  visited again), cover both roots and CloudFront's cache, deal with clients that already installed it, keep the
  frozen commit mapping, and stop the version being published again by accident.
- [Boring Registry](https://boring-registry.github.io/boring-registry/latest/) is worth reconsidering only if a
  publishing API or identity integration becomes worth running a full registry. The approval and upstream import
  work would still be needed.
