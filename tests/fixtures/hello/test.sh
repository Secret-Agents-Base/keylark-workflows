#!/usr/bin/env bash
# The fixture app's "tests": the server parses, and the manifest is JSON.
set -euo pipefail
node --check server.js
node -e 'JSON.parse(require("fs").readFileSync("keylark/manifest.json", "utf8"))'
echo "fixture tests passed"
