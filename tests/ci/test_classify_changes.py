"""Tests for scripts/ci/classify_changes.py.

Check some common patterns of file modifications and the CI lanes they should run.
We should always fail open. We may run a lane we didn't need, never skip one a
change could have broken.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "classify_changes.py"
_spec = importlib.util.spec_from_file_location("classify_changes", _PATH)
if _spec is None or _spec.loader is None:
    raise ImportError("Failed to load classify_changes.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
classify = _mod.classify
ci_review_files = _mod.ci_review_files

DEFAULT = {
    "python": True,
    "caprover": True,
    "backport": True,
    "frontend": True,
    "docker_meta": True,
    "site": True,
    "scan": True,
    "deps": True,
    "uv_lock": True,
    "npm_lock": True,
    "installer": True,
    "mcp_catalog": False,
    "ci_review": True,
}


def _lanes(python=False, caprover=False, backport=False, frontend=False, site=False, scan=False, deps=False, uv_lock=False, npm_lock=False, installer=False, mcp_catalog=False, docker_meta=False, ci_review=False) -> dict[str, bool]:
    return {
        "python": python,
        "caprover": caprover,
        "backport": backport,
        "frontend": frontend,
        "docker_meta": docker_meta,
        "site": site,
        "scan": scan,
        "deps": deps,
        "uv_lock": uv_lock,
        "npm_lock": npm_lock,
        "installer": installer,
        "mcp_catalog": mcp_catalog,
        "ci_review": ci_review,
    }


CASES = {
    "overlay pins": (["deploy/overlay.json"], _lanes(caprover=True, backport=True)),
    "CapRover packaging": (["deploy/package.py"], _lanes(caprover=True, scan=True)),
    "CapRover probe": (["deploy/verify.sh"], _lanes(caprover=True)),
    "CapRover descriptor": (["captain-definition"], _lanes(docker_meta=True, caprover=True)),
    "CapRover build": (["Dockerfile.caprover"], _lanes(docker_meta=True, caprover=True)),
    "CapRover web": (["web/src/x.ts"], _lanes(frontend=True, caprover=True)),
    "patched old package": (
        ["backports/readable-alerts-v017/test_readable_alerts.py"],
        _lanes(backport=True, scan=True),
    ),
    "backport plus current gateway": (
        ["backports/readable-alerts-v017/compatibility.patch", "gateway/run.py"],
        _lanes(backport=True, python=True, scan=True),
    ),
    "docs-only → nothing heavy": (["README.md", "docs/guide.md"], _lanes()),
    "python source → python": (["run_agent.py"], _lanes(python=True, scan=True)),
    "dep manifest → python": (["pyproject.toml"], _lanes(python=True, scan=True, deps=True, uv_lock=True)),
    "uv.lock → python": (["uv.lock"], _lanes(python=True, uv_lock=True)),
    "ts package → frontend": (["apps/desktop/src/app.tsx"], _lanes(frontend=True)),
    "JS test workspace": (["tests-js/example.test.ts"], _lanes(frontend=True)),
    "npm install policy": ([".npmrc"], _lanes(caprover=True, frontend=True, ci_review=True)),
    "ui-tui → frontend": (["ui-tui/src/entry.ts"], _lanes(frontend=True)),
    # Lockfile bump shifts every TS package's tree, but not the Python suite.
    "root lockfile → frontend, not python": (["package-lock.json"], _lanes(frontend=True, caprover=True, npm_lock=True)),
    "nested lockfile → npm_lock": (["website/package-lock.json"], _lanes(site=True, npm_lock=True)),
    "website → site": (["website/docs/intro.md"], _lanes(site=True)),
    # uv lock --check re-resolves against PyPI, so it must stay off for any
    # diff that can't desync the lockfile — a registry blip on a docs PR
    # otherwise shows up as a blocking "uv.lock out of sync" red X.
    "docs → no uv_lock": (["website/docs/user-guide/profiles.md"], _lanes(site=True)),
    "frontend → no uv_lock": (["apps/desktop/src/store/profile.ts"], _lanes(frontend=True)),
    # SKILL.md reads like docs, but the skill-doc tests read skills/, so a
    # skill edit must still run Python.
    "skill md → python + site": (["skills/github/SKILL.md"], _lanes(python=True, site=True)),
    "dockerfile → docker meta": (["Dockerfile"], _lanes(docker_meta=True)),
    # install.ps1 is a shell script Python never imports, but it's also not
    # provably prose, so python stays on (fail-open) alongside the Windows lane.
    "install.ps1 → installer": (["scripts/install.ps1"], _lanes(python=True, installer=True)),
    "installer PATH migration": (
        ["scripts/ci/test_install_ps1_path_migration.ps1"],
        _lanes(python=True, installer=True),
    ),
    "installer test → installer": (
        ["scripts/tests/test-install-ps1-longpath.ps1"],
        _lanes(python=True, installer=True),
    ),
    "python source alone → no installer lane": (["run_agent.py"], _lanes(python=True, scan=True)),
    # Unknown top-level file keeps Python on rather than risk a silent skip.
    "unknown toplevel → python": (["Makefile"], _lanes(python=True)),
    "mixed docs+python → python": (["README.md", "agent/x.py"], _lanes(python=True, scan=True)),
    "mixed docs+frontend → frontend": (["README.md", "apps/x.tsx"], _lanes(frontend=True)),
    "tests-only → python": (
        ["tests/agent/test_foo.py", "tests/conftest.py"],
        _lanes(python=True, scan=True),
    ),
    "tests + prod source → both lanes": (
        ["tests/agent/test_foo.py", "agent/x.py"],
        _lanes(python=True, scan=True),
    ),
    # Runner infrastructure is NOT tests-only — a bad runner edit can mask
    # real failures, so it keeps the conservative full lane set.
    "test runner script → python": (
        ["scripts/run_tests_parallel.py"],
        _lanes(python=True, scan=True),
    ),
    # Supply-chain lanes
    ".pth file → scan": (["evil.pth"], _lanes(python=True, scan=True)),
    "setup.py → scan": (["setup.py"], _lanes(python=True, scan=True)),
    "mcp catalog manifest → mcp_catalog": (
        ["optional-mcps/foo/manifest.yaml"],
        _lanes(python=True, mcp_catalog=True),
    ),
    "mcp_catalog.py → mcp_catalog": (
        ["hermes_cli/mcp_catalog.py"],
        _lanes(python=True, scan=True, mcp_catalog=True),
    ),
    # CI-sensitive files require explicit review label.
    "eslint config → ci_review": (
        ["apps/desktop/eslint.config.mjs"],
        _lanes(frontend=True, ci_review=True),
    ),
    "shared eslint config → ci_review": (
        ["eslint.config.shared.mjs"],
        _lanes(frontend=True, ci_review=True),
    ),
    "ui-tui eslint config → ci_review": (
        ["ui-tui/eslint.config.mjs"],
        _lanes(frontend=True, ci_review=True),
    ),
    "web eslint config → ci_review": (
        ["web/eslint.config.js"],
        _lanes(frontend=True, ci_review=True, caprover=True),
    ),
    "shared package eslint config → ci_review": (
        ["apps/shared/eslint.config.mjs"],
        _lanes(frontend=True, ci_review=True, caprover=True),
    ),
    "bootstrap-installer eslint config → ci_review": (
        ["apps/bootstrap-installer/eslint.config.mjs"],
        _lanes(frontend=True, ci_review=True),
    ),
    "prettier config → ci_review": (
        [".prettierrc"],
        _lanes(frontend=True, ci_review=True),
    ),
    "workflow yml → ci_review (also fail-open all)": (
        [".github/workflows/js-tests.yml"],
        DEFAULT,
    ),
    "composite action → ci_review (also fail-open all)": (
        [".github/actions/retry/action.yml"],
        DEFAULT,
    ),
    # Normal desktop source doesn't trigger ci_review.
    "desktop src → no ci_review": (
        ["apps/desktop/src/app.tsx"],
        _lanes(frontend=True),
    ),
    # Fail open: CI-config / empty / blank diffs run everything.
    ".github change → all": ([".github/workflows/tests.yml"], DEFAULT),
    "dependabot change → all": ([".github/dependabot.yml"], DEFAULT),
    "empty diff → all": ([], DEFAULT),
    "blank lines → all": (["", "  "], DEFAULT),
}


@pytest.mark.parametrize("files,expected", CASES.values(), ids=CASES.keys())
def test_classify(files, expected):
    assert classify(files) == expected


def test_ci_review_files_returns_only_sensitive_paths_sorted_and_unique():
    assert ci_review_files([
        "apps/desktop/src/app.tsx",
        ".github/workflows/ci.yml",
        "apps/desktop/eslint.config.mjs",
        ".github/workflows/ci.yml",
    ]) == [
        ".github/workflows/ci.yml",
        "apps/desktop/eslint.config.mjs",
    ]


@pytest.fixture
def ci_jobs():
    workflow = _PATH.parents[2] / ".github" / "workflows" / "ci.yml"
    return yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]


def test_required_gate_checks_every_lane_and_rejects_cancelled_jobs(tmp_path, ci_jobs):
    if not shutil.which("bash") or not shutil.which("jq"):
        pytest.skip("CI gate requires bash and jq")

    gate = ci_jobs["all-checks-pass"]
    assert set(gate["needs"]) == ci_jobs.keys() - {"all-checks-pass"}

    for result in ("success", "skipped", "failure", "cancelled", "unknown"):
        results = ["success", result]
        proc = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", gate["steps"][0]["run"]],
            env={**os.environ, "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "RESULTS": json.dumps(results), "DETECT": "success"},
        )
        assert (proc.returncode == 0) == (result in ("success", "skipped"))


@pytest.mark.skipif(not shutil.which("bash"), reason="Review gate requires bash")
@pytest.mark.parametrize("labels,api_status,allowed", [
    ("other\nci-reviewed", 0, True),
    ("", 0, False),
    ("ci-reviewed-later", 0, False),
    ("ci-reviewed", 1, False),
])
def test_review_gate_requires_exact_live_label(ci_jobs, labels, api_status, allowed):
    step = ci_jobs["review-labels"]["steps"][0]
    # A rerun gets the original event. Only the API has the current labels.
    script = 'gh() { echo "$LABELS"; return "$API_STATUS"; }\n' + step["run"]
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_REPOSITORY": "example/project",
            "PR": "1",
            "LABELS": labels,
            "API_STATUS": str(api_status),
            "CI_REVIEW": "true",
            "CI_FILES": "[]",
            "MCP_CATALOG": "false",
            "SUPPLY_CHAIN": "false",
        },
    )
    assert (result.returncode == 0) == allowed


@pytest.mark.skipif(not shutil.which("bash"), reason="Dispatch requires bash")
def test_candidate_dispatch_only_runs_the_requested_probe(ci_jobs, tmp_path):
    classifier = next(s for s in ci_jobs["detect"]["steps"] if s.get("id") == "classify")
    output = tmp_path / "outputs"
    env = dict(os.environ, GITHUB_OUTPUT=str(output), EVENT_NAME="workflow_dispatch", CANDIDATE="v1")
    subprocess.run(["bash", "-e", "-c", classifier["run"]], env=env, check=True)
    assert output.read_text().splitlines() == ["caprover=true"]
    output.unlink()
    subprocess.run(["bash", "-e", "-c", classifier["run"]], cwd=_PATH.parents[2], env=env | {"CANDIDATE": ""}, check=True)
    emitted = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert all(emitted[lane] == str(value).lower() for lane, value in classify([]).items())

def test_pnpm_recipe_inputs_select_the_existing_dashboard_lane():
    from deploy.package import PNPM_INPUTS, PNPM_OPTIONAL

    for name in PNPM_INPUTS + PNPM_OPTIONAL:
        lanes = classify([name])
        assert lanes["caprover"], name
        assert not lanes["python"], name


def test_detector_passes_each_test_file_to_exactly_one_slice(ci_jobs, tmp_path):
    if not shutil.which("bash"):
        pytest.skip("CI detector requires bash")
    root = _PATH.parents[2]
    output = tmp_path / "outputs"
    step = next(s for s in ci_jobs["detect"]["steps"] if s.get("id") == "slices")
    assert "steps.classify.outputs.python" in step["if"]
    assert "steps.slices.outputs.matrix" in ci_jobs["detect"]["outputs"]["test_matrix"]
    assert "needs.detect.outputs.test_matrix" in ci_jobs["tests"]["with"]["test_matrix"]
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, check=True,
                   env={**os.environ, "GITHUB_OUTPUT": str(output), "HERMES_TEST_PATHS": "tests/ci"})
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    slices = json.loads(values["matrix"])["slice"]
    assert len(slices) == int(values["count"])
    paths = [path for group in slices for path in group["files"].split(":") if path]
    assert sorted(paths) == sorted(p.relative_to(root).as_posix() for p in (root / "tests/ci").glob("test_*.py"))


@pytest.mark.skipif(not all(map(shutil.which, ("bash", "jq"))), reason="Linux timing merge")
def test_timing_cache_rejects_partial_uploads(ci_jobs, tmp_path):
    steps = ci_jobs["all-checks-pass"]["steps"]
    merge = next(s for s in steps if s.get("id") == "merge")
    for n in (1, 2):
        folder = tmp_path / "durations" / str(n)
        folder.mkdir(parents=True)
        (folder / "test_durations.json").write_text(json.dumps({f"test_{n}.py": n}))
        proc = subprocess.run(["bash", "-e", "-c", merge["run"]], cwd=tmp_path,
                              env={**os.environ, "SLICES": "2"})
        assert (proc.returncode == 0) == (n == 2)
    assert json.loads((tmp_path / "test_durations.json").read_text()) == {"test_1.py": 1, "test_2.py": 2}
