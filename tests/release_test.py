"""PERF-1192: release.yml, the only way a v tag is made here. Its version step runs against a real git repo whose
`origin` holds the tags a case needs, so each refusal is seen refusing. Run: python3 -m unittest tests/release_test.py
(needs PyYAML, tests/requirements.txt)."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def step(step_id: str) -> dict:
    for s in load()["jobs"]["release"]["steps"]:
        if s.get("id") == step_id:
            return s
    raise AssertionError(f"no step {step_id}")


def git(cwd: Path, *args: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args], cwd=cwd, env=env,
                          check=True, capture_output=True, text=True).stdout.strip()


class VersionStepTest(unittest.TestCase):
    """The version step: CHANGELOG.md's top heading, against the tags origin already has."""

    def run_step(self, changelog: str, tags: dict[str, str] | None = None,
                 planted: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess, dict]:
        """tags: tag name -> 'head' (this commit), 'old' (an earlier commit of main) or 'side' (a commit that isn't in
        main). planted: more files in the checkout."""
        tmp = Path(tempfile.mkdtemp())
        origin, work = tmp / "origin.git", tmp / "work"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        git(tmp, "clone", "-q", str(origin), str(work))
        (work / "CHANGELOG.md").write_text("old\n")
        git(work, "add", ".")
        git(work, "commit", "-q", "-m", "old")
        old = git(work, "rev-parse", "HEAD")
        (work / "CHANGELOG.md").write_text(changelog)
        git(work, "commit", "-q", "-am", "head")
        head = git(work, "rev-parse", "HEAD")
        side = git(work, "commit-tree", "-p", old, "-m", "side", f"{old}^{{tree}}")
        self.commits = {"head": head, "old": old, "side": side}
        for name, at in (tags or {}).items():
            git(work, "tag", name, self.commits[at])
        git(work, "push", "-q", "origin", "main", "--tags")
        for name, text in (planted or {}).items():
            (work / name).write_text(text)
        output = tmp / "output"
        output.touch()
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp), "SHA": head,
               "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(tmp)}
        result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step("version")["run"]], cwd=work, env=env,
                                text=True, capture_output=True)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
        result.notes = (tmp / "notes.md").read_text() if (tmp / "notes.md").exists() else None  # type: ignore[attr-defined]
        return result, outputs

    def assert_refused(self, result: subprocess.CompletedProcess, words: str) -> None:
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(words, result.stdout)

    def test_unreleased_releases_nothing(self):
        result, out = self.run_step("# Release notes\n\n## Unreleased\n\n- a change\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(out, {"release": "false"})

    def test_a_new_version_is_released_with_its_section_as_notes(self):
        changelog = "# Release notes\n\n## v1.1.0\n\n- the new thing\n\n## v1.0.0\n\n- the first\n"
        result, out = self.run_step(changelog, {"v1.0.0": "old", "v1": "old"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(out, {"release": "true", "version": "v1.1.0", "major": "v1", "commit": self.commits["head"]})
        self.assertEqual(result.notes, "- the new thing\n")  # type: ignore[attr-defined]

    def test_the_first_release_of_a_major(self):
        result, out = self.run_step("## v2.0.0\n\n- breaking\n", {"v1.4.0": "old", "v1": "old"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(out["major"], "v2")

    def test_a_merge_after_a_release_releases_nothing(self):
        for tags in ({"v1.0.0": "old", "v1": "old"}, {"v0.9.0": "old", "v1.0.0": "old", "v1": "old"}):
            with self.subTest(tags):
                result, out = self.run_step("## v1.0.0\n\n- the first\n", tags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(out, {"release": "false"})

    def test_a_version_already_on_this_commit_releases_nothing(self):
        result, out = self.run_step("## v1.0.0\n\n- the first\n", {"v1.0.0": "head", "v1": "head"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(out, {"release": "false"})

    def test_no_file_of_the_checkout_is_run(self):
        # Python looks for a module in the current folder first, unless told not to (-I).
        planted = {f"{name}.py": "print('PLANTED')\nraise SystemExit(0)\n" for name in ("os", "re", "subprocess", "sys")}
        result, out = self.run_step("## v1.0.0\n\n- the first\n", planted=planted)
        self.assertNotIn("PLANTED", result.stdout)
        self.assertEqual(out.get("version"), "v1.0.0", result.stdout + result.stderr)

    def test_a_run_that_stopped_before_the_major_tag_moved_is_finished(self):
        # On the release's own commit, or after a later merge: the major tag goes to the version's commit either way.
        for tags, commit in (({"v1.0.0": "head"}, "head"), ({"v1.0.0": "head", "v1": "old"}, "head"),
                             ({"v1.0.0": "old"}, "old"), ({"v1.0.0": "old", "v1": "side"}, "old")):
            with self.subTest(tags):
                result, out = self.run_step("## v1.0.0\n\n- the first\n", tags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(out, {"release": "true", "version": "v1.0.0", "major": "v1",
                                       "commit": self.commits[commit]})
                self.assertEqual(result.notes, "- the first\n")  # type: ignore[attr-defined]

    def test_an_older_version_never_takes_the_major_tag_back(self):
        result, _ = self.run_step("## v1.0.0\n\n- the first\n", {"v1.0.0": "head", "v1.1.0": "old", "v1": "old"})
        self.assert_refused(result, "is not above v1.1.0")

    def test_refusals(self):
        cases = [
            ("an exact tag never moves", "## v1.0.0\n\n- again\n", {"v1.0.0": "side"}),
            ("is not above v2.0.0", "## v1.0.1\n\n- a fix\n", {"v1.0.0": "old", "v1": "old", "v2.0.0": "old", "v2": "old"}),
            ("is not above v1.2.0", "## v1.1.9\n\n- older\n", {"v1.2.0": "old"}),
            ("is not above v1.1.0", "## v1.0.5\n\n- a back-port\n", {"v1.1.0": "old", "v1.0.0": "old"}),
            ("a release is v<major>.<minor>.<patch>", "## 1.0.0\n\n- no v\n", {}),
            ("a release is v<major>.<minor>.<patch>", "## v1.0\n\n- short\n", {}),
            ("section is empty", "## v1.0.0\n\n## v0.9.0\n\n- x\n", {}),
            ("has no ## heading", "# Release notes\n", {}),
        ]
        for words, changelog, tags in cases:
            with self.subTest(words=words, changelog=changelog):
                result, _ = self.run_step(changelog, tags)
                self.assert_refused(result, words)


class MainHeadStepTest(unittest.TestCase):
    """The first step: the commit is the head of the branch main, by its full name."""

    def run_step(self, at: str, *refs: str) -> subprocess.CompletedProcess:
        """at: 'head' or 'side', the commit ci passed on. refs: more refs on origin, all on the side commit."""
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            origin, work = tmp / "origin.git", tmp / "work"
            git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
            git(tmp, "clone", "-q", str(origin), str(work))
            git(work, "commit", "-q", "--allow-empty", "-m", "head")
            head = git(work, "rev-parse", "HEAD")
            side = git(work, "commit-tree", "-m", "side", "HEAD^{tree}")
            git(work, "push", "-q", "origin", "main", *(f"{side}:{ref}" for ref in refs))
            env = {"PATH": os.environ["PATH"], "HOME": name, "REPO_URL": str(origin), "SHA": {"head": head, "side": side}[at]}
            return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", load()["jobs"]["release"]["steps"][0]["run"]],
                                  cwd=tmp, env=env, text=True, capture_output=True)

    OTHERS = ("refs/tags/main", "refs/tags/origin/main", "refs/heads/origin/main", "refs/heads/refs/heads/main",
              "refs/tags/refs/heads/main", "refs/a/refs/heads/main")

    def test_mains_head_read_by_its_full_name_passes(self):
        self.assertEqual(self.run_step("head").returncode, 0)
        self.assertEqual(self.run_step("head", *self.OTHERS).returncode, 0)

    def test_mains_head_is_read_by_its_full_name(self):
        for refs in ((), self.OTHERS, *((ref,) for ref in self.OTHERS)):
            with self.subTest(refs):
                result = self.run_step("side", *refs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::", result.stdout)

    def test_no_answer_is_no_head(self):
        script = load()["jobs"]["release"]["steps"][0]["run"]
        for sha in ("", "abc"):
            result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], text=True, capture_output=True,
                                    env={"PATH": os.environ["PATH"], "REPO_URL": "/nowhere", "SHA": sha})
            self.assertNotEqual(result.returncode, 0)


class ReleaseStepTest(unittest.TestCase):
    """The step that makes the release and moves the major tag, against a gh that keeps its tags in a folder."""

    GH = '''#!/bin/bash
args="$*"
case "$args" in
  "api repos/o/r/git/matching-refs/tags/"*)
    name="${2##*/}"; for f in "$TAGS/$name"*; do [[ -e "$f" ]] && jq -n --arg r "refs/tags/${f##*/}" --arg s "$(cat "$f")" \'{ref:$r,object:{sha:$s}}\'; done | jq -s . | jq -r "$4"; exit ;;
  "release view "*) [[ -e "$TAGS/../draft" ]]; exit ;;
esac
echo "$args" >> "$CALLS"
if [[ "$args" == "release create "* && ! -e "$TAGS/../broken" ]]; then echo abc > "$TAGS/$3"; fi
'''

    def run_step(self, tags: dict[str, str] | None = None, *there: str) -> tuple[int, list[str], str]:
        """tags: what GitHub has. there: 'draft', a draft release named as the version, or 'broken', a release that
        makes no tag. Returns the exit code, the calls that change something, and what the step printed."""
        script = next(s["run"] for s in load()["jobs"]["release"]["steps"] if "gh release create" in s.get("run", ""))
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            (tmp / "tags").mkdir()
            for tag, sha in (tags or {}).items():
                (tmp / "tags" / tag).write_text(sha)
            for f in ("calls", *there):
                (tmp / f).touch()
            (tmp / "gh").write_text(self.GH)
            (tmp / "gh").chmod(0o755)
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"), "TAGS": str(tmp / "tags"),
                   "GH_TOKEN": "none", "REPO": "o/r", "COMMIT": "abc", "VERSION": "v1.0.0", "MAJOR": "v1",
                   "RUNNER_TEMP": "/notes", "GITHUB_STEP_SUMMARY": str(tmp / "summary")}
            result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], env=env, text=True, capture_output=True)
            return result.returncode, (tmp / "calls").read_text().splitlines(), result.stdout + result.stderr

    CREATE = "release create v1.0.0 --repo o/r --target abc --title v1.0.0 --notes-file /notes/notes.md"
    ADD = "api -X POST repos/o/r/git/refs -f ref=refs/tags/v1 -f sha=abc --silent"
    MOVE = "api -X PATCH repos/o/r/git/refs/tags/v1 -f sha=abc -F force=true --silent"

    def test_the_first_release_makes_both_tags(self):
        self.assertEqual(self.run_step()[:2], (0, [self.CREATE, self.ADD]))

    def test_a_later_release_moves_the_major_tag(self):
        self.assertEqual(self.run_step({"v1": "old", "v0.9.0": "old"})[:2], (0, [self.CREATE, self.MOVE]))

    def test_a_release_already_made_is_not_made_again(self):
        self.assertEqual(self.run_step({"v1.0.0": "abc"})[:2], (0, [self.ADD]))

    def test_another_tag_that_starts_the_same_is_not_it(self):
        self.assertEqual(self.run_step({"v1.0.0-x": "abc", "v10": "old"})[:2], (0, [self.CREATE, self.ADD]))

    def test_the_major_tag_moves_only_when_the_versions_tag_is_read_back(self):
        for tags, there, calls, words in (({"v1": "old"}, ("draft",), [], "a draft release named v1.0.0"),
                                          ({"v1": "old"}, ("broken",), [self.CREATE], "isn't on"),
                                          ({"v1.0.0": "other", "v1": "old"}, (), [], "isn't on")):
            with self.subTest(words=words, there=there):
                code, made, said = self.run_step(tags, *there)
                self.assertNotEqual(code, 0)
                self.assertEqual(made, calls, said)
                self.assertIn(words, said)


class ShapeTest(unittest.TestCase):
    """The rules the file's header promises."""

    def test_it_runs_only_after_ci_passes_on_a_push_to_main(self):
        wf = load()
        on = wf[True] if True in wf else wf["on"]  # PyYAML reads `on:` as True
        self.assertEqual(on, {"workflow_run": {"workflows": ["ci"], "types": ["completed"], "branches": ["main"]}})
        condition = " ".join(wf["jobs"]["release"]["if"].split())
        for part in ("github.event.workflow_run.conclusion == 'success'", "github.event.workflow_run.event == 'push'",
                     "github.event.workflow_run.head_branch == 'main'"):
            self.assertIn(part, condition)

    def test_only_the_release_environment_holds_the_app_key(self):
        wf = load()
        self.assertEqual(wf["permissions"], {})
        job = wf["jobs"]["release"]
        self.assertEqual(job["environment"], "release")
        self.assertEqual(job["permissions"], {"contents": "read"})
        app = step("app")
        self.assertEqual(app["with"]["app-id"], "${{ secrets.RELEASE_APP_ID }}")
        self.assertEqual(app["with"]["private-key"], "${{ secrets.RELEASE_APP_PRIVATE_KEY }}")
        self.assertEqual(app["if"], "steps.version.outputs.release == 'true'")
        perms = {k: v for k, v in app["with"].items() if k.startswith("permission-")}
        self.assertEqual(perms, {"permission-contents": "write", "permission-workflows": "write"})

    def test_the_commit_is_checked_before_any_of_its_files_is_here(self):
        steps = load()["jobs"]["release"]["steps"]
        self.assertEqual(steps[0]["env"]["SHA"], "${{ github.event.workflow_run.head_sha }}")
        self.assertNotIn("uses", steps[0])
        self.assertEqual(steps[1]["with"]["ref"], "${{ github.event.workflow_run.head_sha }}")

    def test_python_never_looks_in_the_checkout(self):
        for s in load()["jobs"]["release"]["steps"]:
            for call in re.findall(r"python3?\b.*", s.get("run", "")):
                with self.subTest(step=s.get("name")):
                    self.assertTrue(call.startswith("python3 -I "), call)

    def test_no_run_script_holds_an_expression(self):
        for s in load()["jobs"]["release"]["steps"]:
            with self.subTest(s.get("name")):
                self.assertNotIn("${{", s.get("run", ""))


if __name__ == "__main__":
    unittest.main()
