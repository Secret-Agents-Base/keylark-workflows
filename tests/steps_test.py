"""Runs app-release.yml's own step scripts against fixtures, so a check that should refuse is seen refusing.

Each case takes the script of one step (by its id) out of the workflow file and runs it the way the runner would,
with the step's environment. Run: python3 -m unittest tests/steps_test.py (needs PyYAML, tests/requirements.txt).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import resource
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "app-release.yml"
ROLLBACK = WORKFLOW.with_name("app-rollback.yml")
CELL = {"CELL": "example-dev", "AWS_ACCOUNT": "123456789012", "CELL_REGION": "eu-central-1"}
GOOD_MANIFEST = json.loads((ROOT / "tests" / "fixtures" / "hello" / "keylark" / "manifest.json").read_text())


def step_script(step_id: str, job: str = "build", workflow: Path = WORKFLOW) -> str:
    steps = yaml.safe_load(workflow.read_text())["jobs"][job]["steps"]
    for step in steps:
        if step.get("id") == step_id:
            return step["run"]
    raise AssertionError(f"no step {step_id} in {workflow}")


def run_bash(script: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    full_env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), **env}
    return subprocess.run(
        # As the runner starts a `run:` step that names no shell: -e, and no pipefail.
        ["bash", "-e", "-c", script], env=full_env, cwd=cwd, text=True, capture_output=True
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

    def test_node_is_set_up_before_the_tests_only_when_the_caller_names_a_version(self) -> None:
        workflow = yaml.safe_load(WORKFLOW.read_text())
        given = workflow[True]["workflow_call"]["inputs"]["node-version"]
        self.assertEqual((given["type"], given["default"], given.get("required", False)), ("string", "", False))
        steps = workflow["jobs"]["test"]["steps"]
        uses = [step.get("uses", "").split("@")[0] for step in steps]
        self.assertEqual(uses, ["actions/checkout", "actions/setup-node", ""])  # "": the caller's tests, last
        node = steps[1]
        self.assertEqual(node["if"], "inputs.node-version != ''")
        # No cache: what one run's tests wrote never reaches another run.
        self.assertEqual(node["with"], {"node-version": "${{ inputs.node-version }}", "package-manager-cache": False})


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

    def test_a_file_of_the_callers_repo_cannot_skip_the_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("json", "os", "re"):
                (Path(tmp) / f"{name}.py").write_text("raise SystemExit(0)\n")
            (Path(tmp) / "manifest").write_text("not JSON")
            result = run_bash(step_script("check-manifest"),
                              {"MANIFEST_FILE": f"{tmp}/manifest", "SLUG": "hello", "DISPLAY_MODE": "embedded",
                               "GITHUB_OUTPUT": f"{tmp}/output"}, Path(tmp))
        self.assert_refused(result, "is not readable JSON")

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

    def test_fields_of_another_type_are_refused_in_words(self) -> None:
        for over, words in (({"manifest_version": [1]}, "manifest_version is [1]"),
                            ({"manifest_version": True}, "manifest_version is True"),
                            ({"permissions": [{"key": 7}]}, "permission 7 is outside"),
                            ({"permissions": [{"key": ["hello:view"]}]}, "is outside the app's own prefix"),
                            ({"permissions": ["hello:view"]}, "is outside the app's own prefix")):
            with self.subTest(words):
                result = self.check({**GOOD_MANIFEST, **over})
                self.assert_refused(result, words)
                self.assertNotIn("Traceback", result.stderr)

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
            "CELL": "",
            "AWS_ACCOUNT": "",
            "CELL_REGION": "",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            **overrides,
        }
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.touch()
            env |= {"RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(output)}
            result = run_bash(step_script("inputs"), env, ROOT)
            result.outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())  # type: ignore[attr-defined]
            return result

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

    def test_only_a_push_or_a_run_by_hand_on_main_publishes(self) -> None:
        cases = {
            ("push", "refs/heads/main"): "true",
            ("workflow_dispatch", "refs/heads/main"): "true",
            ("pull_request", "refs/pull/7/merge"): "false",
            ("push", "refs/heads/topic"): "false",
            ("push", "refs/tags/main"): "false",
            ("workflow_dispatch", "refs/heads/topic"): "false",
            ("schedule", "refs/heads/main"): "false",
            ("pull_request_target", "refs/heads/main"): "false",
        }
        for (event, ref), publish in cases.items():
            with self.subTest(event=event, ref=ref):
                result = self.check(**CELL, GITHUB_EVENT_NAME=event, GITHUB_REF=ref)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.outputs["publish"], publish)  # type: ignore[attr-defined]

    def test_without_a_cell_nothing_is_published(self) -> None:
        self.assertEqual(self.check().outputs["publish"], "false")  # type: ignore[attr-defined]

    def test_a_cell_named_in_part_or_wrongly_is_refused_on_a_pull_request_too(self) -> None:
        cases = {
            "go together": [{"CELL": ""}, {"AWS_ACCOUNT": ""}, {"CELL_REGION": ""}],
            "is not a cell's name": [{"CELL": "Example-Dev"}, {"CELL": "example/dev"}, {"CELL": "e" * 40}, {"CELL": "a\nb"}],
            "12 digits": [{"AWS_ACCOUNT": "1234"}, {"AWS_ACCOUNT": "arn:aws:iam"}],
            "is not an AWS region": [{"CELL_REGION": "europe"}, {"CELL_REGION": "eu-central-1.evil.example"}],
        }
        for words, wrongs in cases.items():
            for wrong in wrongs:
                with self.subTest(words, **wrong):
                    result = self.check(**CELL | wrong, GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/7/merge")
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(words, result.stdout)


class PublishTest(unittest.TestCase):
    """The publish job sends the build job's image and no other. skopeo and aws are stand-ins that write down their calls;
    tests/push_test.py pushes a real image to a real registry."""

    def run_step(self, step_id: str, *, digest: str = "", in_registry: str = "", version: str = "0.1.0",
                 index: object = None, skopeo_fails: str = "") -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            layout, bin_dir = t / "image", t / "bin"
            (layout / "blobs" / "sha256").mkdir(parents=True)
            bin_dir.mkdir()
            image = b'{"manifests": []}'
            built = "sha256:" + hashlib.sha256(image).hexdigest()
            (layout / "blobs" / "sha256" / built.split(":")[1]).write_bytes(image)
            (layout / "index.json").write_text(json.dumps({"manifests": [{"digest": built}]} if index is None else index))
            (t / "registry").write_bytes(image if not in_registry else in_registry.encode())
            (bin_dir / "aws").write_text('#!/bin/bash\necho "aws $*" >> "$CALLS"\necho a-password\n')
            (bin_dir / "skopeo").write_text(
                '#!/bin/bash\necho "skopeo $*" >> "$CALLS"\n'
                f'[[ "$1" == "{skopeo_fails}" ]] && {{ echo "denied" >&2; exit 1; }}\n'
                '[[ "$1 $2" == "login --authfile" ]] && cat > "$3"\n[[ "$1" == inspect ]] && cat "$REGISTRY_HOLDS"\nexit 0\n')
            for tool in bin_dir.iterdir():
                tool.chmod(0o755)
            for name in ("output", "calls"):
                (t / name).touch()
            result = run_bash(step_script(step_id, "publish"), {
                "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(t / "calls"), "REGISTRY_HOLDS": str(t / "registry"),
                "RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(t / "output"), "GITHUB_RUN_ID": "991", "GITHUB_RUN_ATTEMPT": "2",
                "LAYOUT": str(layout), "DIGEST": digest or built, "SLUG": "hello", "VERSION": version,
                "REGISTRY": "123456789012.dkr.ecr.eu-central-1.amazonaws.com", "AWS_REGION": "eu-central-1",
            }, t)
            result.calls = (t / "calls").read_text()  # type: ignore[attr-defined]
            result.outputs = (t / "output").read_text()  # type: ignore[attr-defined]
            result.left_behind = (t / "registry-auth.json").exists()  # type: ignore[attr-defined]
            return result

    def test_the_built_image_passes(self) -> None:
        result = self.run_step("image")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_another_image_is_refused(self) -> None:
        other = "sha256:" + "0" * 64
        for case in ({"digest": other}, {"index": {"manifests": []}}, {"digest": "latest"},
                     {"index": {"manifests": [{"digest": other}, {"digest": other}]}}):
            with self.subTest(**case):
                result = self.run_step("image", **case)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("not the image the build job made", result.stdout)

    def test_the_push_keeps_the_digest_and_names_the_run(self) -> None:
        result = self.run_step("push")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.calls, r"skopeo copy .*--all .*--preserve-digests ")  # type: ignore[attr-defined]
        self.assertIn("docker://123456789012.dkr.ecr.eu-central-1.amazonaws.com/proto-app-hello:0.1.0-991-2\n", result.calls)  # type: ignore[attr-defined]
        self.assertEqual(result.outputs, "tag=0.1.0-991-2\n")  # type: ignore[attr-defined]
        self.assertNotIn("a-password", result.calls + result.stdout + result.stderr)  # type: ignore[attr-defined]
        self.assertFalse(result.left_behind)  # type: ignore[attr-defined]

    def test_a_registry_that_holds_something_else_fails_the_run(self) -> None:
        result = self.run_step("push", in_registry="something else")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("the registry holds", result.stdout)
        self.assertEqual(result.outputs, "")  # type: ignore[attr-defined]

    def test_a_refused_sign_in_or_push_says_so_and_gives_no_tag(self) -> None:
        for command in ("login", "copy"):
            with self.subTest(command):
                result = self.run_step("push", skopeo_fails=command)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("::error::", result.stdout)
                self.assertEqual(result.outputs, "")  # type: ignore[attr-defined]
                self.assertFalse(result.left_behind)  # type: ignore[attr-defined]

    def test_a_long_version_is_refused_before_the_push(self) -> None:
        # A registry tag has at most 128 characters.
        result = self.run_step("push", version="1.0.0-" + "a" * 120)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("too long", result.stdout)
        self.assertEqual(result.calls, "")  # type: ignore[attr-defined]


class ChangedTest(unittest.TestCase):
    """A push publishes an app only when a file it is built from changed. The repository is a real one; `gh` is a stand-in
    that answers GitHub's question (which object is at this commit and path) from that repository."""

    CALLER, SECOND = ".github/workflows/release.yml", ".github/workflows/shared.yml"
    GH = """#!/bin/bash
while (( $# )); do case "$1" in at=*) at="${1#at=}" ;; --jq) query="$2"; shift ;; esac; shift; done
if oid="$(git rev-parse --verify --quiet "$at")"; then object="{\\"oid\\": \\"$oid\\"}"; else object=null; fi
jq -nr "{data: {repository: {object: $object}}} | $query"
"""

    def decide(self, change: str | None, *, context: str = "one", dockerfile: str = "", event: str = "push",
               before: str | None = None, publish: str = "true", gh: str = GH, remove: bool = False,
               links: dict[str, str] | None = None) -> dict[str, str]:
        """change: the file the push changed, or removed; None changes nothing in the tree. links: each link and its target."""
        with tempfile.TemporaryDirectory() as tmp:
            repo, bin_dir = Path(tmp) / "repo", Path(tmp) / "bin"
            bin_dir.mkdir()
            for name in ("Dockerfile", "one/Dockerfile", "one/src/app.js", "two/Dockerfile", "docker/One", "docker/Two",
                         "docker/Two.dockerignore", "README.md", self.CALLER, self.SECOND):
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(name)
            for name, target in (links or {}).items():
                (repo / name).unlink(missing_ok=True)
                (repo / name).symlink_to(target)

            def git(*args: str) -> str:
                return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                                       "-C", str(repo), *args], check=True, text=True, capture_output=True).stdout.strip()

            git("init", "-q", "-b", "main")
            git("add", ".")
            git("commit", "-qm", "before")
            was = git("rev-parse", "HEAD")
            if change is not None and remove:
                (repo / change).unlink()
            elif change is not None:
                (repo / change).write_text("changed")
            git("add", ".")
            git("commit", "-qm", "after", "--allow-empty")
            (bin_dir / "gh").write_text(gh)
            (bin_dir / "gh").chmod(0o755)
            (Path(tmp) / "output").touch()
            result = run_bash(step_script("changed"), {
                "PATH": f"{bin_dir}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(Path(tmp) / "output"),
                "PUBLISH": publish, "CONTEXT": context, "DOCKERFILE": dockerfile or f"{context.rstrip('/')}/Dockerfile",
                "BEFORE": was if before is None else before, "GITHUB_EVENT_NAME": event, "GITHUB_REPOSITORY": "acme/apps",
                "GH_TOKEN": "x",
            }, repo)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return dict(line.split("=", 1) for line in (Path(tmp) / "output").read_text().splitlines())

    def test_a_push_that_leaves_the_app_alone_publishes_nothing_of_it(self) -> None:
        for case in ({"change": "README.md"}, {"change": "two/Dockerfile"}, {"change": None},
                     {"change": "README.md", "context": "./one/"}, {"change": None, "context": "."},
                     {"change": "README.md", "dockerfile": "docker/One"}, {"change": "README.md", "dockerfile": "docker/Two"},
                     {"change": "docker/Two.dockerignore", "dockerfile": "docker/One"}):
            with self.subTest(**case):
                self.assertEqual(self.decide(**case), {"publish": "false", "unchanged": "true"})

    def test_a_push_that_changes_what_it_is_built_from_publishes_it(self) -> None:
        for case in ({"change": "one/src/app.js"}, {"change": "one/new"}, {"change": self.CALLER},
                     {"change": self.SECOND},  # the caller may call app-release through another file of its own
                     {"change": "docker/One", "dockerfile": "docker/One"}, {"change": "README.md", "context": "."}):
            with self.subTest(**case):
                self.assertEqual(self.decide(**case), {"publish": "true", "unchanged": "false"})

    def test_the_dockerfiles_own_ignore_file_counts(self) -> None:
        # BuildKit reads <Dockerfile>.dockerignore, beside the Dockerfile, before the context's own.
        for case in ({"change": "docker/One.dockerignore", "dockerfile": "docker/One"},
                     {"change": "docker/Two.dockerignore", "dockerfile": "docker/Two"},
                     {"change": "docker/Two.dockerignore", "dockerfile": "docker/Two", "remove": True}):
            with self.subTest(**case):
                self.assertEqual(self.decide(**case), {"publish": "true", "unchanged": "false"})

    def test_a_link_is_never_taken_as_unchanged(self) -> None:
        # Git's id of a link is the id of its target's name: it stays the same when the target changes.
        for case in ({"change": "docker/One", "links": {"one/Dockerfile": "../docker/One"}},
                     {"change": "one/src/app.js", "links": {"app": "one"}, "context": "app", "dockerfile": "docker/One"},
                     {"change": "docker/One", "links": {"other": "docker"}, "dockerfile": "other/One"},
                     {"change": "docker/Two.dockerignore", "links": {"docker/One.dockerignore": "Two.dockerignore"},
                      "dockerfile": "docker/One"}):
            with self.subTest(**case):
                self.assertEqual(self.decide(**case), {"publish": "true", "unchanged": "false"})

    def test_a_run_by_hand_and_any_doubt_publish_it(self) -> None:
        for case in ({"event": "workflow_dispatch"}, {"before": ""}, {"before": "0" * 40}, {"before": "1" * 40},
                     {"gh": "#!/bin/bash\nexit 1\n"}, {"gh": "#!/bin/bash\nexit 0\n"},
                     # GitHub answers for every path but the ignore file, which isn't there: no answer is not "absent".
                     *({"gh": self.GH.replace("if oid=", f'[[ "$at" == *.dockerignore ]] && exit {code}\nif oid=', 1)}
                       for code in (0, 1))):
            with self.subTest(**case):
                self.assertEqual(self.decide("README.md", **case), {"publish": "true", "unchanged": "false"})

    def test_it_never_turns_publishing_on(self) -> None:
        self.assertEqual(self.decide("one/src/app.js", publish="false"), {"publish": "false", "unchanged": "false"})


