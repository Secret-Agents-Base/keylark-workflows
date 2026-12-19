# Release notes

Every release of these workflows, newest first. `@v1` points at the newest `v1.x.y`.

## Unreleased

- `app-release`: builds the app's image, runs its tests, checks `/keylark/manifest.json` (manifest versions 0, 1 and
  2), attaches an SBOM and build provenance, and writes the digest into the run summary. It publishes nothing yet.
- `release`: the only way a `v` tag is made here, from CHANGELOG.md's top heading, after CI passes on main.
