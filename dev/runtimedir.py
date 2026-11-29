"""Refuse to run a suite against a runtime directory someone actually uses.

The bug this guards against: every suite here sets `DB_MCP_RUNTIME` to its own
temporary directory, but a few things read the ambient value instead — most
importantly `bundle_cli.test.py`, which looks for the plugin's virtual
environment under it. Running `DB_MCP_RUNTIME=~/.dsh/db-mcp npm test` by hand
therefore let the suites write into the registry a person is really using. It
happened once (an allow-write run against the real directory), which is why this
check exists rather than a comment asking people to be careful.

A directory is accepted when it is either

* inside the system temporary directory, which is where the suites put their
  own; or
* inside the checkout, which is what the CI workflows use
  (`${{ github.workspace }}/.ci-runtime`) precisely so a build cannot reach
  outside its own workspace.

Everything else is refused, and the default `~/.dsh/db-mcp` is the case that
matters. The message names the three ways out rather than just failing.

Usage, at import time so a refusal stops the suite before any test runs:

    import runtimedir
    runtimedir.require_test_runtime(__file__)
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent


def _resolve(path: Path) -> Path:
    """The real path, so a short 8.3 name and a symlink compare equal."""
    try:
        return path.resolve()
    except OSError:  # a path we cannot resolve is compared as written
        return Path(os.path.abspath(str(path)))


def _inside(child: Path, parent: Path) -> bool:
    child = _resolve(child)
    parent = _resolve(parent)
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


def default_runtime() -> Path:
    """The directory the plugin uses when nobody sets anything."""
    home = os.environ.get("DSH_HOME") or os.path.join(os.path.expanduser("~"), ".dsh")
    return Path(home) / "db-mcp"


def ambient_runtime() -> Path | None:
    raw = (os.environ.get("DB_MCP_RUNTIME") or "").strip()
    return Path(raw) if raw else None


def is_safe(path: Path) -> bool:
    return _inside(path, Path(tempfile.gettempdir())) or _inside(path, PACKAGE)


def require_test_runtime(origin: str | None = None) -> Path | None:
    """Fail loudly when the ambient runtime directory is somebody's real one.

    Returns the accepted directory, or `None` when the variable was unset (the
    suites that need one create their own in that case).
    """
    runtime = ambient_runtime()
    if runtime is None:
        return None
    if is_safe(runtime):
        return runtime
    where = str(_resolve(runtime))
    label = os.path.basename(origin) if origin else "this suite"
    lines = [
        f"{label}: refusing to run against the runtime directory {where}",
        "  That directory is neither a temporary directory nor inside the checkout,",
        "  so the suites could write into a registry someone is really using.",
        "  Pick one of:",
        "    unset DB_MCP_RUNTIME                     (each suite makes its own)",
        "    DB_MCP_RUNTIME=<a directory under %TEMP%>",
        f"    DB_MCP_RUNTIME={PACKAGE / '.ci-runtime'}   (inside the checkout)",
    ]
    default = _resolve(default_runtime())
    if where.lower() == str(default).lower():
        lines.append("  This is the plugin's own runtime directory, the one the panel uses.")
    sys.stderr.write("\n".join(lines) + "\n")
    raise SystemExit(2)
