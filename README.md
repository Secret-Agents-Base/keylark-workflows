# Keylark workflows

Ready-made GitHub workflows that publish a Keylark app from your own repository. Your pipeline is one small file that
calls ours. When we fix a workflow, your next run gets the fix, with no change on your side.

This repository is public because GitHub lets a repository in another organization call only a public workflow. It
holds no secrets and no keys.

## Publish an app

Add `.github/workflows/release.yml` to your app's repository:

```yaml
name: release
on:
  push:
    branches: [main]
  pull_request:
jobs:
  release:
    permissions:
      contents: read
      id-token: write          # lets the run prove to your cell which repository it is; it is not a key
    uses: Secret-Agents-Base/keylark-workflows/.github/workflows/app-release.yml@v1
    with:
      slug: hello                # your app's slug, as /keylark/manifest.json says
      test-command: |            # your tests; leave out to run none
        npm ci
        npm test
      cell: example-dev          # these three come from Keylark; leave all three out to build and check only
      aws-account: "123456789012"   # keep the quotes
      aws-region: eu-central-1
```

A pull request builds and checks your app. A merge to `main` also puts the image in your cell's registry. Rolling the
app out arrives in a later `v1` release; until then, Keylark puts the new version on your cell.

Keep both `permissions` lines. GitHub lets our workflow use only what your file grants, and doesn't start the run
without `id-token: write`. Only the job that pushes the image gets it. The jobs that run your tests and your Dockerfile
never do, and the job that pushes runs none of your code. There is no key to store.

### What it does

1. Runs your tests (`test-command`, in `context`), in a job that holds no token. The job starts from a fresh checkout,
   and any line that fails stops the release. Give each command a line of its own: in `a && b`, bash goes on to the next
   line when `a` fails.
2. Builds your image for `linux/amd64`, with `SLUG` and `APP_DISPLAY` as build arguments.
3. Reads `/keylark/manifest.json` from the built image and checks it: the slug and display match what you called it
   with, the fields your manifest version needs are there, and every permission starts with `<slug>:`. The platform
   checks the whole manifest again when it installs your app.
4. Attaches an SBOM (SPDX) and build provenance (SLSA) to the image, and keeps them, with the manifest, in the run's
   artifact `app-release-<slug>`.
5. On `main`, for a push or a run you start by hand: signs in to your cell's AWS account with the run's own
   short-lived token, and pushes that same image to your app's registry, `proto-app-<slug>`. It then reads the image
   back and compares the digest.
6. Writes the image digest, the app's version and the registry tag into the run summary.

### Inputs

| Input | Default | What it is |
|--|--|--|
| `slug` | (required) | The app's slug: 2 to 20 of `a-z`, `0-9` and `-`, starting with a letter. |
| `context` | `.` | The folder to build. |
| `dockerfile` | `<context>/Dockerfile` | The Dockerfile. |
| `display` | `embedded` | `embedded` or `chromeless`. Your manifest must say the same. |
| `build-args` | none | More build arguments, one `KEY=VALUE` per line. |
| `test-command` | none | Your tests, run with bash in `context`. |
| `node-version` | the runner's own | The Node version your tests run on, in quotes, such as `"22"`. Give the one your image uses. v1.0.0 does not have this input; every later release does. |
| `cell` | none | The cell to publish to, as Keylark named it. Give it with the next two, or leave all three out. |
| `aws-account` | none | The cell's AWS account number, in quotes. |
| `aws-region` | none | The cell's AWS region. |

### Outputs

| Output | What it is |
|--|--|
| `digest` | The image digest, `sha256:<64 hex>`. |
| `version` | The app's version, from its manifest. |
| `tag` | The image's tag in the registry, `<version>-<run id>-<attempt>`. Empty when nothing was published. |

## Versions

- `@v1` moves forward with every fix and every addition that keeps your file working. Most callers use it.
- Each release also has an exact tag, such as `v1.2.0`, that never moves. Pin one if you want to choose when to take
  changes; Dependabot can bump the pin for you.
- A change that would break a caller's file goes only to `@v2`. `@v1` keeps working through an overlap window, and
  the release notes say until when.
- [CHANGELOG.md](CHANGELOG.md) has the notes for every release.
- Only this repo's release workflow makes a tag: when CI has passed on main and CHANGELOG.md's top heading is a new
  `v<major>.<minor>.<patch>`, it makes that tag and a GitHub Release, then moves the major tag to it, with a release
  App's token. No person or agent can make, move or delete a `v` tag here by hand.

## Security

Report a security problem in these workflows privately, with "Report a vulnerability" on this repository's Security
tab, not in a public issue.
