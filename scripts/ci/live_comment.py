#!/usr/bin/env python3
"""Publish one summary for a completed CI run from the trusted default branch."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

API_BASE = "https://api.github.com"

# Map GitHub API conclusion values to our result strings.
_CONCLUSION_MAP = {
    "success": "success",
    "failure": "failure",
    "skipped": "skipped",
    "cancelled": "failure",
    "neutral": "skipped",
    "timed_out": "failure",
    "action_required": "failure",
}

def classify_jobs(api_jobs: list[dict]) -> tuple[dict[str, str], list[str], dict[str, str]]:
    """Classify raw API job dicts into completed + pending + job_urls.

    Returns ``(completed, pending, job_urls)``:

    - ``completed``: ``{job_name: result}`` where result is
      ``"success"`` / ``"failure"`` / ``"skipped"``. Successful infrastructure jobs are hidden.
    - ``pending``: list of job names still running (in_progress / queued
      / waiting).
    - ``job_urls``: ``{job_name: html_url}`` — direct links to each
      job's logs page, for the assembler to use in ❌ Error links.

    """
    completed: dict[str, str] = {}
    pending: list[str] = []
    job_urls: dict[str, str] = {}

    for job in api_jobs:
        name = job.get("name", "unknown")
        status = job.get("status", "")
        conclusion = job.get("conclusion", "")
        html_url = job.get("html_url", "")

        if html_url:
            job_urls[name] = html_url

        if status != "completed":
            pending.append(name)
        elif name not in ("Detect affected areas", "All required checks pass") or conclusion != "success":
            result = _CONCLUSION_MAP.get(conclusion, "failure")
            completed[name] = result

    return completed, pending, job_urls


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------


def _api_get_paginated(url: str, token: str, list_key: str | None = None) -> list:
    """Authenticated GitHub API GET with pagination."""
    results: list = []
    while url:
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-live-comment",
        })
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
            link_header = resp.headers.get("Link", "")

        if list_key:
            results.extend(data.get(list_key, []))
        elif isinstance(data, list):
            results.extend(data)
        else:
            return data

        next_url = None
        for part in link_header.split(","):
            part = part.strip()
            if 'rel="next"' in part:
                next_url = part[part.find("<") + 1:part.find(">")]
                break
        url = next_url

    return results


def find_comment_id(token: str, repo: str, pr_number: str) -> int | None:
    """Find our existing review comment by marker prefix."""
    owner, repo_name = repo.split("/")
    comments = _api_get_paginated(
        f"{API_BASE}/repos/{owner}/{repo_name}/issues/{pr_number}/comments",
        token,
    )
    for c in comments:
        body = c.get("body", "") if isinstance(c, dict) else ""
        if body.startswith("<!-- hermes-ci-review-bot -->") and c.get("user", {}).get("login") == "github-actions[bot]":
            return c.get("id") if isinstance(c, dict) else None
    return None


def upsert_comment(
    token: str, repo: str, pr_number: str, body: str, comment_id: int | None = None
) -> int | None:
    """Create or update the review comment. Returns the comment ID."""
    owner, repo_name = repo.split("/")
    if comment_id is None:
        comment_id = find_comment_id(token, repo, pr_number)

    if comment_id:
        url = f"{API_BASE}/repos/{owner}/{repo_name}/issues/comments/{comment_id}"
        method = "PATCH"
    else:
        url = f"{API_BASE}/repos/{owner}/{repo_name}/issues/{pr_number}/comments"
        method = "POST"

    data = json.dumps({"body": body}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "ci-live-comment",
    })
    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read())
            return result.get("id")
    except urllib.error.HTTPError as e:
        print(f"  API error {e.code}: {e.reason}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Artifact fetching (dynamic review-status artifacts)
# ---------------------------------------------------------------------------

# Prefix for all review-status artifacts uploaded by status-producing jobs.
# Each job uploads a ``review-status-<name>`` artifact containing a
# ``review-status.json`` file in GITHUB_OUTPUT format:
#   review_status=<json array of {source, results: [...]} objects>
_REVIEW_STATUS_ARTIFACT_PREFIX = "review-status-"


def _list_artifacts(token: str, repo: str, run_id: str) -> list[dict]:
    """List artifacts for a given run (paginated)."""
    owner, repo_name = repo.split("/")
    return _api_get_paginated(
        f"{API_BASE}/repos/{owner}/{repo_name}/actions/runs/{run_id}/artifacts",
        token, list_key="artifacts",
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that never follows — used to capture the Location."""

    def redirect_request(self, *args, **kwargs):
        return None


def _download_artifact(
    token: str, repo: str, artifact: dict, dest_dir: Path,
) -> Path | None:
    """Download a single artifact zip via the API and extract it.

    Returns the path to ``review-status.json`` inside the extracted dir,
    or ``None`` if the download or extraction failed.
    """
    owner, repo_name = repo.split("/")
    archive_download_url = artifact.get("archive_download_url", "")
    if not archive_download_url:
        return None

    # The archive_download_url is an API URL that 302s to a signed blob
    # URL. Hop 1 authenticates to the API; hop 2 follows the redirect
    # WITHOUT the Authorization header — the blob rejects a request that
    # carries both a SAS token and an Authorization header (401).
    opener = urllib.request.build_opener(_NoRedirectHandler)
    location = ""
    try:
        opener.open(urllib.request.Request(archive_download_url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-live-comment",
        }), timeout=30)
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location", "") if e.code == 302 else ""
    except Exception:
        location = ""
    if not location:
        return None

    zip_path = dest_dir / f"{artifact['name']}.zip"
    try:
        # No auth headers here; further redirects are safe to follow.
        with urllib.request.urlopen(
            urllib.request.Request(location, headers={"User-Agent": "ci-live-comment"}),
            timeout=60,
        ) as resp:
            zip_path.write_bytes(resp.read())
    except Exception:
        return None

    extract_dir = dest_dir / artifact["name"]
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            if any(".." in name or name.startswith("/") for name in zf.namelist()):
                return None
            zf.extractall(extract_dir)
    except Exception:
        return None

    status_file = extract_dir / "review-status.json"
    return status_file if status_file.exists() else None


