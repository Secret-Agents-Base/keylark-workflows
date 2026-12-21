"""Runs app-release.yml's own step scripts against fixtures, so a check that should refuse is seen refusing.

Each case takes the script of one step (by its id) out of the workflow file and runs it the way the runner would,
with the step's environment. Run: python3 -m unittest tests/steps_test.py (needs PyYAML, tests/requirements.txt).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "app-release.yml"
GOOD_MANIFEST = json.loads((ROOT / "tests" / "fixtures" / "hello" / "keylark" / "manifest.json").read_text())


def step_script(step_id: str) -> str:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["build"]["steps"]
    for step in steps:
        if step.get("id") == step_id:
            return step["run"]
    raise AssertionError(f"no step {step_id} in {WORKFLOW}")


def run_bash(script: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    full_env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), **env}
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script], env=full_env, cwd=cwd, text=True, capture_output=True
    )


class TestCommandTest(unittest.TestCase):
    """The caller's test-command, run as the test job runs it."""

    def run_tests(self, command: str) -> subprocess.CompletedProcess[str]:
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test"]["steps"]
        script = next(step["run"] for step in steps if "TEST_COMMAND" in step.get("env", {}))
        with tempfile.TemporaryDirectory() as tmp:
            return run_bash(script, {"CONTEXT": ".", "TEST_COMMAND": command}, Path(tmp))

    def test_any_line_or_part_that_fails_fails_the_tests(self) -> None:
        for command in ("false", "false\ntrue", "true\nfalse\necho after", "false | cat"):
            with self.subTest(command=command):
                self.assertNotEqual(self.run_tests(command).returncode, 0)

    def test_every_line_runs_when_all_pass(self) -> None:
        result = self.run_tests("echo one\necho two | cat")
        self.assertEqual((result.returncode, result.stdout), (0, "one\ntwo\n"))


