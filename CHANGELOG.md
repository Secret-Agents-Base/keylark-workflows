# Release notes

Every release of these workflows, newest first. `@v1` points at the newest `v1.x.y`.

## Unreleased

- **A deploy or a rollback waits up to 20 minutes for its result, no longer 15.** A version that starts but never answers its health check can take a cell about 13 minutes to give up on. The run now has time to see that and end red, with "was put back". Nothing to change on your side.
- **A new workflow, `kit-release`, for Keylark's own kits.** It tests a kit against the platform release it pins, builds and checks its packages, and adds them to Keylark's package store. It doesn't serve a customer's repository yet, and `app-release` and `app-rollback` are unchanged by it.

## v1.2.0

- **A new workflow, `app-rollback`, puts an earlier version of your app live again.** You start it by hand with that version's image digest. It builds nothing, and your cell takes only a version that was live there before. It works only once Keylark has let your repository roll back on that cell, so ask before you need it. The earlier version stays until the next merge that publishes the app, so revert or fix `main` first. The [README](https://github.com/Secret-Agents-Base/keylark-workflows/blob/v1.2.0/README.md#go-back-to-an-earlier-version) shows the small file you add.

## v1.1.0

- **A merge to `main` now puts your app live.** After the push, a new job, Deploy, asks your cell to run the image, waits up to 15 minutes and shows how it went. If you call `@v1` with a cell, this starts with your next merge that changes the app, with no change to your file. A version that doesn't get healthy is put back by the cell. If your cell has no deploy step yet, the run says so and ends green, and Keylark puts the version on your cell as before. To publish without deploying, stay on `@v1.0.0`.
- **A merge that changes none of an app's files no longer publishes it.** What counts is the app's `context` folder, its Dockerfile, the Dockerfile's own ignore file and the files in `.github/workflows`. When the folder or the Dockerfile is a symbolic link, every merge publishes. Add `workflow_dispatch:` to your file's `on:` to publish by hand.
- A new input, `node-version`, chooses the Node version your tests run on. Give the one your image uses. Without it, your tests run on the runner's own Node, as before.

## v1.0.0

The first release. It has one workflow for you to call, `app-release`, which builds, checks and publishes a Keylark app from your own repository. The [README](https://github.com/Secret-Agents-Base/keylark-workflows/blob/v1.0.0/README.md) shows the one small file you add.

What it does:

- Runs your tests, if you give it a test command.
- Builds your app's image and checks the app's manifest. Manifest versions 0, 1 and 2 are accepted.
- Attaches two records to the image: a list of what is in it (an SBOM) and how it was built (build provenance). The run keeps a copy of both.
- On `main`, puts the image in your cell's registry, with no key for you to store. This needs your cell's name, AWS account and region, which Keylark gives you. Without them, it builds and checks only.
- Writes the image's digest into the run summary.

What it doesn't do yet:

- It doesn't roll the app out. Once the image is in your cell's registry, Keylark puts the new version on your cell. Rolling out from your own pipeline comes in a later `v1` release.

Call it at `@v1` to get fixes as we make them, or at `@v1.0.0` to stay on exactly this release.