class DeployTest(unittest.TestCase):
    """The deploy job asks the cell's deploy step and shows its answer. curl and aws are stand-ins: each call to aws takes the
    next reply, and the last one stays."""

    DIGEST = "sha256:" + "a" * 64
    ROLLING = {"answer": "rolling", "deployment": "ecs-svc/1"}
    UNKNOWN = {"answer": "refused", "check": "unknown_run", "message": "This run hasn't asked."}
    ERROR = "FunctionError"
    NO_FUNCTION = "An error occurred (ResourceNotFoundException) when calling the Invoke operation: Function not found: arn:x"
    NOT_AUTHORIZED = ("An error occurred (AccessDeniedException) when calling the Invoke operation: User: arn:aws:sts::1:x is "
                      "not authorized to perform: lambda:InvokeFunction on resource: arn:x ")
    NO_RIGHT = NOT_AUTHORIZED + "because no identity-based policy allows the lambda:InvokeFunction action"

    def deploy(self, *replies: object, limit: str = "1200", token: str = '{"value": "a-token"}',
               asked_by: str = "app-release") -> subprocess.CompletedProcess[str]:
        """A dict is the step's answer, ERROR its own failure, any other text what the AWS CLI says as it fails."""
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "bin").mkdir()
            for i, reply in enumerate(replies):
                (t / f"reply-{i}").write_text(reply if isinstance(reply, str) else json.dumps(reply))
            stand_ins = {
                "curl": 'echo "curl $*" >> "$CALLS"\ncat "$TOKEN_ANSWER"\n',
                "sleep": 'echo "sleep $1" >> "$CALLS"\n',
                "aws": 'n="$(grep -c ^aws "$CALLS")"\necho "aws $*" >> "$CALLS"\n'
                       'while [[ ! -e "$REPLIES/reply-$n" ]]; do n=$((n - 1)); done\n'
                       'while [[ $# -gt 0 ]]; do [[ "$1" == --payload ]] && jq -c . "${2#file://}" >> "$ASKED"; last="$1"; shift; done\n'
                       'if [[ "$(head -c 1 "$REPLIES/reply-$n")" == "{" ]]; then cp "$REPLIES/reply-$n" "$last"; echo None\n'
                       'elif grep -qx FunctionError "$REPLIES/reply-$n"; then echo \'{"errorMessage": "inside"}\' > "$last"; echo Unhandled\n'
                       'else cat "$REPLIES/reply-$n" >&2; exit 254; fi\n',
            }
            for name, script in stand_ins.items():
                (t / "bin" / name).write_text("#!/bin/bash\n" + script)
                (t / "bin" / name).chmod(0o755)
            for name in ("calls", "asked", "summary"):
                (t / name).touch()
            (t / "token").write_text(token)
            result = run_bash(step_script("deploy", "deploy"), {
                "PATH": f"{t / 'bin'}:{os.environ['PATH']}", "CALLS": str(t / "calls"), "ASKED": str(t / "asked"),
                "REPLIES": tmp, "TOKEN_ANSWER": str(t / "token"), "RUNNER_TEMP": tmp, "GITHUB_STEP_SUMMARY": str(t / "summary"),
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "ask-token", "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example/?v=1",
                "GITHUB_SHA": "c" * 40, "GITHUB_REPOSITORY_ID": "42", "CELL": "example-dev", "SLUG": "hello", "VERSION": "0.1.0",
                "DIGEST": self.DIGEST, "AWS_REGION": "eu-central-1", "LIMIT": limit, "ASKED_BY": asked_by,
            }, t)
            result.calls = (t / "calls").read_text()  # type: ignore[attr-defined]
            result.asked = [json.loads(line) for line in (t / "asked").read_text().splitlines()]  # type: ignore[attr-defined]
            result.actions = [a["action"] for a in result.asked]  # type: ignore[attr-defined]
            result.summary = (t / "summary").read_text()  # type: ignore[attr-defined]
            result.left_behind = [f.name for f in t.glob("deploy-*.json")]  # type: ignore[attr-defined]
            return result

    def ends(self, result: subprocess.CompletedProcess[str], kind: str, words: str) -> None:
        self.assertEqual(result.returncode == 0, kind != "error", result.stdout + result.stderr)
        last = result.stdout.splitlines()[-1]
        self.assertTrue(last.startswith(f"::{kind} title="), last)
        self.assertIn(words, last)
        self.assertIn(words, result.summary)  # type: ignore[attr-defined]

    def test_a_version_goes_live(self) -> None:
        result = self.deploy(self.ROLLING, self.ROLLING, {"answer": "live", "url": "https://hello.example.dev"})
        self.ends(result, "notice", "Open it at https://hello.example.dev")
        self.ends(self.deploy({"answer": "live"}), "notice", "is live on example-dev")
        self.assertEqual(result.asked, [  # type: ignore[attr-defined]
            {"action": "deploy", "slug": "hello", "digest": self.DIGEST, "token": "a-token"},
            {"action": "status", "slug": "hello", "token": "a-token"}, {"action": "status", "slug": "hello", "token": "a-token"}])

    def test_each_call_has_a_token_of_its_own_for_this_cell_only(self) -> None:
        result = self.deploy(self.ROLLING, {"answer": "live"})
        calls = result.calls.splitlines()  # type: ignore[attr-defined]
        self.assertEqual([c.split()[0] for c in calls], ["curl", "aws", "sleep", "curl", "aws"])
        self.assertIn("audience=keylark-app-deploy:example-dev ", calls[0])
        self.assertIn("--function-name proto-app-deploy-example-dev ", calls[1])

    def test_the_token_is_never_shown_and_nothing_is_left_behind(self) -> None:
        result = self.deploy(self.ROLLING, self.ERROR, {"answer": "live"})
        shown = [line for line in (result.stdout + result.stderr).splitlines() if not line.startswith("::add-mask::")]
        self.assertNotIn("a-token", "\n".join(shown) + result.calls + result.summary)  # type: ignore[attr-defined]
        self.assertEqual(result.left_behind, [])  # type: ignore[attr-defined]
        self.assertLess(result.stdout.index("::add-mask::a-token"), result.stdout.index("deploy: "))

    def test_what_did_not_go_live_ends_red_with_its_reason(self) -> None:
        for answer, words in (({"answer": "put_back"}, "version from before still runs"), ({"answer": "paused"}, "paused"),
                              ({"answer": "refused", "check": "platform", "message": "The manifest\nis too new."}, "The manifest is too new."),
                              ({"answer": "new_word"}, "new_word"), ({}, "doesn't know")):
            with self.subTest(answer=answer):
                result = self.deploy(answer)
                self.ends(result, "error", words)
                self.assertEqual(result.actions, ["deploy"])  # type: ignore[attr-defined]

    def test_an_overtaken_version_is_no_failure(self) -> None:
        self.ends(self.deploy(self.ROLLING, {"answer": "overtaken"}), "notice", "overtaken")

    def test_a_busy_cell_is_asked_again(self) -> None:
        result = self.deploy({"answer": "busy"}, {"answer": "busy"}, {"answer": "live"})
        self.ends(result, "notice", "is live")
        self.assertEqual(result.actions, ["deploy"] * 3)  # type: ignore[attr-defined]

    def test_after_an_error_it_asks_how_it_went_before_it_asks_again(self) -> None:
        # A blind second `deploy` would start a version again that was put back meanwhile.
        for error in (self.ERROR, "Read timeout on endpoint URL"):
            with self.subTest(error=error):
                result = self.deploy(error, {"answer": "put_back"})
                self.ends(result, "error", "put back")
                self.assertEqual(result.actions, ["deploy", "status"])  # type: ignore[attr-defined]
                again = self.deploy(error, self.UNKNOWN, self.ROLLING, error, {"answer": "live"})
                self.ends(again, "notice", "is live")
                self.assertEqual(again.actions, ["deploy", "status", "deploy", "status", "status"])  # type: ignore[attr-defined]

    def test_a_roll_the_cell_was_never_told_of_is_asked_for_again(self) -> None:
        result = self.deploy(self.ERROR, {"answer": "rolling"}, {"answer": "live"})
        self.assertEqual(result.actions, ["deploy", "status", "deploy"])  # type: ignore[attr-defined]

    def test_after_the_limit_it_says_what_it_knows(self) -> None:
        for reply, kind, words in ((self.ROLLING, "warning", "still starting"), ({"answer": "busy"}, "error", "was busy"),
                                   (self.ERROR, "error", "gave no answer"), (self.UNKNOWN, "error", "no request from this run")):
            with self.subTest(reply=reply):
                self.ends(self.deploy(reply, limit="0"), kind, words)
        self.assertNotIn("inside", self.deploy(self.ERROR, limit="0").stdout)

    def test_no_token_from_github_is_said(self) -> None:
        for token in ("", "{}", '{"value": ""}', "no json"):
            with self.subTest(token=token):
                result = self.deploy({"answer": "live"}, limit="0", token=token)
                self.ends(result, "error", "GitHub gave no token")
                self.assertEqual(result.asked, [])  # type: ignore[attr-defined]

    def test_a_cell_without_the_step_ends_green_and_says_so(self) -> None:
        for said in (self.NO_FUNCTION, self.NO_RIGHT):
            with self.subTest(said=said):
                result = self.deploy(said)
                self.ends(result, "notice", "is published, not deployed")
                self.assertEqual(result.actions, ["deploy"])  # type: ignore[attr-defined]

    def test_a_rollback_there_is_red_because_nothing_was_put_back(self) -> None:
        for said in (self.NO_FUNCTION, self.NO_RIGHT):
            with self.subTest(said=said):
                self.ends(self.deploy(said, asked_by="app-rollback"), "error", "was not rolled back")

    def test_a_rollback_whose_version_does_not_start_never_reads_as_done(self) -> None:
        # "Put back" and "the version from before" are what the person asked for, and the bad version still runs.
        result = self.deploy({"answer": "put_back"}, asked_by="app-rollback")
        self.ends(result, "error", "did not start, so nothing was rolled back")
        said = result.stdout + result.summary  # type: ignore[attr-defined]
        self.assertIn("The version that ran before this rollback still runs", said)
        for misleading in ("was put back", "version from before", "new version"):
            self.assertNotIn(misleading, said)

    def test_only_a_release_that_is_still_starting_says_to_start_it_again(self) -> None:
        # Started by hand on main after a rollback, app-release would put the newer version live again.
        again = "start this workflow by hand on main"
        for asked_by, says in (("app-release", True), ("app-rollback", False)):
            with self.subTest(asked_by):
                result = self.deploy(self.ROLLING, limit="0", asked_by=asked_by)
                self.ends(result, "warning", "still starting")
                self.assertEqual(again in result.stdout, says)

    def test_a_rollback_names_no_commit(self) -> None:
        # The run's commit is main's newest, not the one the earlier version was built from.
        self.assertIn("c" * 40, self.deploy({"answer": "live"}).summary)  # type: ignore[attr-defined]
        summary = self.deploy({"answer": "live"}, asked_by="app-rollback").summary  # type: ignore[attr-defined]
        self.assertNotIn("c" * 40, summary)
        self.assertIn(self.DIGEST, summary)

    def test_any_other_refusal_by_aws_is_red(self) -> None:
        for why in ("with an explicit deny in a service control policy",
                    "because no service control policy allows the lambda:InvokeFunction action",
                    "because no identity-based policy allows the kms:Decrypt action", ""):
            with self.subTest(why=why):
                self.ends(self.deploy(self.NOT_AUTHORIZED + why), "error", "AWS refused the call")


