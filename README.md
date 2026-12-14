# Terraform/OpenTofu mirror

Patterns for keeping Terraform and OpenTofu installs working, from approved versions only, when an upstream registry
is down or can't be trusted. Each folder copies one kind of dependency into the same S3 bucket:

- [`providers/`](providers/): a
  [provider network mirror](https://developer.hashicorp.com/terraform/internals/provider-network-mirror-protocol) of
  the providers listed in [`providers/mirror.yaml`](providers/mirror.yaml).
- [`modules/`](modules/): approved community registry modules, laid out as a module registry, either pointing at
  the exact GitHub commit or serving a zip of it.

Each folder is a self-contained uv project, so run its commands from inside it. The bucket's name comes from the
`MIRROR_BUCKET` environment variable, so nothing account-specific lives in this repo.

## Before you use it

This is a working example, not a product. It was mostly written by AI: Claude (in Claude Code) wrote the code and
docs, Codex reviewed and tested them, and a person directed the work and made the decisions. It's published as is,
under the [Unlicense](LICENSE), with no support and no releases. This repo runs no CI of its own.

- **Copy or fork it, and run your copy.** The code that runs your mirror decides what goes into your bucket, and
  nothing mirrored is ever deleted. Keep the code in a repo you control, and review changes before you take them. If
  you do run it straight from this repo, pin a full commit SHA, never a branch or a tag.
- **The approval lists are examples.** `providers/mirror.yaml` lists what this was tested with. Replace it with
  versions you have approved yourself.
- **It keeps approved versions from changing. It doesn't make them safe.** A release that was bad when you approved
  it stays bad. What it stops is an unapproved release reaching your installs, and an approved one being swapped
  later. Providers also get your committed lock files as a second check. Modules have no lock files, so approval and
  write-once records are all they get.
- **Not everything has been tried.** Checked against a real bucket served by S3's own HTTPS endpoint: providers with
  Terraform and OpenTofu, and modules with OpenTofu. Not tried: CloudFront, which Terraform needs for modules; the
  write-once bucket statement below; and a scheduled workflow.

## Bucket setup

- **The writer** (whatever runs a `mirror.py`) needs `s3:ListBucket` on the bucket, plus `s3:GetObject` and
  `s3:PutObject` on its objects. Don't give it delete.
- **Readers** need `s3:GetObject`. Also grant `s3:ListBucket` so a missing file returns 404 instead of 403. Otherwise,
  asking for something that isn't mirrored fails with a misleading "unauthorized" error.
- **Write-once files.** Add this statement to the bucket policy so the bucket itself, not just `mirror.py`, refuses to
  replace a mirrored file, even for someone holding the writer's keys:

  ```json
  {
    "Sid": "MirrorFilesAreWriteOnce",
    "Effect": "Deny",
    "Principal": "*",
    "Action": "s3:PutObject",
    "NotResource": [
      "arn:aws:s3:::<bucket>/*/index.json",
      "arn:aws:s3:::<bucket>/modules/*/versions",
      "arn:aws:s3:::<bucket>/*/modules/*/versions"
    ],
    "Condition": {
      "Null": { "s3:if-none-match": "true" },
      "Bool": { "s3:ObjectCreationOperation": "true" }
    }
  }
  ```

  It denies every upload without `If-None-Match: *` (a write that succeeds only if the key is new), except to the
  version lists each run rewrites: providers' `index.json` and modules' `versions`. The two module entries cover no
  prefix and any prefix. That includes uploads and copies in the console. It applies to every upload in the bucket,
  so it assumes the bucket holds only the mirror.
  Someone with the writer's keys can still add a version you never listed, so guard the keys.

  This statement hasn't been tried on a real bucket yet. To check it, write test objects under a new folder, which
  stay there because the writer can't delete. A plain PUT, without `If-None-Match: *`, to a key like `<version>.json`
  or `<version>/download` must be denied, while a conditional one works. Plain PUTs to an `index.json`, and to a
  module `versions` both with a prefix and without one, must still work.

## Running it on a schedule

This repo has no workflow, and none has been tried. If your copy runs the mirrors on a schedule, for example with
GitHub Actions:

- Give the workflow a `concurrency` group. Each script expects to be the only one writing to the bucket.
- Make the workflow's role, assumed through GitHub's OIDC, the only thing that can write to the bucket.
- If the repo is public, so are its logs. Take the bucket name and the role ARN from repository secrets, which GitHub
  masks in logs. It masks only whole values, and AWS errors also print the account ID on its own, so mask that too
  with `::add-mask::`. When `CI` is set, as it is on GitHub, `mirror.py` already hides AWS's error messages, but
  masking also covers the workflow's other steps.
- The runner needs `uv` and `terraform`, plus `git` and `tofu` for the module mirror.
- Before the mirrors run, check both lists for duplicate keys, which YAML otherwise drops silently:
  `yamllint -d '{rules: {key-duplicates: enable}}' providers/mirror.yaml modules/mirror.yaml`. That runs only the
  duplicate-key check. yamllint's default style rules fail on these files' comments and don't matter here.
