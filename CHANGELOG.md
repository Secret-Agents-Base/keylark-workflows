# Release notes

Every release of these workflows, newest first. `@v1` points at the newest `v1.x.y`.

## Unreleased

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