class RollbackTest(unittest.TestCase):
    """app-rollback.yml: what it takes, and that it asks the cell just as app-release does."""

    DIGEST = "sha256:" + "a1" * 32
    GOOD = {"SLUG": "hello", "DIGEST": DIGEST, "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main", **CELL}

    def check(self, **change: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.touch()
            result = run_bash(step_script("inputs", "rollback", ROLLBACK), {**self.GOOD, **change, "GITHUB_OUTPUT": str(output)}, Path(tmp))
            return result, dict(line.split("=", 1) for line in output.read_text().splitlines())

    def job(self) -> dict:
        jobs = yaml.safe_load(ROLLBACK.read_text())["jobs"]
        self.assertEqual(list(jobs), ["rollback"])
        return jobs["rollback"]

    def test_a_digest_passes_also_with_space_around_it(self) -> None:
        for pasted in (self.DIGEST, f"  {self.DIGEST}\n"):
            with self.subTest(pasted=pasted):
                result, outputs = self.check(DIGEST=pasted)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(outputs, {"digest": self.DIGEST, "version": "(sha256:a1a1a1a1a1a1)"})

    def test_a_wrong_digest_is_refused_and_says_where_the_right_one_is(self) -> None:
        for wrong in ("", "latest", "0.1.0-991-2", "a1" * 32, "sha256:" + "a" * 63, "sha256:" + "A1" * 32, self.DIGEST + "0"):
            with self.subTest(wrong=wrong):
                result, outputs = self.check(DIGEST=wrong)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Open an earlier release run of this app that ended live, and copy the Image digest from its summary", result.stdout)
                self.assertEqual(outputs, {})

    def test_only_a_run_by_hand_on_main_may_roll_back(self) -> None:
        for change, words in (({"GITHUB_EVENT_NAME": "push"}, "started by hand"), ({"GITHUB_EVENT_NAME": "pull_request"}, "started by hand"),
                              ({"GITHUB_EVENT_NAME": "schedule"}, "started by hand"), ({"GITHUB_REF": "refs/heads/other"}, "on main"),
                              ({"GITHUB_REF": "refs/tags/main"}, "on main")):
            with self.subTest(**change):
                result, _ = self.check(**change)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(words, result.stdout)

    def test_the_other_inputs_are_checked_too(self) -> None:
        for change in ({"SLUG": "Hello"}, {"CELL": "Example Dev"}, {"CELL": ""}, {"AWS_ACCOUNT": "1234"}, {"CELL_REGION": "europe"}):
            with self.subTest(**change):
                self.assertNotEqual(self.check(**change)[0].returncode, 0)

    def test_the_inputs_are_checked_before_the_sign_in(self) -> None:
        self.assertEqual([step.get("id") for step in self.job()["steps"]], ["inputs", "aws", None, "deploy"])

    def test_it_asks_the_cell_with_app_releases_own_script(self) -> None:
        self.assertEqual(step_script("deploy", "rollback", ROLLBACK), step_script("deploy", "deploy"))
        ours, theirs = (next(step["env"] for step in steps if step.get("id") == "deploy")
                        for steps in (self.job()["steps"], yaml.safe_load(WORKFLOW.read_text())["jobs"]["deploy"]["steps"]))
        self.assertEqual(ours.keys(), theirs.keys())
        for name in ("CELL", "SLUG", "AWS_REGION", "AWS_MAX_ATTEMPTS", "LIMIT"):
            self.assertEqual(ours[name], theirs[name])
        self.assertEqual((ours["ASKED_BY"], theirs["ASKED_BY"]), ("app-rollback", "app-release"))
        self.assertEqual(ours["DIGEST"], "${{ steps.inputs.outputs.digest }}")  # the checked one, not what was pasted

    def test_its_job_holds_a_token_and_runs_nothing_of_the_callers(self) -> None:
        workflow, job = yaml.safe_load(ROLLBACK.read_text()), self.job()
        self.assertEqual((workflow["permissions"], job["permissions"]), ({"contents": "read"}, {"id-token": "write"}))
        self.assertFalse(job.keys() & {"container", "services", "uses", "secrets"})
        self.assertEqual([step["uses"].split("@")[0] for step in job["steps"] if "uses" in step], ["aws-actions/configure-aws-credentials"])
        self.assertIn(":role/proto-GitHubRollback-${{ inputs.cell }}-${{ github.repository_id }}", job["steps"][1]["with"]["role-to-assume"])
        for step in job["steps"]:
            self.assertNotIn("${{", step.get("run", ""))

    def test_the_readmes_file_is_one_it_takes(self) -> None:
        caller = next(c for c in map(yaml.safe_load, re.findall(r"```yaml\n(.*?)```", (ROOT / "README.md").read_text(), re.S)) if c["name"] == "rollback")
        self.assertEqual(list(caller[True]), ["workflow_dispatch"])
        call = caller["jobs"]["rollback"]
        self.assertEqual(call["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(call["with"].keys(), yaml.safe_load(ROLLBACK.read_text())[True]["workflow_call"]["inputs"].keys())


class ReadImageTest(unittest.TestCase):
    """The manifest comes from the topmost layer that has it, and a layer above can delete it."""

    def read(self, *layers: dict[str, bytes | None] | bytes) -> subprocess.CompletedProcess[str]:
        """Runs the step on an OCI layout with these layers, lowest first, each a map of file name to content (None is a
        link to somewhere else) or a blob as it is."""
        with tempfile.TemporaryDirectory() as tmp:
            blobs = Path(tmp) / "layout" / "blobs" / "sha256"
            blobs.mkdir(parents=True)

            def put(data: bytes) -> str:
                name = hashlib.sha256(data).hexdigest()
                (blobs / name).write_bytes(data)
                return f"sha256:{name}"

            def layer(files: dict[str, bytes | None] | bytes) -> dict:
                if isinstance(files, bytes):
                    return {"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": put(files)}
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as tar:
                    for name, content in files.items():
                        info = tarfile.TarInfo(name)
                        if content is None:
                            info.type, info.linkname = tarfile.SYMTYPE, "/elsewhere/manifest.json"
                            tar.addfile(info)
                            continue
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

    def test_a_large_layer_above_the_manifest_is_never_held_in_memory(self) -> None:
        class Zeros(io.RawIOBase):
            def read(self, size: int = -1) -> bytes:
                return bytes(size)

        size = 600 * 1024 * 1024
        blob = io.BytesIO()
        with gzip.GzipFile(fileobj=blob, mode="wb", compresslevel=1) as zipped, tarfile.open(fileobj=zipped, mode="w|") as tar:
            info = tarfile.TarInfo("app/model.bin")
            info.size = size
            tar.addfile(info, Zeros())
        result = self.read({"keylark/manifest.json": b"found"}, blob.getvalue())
        self.assertEqual((result.returncode, result.manifest), (0, b"found"), result.stdout + result.stderr)
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        self.assertLess(peak, size // 2)

    def test_a_manifest_or_layer_it_cannot_read_is_refused_in_words(self) -> None:
        for layers, words in ((({"keylark/manifest.json": None},), "is a link"),
                              ((b"\x28\xb5\x2f\xfd not gzip",), "is not a tar or gzip layer")):
            with self.subTest(words):
                result = self.read(*layers)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::", result.stdout)
                self.assertIn(words, result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_a_deleted_manifest_is_not_read(self) -> None:
        # The file, the folder's content, and the folder itself: three ways a later layer deletes it.
        for whiteout in ("keylark/.wh.manifest.json", "keylark/.wh..wh..opq", ".wh.keylark"):
            with self.subTest(whiteout):
                result = self.read({"keylark/manifest.json": b"old"}, {whiteout: b""})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("has no /keylark/manifest.json", result.stdout)


class WhichJobsRunTest(unittest.TestCase):
    """The jobs' own conditions, worked out as GitHub does: a job whose condition names no status function runs only when
    every job before it, all the way back, succeeded. A skipped one counts as not succeeded."""

    def results(self, tests: str, wants: str = "true", push: str = "success") -> dict[str, str]:
        """tests: 'success', 'failure', or 'none' when the caller names no tests. wants: the build's `publish` output."""
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        done: dict[str, str] = {}
        before: dict[str, set[str]] = {}
        for job_id in ("test", "build", "publish", "deploy"):
            needs = jobs[job_id].get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            before[job_id] = set(needs).union(*(before[n] for n in needs))
            condition = str(jobs[job_id].get("if", "success()")).strip().removeprefix("${{").removesuffix("}}").strip()
            succeeded = all(done[n] == "success" for n in before[job_id])
            values = {"inputs.test-command": "" if tests == "none" else "x", "needs.build.outputs.publish": wants,
                      **{f"needs.{n}.result": done[n] for n in needs}}
            text = condition
            for name, value in values.items():
                text = text.replace(name, repr(value))
            text = re.sub(r"!(?!=)", " not ", text.replace("&&", " and ").replace("||", " or "))
            named = re.search(r"\b(success|always|cancelled|failure)\(\)", condition)
            says = eval(text, {"__builtins__": {}}, {"success": lambda: succeeded, "always": lambda: True,  # noqa: S307
                                                     "cancelled": lambda: False, "failure": lambda: "failure" in done.values()})
            runs = bool(says) and (bool(named) or succeeded)
            done[job_id] = "skipped" if not runs else tests if job_id == "test" else push if job_id == "publish" else "success"
        return done

    def test_an_app_is_published_when_its_tests_passed_or_it_names_none(self) -> None:
        self.assertEqual(self.results("success"), {"test": "success", "build": "success", "publish": "success", "deploy": "success"})
        self.assertEqual(self.results("none"), {"test": "skipped", "build": "success", "publish": "success", "deploy": "success"})

    def test_nothing_is_published_when_the_tests_failed_or_nothing_is_to_be(self) -> None:
        self.assertEqual(self.results("failure"), {"test": "failure", "build": "skipped", "publish": "skipped", "deploy": "skipped"})
        nothing = self.results("none", wants="false")
        self.assertEqual((nothing["publish"], nothing["deploy"]), ("skipped", "skipped"))

    def test_nothing_is_deployed_when_the_push_failed(self) -> None:
        self.assertEqual(self.results("success", push="failure")["deploy"], "skipped")

    def test_only_the_job_that_pushed_says_published(self) -> None:
        for job_id, job in yaml.safe_load(WORKFLOW.read_text())["jobs"].items():
            for step in job["steps"]:
                if "GITHUB_STEP_SUMMARY" in step.get("run", "") and job_id not in ("publish", "deploy"):  # deploy runs only after a push
                    self.assertNotRegex(step["run"], r"Published|is in .*registry")
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]
        self.assertIn("GITHUB_STEP_SUMMARY", steps[-1]["run"])
        self.assertNotIn("if", steps[-1])  # so it is written only after every step before it, the push included


class WorkflowShapeTest(unittest.TestCase):
    """The rules the file's header promises."""

    def test_no_run_script_holds_an_expression(self) -> None:
        text = yaml.safe_load(WORKFLOW.read_text())
        for job_id, job in text["jobs"].items():
            for step in job.get("steps", []):
                with self.subTest(job=job_id, step=step.get("name")):
                    self.assertNotIn("${{", step.get("run", ""))

    def test_only_the_publish_and_deploy_jobs_may_ask_for_a_token(self) -> None:
        text = yaml.safe_load(WORKFLOW.read_text())
        self.assertEqual(text["permissions"], {"contents": "read"})
        for job_id, job in text["jobs"].items():
            with self.subTest(job=job_id):
                self.assertEqual(job.get("permissions"), {"id-token": "write"} if job_id in ("publish", "deploy") else {"contents": "read"})

    def test_the_jobs_with_a_token_run_nothing_of_the_callers(self) -> None:
        # Whatever runs in these jobs can ask GitHub for the token: so no checkout, no build and no container, only the
        # actions below and our own scripts. They never see the caller's commands.
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        self.assertEqual(jobs["publish"]["needs"], "build")
        self.assertIn("needs.build.outputs.publish == 'true'", jobs["publish"]["if"])
        for job_id, uses in (("publish", ["actions/download-artifact", "aws-actions/configure-aws-credentials"]),
                             ("deploy", ["aws-actions/configure-aws-credentials"])):
            job = jobs[job_id]
            self.assertFalse(job.keys() & {"container", "services", "uses", "secrets"})
            self.assertEqual([step["uses"].split("@")[0] for step in job["steps"] if "uses" in step], uses)
            for step in job["steps"]:
                with self.subTest(job=job_id, step=step["name"]):
                    self.assertNotRegex(step.get("run", ""), r"\b(docker(?!://)|podman|buildah|bash -c|eval|source|npm|pip)\b")
            for name in ("test-command", "build-args", "context", "dockerfile"):
                self.assertNotIn(f"inputs.{name}", json.dumps(job))

    def test_the_deploy_job_outlasts_its_own_limit(self) -> None:
        # The step's last call may start just before the limit and take the 330 seconds the CLI waits.
        job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["deploy"]
        limit = next(int(step["env"]["LIMIT"]) for step in job["steps"] if step.get("id") == "deploy")
        self.assertGreater(job["timeout-minutes"] * 60, limit + 330 + 120)

    def test_the_wait_outlasts_a_version_that_never_answers(self) -> None:
        # On a real cell, on 29 December 2026, AWS gave up after three tries and 12 minutes 50 seconds. A run that stops
        # asking before that ends green, on a version that is then put back.
        for path in (WORKFLOW, ROLLBACK):
            steps = next(iter(job for job in yaml.safe_load(path.read_text())["jobs"].values()
                              if any(step.get("id") == "deploy" for step in job["steps"])))["steps"]
            with self.subTest(path.name):
                limit = next(int(step["env"]["LIMIT"]) for step in steps if step.get("id") == "deploy")
                self.assertGreaterEqual(limit, 770 + 5 * 60)

    def test_the_image_is_checked_before_the_sign_in(self) -> None:
        ids = [step.get("id") for step in yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]]
        self.assertLess(ids.index("image"), ids.index("aws"))
        self.assertLess(ids.index("aws"), ids.index("push"))

    def test_the_readme_caller_grants_what_publishing_needs(self) -> None:
        # GitHub lets a called workflow lower the caller's permissions, never raise them. A caller's file without
        # id-token: write would break on the v1 release that signs in.
        readme = (ROOT / "README.md").read_text()
        caller = yaml.safe_load(re.search(r"```yaml\n(.*?)```", readme, re.S).group(1))
        self.assertEqual(caller["jobs"]["release"]["permissions"], {"contents": "read", "id-token": "write"})
        # An account number without quotes loses a leading zero.
        inputs = yaml.safe_load(WORKFLOW.read_text())[True]["workflow_call"]["inputs"]
        self.assertLessEqual(caller["jobs"]["release"]["with"].keys(), inputs.keys())
        self.assertIsInstance(caller["jobs"]["release"]["with"]["aws-account"], str)

    def test_python_never_looks_in_the_working_folder(self) -> None:
        # The build job's folder is the caller's checkout. Python looks there first for a module, unless told not to (-I).
        calls = 0
        for job_id, job in yaml.safe_load(WORKFLOW.read_text())["jobs"].items():
            for step in job.get("steps", []):
                for call in re.findall(r"python3?\b.*", step.get("run", "")):
                    calls += 1
                    with self.subTest(job=job_id, step=step.get("name")):
                        self.assertTrue(call.startswith("python3 -I "), call)
        self.assertGreater(calls, 1)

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
