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
  workflow_dispatch:           # lets you publish and deploy by hand, from the Actions tab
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

A pull request builds and checks your app. A merge to `main` that changes your app also puts the image in your cell's
registry and asks the cell to run it.

Keep both `permissions` lines. GitHub lets our workflow use only what your file grants, and doesn't start the run
without `id-token: write`. Only the job that pushes the image and the job that asks the cell to run it get it. The jobs
that run your tests and your Dockerfile never do, and the two with the token run none of your code. There is no key to
store.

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
6. Asks your cell to run that image, waits up to 20 minutes, and shows how it went (below).
7. Writes the image digest, the app's version and the registry tag into the run summary.

### Which merges publish your app

A merge publishes an app when it changes a file in the app's `context`, its Dockerfile, the Dockerfile's own ignore file
(`<Dockerfile>.dockerignore`), or a file in `.github/workflows`. Any other merge only builds and checks it, so the running
app isn't restarted for nothing. With several apps in one repository, give each a folder of its own as `context`: then
each one is published on its own. When `context` is the whole repository, every merge counts, one that changes only the
README too. When the `context` or the Dockerfile is a symbolic link, every merge counts as well.

- Nothing else counts, such as a new value of a variable your `build-args` use, or a file outside `context` that they are
  made from. To publish then, start the workflow by hand on `main`.
- If a run ends red or is cancelled, re-run it or start one by hand. A later merge that leaves the app alone doesn't
  publish it for you.
- If a run ends with "still starting", look at the app a few minutes later. If it still shows the old version, start the
  workflow by hand on `main`, for the same reason.
- Don't put a `concurrency` group on the job that calls `app-release`, or on its workflow. GitHub can then cancel a waiting
  run, and the change in it is never published. Two merges close together are safe without one: the newest version wins.

### How a deploy ends

| The run says | What it means | The run is |
|--|--|--|
| Live | The new version runs and answers its health check. | green |
| Overtaken | A newer run of this app came in, and that version goes live instead. | green |
| Still starting | No result after 20 minutes. The cell goes on by itself. | green, with a warning |
| Published, not deployed | Your cell has no deploy step for this repository yet. Keylark puts the version on your cell. | green |
| Put back | The new version didn't start or didn't answer its health check. The one from before still runs. | red |
| Refused | A check failed. The message says which, and what to do. | red |
| Paused, or busy | Keylark has switched deploys off for now, or was deploying the cell. Re-run the job later. | red |
| No answer | The call to the cell failed. The version may still go live, so look at the app before you re-run the job. | red |

An older run started again is refused. To go back to an older version, revert the change and merge, or roll back.

### Go back to an earlier version

Add `.github/workflows/rollback.yml` to the same repository:

```yaml
name: rollback
on:
  workflow_dispatch:           # by hand only, on main
    inputs:
      digest:
        description: The Image digest from the summary of an earlier release run
        required: true
jobs:
  rollback:
    permissions:
      contents: read
      id-token: write
    uses: Secret-Agents-Base/keylark-workflows/.github/workflows/app-rollback.yml@v1
    with:
      slug: hello
      digest: ${{ inputs.digest }}
      cell: example-dev
      aws-account: "123456789012"
      aws-region: eu-central-1
```

Start it from the Actions tab, with the image digest of the version you want. The digest is in the summary of the release
run that published it. The rollback builds nothing: the cell runs that image again. Only a version that was live on your
cell before is taken.

The run ends as in the table above, with two differences:

- **The earlier version doesn't start:** the run is red and says that nothing was rolled back. The version that ran before
  the rollback still runs.
- **Your cell has no deploy step for this repository yet:** the run is red too, because nothing changed.

The earlier version stays until your next merge that publishes the app, or until somebody starts the release by hand. See
[Which merges publish your app](#which-merges-publish-your-app): a change to any file in `.github/workflows` counts, also
one to `rollback.yml`. Your `main` still holds the newer code, so **revert or fix it before you merge anything else**.
Otherwise the version you went back from can go live again.

### Inputs of app-release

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

### Outputs of app-release

| Output | What it is |
|--|--|
| `digest` | The image digest, `sha256:<64 hex>`. |
| `version` | The app's version, from its manifest. |
| `tag` | The image's tag in the registry, `<version>-<run id>-<attempt>`. Empty when nothing was published. |

## Publish a kit (Keylark's own only)

`kit-release` is for the repositories of Keylark's own kits. It doesn't serve a customer's repository yet.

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
      id-token: write
    uses: Secret-Agents-Base/keylark-workflows/.github/workflows/kit-release.yml@v1
    with:
      kit: example                  # the kit's id, one word
      node-version: "26.13.1"       # the Node version of the platform release the kit is built on
      aws-account: "123456789012"   # the package store's; keep the quotes
      aws-region: us-east-1
```

The repository's `platform.json` names the platform release the kit is built on, with the version and the SHA-256 of its
three packages: `{"release", "version", "sha256": {"core", "testing", "screens"}}`. Each run:

1. fetches those packages and checks their hashes, and fetches the newest package check;
2. runs the platform's kit command, with PostgreSQL and Redis beside it. It tests the kit and builds its two Python
   packages and its npm package. This job has no token;
3. checks the packages for customers' data and secrets, in another job with no token;
4. on `main`, publishes the three files that were checked. Nothing published is ever changed or deleted.

The release's name comes from the commit: `vYYYY.MM.DD` by its UTC day, then `.2`, `.3` for later merges that day. A
second run for the same commit has the same name. The run's artifact `kit-release-<kit>` holds the packages and `pin.json`,
which the platform installs the kit by.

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
