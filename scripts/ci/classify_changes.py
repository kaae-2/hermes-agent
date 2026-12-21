#!/usr/bin/env python3
"""Classify a push or PR's changed files into CI work lanes.

Reads newline-separated changed paths (or a GitHub comparison with --compare)
on stdin and writes ``key=value``
booleans (one per lane) to ``$GITHUB_OUTPUT`` and stdout. The detect job in ci.yml
exposes them to the downstream checks.

Lanes:

* ``python``      — pytest / ruff / footguns.
* ``docker_meta`` — Dockerfiles etc.
* ``frontend``    — TS typecheck matrix + desktop build.
* ``site``        — Docusaurus + generated skill docs.
* ``scan``        — supply-chain scan (Python files, .pth, setup hooks).
* ``deps``        — pyproject.toml dependency bounds check.
* ``uv_lock``     — ``uv lock --check``. Re-resolves the whole graph against
  PyPI, so a diff that touches neither ``pyproject.toml`` nor ``uv.lock``
  must not run it.
* ``npm_lock``    — npm dependency summary and OSV lockfile scan.
* ``installer``   — PowerShell installer tests (Windows runner).
* ``mcp_catalog`` — bundled MCP catalog / installer review.
* ``ci_review``   — maintainer approval for sensitive configuration.
* ``caprover``    — build the dashboard using the deployed recipe.
* ``backport``    — exercise the readable-alerts patch in a v0.17 checkout.

Contract — *fail open, never closed*. We may run a lane we didn't need, but
must never skip one a change could break:

* Empty diffs and ``.github/`` changes run everything, except verified edits
  confined to non-executable issue and PR templates.
* ``python`` is a denylist: skipped only when *every* file is provably prose
  or a frontend-only package; an unrecognized path keeps it on.
* ``skills/`` (incl. ``SKILL.md``) is python-relevant — the skill-doc tests
  read that tree, so a doc-looking edit can still break Python.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

_FRONTEND = ("ui-tui/", "web/", "apps/", "tests-js/")  # TS typecheck-matrix packages
_ROOT_NPM = {"package.json", "package-lock.json"}  # shifts every package's tree
_JS_LINT = {".prettierrc", ".prettierignore", "eslint.config.shared.mjs"}
_DOCKER_META = ("docker/", ".hadolint.yaml", "Dockerfile", ".dockerignore", "captain-definition")
_OVERLAY = "deploy/overlay.json"
_CAPROVER = ("deploy/", "web/", "apps/shared/", "Dockerfile.caprover", ".dockerignore", "captain-definition")
_CAPROVER_FILES = _ROOT_NPM | {
    ".npmrc", "pnpm-lock.yaml", "pnpm-workspace.yaml", "pm/lock.json",
    "scripts/vitest-worker-slots.mjs",
    "scripts/build/web.mjs", "scripts/build/frontend-common.mjs", "scripts/build/freshness.mjs",
}
_BACKPORT = "backports/readable-alerts-v017/"
_SITE = ("website/", "skills/", "optional-skills/")  # docs site + skill pages
# Prose/frontend trees that can't touch Python. skills/ is excluded on purpose.
_PY_SKIP = ("docs/", "website/") + _FRONTEND

# Changes to executable CI and lint configuration require maintainer review.
_CI_REVIEW_FILES = {
    ".prettierrc",
    ".npmrc",
}
_CI_REVIEW_PATHS = (".github/workflows/", ".github/actions/")
_TEMPLATES = {
    ".github/ISSUE_TEMPLATE/bug_report.yml",
    ".github/ISSUE_TEMPLATE/config.yml",
    ".github/ISSUE_TEMPLATE/feature_request.yml",
    ".github/ISSUE_TEMPLATE/setup_help.yml",
    ".github/PULL_REQUEST_TEMPLATE.md",
}

# Supply-chain scan: files that can execute code at install/import time.
_SCAN_EXTS = (".py", ".pth")
_SCAN_FILES = {"setup.cfg", "pyproject.toml"}

# MCP catalog files that require explicit security review.
_MCP_CATALOG_PATHS = ("optional-mcps/",)
_MCP_CATALOG_FILES = {"hermes_cli/mcp_catalog.py"}

# Windows installer + its PowerShell tests. These only run on a Windows runner,
# so they get their own lane rather than riding along with ``python``.
_INSTALLER_PATHS = ("scripts/tests/",)
_INSTALLER_FILES = {
    "scripts/install.ps1",
    "scripts/install.cmd",
    "scripts/ci/test_install_ps1_path_migration.ps1",
}


def _is_docs(p: str) -> bool:
    if p.startswith(("skills/", "optional-skills/")):
        return False
    return p.endswith((".md", ".mdx")) or p.startswith("docs/") or p.startswith("LICENSE")


def _py_irrelevant(p: str) -> bool:
    return _is_docs(p) or p in _CAPROVER_FILES or p in _JS_LINT or p.startswith(_PY_SKIP + _DOCKER_META + (_BACKPORT, "deploy/"))


def _is_scan(p: str) -> bool:
    return p.endswith(_SCAN_EXTS) or p in _SCAN_FILES


def _is_mcp_catalog(p: str) -> bool:
    return p.startswith(_MCP_CATALOG_PATHS) or p in _MCP_CATALOG_FILES


def _is_installer(p: str) -> bool:
    return p.startswith(_INSTALLER_PATHS) or p in _INSTALLER_FILES


def _is_ci_review(p: str) -> bool:
    if p in _CI_REVIEW_FILES or p.startswith(_CI_REVIEW_PATHS):
        return True
    # Any eslint config file at any path — eslint configs can define custom
    # fix functions that execute arbitrary code, so they all require review.
    return os.path.basename(p).startswith("eslint.config.")


def ci_review_files(files: list[str]) -> list[str]:
    """Return the CI-sensitive paths that need maintainer review."""
    return sorted({f.strip() for f in files if f.strip() and _is_ci_review(f.strip())})


def classify(files: list[str], *, regular_edits: bool = False) -> dict[str, bool]:
    """Map changed paths to ``{lane: should_run}``."""
    files = [f.strip() for f in files if f.strip()]
    ret = {
        "python": any(not _py_irrelevant(f) for f in files),
        "caprover": any(f.startswith(_CAPROVER) or f in _CAPROVER_FILES for f in files),
        "backport": any(f.startswith(_BACKPORT) or f == _OVERLAY for f in files),
        "docker_meta": any(f.startswith(_DOCKER_META) for f in files),
        "frontend": any(f.startswith(_FRONTEND) or f in _ROOT_NPM or f in _JS_LINT or f == ".npmrc" for f in files),
        "site": any(f.startswith(_SITE) for f in files),
        "scan": any(_is_scan(f) for f in files),
        "deps": any(f == "pyproject.toml" for f in files),
        "uv_lock": any(f in ("pyproject.toml", "uv.lock") for f in files),
        "npm_lock": any(f.split("/")[-1] == "package-lock.json" for f in files),
        "installer": any(_is_installer(f) for f in files),
        "mcp_catalog": any(_is_mcp_catalog(f) for f in files),
        "ci_review": any(_is_ci_review(f) for f in files),
    }
    if files and regular_edits and _TEMPLATES.issuperset(files):
        return dict.fromkeys(ret, False)
    if not files or any(f.startswith(".github/") for f in files):
        for lane in ret:
            if lane != "mcp_catalog":
                ret[lane] = True
    return ret


def _local_diff(start: str, head: str) -> tuple[list[str], bool]:
    # Fetch only the two immutable trees. The checkout is shallow and HEAD
    # on pull requests is a synthetic merge, so neither HEAD^ nor a local
    # merge-base is reliable. Disabling rename detection keeps both paths.
    subprocess.run(
        ["git", "fetch", "--no-tags", "--no-recurse-submodules", "--depth=1",
         "--filter=blob:none", "origin", start, head],
        check=True, timeout=90,
    )
    raw = subprocess.check_output(
        ["git", "diff", "--raw", "--no-renames", "-z", start, head, "--"],
        timeout=30,
    )
    records = raw.decode("utf-8").split("\0")
    if records.pop() or len(records) % 2:
        raise ValueError("incomplete git diff")
    regular_edits = all(header.startswith(":100644 100644 ") for header in records[::2])
    return records[1::2], regular_edits


def _comparison() -> tuple[list[str], bool]:
    data = json.load(sys.stdin)
    base, head = os.environ["BASE_SHA"], os.environ["HEAD_SHA"]
    start = data["merge_base_commit"]["sha"]
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) and sha != "0" * 40 for sha in (base, head, start)):
        raise ValueError("invalid comparison revision")
    if data["base_commit"]["sha"] != base or (os.environ["EVENT_NAME"] == "push" and start != base):
        raise ValueError("unexpected comparison base")
    entries = data["files"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("missing comparison files")
    # GitHub caps the first page at 300 files. Never classify that prefix.
    if len(entries) >= 300 or (os.getenv("PR_FILES") and len(entries) != int(os.environ["PR_FILES"])):
        return _local_diff(start, head)
    paths = []
    for entry in entries:
        if entry["status"] not in {"added", "removed", "modified", "renamed", "copied", "changed"}:
            raise ValueError("unknown file status")
        paths.append(entry["filename"])
        if entry["status"] == "renamed" or "previous_filename" in entry:
            paths.append(entry["previous_filename"])
    # The API doesn't report file modes. Verify both sides of template edits
    # so executable bits, symlinks, gitlinks, additions and removals stay gated.
    if _TEMPLATES.issuperset(paths):
        return _local_diff(start, head)
    return paths, False


def main() -> int:
    regular_edits = False
    if sys.argv[1:] == ["--compare"]:
        try:
            files, regular_edits = _comparison()
            if any(not isinstance(p, str) or not p or p.strip() != p or not p.isprintable() for p in files):
                raise ValueError("ambiguous path")
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            print("No reliable comparison, running full validation", file=sys.stderr)
            files = []
    else:
        files = sys.stdin.read().splitlines()
    lanes = classify(files, regular_edits=regular_edits)
    # Workflow-only edits exercise the packaging checks without starting a
    # dependency scan. An uncertain diff still verifies both dependency sets.
    lanes["manifest"] = not files or bool({"uv.lock", "pyproject.toml"}.intersection(files))
    lanes["lockfiles"] = lanes["manifest"] or any(os.path.basename(f) == "package-lock.json" for f in files)
    out = "\n".join([
        *(f"{key}={str(value).lower()}" for key, value in lanes.items()),
        f"ci_review_files={json.dumps(ci_review_files(files))}",
    ])
    if dest := os.environ.get("GITHUB_OUTPUT"):
        with open(dest, "a", encoding="utf-8") as fh:
            fh.write(out + "\n")
    print(out)  # echo for local runs + CI step logs
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
