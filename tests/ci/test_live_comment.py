"""Contract tests for the one-shot review summary."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "live_comment.py"
_spec = importlib.util.spec_from_file_location("live_comment", _PATH)
if _spec is None or _spec.loader is None:
    raise ImportError("Failed to load live_comment.py")
_mod = importlib.util.module_from_spec(_spec)
sys.modules["live_comment"] = _mod
_spec.loader.exec_module(_mod)

@pytest.mark.parametrize("conclusion", ["cancelled", "failure", "timed_out", "action_required"])
def test_failed_checks_are_not_rendered_as_skips(conclusion):
    completed, pending, urls = _mod.classify_jobs([
        {"status": "completed", "name": "Gate / test", "conclusion": conclusion, "html_url": "logs"},
        {"status": "completed", "name": "Docs", "conclusion": "skipped"},
    ])
    assert completed == {"Gate / test": "failure", "Docs": "skipped"}
    assert pending == []
    assert urls == {"Gate / test": "logs"}


def test_only_publish_for_a_unique_open_current_head(monkeypatch):
    def pr(number, sha="new", repo="owner/repo", state="open"):
        return {"number": number, "head": {"sha": sha, "repo": {"full_name": repo}}, "state": state}

    pulls = [pr(1, "old"), pr(2, repo="fork/repo"), pr(3, state="closed")]
    monkeypatch.setattr(_mod, "_api_get_paginated", lambda *args: pulls)
    assert _mod.current_pr("token", "owner/repo", "new") is None
    pulls.append(pr(4))
    assert _mod.current_pr("token", "owner/repo", "new") == "4"
    pulls.append(pr(5))
    assert _mod.current_pr("token", "owner/repo", "new") is None


def test_summary_fetches_jobs_once_and_does_not_publish_partial_results(monkeypatch):
    from unittest.mock import Mock

    for key in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "CI_RUN_ID", "COMMIT_SHA", "RUN_URL"):
        monkeypatch.setenv(key, "fixture")
    monkeypatch.setattr(sys, "argv", ["live_comment.py"])
    jobs = [{"name": "Gate / test", "status": "in_progress"}]
    fetch = Mock(return_value=jobs)
    send = Mock(return_value=1)
    monkeypatch.setattr(_mod, "_api_get_paginated", fetch)
    monkeypatch.setattr(_mod, "current_pr", lambda *args: "10")
    monkeypatch.setattr(_mod, "fetch_all_review_statuses", lambda *args: [])
    monkeypatch.setattr(_mod, "upsert_comment", send)
    assert _mod.main() == 0
    send.assert_not_called()
    fetch.assert_called_once()
    fetch.reset_mock()
    jobs[0].update(status="completed", conclusion="success")
    assert _mod.main() == 0
    fetch.assert_called_once()
    send.assert_called_once()
