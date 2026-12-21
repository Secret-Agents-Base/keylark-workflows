"""Builds the fixture app and pushes it with app-release's own step scripts, to a registry that needs no sign-in.

Run: python3 tests/push_test.py localhost:5000 (needs PyYAML, docker buildx, skopeo and a registry there; CI's `push`
job has them). It shows what stand-ins can't: the image arrives under the digest the build gave, with its SBOM and
provenance, and every part of it can be read back. Only `aws` is a stand-in, since there is no AWS here.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

from steps_test import ROOT, run_bash, step_script

REPOSITORY, VERSION = "proto-app-hello", "0.1.0"
INDEX = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"


def main(registry: str) -> None:
    def get(kind: str, name: str) -> bytes:
        request = urllib.request.Request(f"http://{registry}/v2/{REPOSITORY}/{kind}/{name}", headers={"Accept": INDEX})
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.read()

    def checked(kind: str, digest: str) -> bytes:
        data = get(kind, digest)
        assert "sha256:" + hashlib.sha256(data).hexdigest() == digest, f"{digest} came back changed"
        return data

    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        (t / "bin").mkdir()
        (t / "bin" / "aws").write_text("#!/bin/bash\necho no-password-needed\n")
        (t / "bin" / "aws").chmod(0o755)
        (t / "args").touch()
        # Plain HTTP for this one registry. skopeo reads the file from its home folder, on every version.
        settings = t / "home" / ".config" / "containers" / "registries.conf"
        settings.parent.mkdir(parents=True)
        settings.write_text(f'[[registry]]\nlocation = "{registry}"\ninsecure = true\n')
        env = {
            "PATH": f"{t / 'bin'}:{os.environ['PATH']}", "RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(t / "output"),
            "GITHUB_SHA": "0" * 40, "GITHUB_RUN_ID": os.environ.get("GITHUB_RUN_ID", "1"), "GITHUB_RUN_ATTEMPT": "1",
            "SLUG": "hello", "VERSION": VERSION, "REGISTRY": registry, "AWS_REGION": "eu-central-1",
        }

        def step(step_id: str, job: str, **extra: str) -> dict[str, str]:
            (t / "output").write_text("")
            result = run_bash(step_script(step_id, job), env | extra, ROOT)
            print(result.stdout, result.stderr, sep="", flush=True)
            assert result.returncode == 0, f"the {step_id} step failed"
            return dict(line.split("=", 1) for line in (t / "output").read_text().splitlines())

        context = "tests/fixtures/hello"
        built = step("build", "build", CONTEXT=context, DOCKERFILE=f"{context}/Dockerfile", DISPLAY_MODE="embedded",
                     ARGS_FILE=str(t / "args"), SOURCE_URL="https://example.com/hello")
        handed = {"LAYOUT": built["layout"], "DIGEST": built["digest"]}
        step("image", "publish", **handed)
        tag = step("push", "publish", **handed, HOME=str(t / "home"))["tag"]

    index_bytes = get("manifests", tag)
    assert "sha256:" + hashlib.sha256(index_bytes).hexdigest() == built["digest"], "the tag names another image"
    predicates = set()
    manifests = json.loads(index_bytes)["manifests"]
    for entry in manifests:
        manifest = json.loads(checked("manifests", entry["digest"]))
        checked("blobs", manifest["config"]["digest"])
        for layer in manifest["layers"]:
            checked("blobs", layer["digest"])
            predicates.add(layer.get("annotations", {}).get("in-toto.io/predicate-type"))
    assert len(manifests) == 2, f"expected the image and its attestations, found {len(manifests)}"
    for wanted in ("https://spdx.dev/Document", "https://slsa.dev/provenance"):
        assert any((p or "").startswith(wanted) for p in predicates), f"no {wanted} in the registry"
    print(f"ok: {built['digest']} is in the registry as {tag}, with its SBOM and provenance")


if __name__ == "__main__":
    main(sys.argv[1])
