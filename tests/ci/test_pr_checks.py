"""Exercise the public fork's PR workflow steps in disposable repositories."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ".github/ISSUE_TEMPLATE/bug_report.yml"
PR_TEMPLATE = ".github/PULL_REQUEST_TEMPLATE.md"

pytestmark = pytest.mark.skipif(
    os.name != "posix" or not shutil.which("bash") or not shutil.which("git"),
    reason="Ubuntu workflow steps",
)


def jobs(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text())["jobs"]


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q", "-b", "main")
    git(source, "config", "uploadpack.allowFilter", "true")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.org")
    git(source, "config", "commit.gpgsign", "false")
    (source / TEMPLATE).parent.mkdir(parents=True)
    for name in (TEMPLATE, PR_TEMPLATE, "setup.py"):
        (source / name).write_text("original\n")
    commit(source)
    return source


def detect(repo, base, head, files, *, start=None, event="pull_request", forced="false"):
    # The runner starts shallow, without the PR's parent commits.
    runner = repo.parent / "runner"
    git(repo, "clone", "-q", "--depth=1", "--branch=main", repo.as_uri(), str(runner))
    (runner / "scripts/ci").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/ci/classify_changes.py", runner / "scripts/ci")
    response = {
        "base_commit": {"sha": base}, "merge_base_commit": {"sha": start or base},
        "files": files,
    }
    (runner / "comparison").write_text(json.dumps(response))
    output = runner / "output"
    step = next(s for s in jobs("ci.yml")["detect"]["steps"] if s.get("id") == "classify")
    subprocess.run(
        ["bash", "-e", "-c", 'gh() { cat comparison; }\n' + step["run"]],
        check=True, cwd=runner,
        env=dict(os.environ, GITHUB_OUTPUT=str(output), REPO="example/project",
                 EVENT_NAME=event, BASE_SHA=base, HEAD_SHA=head, FORCED=forced, PR_FILES=""),
    )
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


@pytest.mark.parametrize("kind", ["regular", "executable", "symlink", "mixed", "unknown"])
def test_only_regular_template_edits_skip_validation(repo, kind):
    base = git(repo, "rev-parse", "HEAD")
    paths = [TEMPLATE, PR_TEMPLATE]
    if kind == "mixed":
        paths.append("README.md")
    if kind == "unknown":
        paths.append(".github/ISSUE_TEMPLATE/extra.yml")
    for path in paths:
        (repo / path).write_text("edited\n")
    if kind == "executable":
        (repo / TEMPLATE).chmod(0o755)
    if kind == "symlink":
        (repo / PR_TEMPLATE).unlink()
        (repo / PR_TEMPLATE).symlink_to("../setup.py")
    files = [{"filename": p, "status": "modified"} for p in paths]
    lanes = detect(repo, base, commit(repo), files)
    if kind == "regular":
        assert not any(v == "true" for v in lanes.values())
    else:
        assert lanes["ci_review"] == lanes["python"] == lanes["frontend"] == "true"


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_capped_comparison_uses_complete_diff_and_both_rename_paths(repo, event):
    start = base = git(repo, "rev-parse", "HEAD")
    if event == "pull_request":
        (repo / "uv.lock").write_text("base branch only")
        base = commit(repo)
        git(repo, "checkout", "-qb", "feature", start)
    files = [{"filename": f"docs/{i}.md", "status": "added"} for i in range(300)]
    (repo / "docs").mkdir()
    for entry in files:
        (repo / entry["filename"]).write_text("doc")
    (repo / "web").mkdir()
    (repo / "setup.py").rename(repo / "web/renamed.md")
    lanes = detect(repo, base, commit(repo), files, start=start, event=event)
    assert lanes["python"] == lanes["scan"] == lanes["frontend"] == "true"
    assert lanes["uv_lock"] == lanes["ci_review"] == "false"


@pytest.mark.parametrize("entry", [
    {"filename": PR_TEMPLATE, "status": "modified"},  # missing head during fetch
    {"filename": "guide.md", "status": "renamed"},  # missing old path
    {"filename": "guide.md\nother.md", "status": "modified"},
    {"filename": "guide.md", "status": "unknown"},
])
def test_unreliable_comparisons_select_full_validation(repo, entry):
    lanes = detect(repo, git(repo, "rev-parse", "HEAD"), "a" * 40, [entry])
    assert lanes["python"] == lanes["frontend"] == lanes["ci_review"] == lanes["deps"] == "true"


def test_api_rename_keeps_review(repo):
    base = git(repo, "rev-parse", "HEAD")
    entry = {"filename": "guide.md", "status": "renamed", "previous_filename": ".npmrc"}
    lanes = detect(repo, base, "a" * 40, [entry])
    assert json.loads(lanes["ci_review_files"]) == [".npmrc"]
    assert lanes["frontend"] == "true" and lanes["python"] == "false"


def test_forced_push_ignores_api(repo):
    base = git(repo, "rev-parse", "HEAD")
    entry = {"filename": "guide.md", "status": "modified"}
    lanes = detect(repo, base, "a" * 40, [entry], event="push", forced="true")
    assert lanes["python"] == lanes["deps"] == "true"


def test_pr_audit_keeps_findings_and_independent_failures(repo):
    ci = jobs("ci.yml")
    audit = ci["history-check"]
    assert audit["if"] == "github.event_name == 'pull_request'"
    workflow = jobs(Path(audit["uses"]).name)["scan"]
    gate = ci["review-labels"]
    assert "history-check" in gate["needs"] and "always()" in gate["if"]
    assert "needs.history-check.outputs.critical_findings" in gate["if"]
    assert "needs.history-check.outputs.critical_findings" in gate["steps"][0]["env"]["SUPPLY_CHAIN"]

    base = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    (repo / "setup.py").write_text("changed\n")
    (repo / "pyproject.toml").write_text('dependencies = ["example>=1"]\n')
    (repo / "package-lock.json").write_text('{"packages":{"node_modules/pkg":{"version":"1"}}}')
    head = commit(repo)
    (repo / "scripts/ci").mkdir(parents=True)
    for path in ["scripts/audit_pr_attribution.py", "scripts/ci/lockfile_diff.py"]:
        shutil.copy(ROOT / path, repo / path)

    # Actions provides separate output and summary files for each step.
    failed = []
    summaries = []
    for index, step in enumerate(workflow["steps"]):
        if "run" not in step:
            continue
        if failed:
            assert "!cancelled()" in step["if"]
        assert not step.get("continue-on-error")
        output, summary = repo / f"out{index}", repo / f"summary{index}"
        proc = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step["run"]], cwd=repo,
            env=dict(os.environ, BASE=base, HEAD_SHA=head, GITHUB_OUTPUT=str(output),
                     GITHUB_STEP_SUMMARY=str(summary)),
        )
        if proc.returncode:
            failed.append(step["name"])
        if step.get("id") == "scan":
            assert output.read_text().strip() == "found=true"
        if summary.exists():
            summaries.append(summary.read_text())
    assert failed == ["Check for unbounded PyPI deps", "Check contributor mappings"]
    assert "Install hook" in summaries[0]
    assert "example>=1" in summaries[1]
    assert "pkg" in summaries[2]