class CheckManifestTest(unittest.TestCase):
    def check(self, manifest: object, slug: str = "hello", display: str = "embedded") -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "keylark-manifest.json"
            path.write_text(manifest if isinstance(manifest, str) else json.dumps(manifest))
            output = Path(tmp) / "output"
            output.touch()
            result = run_bash(
                step_script("check-manifest"),
                {"MANIFEST_FILE": str(path), "SLUG": slug, "DISPLAY_MODE": display, "GITHUB_OUTPUT": str(output)},
                Path(tmp),
            )
            result.output_file = output.read_text()  # type: ignore[attr-defined]
            return result

    def assert_refused(self, result: subprocess.CompletedProcess[str], words: str) -> None:
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(words, result.stdout)

    def test_the_fixture_passes_and_gives_its_version(self) -> None:
        result = self.check(GOOD_MANIFEST)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("version=0.1.0", result.output_file)  # type: ignore[attr-defined]

    def test_another_slug_is_refused(self) -> None:
        self.assert_refused(self.check(GOOD_MANIFEST, slug="other"), "but the workflow was called with slug 'other'")

    def test_another_display_is_refused(self) -> None:
        self.assert_refused(self.check(GOOD_MANIFEST, display="chromeless"), "display is 'embedded'")

    def test_a_permission_outside_the_prefix_is_refused(self) -> None:
        m = {**GOOD_MANIFEST, "permissions": [{"key": "other:view", "name": "x", "description": "x"}]}
        self.assert_refused(self.check(m), "outside the app's own prefix, hello:")

    def test_a_permission_twice_is_refused(self) -> None:
        p = GOOD_MANIFEST["permissions"][0]
        self.assert_refused(self.check({**GOOD_MANIFEST, "permissions": [p, p]}), "declared twice")

    def test_a_missing_field_is_refused(self) -> None:
        m = {k: v for k, v in GOOD_MANIFEST.items() if k != "owner"}
        self.assert_refused(self.check(m), "it has no owner.")

    def test_v1_needs_a_licence_and_knows_no_publisher(self) -> None:
        v1 = GOOD_MANIFEST | {"manifest_version": 1, "licence": "example.app.hello"}
        result = self.check(v1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_refused(self.check({k: v for k, v in v1.items() if k != "licence"}), "it has no licence.")
        self.assert_refused(self.check(v1 | {"publisher": "customer"}), "publisher needs manifest_version 2")

    def test_v2_licence_follows_publisher(self) -> None:
        for publisher in ("customer", None):
            with self.subTest(publisher=publisher):
                m = GOOD_MANIFEST if publisher is None else GOOD_MANIFEST | {"publisher": publisher}
                result = self.check(m)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_refused(self.check(m | {"licence": "example.app.hello"}), "a customer's own app has no licence")
        keylark = GOOD_MANIFEST | {"publisher": "keylark", "licence": "keylark.app.hello"}
        result = self.check(keylark)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_refused(self.check(GOOD_MANIFEST | {"publisher": "keylark"}), "Keylark's apps name the licence")
        self.assert_refused(self.check(GOOD_MANIFEST | {"publisher": "someone"}), "publisher is 'someone'")

    def test_an_unknown_field_is_refused(self) -> None:
        self.assert_refused(self.check(GOOD_MANIFEST | {"made_by": "customer"}), "made_by is not a field of manifest_version 2")
        v0 = GOOD_MANIFEST | {"manifest_version": 0, "licence": "example.app.hello"}
        self.assert_refused(self.check(v0), "display is not a field of manifest_version 0")

    def test_a_customers_app_may_not_take_keylarks_slug_prefix(self) -> None:
        def named(slug: str, **over: object) -> dict:
            return GOOD_MANIFEST | {"slug": slug, "permissions": []} | over
        words = "is kept for Keylark's own apps"
        self.assert_refused(self.check(named("keylark"), slug="keylark"), words)
        self.assert_refused(self.check(named("keylark-hello"), slug="keylark-hello"), words)
        self.assert_refused(self.check(named("keylark-hello", publisher="customer"), slug="keylark-hello"), words)
        v1 = named("keylark-hello", manifest_version=1, licence="example.app.hello")
        self.assert_refused(self.check(v1, slug="keylark-hello"), words)
        # Whether a Keylark app is in the catalogue is the register's to say; a slug that only resembles it is free.
        for ok, slug in ((named("keylark-hello", publisher="keylark", licence="keylark.app.hello"), "keylark-hello"),
                         (named("keylarkish"), "keylarkish")):
            with self.subTest(slug=slug):
                result = self.check(ok, slug=slug)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_customers_app_may_not_name_a_keylark_apps_licence(self) -> None:
        for version in (0, 1):
            with self.subTest(version=version):
                m = {k: v for k, v in GOOD_MANIFEST.items() if k != "display"} | {"manifest_version": version}
                self.assert_refused(self.check(m | {"licence": "keylark.app.hello"}), "is a Keylark app's licence")
                result = self.check(m | {"licence": "example.app.hello"})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_an_unknown_manifest_version_is_refused(self) -> None:
        self.assert_refused(self.check(GOOD_MANIFEST | {"manifest_version": 3}), "knows 0, 1 and 2")

    def test_a_bad_version_is_refused(self) -> None:
        self.assert_refused(self.check({**GOOD_MANIFEST, "version": "1.0"}), "not a semantic version")

    def test_another_kind_is_refused(self) -> None:
        self.assert_refused(self.check({**GOOD_MANIFEST, "kind": "kit"}), "kind is 'kit'")

    def test_not_json_is_refused(self) -> None:
        self.assert_refused(self.check("{not json"), "not readable JSON")

    def test_not_an_object_is_refused(self) -> None:
        self.assert_refused(self.check([1, 2]), "not a JSON object")


class CheckInputsTest(unittest.TestCase):
    def check(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        env = {
            "SLUG": "hello",
            "CONTEXT": "tests/fixtures/hello",
            "DOCKERFILE": "",
            "DISPLAY_MODE": "embedded",
            "BUILD_ARGS": "",
            **overrides,
        }
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.touch()
            env |= {"RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(output)}
            return run_bash(step_script("inputs"), env, ROOT)

    def test_the_fixture_passes(self) -> None:
        result = self.check(BUILD_ARGS="LICENCE_PUBLISHER=example\n\nOTHER=a=b\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bad_inputs_are_refused(self) -> None:
        cases = {
            "not an app slug": {"SLUG": "Hello"},
            "embedded or chromeless": {"DISPLAY_MODE": "full"},
            "a folder inside the repo": {"CONTEXT": "../elsewhere"},
            "is not a folder of the repo": {"CONTEXT": "nowhere"},
            "a file inside the repo": {"DOCKERFILE": "/etc/passwd"},
            "no Dockerfile at": {"DOCKERFILE": "tests/fixtures/hello/Missing"},
            "may not set SLUG": {"BUILD_ARGS": "SLUG=other"},
            "may not set APP_DISPLAY": {"BUILD_ARGS": "APP_DISPLAY=chromeless"},
            "takes KEY=VALUE lines": {"BUILD_ARGS": "--network=host"},
        }
        for words, overrides in cases.items():
            with self.subTest(words):
                result = self.check(**overrides)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(words, result.stdout)


class ReadImageTest(unittest.TestCase):
    """The manifest comes from the topmost layer that has it, and a layer above can delete it."""

    def read(self, *layers: dict[str, bytes]) -> subprocess.CompletedProcess[str]:
        """Runs the step on an OCI layout with these layers, lowest first, each a map of file name to content."""
        with tempfile.TemporaryDirectory() as tmp:
            blobs = Path(tmp) / "layout" / "blobs" / "sha256"
            blobs.mkdir(parents=True)

            def put(data: bytes) -> str:
                name = hashlib.sha256(data).hexdigest()
                (blobs / name).write_bytes(data)
                return f"sha256:{name}"

            def layer(files: dict[str, bytes]) -> dict:
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as tar:
                    for name, content in files.items():
                        info = tarfile.TarInfo(name)
                        info.size = len(content)
                        tar.addfile(info, io.BytesIO(content))
                return {"mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": put(buf.getvalue())}

            image = put(json.dumps({"layers": [layer(files) for files in layers]}).encode())
            attestation = put(json.dumps({"layers": [
                {"digest": put(kind.encode()), "annotations": {"in-toto.io/predicate-type": kind}}
                for kind in ("https://spdx.dev/Document", "https://slsa.dev/provenance/v1")
            ]}).encode())
            index = put(json.dumps({"manifests": [
                {"digest": image},
                {"digest": attestation, "annotations": {"vnd.docker.reference.type": "attestation-manifest"}},
            ]}).encode())
            output = Path(tmp) / "output"
            output.touch()
            result = run_bash(
                step_script("read-image"),
                {"LAYOUT": str(blobs.parents[1]), "DIGEST": index, "OUT": f"{tmp}/out", "GITHUB_OUTPUT": str(output)},
                Path(tmp),
            )
            found = Path(tmp) / "out" / "keylark-manifest.json"
            result.manifest = found.read_bytes() if found.exists() else None  # type: ignore[attr-defined]
            return result

    def test_the_topmost_manifest_is_read(self) -> None:
        result = self.read({"keylark/manifest.json": b"old"}, {"./keylark/manifest.json": b"new"}, {"app": b"x"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.manifest, b"new")

    def test_a_deleted_manifest_is_not_read(self) -> None:
        # The file, the folder's content, and the folder itself: three ways a later layer deletes it.
        for whiteout in ("keylark/.wh.manifest.json", "keylark/.wh..wh..opq", ".wh.keylark"):
            with self.subTest(whiteout):
                result = self.read({"keylark/manifest.json": b"old"}, {whiteout: b""})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("has no /keylark/manifest.json", result.stdout)


class WorkflowShapeTest(unittest.TestCase):
    """The rules the file's header promises."""

    def test_no_run_script_holds_an_expression(self) -> None:
        text = yaml.safe_load(WORKFLOW.read_text())
        for job_id, job in text["jobs"].items():
            for step in job.get("steps", []):
                with self.subTest(job=job_id, step=step.get("name")):
                    self.assertNotIn("${{", step.get("run", ""))

    def test_no_job_may_ask_for_a_token(self) -> None:
        # This version signs in to nothing: no job gets id-token, and no job may write.
        text = yaml.safe_load(WORKFLOW.read_text())
        self.assertEqual(text["permissions"], {"contents": "read"})
        for job_id, job in text["jobs"].items():
            with self.subTest(job=job_id):
                self.assertEqual(job.get("permissions"), {"contents": "read"})

    def test_the_readme_caller_grants_what_publishing_needs(self) -> None:
        # GitHub lets a called workflow lower the caller's permissions, never raise them. A caller's file without
        # id-token: write would break on the v1 release that signs in.
        readme = (ROOT / "README.md").read_text()
        caller = yaml.safe_load(re.search(r"```yaml\n(.*?)```", readme, re.S).group(1))
        self.assertEqual(caller["jobs"]["release"]["permissions"], {"contents": "read", "id-token": "write"})

    def test_the_builder_and_the_sbom_scanner_are_pinned_by_digest(self) -> None:
        script = step_script("build")
        for image in (r"--driver-opt \"?image=(\S+?)\"?\s", r"--sbom=generator=(\S+)"):
            with self.subTest(image=image):
                found = re.findall(image, script)
                self.assertEqual(len(found), 1, script)
                self.assertRegex(found[0], r"@sha256:[0-9a-f]{64}$")

    def test_every_action_is_pinned_to_a_commit(self) -> None:
        for path in (ROOT / ".github" / "workflows").glob("*.yml"):
            for line in path.read_text().splitlines():
                m = re.match(r"\s*(?:-\s+)?uses:\s*(\S+)", line)
                if m and not m.group(1).startswith("./"):
                    with self.subTest(file=path.name, uses=m.group(1)):
                        self.assertRegex(m.group(1), r"@[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
