# Provider mirror

Copies the Terraform/OpenTofu providers listed in [`mirror.yaml`](mirror.yaml) into an S3 bucket, laid out as a
[provider network mirror](https://developer.hashicorp.com/terraform/internals/provider-network-mirror-protocol).
Read [Before you use it](../README.md#before-you-use-it) first. For the bucket's permissions and write-once policy,
see [Bucket setup](../README.md#bucket-setup). Run every command below from this folder.

## Running it

Needs `terraform` and [`uv`](https://docs.astral.sh/uv/) on the PATH, and AWS credentials (environment or
`AWS_PROFILE`) that can list, read and write the bucket. The bucket's name comes from `MIRROR_BUCKET`, so nothing
account-specific lives in this repo:

```sh
MIRROR_BUCKET=<bucket> uv run mirror.py     # reads mirror.yaml
```

- Only versions the bucket doesn't have yet are downloaded, one at a time, so re-running is cheap.
- A version is mirrored once and never re-downloaded or overwritten. Published `x.y.z` releases don't change, so
  different bytes for one would mean tampering. Changing `platforms` only affects versions mirrored afterwards.
- Nothing is ever deleted from the bucket.
- If a listed version can't be mirrored from any registry (not published, or not for any of our platforms), it still
  mirrors everything else, then exits 1.
- Run one copy at a time per bucket. Overlapping runs can't change mirrored files, but one can briefly leave a new
  version out of `index.json` until the next run.
- The provider folders in the bucket belong to this tool. Don't put other files in them.

## Using the mirror

Serve the bucket over HTTPS (CloudFront, or S3's own HTTPS endpoint), then add this to `~/.terraformrc` or `~/.tofurc`:

```hcl
provider_installation {
  network_mirror {
    url = "https://<mirror host>/"
  }
}
```

If you set a `prefix`, the URL ends with it: `https://<mirror host>/<prefix>/`.

Don't add a `direct {}` block that also covers the mirrored providers. Terraform asks every source that matches a
provider, and an error from any of them stops the install, so a registry outage would still break it.

**Lock files.** The mirror serves the same zips as the registries, so existing `.terraform.lock.hcl` files keep
working, and their hashes, recorded before the mirror existed, also check the mirror. Keep committing them. A first
install through the mirror records checksums only for the platform it ran on. If your team uses several platforms,
create the lock file like this, then review and commit it:

```sh
terraform providers lock -net-mirror=https://<mirror host>/ -platform=linux_amd64 -platform=darwin_arm64
```

That takes its checksums from the mirror itself, so for a provider you already had locked, compare the result with the
old lock file rather than replacing it blindly. Use the same URL as in `network_mirror`, including any prefix.

## Tests

```sh
uv run pytest
```

S3 is faked with moto, but `terraform` runs for real against the public registries, so this needs internet access (about 10 seconds).

To try the CLI against a fake bucket:

```sh
uvx --from 'moto[server]' moto_server -p 5055 &
export AWS_ENDPOINT_URL=http://127.0.0.1:5055 AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-east-1
aws s3 mb s3://demo
MIRROR_BUCKET=demo uv run mirror.py
```
