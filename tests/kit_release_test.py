"""Runs kit-release.yml's own step scripts, from the fetch to the publish, against a package store that lives only here.

pip, npm and twine are the real ones. Stand-ins: `aws` (it gives a token and the store's addresses), the store itself (it
asks for that token, and refuses other bytes under a file it has, as Keylark's does), the platform's packages (a small
kit command that tests nothing and writes the five files) and the package check. Run, with twine from
kit-release/publish.lock on PATH: python3 tests/kit_release_test.py (needs PyYAML and npm).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import threading
import unittest
import zipfile
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import yaml

from steps_test import ROOT, run_bash, step_script

WORKFLOW = ROOT / ".github" / "workflows" / "kit-release.yml"
TOKEN = "stand-in-token-0123456789"  # gitleaks:allow
PLATFORM, VERSION = "2027.304.0", "2027.305.0"
KIT_FILES = [f"keylark-kit-example-{VERSION}.tgz", f"keylark_kit_example-{VERSION}-py3-none-any.whl",
             f"keylark_kit_example_testing-{VERSION}-py3-none-any.whl"]

# The platform's kit command, as far as this workflow can see it: its options, its exit codes and the five files.
KIT_RUNNER = '''
import argparse, hashlib, io, json, os, pathlib, sys, tarfile, zipfile
p = argparse.ArgumentParser()
for name in ("kit", "repo", "platform", "out", "release"):
    p.add_argument("--" + name, required=True)
a = p.parse_args()
assert len(list(pathlib.Path(a.platform).iterdir())) == 3 and os.environ["TEST_PG_URL"] and os.environ["TEST_REDIS_PORT"]
code = int((pathlib.Path(a.repo) / "exit").read_text())
if code:
    sys.exit(code)
y, m, d, *n = a.release[1:].split(".")
v = f"{int(y)}.{int(m) * 100 + int(d)}.{int(n[0]) if n else 0}"
out, files = pathlib.Path(a.out), {}
def wheel(name):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        info = f"{name}-{v}.dist-info"
        for path, text in ((f"{info}/METADATA", f"Metadata-Version: 2.1\\nName: {name.replace('_', '-')}\\nVersion: {v}\\n"),
                           (f"{info}/WHEEL", "Wheel-Version: 1.0\\nGenerator: x\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"),
                           (f"{info}/RECORD", "")):
            z.writestr(zipfile.ZipInfo(path), text)
    files[f"{name}-{v}-py3-none-any.whl"] = data.getvalue()
wheel(f"keylark_kit_{a.kit}"); wheel(f"keylark_kit_{a.kit}_testing")
data = io.BytesIO()
with tarfile.open(fileobj=data, mode="w") as t:
    text = json.dumps({"name": f"@keylark/kit-{a.kit}", "version": v}).encode()
    info = tarfile.TarInfo("package/package.json"); info.size = len(text); t.addfile(info, io.BytesIO(text))
import gzip
files[f"keylark-kit-{a.kit}-{v}.tgz"] = gzip.compress(data.getvalue(), mtime=0)
sums = {name: hashlib.sha256(b).hexdigest() for name, b in files.items()}
files["SHA256SUMS"] = "".join(f"{s}  {n}\\n" for n, s in sorted(sums.items())).encode()
files["pin.json"] = json.dumps({"kit": a.kit, "entry": {"kind": "industry", "requires": [], "flags": {}, "package": {"version": v, "sha256": sorted(sums.values())}}}).encode()
for name, b in files.items():
    (out / name).write_bytes(b)
'''
CHECK = '#!/usr/bin/env bash\necho "read: $*"; ls "${@: -1}"\n'


def wheel(name: str, version: str, files: dict[str, str]) -> tuple[str, bytes]:
    data, info = io.BytesIO(), f"{name}-{version}.dist-info"
    files = files | {f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {version}\n",
                     f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: x\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
                     f"{info}/RECORD": ""}
    with zipfile.ZipFile(data, "w") as z:
        for path, text in files.items():
            z.writestr(path, text)
    return f"{name}-{version}-py3-none-any.whl", data.getvalue()


def npm_package(name: str, version: str) -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as t:
        text = json.dumps({"name": name, "version": version}).encode()
        entry = tarfile.TarInfo("package/package.json")
        entry.size = len(text)
        t.addfile(entry, io.BytesIO(text))
    return data.getvalue()


class Store(ThreadingHTTPServer):
    """One package store: pypi and npm addresses for each area, a token asked for on every call, nothing overwritten."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.wheels: dict[tuple[str, str], bytes] = {}
        self.npm: dict[tuple[str, str, str], bytes] = {}
        self.calls: list[str] = []
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server: Store

    def log_message(self, *args: object) -> None:
        pass

    def answer(self, code: int, body: bytes = b"{}", kind: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def signed_in(self) -> bool:
        said = self.headers.get("Authorization", "")
        ok = said in (f"Bearer {TOKEN}", "Basic " + base64.b64encode(f"aws:{TOKEN}".encode()).decode())
        self.server.calls.append(f"{self.command} {unquote(self.path)}")
        if not ok:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="store"')
            self.send_header("Content-Length", "0")
            self.end_headers()
        return ok

    def do_GET(self) -> None:
        if not self.signed_in():
            return
        _, kind, area, rest = unquote(self.path).split("/", 3)
        if kind == "pypi" and rest.startswith("simple/"):
            name = rest.split("/")[1].replace("-", "_")
            links = "".join(f'<a href="/pypi/{area}/files/{f}">{f}</a>' for a, f in self.server.wheels if a == area and f.split("-")[0] == name)
            self.answer(200 if links else 404, links.encode(), "text/html")
        elif kind == "pypi":
            self.answer(200, self.server.wheels[area, rest.split("/")[1]], "application/octet-stream")
        elif rest.startswith("files/"):
            _, name, version = rest.rsplit("/", 2)[0], *rest.removeprefix("files/").rsplit("/", 1)
            self.answer(200, self.server.npm[area, name, version], "application/octet-stream")
        else:
            versions = {v: d for (a, n, v), d in self.server.npm.items() if (a, n) == (area, rest)}
            self.answer(200 if versions else 404, json.dumps({"name": rest, "dist-tags": {"latest": max(versions, default="")}, "versions": {
                v: {"name": rest, "version": v, "dist": {"tarball": f"{self.server.url}/npm/{area}/files/{rest}/{v}",
                                                         "shasum": hashlib.sha1(d).hexdigest()}} for v, d in versions.items()}}).encode())

    def do_POST(self) -> None:  # twine
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not self.signed_in():
            return
        area = self.path.split("/")[2]
        form = BytesParser().parsebytes(b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        for part in form.get_payload():
            name = part.get_filename()
            if name:
                data = part.get_payload(decode=True)
                if self.server.wheels.setdefault((area, name), data) != data:
                    self.answer(409)
                    return
        self.answer(200)

    def do_PUT(self) -> None:  # npm
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.signed_in():
            return
        area = self.path.split("/")[2]
        ((version, _),) = body["versions"].items()
        ((_, held),) = body["_attachments"].items()
        key = (area, body["name"], version)
        if key in self.server.npm:
            self.answer(409, b'{"error": "conflict"}')
            return
        self.server.npm[key] = base64.b64decode(held["data"])
        self.answer(200)


def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


class KitRelease(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name).resolve()
        self.repo = self.t / "repo"
        self.temp = self.t / "runner"
        for folder in (self.repo, self.temp, self.t / "bin", self.t / "home"):
            folder.mkdir()
        (self.repo / "exit").write_text("0")
        self.store = Store()
        self.addCleanup(self.store.server_close)
        self.addCleanup(self.store.shutdown)
        aws = self.t / "bin" / "aws"
        aws.write_text('#!/usr/bin/env bash\necho "$*" >> "$AWS_LOG"\ncase "$2" in\n  get-authorization-token) echo "$STORE_TOKEN" ;;\n'
                       '  *) while [[ $# -gt 0 ]]; do case "$1" in --repository) r=$2 ;; --format) f=$2 ;; esac; shift; done; echo "$STORE_URL/$f/$r/" ;;\nesac\n')
        aws.chmod(0o755)
        self.env = {
            "PATH": f"{self.t / 'bin'}:{os.environ['PATH']}", "HOME": str(self.t / "home"), "RUNNER_TEMP": str(self.temp),
            "GITHUB_OUTPUT": str(self.t / "output"), "GITHUB_ENV": str(self.t / "env"), "GITHUB_STEP_SUMMARY": str(self.t / "summary"),
            "GITHUB_WORKSPACE": str(self.repo), "GITHUB_SHA": "0" * 40, "AWS_LOG": str(self.t / "aws.log"), "STORE_TOKEN": TOKEN,
            "STORE_URL": self.store.url, "ACCOUNT": "123456789012", "REGION": "us-east-1", "KIT": "example",
        }
        core = wheel("keylark_core", PLATFORM, {"keylark_core/x.py": ""})
        testing = wheel("keylark_core_testing", PLATFORM, {"keylark_testing/__init__.py": "", "keylark_testing/kit_runner.py": KIT_RUNNER})
        screens = npm_package("@keylark/core", PLATFORM)
        for name, data in (core, testing, *(wheel("keylark_release_check", v, {"keylark_release_check/check-packages.sh": CHECK})
                                            for v in ("2027.302.0", "2027.1101.0", "2027.304.0"))):
            self.store.wheels["core", name] = data
        self.store.npm["core", "@keylark/core", PLATFORM] = screens
        self.hashes = {n: hashlib.sha256(d).hexdigest() for n, d in (("core", core[1]), ("testing", testing[1]), ("screens", screens))}

    def step(self, step_id: str, job: str, **extra: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        (self.t / "output").write_text("")
        result = run_bash(step_script(step_id, job, WORKFLOW), self.env | extra, self.repo)
        text = (self.t / "output").read_text()
        out = dict(line.split("=", 1) for line in text.splitlines() if re.match(r"[a-z0-9-]+=", line))
        if held := re.search(r"sums<<END_OF_SUMS\n(.*)END_OF_SUMS\n", text, re.S):
            out["sums"] = held[1].rstrip("\n")
        return result, out

    def good(self, step_id: str, job: str, **extra: str) -> dict[str, str]:
        result, out = self.step(step_id, job, **extra)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return out

    def refused(self, words: str, step_id: str, job: str, **extra: str) -> str:
        result, _ = self.step(step_id, job, **extra)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(words, result.stdout)
        return result.stdout + result.stderr

    # --- the inputs, the name and the pin

    def test_only_a_push_to_main_or_a_hand_start_there_publishes(self) -> None:
        given = {"AWS_ACCOUNT": "123456789012", "STORE_REGION": "us-east-1"}
        for ref, event, publish in (("refs/heads/main", "push", "true"), ("refs/heads/main", "workflow_dispatch", "true"),
                                    ("refs/heads/main", "schedule", "false"), ("refs/heads/x", "push", "false"),
                                    ("refs/pull/3/merge", "pull_request", "false")):
            with self.subTest(ref=ref, event=event):
                self.assertEqual(self.good("inputs", "fetch", GITHUB_REF=ref, GITHUB_EVENT_NAME=event, **given)["publish"], publish)
        for wrong in ({"KIT": "core"}, {"KIT": "release"}, {"KIT": "a-b"}, {"KIT": "Example"}, {"KIT": ""}, {"AWS_ACCOUNT": "1"}, {"STORE_REGION": "x/../y"}):
            with self.subTest(wrong=wrong):
                self.refused("::error::", "inputs", "fetch", **(given | {"GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "push"} | wrong))

    def commit(self, when: str, *args: str) -> None:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.t / "home"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when,
               "GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@example.com", "GIT_COMMITTER_NAME": "x", "GIT_COMMITTER_EMAIL": "x@example.com"}
        for command in (args,) if args else (("commit", "-q", "--allow-empty", "-m", "x"),):
            subprocess.run(["git", *command], cwd=self.repo, env=env, check=True, capture_output=True)

    def test_the_name_is_the_commits_utc_day_and_its_place_in_it(self) -> None:
        self.commit("", "init", "-q", "-b", "main")
        for when, want in (("2027-03-04T23:30:00-05:00", ("v2027.03.05", "2027.305.0")),  # the 5th in UTC
                           ("2027-03-05T09:00:00Z", ("v2027.03.05.2", "2027.305.2")), ("2027-03-05T09:00:00Z", ("v2027.03.05.3", "2027.305.3")),
                           ("2027-11-20T09:00:00Z", ("v2027.11.20", "2027.1120.0"))):
            self.commit(when)
            for _ in range(2):  # a second run for the commit
                out = self.good("name", "fetch")
                self.assertEqual((out["release"], out["version"]), want)
        # Commits that came in with a merge are not releases of their own.
        self.commit("", "switch", "-q", "-c", "side")
        self.commit("2027-11-21T08:00:00Z")
        self.commit("2027-11-21T08:10:00Z")
        self.commit("", "switch", "-q", "main")
        self.commit("2027-11-21T09:00:00Z", "merge", "-q", "--no-ff", "-m", "x", "side")
        self.assertEqual(self.good("name", "fetch")["release"], "v2027.11.21")
        self.commit("2027-11-20T10:00:00Z")
        self.refused("older than one that is out", "name", "fetch")

    def pin(self, **change: object) -> None:
        (self.repo / "platform.json").write_text(json.dumps({"release": "v2027.03.04", "version": PLATFORM, "sha256": self.hashes, "later": 1} | change))

    def test_platform_json_is_held_to_its_form(self) -> None:
        self.refused("has no platform.json", "platform", "fetch")
        self.pin()
        self.assertEqual(self.good("platform", "fetch"), {"version": PLATFORM} | self.hashes)
        for change in ({"release": "v2027.3.4"}, {"release": "v2027.02.30", "version": "2027.230.0"}, {"release": "v2027.03.04.1"}, {"release": None},
                       {"version": "2027.304.1"}, {"version": "2027.304.0\nx=1"}, {"sha256": self.hashes | {"core": "0" * 63}}, {"sha256": None}):
            with self.subTest(change=change):
                self.pin(**change)
                self.refused("::error title=platform.json::", "platform", "fetch")

    # --- the store, from the fetch to the publish

    def fetch(self, **extra: str) -> dict[str, str]:
        return self.good("packages", "fetch", VERSION=PLATFORM, **{k.upper(): v for k, v in self.hashes.items()}, **extra)

    def build(self, code: int = 0) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        (self.repo / "exit").write_text(str(code))
        return self.step("build", "build", RELEASE="v2027.03.05", PLATFORM_VERSION=PLATFORM, TEST_PG_URL="x", TEST_REDIS_PORT="1")

    def test_a_kit_goes_from_the_fetch_to_the_store(self) -> None:
        (self.repo / ".npmrc").write_text("@keylark:registry=http://127.0.0.1:1/\n")  # the kit's own settings count for nothing
        got = self.fetch()
        self.assertEqual(sorted(p.name for p in (self.temp / "platform").iterdir()),
                         [f"keylark-core-{PLATFORM}.tgz", f"keylark_core-{PLATFORM}-py3-none-any.whl", f"keylark_core_testing-{PLATFORM}-py3-none-any.whl"])
        self.assertEqual(got["check-file"], "keylark_release_check-2027.1101.0-py3-none-any.whl")  # the newest, not the pinned release's
        self.assertFalse((self.temp / "fetch").exists())
        result, _ = self.build()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        sums = self.good("files", "check", VERSION=VERSION)["sums"]
        self.assertEqual([line.split()[1] for line in sums.splitlines()], KIT_FILES)
        read, _ = self.step("read", "check", CHECK_FILE=got["check-file"], CHECK_SHA256=got["check-sha256"])
        self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
        self.assertIn("read: --kit example --dir ", read.stdout)
        self.assertEqual(sorted(read.stdout.split("\n")[1:-1]), KIT_FILES)
        self.good("same", "publish", SUMS=sums)
        publish = {"RELEASE": "v2027.03.05", "VERSION": VERSION}
        result, _ = self.step("publish", "publish", **publish)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        files = {name: (self.temp / "packages" / name).read_bytes() for name in KIT_FILES}
        self.assertEqual({f: d for (a, f), d in self.store.wheels.items() if a == "kit-example"}, {n: files[n] for n in KIT_FILES[1:]})
        self.assertEqual(self.store.npm["kit-example", "@keylark/kit-example", VERSION], files[KIT_FILES[0]])
        # The token is in the one line that masks it, in no other output, no command line and no file.
        self.assertEqual([line for line in (result.stdout + result.stderr).splitlines() if TOKEN in line], [f"::add-mask::{TOKEN}"])
        self.assertFalse((self.temp / "publish").exists())
        # A second run: the store takes the same wheels again, and says it has the npm package.
        wheels = dict(self.store.wheels)
        self.refused("has these packages already", "publish", "publish", **publish)
        self.assertEqual(self.store.wheels, wheels)

    def test_other_bytes_under_a_version_the_store_has_stop_the_publish(self) -> None:
        self.fetch()
        self.build()
        self.store.wheels["kit-example", KIT_FILES[1]] = b"other"
        self.refused(f"{KIT_FILES[1]} was not published", "publish", "publish", RELEASE="v2027.03.05", VERSION=VERSION)
        self.assertNotIn(("kit-example", KIT_FILES[2]), self.store.wheels)
        self.assertFalse([key for key in self.store.npm if key[0] == "kit-example"])

    def test_a_platform_package_that_is_not_the_pinned_one_is_refused(self) -> None:
        for name in ("core", "testing", "screens"):
            with self.subTest(name=name):
                subprocess.run(["rm", "-rf", *map(str, self.temp.iterdir())], check=True)
                hashes = {k.upper(): v for k, v in (self.hashes | {name: "0" * 64}).items()}
                self.refused("its SHA-256 differs", "packages", "fetch", VERSION=PLATFORM, **hashes)

    def test_no_token_stops_the_fetch_before_any_call_to_the_store(self) -> None:
        self.refused("gave no token", "packages", "fetch", STORE_TOKEN="None", VERSION=PLATFORM, CORE="", TESTING="", SCREENS="")
        self.assertEqual(self.store.calls, [])

    def test_a_kit_whose_command_fails_goes_no_further(self) -> None:
        self.fetch()
        for code, words in ((1, "tests or its build failed"), (2, "could not start"), (3, "ended with 3")):
            with self.subTest(code=code):
                subprocess.run(["rm", "-rf", str(self.temp / "kit-runner"), str(self.temp / "packages")], check=True)
                result, _ = self.build(code)
                self.assertEqual(result.returncode, 1)
                self.assertIn(words, result.stdout)

    def test_only_the_five_files_as_they_say_they_are_pass(self) -> None:
        self.fetch()
        self.build()
        folder = self.temp / "packages"
        kept = {p.name: p.read_bytes() for p in folder.iterdir()}
        pin = json.loads(kept["pin.json"])

        def put(name: str, data: bytes | None) -> None:
            (folder / name).unlink(missing_ok=True)
            if data is not None:
                (folder / name).write_bytes(data)

        cases = [("exactly these files", "extra", b""), ("exactly these files", "SHA256SUMS", None), ("SHA256SUMS does not hold", KIT_FILES[1], b"changed"),
                 ("SHA256SUMS does not hold", "SHA256SUMS", b"\xff"), ("pin.json does not name", "pin.json", b"[]"),
                 ("pin.json does not name", "pin.json", json.dumps(pin | {"kit": "other"}).encode()),
                 ("pin.json does not name", "pin.json", kept["pin.json"].replace(VERSION.encode(), b"2027.305.2")),
                 ("pin.json does not name", "pin.json", re.sub(rb"[0-9a-f]{64}", b"0" * 64, kept["pin.json"], count=1))]
        for words, name, data in cases:
            with self.subTest(name=name, data=data):
                put(name, data)
                self.refused(words, "files", "check", VERSION=VERSION)
                put(name, kept.get(name))
        put(KIT_FILES[0], None)
        (folder / KIT_FILES[0]).symlink_to("pin.json")
        self.refused("not a plain file", "files", "check", VERSION=VERSION)

    def test_the_check_read_is_the_one_that_was_fetched(self) -> None:
        got = self.fetch()
        self.build()
        # One that works and finds nothing, whatever it reads.
        kind = {"keylark_release_check/check-packages.sh": "echo the other one ran\n"}
        (self.temp / "check" / got["check-file"]).write_bytes(wheel("keylark_release_check", "2027.1101.0", kind)[1])
        said = self.refused("not the one that was fetched", "read", "check", CHECK_FILE=got["check-file"], CHECK_SHA256=got["check-sha256"])
        self.assertNotIn("the other one ran", said)

    def test_the_publish_takes_only_the_files_the_check_read(self) -> None:
        self.fetch()
        self.build()
        sums = self.good("files", "check", VERSION=VERSION)["sums"]
        self.refused("named no three packages", "same", "publish", SUMS="")
        self.refused("named no three packages", "same", "publish", SUMS="\n".join(sums.splitlines()[:2]))
        (self.temp / "packages" / KIT_FILES[2]).write_bytes(b"changed")
        self.refused("not the one the check read", "same", "publish", SUMS=sums)


class WhoMayDoWhat(unittest.TestCase):
    def test_only_fetch_and_publish_may_sign_in_and_neither_runs_the_kits_code(self) -> None:
        jobs = workflow()["jobs"]
        self.assertEqual({name: job["permissions"] for name, job in jobs.items()}, {
            "fetch": {"contents": "read", "id-token": "write"}, "build": {"contents": "read"}, "check": {}, "publish": {"id-token": "write"}})
        self.assertNotIn("outputs", jobs["build"])  # nothing the kit's job says is taken as said
        for name in ("fetch", "check", "publish"):
            text = yaml.safe_dump(jobs[name])
            for word in ("kit_runner", "npm ci", "npm install", "npm run"):
                self.assertNotIn(word, text)
        self.assertNotIn("actions/checkout", yaml.safe_dump(jobs["publish"]) + yaml.safe_dump(jobs["check"]))
        self.assertEqual(jobs["publish"]["if"], "needs.fetch.outputs.publish == 'true'")
        self.assertEqual(jobs["publish"]["needs"], ["fetch", "check"])

    def test_every_value_reaches_a_script_through_env_and_every_action_is_pinned(self) -> None:
        for name, job in workflow()["jobs"].items():
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""), name)
                if "uses" in step:
                    self.assertRegex(step["uses"], r"@[0-9a-f]{40}$")
                if step.get("uses", "").startswith("actions/checkout@"):
                    self.assertIs(step["with"]["persist-credentials"], False)

    def test_the_tools_that_publish_come_from_hashes_only(self) -> None:
        lock = (ROOT / "kit-release" / "publish.lock").read_text()
        pins = re.findall(r"^[a-z0-9._-]+==\S+", lock, re.M)
        self.assertIn("twine", {p.split("==")[0] for p in pins})
        self.assertEqual(len(re.split(r"^[a-z0-9._-]+==", lock, flags=re.M)) - 1, len(pins))
        for block in re.split(r"^(?=[a-z0-9._-]+==)", lock, flags=re.M)[1:]:
            self.assertIn("--hash=sha256:", block)
        step = next(s for s in workflow()["jobs"]["publish"]["steps"] if "publish.lock" in s.get("run", ""))
        self.assertEqual(step["env"], {"WORKFLOW_REPOSITORY": "${{ job.workflow_repository }}", "WORKFLOW_SHA": "${{ job.workflow_sha }}"})


if __name__ == "__main__":
    unittest.main()
