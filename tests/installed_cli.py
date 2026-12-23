"""Build and exercise the installed console script, separately from source tests."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]


def isolated_env():
    # A caller's repository, import path or pip destination must not leak in.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("GIT_", "PYTHON", "PIP_"))
           and k not in ("VIRTUAL_ENV", "__PYVENV_LAUNCHER__")}
    for key in ("PIP_CACHE_DIR", "PIP_NO_INDEX", "PIP_FIND_LINKS", "PIP_INDEX_URL"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               PYTHONNOUSERSITE="1", PYTHONIOENCODING="utf-8",
               PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1")
    return env


def build_and_install(tmp, env):
    # Use current tracked files, excluding stale build/lib, egg-info and local venvs.
    source = tmp / "source"
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=PROJECT, env=env)
    for name in files.rstrip(b"\0").split(b"\0"):
        relative = Path(os.fsdecode(name))
        (source / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT / relative, source / relative)

    venv = tmp / "venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", venv], cwd=tmp, env=env, check=True)
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    relay = scripts / ("relay.exe" if os.name == "nt" else "relay")
    pip = [python, "-I", "-m", "pip"]
    wheels = tmp / "wheels"
    subprocess.run([*pip, "wheel", "--no-deps", "--wheel-dir", wheels, source],
                   cwd=tmp, env=env, check=True)
    wheel, = wheels.glob("*.whl")
    subprocess.run([*pip, "install", "--no-index", wheel], cwd=tmp, env=env, check=True)
    return python, relay


class InstalledCliTests(unittest.TestCase):
    def test_installed_handoff(self):
        with tempfile.TemporaryDirectory(prefix="relay install ") as folder:
            tmp = Path(folder).resolve()
            self.assertFalse(tmp.is_relative_to(PROJECT), "Choose a temporary directory outside the checkout")
            env = isolated_env()
            python, relay = build_and_install(tmp, env)
            self.assertTrue(relay.is_file(), f"Missing installed console script: {relay}")

            repo = tmp / "consumer repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "-c", "user.name=Relay Test", "-c", "user.email=test@example.invalid",
                            "commit", "--allow-empty", "-qm", "initial"], cwd=repo, env=env, check=True)
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=env).decode().strip()
            goal, action = "修复 cache", "run tests"
            subprocess.run([relay, "save", "--goal", goal, "--next", action], cwd=repo, env=env, check=True)
            resume = [relay, "resume", "--json"]
            data = json.loads(subprocess.check_output(resume, cwd=repo, env=env))
            self.assertEqual(data["self_reported"]["goal"], goal)
            self.assertEqual(data["self_reported"]["next_action"], action)
            self.assertEqual(data["git"]["head"], head)

            # Leave the real launcher in place. A source checkout or another
            # installation must not rescue a wheel missing its Python package.
            locate = ("from importlib.metadata import distribution; "
                      "print(distribution('agent-relay-local').locate_file('relay'))")
            package = Path(subprocess.check_output([python, "-I", "-X", "utf8", "-c", locate],
                                                   cwd=repo, env=env).decode().strip()).resolve()
            self.assertTrue(package.is_relative_to(tmp / "venv"), package)
            package.rename(tmp / "removed")
            broken = subprocess.run(resume, cwd=repo, env=env, capture_output=True)
            self.assertNotEqual(broken.returncode, 0)
            self.assertIn(b"ModuleNotFoundError: No module named 'relay'", broken.stderr)


if __name__ == "__main__":
    unittest.main()
