"""Offline wheel and interpreter check. Run with python -I -B tests/installed_unittest.py -v."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv


PROJECT = Path(__file__).resolve().parents[1]
CASE = """
import os, sys, unittest
from pathlib import Path

class Identity(unittest.TestCase):
    def test_identity(self):
        with Path(os.environ["COUNTER"]).open("ab") as counter:
            counter.write(b"x")
        self.assertNotIn("_RELAY_UNITTEST_REPORT", os.environ)
        self.assertEqual(Path.cwd(), Path(os.environ["EXPECTED_CWD"]))
        if os.getenv("BASE_ONLY"):
            self.assertEqual(sys.prefix, sys.base_prefix, "wrong interpreter would pass")
        else:
            self.assertEqual(Path(sys.executable), Path(os.environ["TARGET"]))
            self.assertEqual(Path(sys.prefix), Path(os.environ["VENV"]))
"""


class InstalledUnittestTests(unittest.TestCase):
    def test_explicit_target_from_external_project_and_subdirectory(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        source, target, repo = root / "src", root / "test env", root / "outside"
        pkg = repo / "sub project"
        pkg.mkdir(parents=True)
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
        for key in ("PYTHONPATH", "PYTHONHOME", "BASE_ONLY"):
            env.pop(key, None)

        def run(*args, code=0):
            p = subprocess.run(args, cwd=pkg, env=env, encoding="utf-8", capture_output=True, timeout=90)
            self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
            return p

        # Keep the build and installation outside both the checkout and the tested repo.
        shutil.copytree(PROJECT / "relay", source / "relay", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("pyproject.toml", "LICENSE"):
            shutil.copyfile(PROJECT / name, source / name)
        pip = [sys.executable, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir"]
        run(*pip, "wheel", "--no-index", "--no-deps", "--no-build-isolation", "-w", root, source)
        wheel, = root.glob("*.whl")
        venv.EnvBuilder(with_pip=False).create(target)
        scripts = target / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        relay = scripts / ("relay.exe" if os.name == "nt" else "relay")
        run(*pip, "--python", python, "install", "--no-index", "--no-deps", "--no-compile", wheel)
        counter = root / "runs"
        reports = root / "reports"
        reports.mkdir()
        env.update(PATH=str(scripts) + os.pathsep + env["PATH"], TARGET=str(python),
                   VENV=str(target), COUNTER=str(counter), TEMP=str(reports), TMP=str(reports), TMPDIR=str(reports))
        run("git", "init", "-q", repo)
        run("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "initial")
        for folder in (repo, pkg):
            (folder / "test_identity.py").write_text(CASE, encoding="utf-8")
        run(relay, "save", "--goal", "identity", "--next", "check")
        args = ["-B", "-m", "relay.unittest_runner", "discover"]
        for cwd, extra in ((repo, []), (pkg, ["--here"])):
            env["EXPECTED_CWD"] = str(cwd)
            self.assertIn("绝对路径", run(relay, "record", *extra, "--", "python", *args, code=2).stderr)
            run(relay, "record", *extra, "--", python, *args)
        rows = json.loads(run(relay, "checks", "--json").stdout)["latest_checks"]
        self.assertEqual([r["cwd"] for r in rows], ["sub project", "."])
        for row in rows:
            self.assertEqual(row["command"], [str(python), *args])
            self.assertEqual(row["unittest"]["status"], "passed")
            self.assertTrue(row["current"])
        self.assertEqual(counter.read_bytes(), b"xx")

        # Let even the base interpreter import Relay. The same test would succeed
        # there, but must fail in the chosen venv. An ambiguous request must not run.
        shutil.copytree(source / "relay", pkg / "relay")
        env["BASE_ONLY"] = "1"
        run(sys._base_executable, *args)
        run(relay, "record", "--here", "--", "python", *args, code=2)
        failed = run(relay, "record", "--here", "--", python, *args, code=1)
        self.assertIn("wrong interpreter would pass", failed.stderr)
        row = json.loads(run(relay, "checks", "--json").stdout)["latest_checks"][0]
        self.assertEqual((row["exit_code"], row["unittest"]["status"]), (1, "failed"))
        self.assertEqual(counter.read_bytes(), b"xxxx")
        self.assertEqual(list(reports.iterdir()), [])
        self.assertNotIn(b"wrong interpreter would pass", (repo / ".agent-relay/checkpoint.json").read_bytes())


if __name__ == "__main__":
    unittest.main()
