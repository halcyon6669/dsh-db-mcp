"""Tests for `dev/runtimedir.py`, the guard that keeps a suite out of a real registry.

The rule is a whitelist, not a blacklist: a runtime directory is accepted only
when it sits under the system temporary directory or inside the checkout. A
blacklist would have to name every directory a person might use, and the one
that matters — `~/.dsh/db-mcp` — is not the only one.

The tests drive the guard the way the suites do, by setting `DB_MCP_RUNTIME`
in the environment and calling `require_test_runtime`, and they check the exit
code of a real subprocess for the refusal because that is what stops a suite
before it writes anything.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent

# Refuse a runtime directory someone actually uses, before any test runs.
# See dev/runtimedir.py for why this is a hard failure rather than a note.
import sys as _sys

_sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtimedir as _runtimedir  # noqa: E402  (path first, then the helper)

_runtimedir.require_test_runtime(__file__)

GUARD = PACKAGE / "dev" / "runtimedir.py"


def _guarded(body: str) -> str:
    """A script that imports the guard, then runs `body`."""
    return (
        "import sys\n"
        f"sys.path.insert(0, {str(GUARD.parent)!r})\n"
        "import runtimedir\n"
        "runtimedir.require_test_runtime('probe')\n"
        f"{body}\n"
    )


class Classification(unittest.TestCase):
    """Which directories count as somebody's real one."""

    def test_a_temporary_directory_is_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(_runtimedir.is_safe(Path(tmp)))

    def test_inside_the_checkout_is_safe(self):
        self.assertTrue(_runtimedir.is_safe(PACKAGE / ".ci-runtime"))

    def test_the_plugin_default_is_not_safe(self):
        self.assertFalse(_runtimedir.is_safe(_runtimedir.default_runtime()))

    def test_a_relatives_trick_is_not_safe(self):
        # `..` inside a temporary path must not smuggle a real directory in.
        with tempfile.TemporaryDirectory() as tmp:
            escape = Path(tmp) / ".." / ".." / "elsewhere"
            self.assertFalse(_runtimedir.is_safe(escape))

    def test_a_sibling_with_a_shared_prefix_is_not_inside(self):
        # `repo-other` must not count as inside `repo`: a string prefix test
        # would say yes, a path test has to say no. `-other` under the same
        # parent is outside the checkout.
        self.assertFalse(_runtimedir.is_safe(PACKAGE.parent / (PACKAGE.name + "-other")))


class Refusal(unittest.TestCase):
    """What a suite does when the ambient directory is a real one."""

    def _run(self, runtime: str | None, body: str = "print('reached the tests')"):
        env = dict(os.environ)
        env.pop("DB_MCP_RUNTIME", None)
        env["PYTHONIOENCODING"] = "utf-8"
        if runtime is not None:
            env["DB_MCP_RUNTIME"] = runtime
        return subprocess.run(
            [sys.executable, "-c", _guarded(body)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )

    def test_the_plugin_default_is_refused_before_the_tests_run(self):
        run = self._run(str(_runtimedir.default_runtime()))
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertNotIn("reached the tests", run.stdout)
        self.assertIn("refusing to run against the runtime directory", run.stderr)
        # The message has to say how to fix it, not just that it refused.
        self.assertIn("DB_MCP_RUNTIME", run.stderr)
        self.assertIn("unset DB_MCP_RUNTIME", run.stderr)

    def test_the_plugin_default_is_named_for_what_it_is(self):
        run = self._run(str(_runtimedir.default_runtime()))
        self.assertIn("the plugin's own runtime directory", run.stderr)

    def test_a_temporary_directory_proceeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self._run(tmp)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("reached the tests", run.stdout)

    def test_an_unset_variable_proceeds(self):
        run = self._run(None)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("reached the tests", run.stdout)

    def test_the_checkout_is_accepted(self):
        run = self._run(str(PACKAGE / ".ci-runtime"))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("reached the tests", run.stdout)

    def test_an_empty_value_counts_as_unset(self):
        run = self._run("")
        self.assertEqual(run.returncode, 0, run.stderr)


class EverySuiteIsGuarded(unittest.TestCase):
    """A suite added without the guard is the failure this whole file is about."""

    def test_each_suite_calls_the_guard(self):
        unguarded = []
        for path in sorted((PACKAGE / "dev").glob("*.test.py")):
            text = path.read_text(encoding="utf-8")
            if "require_test_runtime" not in text:
                unguarded.append(path.name)
        self.assertEqual(unguarded, [], f"suites without the runtime-dir guard: {unguarded}")

    def test_the_guard_runs_at_import_time_not_in_a_test(self):
        # A guard inside a unittest method would only fire once the module has
        # already been imported, which is after any module-level work. So the
        # call has to sit at column zero and above the first `class`.
        problems = []
        for path in sorted((PACKAGE / "dev").glob("*.test.py")):
            lines = path.read_text(encoding="utf-8").split("\n")
            call = next(
                (index for index, line in enumerate(lines) if line.startswith("_runtimedir.require_test_runtime(")),
                None,
            )
            first_class = next(
                (index for index, line in enumerate(lines) if line.startswith("class ")),
                len(lines),
            )
            if call is None:
                problems.append(f"{path.name}: no module-level guard call")
            elif call > first_class:
                problems.append(f"{path.name}: the guard call is below the first class")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