def _parse_status_file(status_file: Path) -> list[dict]:
    """Parse a review-status.json file in GITHUB_OUTPUT format."""
    try:
        content = status_file.read_text(encoding="utf-8").strip()
        if content.startswith("review_status="):
            content = content[len("review_status="):]
        statuses = json.loads(content)
        if isinstance(statuses, list):
            return statuses
    except (json.JSONDecodeError, OSError):
        pass
    return []


def fetch_all_review_statuses(
    token: str, repo: str, run_id: str,
) -> list[dict]:
    """Fetch and merge all review-status artifacts from the run.

    Lists artifacts with the ``review-status-`` prefix on the orchestrator
    run, downloads each, parses the ``review-status.json`` inside, and
    merges into a single flat array. GitHub attaches artifacts uploaded by
    reusable workflow jobs to the caller run, so one listing covers every
    status-producing job.

    Returns the merged list of ``{source, results: [...]}`` objects.
    Artifacts that don't exist yet or fail to parse are silently skipped.
    """
    all_statuses: list[dict] = []
    temp_base = Path("/tmp/review-status-artifacts")

    try:
        artifacts = _list_artifacts(token, repo, run_id)
    except Exception:
        return all_statuses

    rs_artifacts = [
        a for a in artifacts
        if a.get("name", "").startswith(_REVIEW_STATUS_ARTIFACT_PREFIX)
    ]
    if not rs_artifacts:
        return all_statuses

    # Clean temp dir for this run's artifacts.
    run_dl_dir = temp_base / str(run_id)
    if run_dl_dir.exists():
        shutil.rmtree(run_dl_dir)
    run_dl_dir.mkdir(parents=True, exist_ok=True)

    for artifact in rs_artifacts:
        status_file = _download_artifact(token, repo, artifact, run_dl_dir)
        if status_file is None:
            continue
        statuses = _parse_status_file(status_file)
        all_statuses.extend(statuses)

    # A re-run can leave several non-expired artifacts with the same name,
    # each carrying the same source — dedupe by source so the comment
    # doesn't render duplicate sections.
    seen: set[str] = set()
    deduped: list[dict] = []
    for status in all_statuses:
        src = status.get("source", "")
        if src in seen:
            continue
        if src:
            seen.add(src)
        deduped.append(status)
    return deduped


# ---------------------------------------------------------------------------
# Comment assembly
# ---------------------------------------------------------------------------


def _import_assembler():
    """Import assemble_review_comment.py from the same directory."""
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here))
    import assemble_review_comment as asm
    return asm


def build_comment_body(
    asm_mod,
    completed: dict[str, str],
    pending: list[str],
    run_url: str,
    job_urls: dict[str, str],
    review_statuses_json: str,
    commit_info: str = "",
    waiting: bool = False,
) -> str:
    """Assemble the comment body from current job states + static inputs."""
    needs_json = json.dumps(completed) if completed else ""

    return asm_mod.assemble(
        needs_json=needs_json,
        run_url=run_url,
        job_urls=job_urls,
        review_statuses_json=review_statuses_json,
        pending_jobs=pending if pending else None,
        commit_info=commit_info,
        waiting=waiting,
    )


def current_pr(token: str, repo: str, sha: str) -> str | None:
    """Do not overwrite a newer push's summary or pick between ambiguous PRs."""
    pulls = _api_get_paginated(f"{API_BASE}/repos/{repo}/commits/{sha}/pulls", token)
    matches = [
        str(pr["number"]) for pr in pulls
        if pr["state"] == "open" and pr["head"]["sha"] == sha
        and (pr["head"].get("repo") or {}).get("full_name") == repo
    ]
    return matches[0] if len(matches) == 1 else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print the summary locally.")
    args = parser.parse_args()
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["CI_RUN_ID"]
    sha = os.environ["COMMIT_SHA"]
    jobs = _api_get_paginated(
        f"{API_BASE}/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", token, list_key="jobs"
    )
    completed, pending, urls = classify_jobs(jobs)
    if pending or not completed:
        print("No completed results to publish.")
        return 0
    statuses = fetch_all_review_statuses(token, repo, run_id)
    body = build_comment_body(
        _import_assembler(), completed, [], os.environ["RUN_URL"], urls,
        json.dumps(statuses), f"<sub>ran on `{sha[:7]}`</sub>",
    )
    if args.dry_run:
        print(body)
        return 0
    number = current_pr(token, repo, sha)
    if not number:
        print("No unique open PR at this commit.")
        return 0
    return 0 if upsert_comment(token, repo, number, body) else 1


if __name__ == "__main__":
    sys.exit(main())
