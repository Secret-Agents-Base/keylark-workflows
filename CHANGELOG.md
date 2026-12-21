# Release notes

Every release of these workflows, newest first. `@v1` points at the newest `v1.x.y`.

## Unreleased

- `app-release`: builds the app's image, runs its tests, checks `/keylark/manifest.json` (manifest versions 0, 1 and
  2), attaches an SBOM and build provenance, and writes the digest into the run summary.
- `app-release` publishes: with `cell`, `aws-account` and `aws-region`, a run on `main` pushes the image to the cell's
  registry, with no stored key. It doesn't roll the app out yet.
- `release`: the only way a `v` tag is made here, from CHANGELOG.md's top heading, after CI passes on main.
