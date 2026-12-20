"""Run the exported upgrade CLI against a local Git mirror and fake Docker."""

import hashlib
import http.client
import json
import os
import runpy
import shutil
import sys
from unittest.mock import Mock

import pytest

from deploy.thin_export import export
from tests.ci.test_deployment_overlay import checkout as checkout, commit
from tests.ci.test_thin_deployment import git, source as source


@pytest.fixture
def deployment(source, tmp_path_factory, monkeypatch):
    if not all(
        shutil.which(name) for name in ("bash", "jq", "openssl", "sha256sum", "python3")
    ):
        pytest.skip("requires the deployment shell tools")
    lab = tmp_path_factory.mktemp("upgrade")
    repo = lab / "export"
    export(source, repo)
    remote = source.parent / (source.name + "-upstream.git")
    (source / "web/src/main.ts").write_text("export const upgraded = true")
    candidate = commit(source)
    git(source, "tag", "-a", "v1.2.3", "-m", "stable")
    git(remote, "fetch", "-q", source, "refs/tags/v1.2.3:refs/tags/v1.2.3")
    # Local tags must not shadow upstream's annotated tag.
    git(repo, "tag", "v1.2.3")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")

    docker = lab / "docker"
    docker.write_text("""#!/bin/bash
set -eu
echo "$1" >> "$CALLS"
case "$1" in
  build) cat >/dev/null; echo test > "$3" ;;
  image) echo '[{"Config":{"Cmd":["gateway","run"],"Entrypoint":["start"],"ExposedPorts":{"9119/tcp":{}},"Volumes":{"/opt/data":{}}}}]' ;;
  run) echo test > "$5" ;;
  exec)
    cat >/dev/null
    case "${SMOKE:-pass}" in
      fail) exit 1 ;;
      silent) exit 0 ;;
      duplicate) echo "Candidate context SHA-256 $(printf '%064d' 0) (pins unchanged)" ;;
      conflict) echo "$(printf '%064d' 0)  /tmp/other/context.tar" ;;
    esac
    echo 'Isolated gateway, authenticated dashboard and served JavaScript passed' ;;
  rm) ;;
  *) exit 2 ;;
esac
""")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(lab) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CALLS", str(lab / "calls"))
    monkeypatch.syspath_prepend(str(repo / "deploy"))
    monkeypatch.delitem(sys.modules, "dashboard", raising=False)
    monkeypatch.chdir(repo)
    api = Mock()
    monkeypatch.setattr(http.client, "HTTPSConnection", api)
    response = api.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps({
        "draft": False,
        "prerelease": False,
        "tag_name": "v1.2.3",
        "target_commitish": "main",
        "tarball_url": "https://example.invalid",
    })
    return repo, lab / "stage", candidate, api


def run_cli(*args, fails=False):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", ["deploy/upgrade.py", *map(str, args)])
        if fails:
            with pytest.raises(SystemExit) as exc:
                runpy.run_path("deploy/upgrade.py", run_name="__main__")
            assert exc.value.code == 1
        else:
            runpy.run_path("deploy/upgrade.py", run_name="__main__")


def test_stable_upgrade_and_offline_rollback(deployment, monkeypatch):
    repo, stage, candidate, api = deployment
    lock = repo / "deploy/overlay.json"
    original = lock.read_bytes()
    calls = stage.parent / "calls"
    run_cli("check")
    api.assert_called_once_with("api.github.com", timeout=20)
    api.return_value.request.assert_called_once_with(
        "GET",
        "/repos/NousResearch/hermes-agent/releases/latest",
        headers={"User-Agent": "hermes-dashboard-upgrade"},
    )
    assert not calls.exists()
    run_cli("qualify", stage)
    assert lock.read_bytes() == original and not git(repo, "status", "--porcelain")
    assert not (stage / "verified.tar").exists()
    assert (
        json.loads((stage / "qualification.json").read_bytes())["upstream"] == candidate
    )
    run_cli("promote", stage)
    assert git(repo, "diff", "--name-only") == "deploy/overlay.json"
    assert not git(repo, "diff", "--cached", "--name-only")
    assert lock.read_bytes() == (stage / "overlay.json").read_bytes()
    expected = json.loads(original)
    expected["dashboard"].update(
        upstream=candidate,
        context_sha256=hashlib.sha256(
            (stage / "verified.tar").read_bytes()
        ).hexdigest(),
    )
    assert json.loads(lock.read_bytes()) == expected
    assert calls.read_text().splitlines() == ["build", "image", "run", "exec", "rm"] * 2

    git(repo, "add", "deploy/overlay.json")
    run_cli("rollback", stage, fails=True)
    assert json.loads(lock.read_bytes()) == expected
    commit(repo)
    calls.unlink()
    run_cli("qualify", stage.parent / "unchanged")
    assert not calls.exists() and not (stage.parent / "unchanged").exists()
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    promoted = lock.read_bytes()
    lock.write_bytes(promoted + b"\n")
    run_cli("rollback", stage, fails=True)
    assert lock.read_bytes() == promoted + b"\n"
    lock.write_bytes(promoted)
    run_cli("rollback", stage)
    assert lock.read_bytes() == original and not calls.exists()
    run_cli("rollback", stage, fails=True)


def test_discovery_rejects_nonstable_or_redirect(deployment):
    repo, stage, _, api = deployment
    response = api.return_value.getresponse.return_value
    metadata = json.loads(response.read.return_value)
    for change in (
        {"draft": True},
        {"prerelease": True},
        {"draft": 0},
        {"tag_name": "v1.2.3-rc1"},
        {"tag_name": "v2026.1.1"},
        {"tag_name": "https://example.invalid"},
    ):
        response.read.return_value = json.dumps(metadata | change)
        run_cli("qualify", stage, fails=True)
    response.read.return_value = json.dumps(metadata)
    response.status = 302
    run_cli("qualify", stage, fails=True)
    for target in ("https://example.invalid", "HEAD", "v1.2.3^{}", "v9.9.9"):
        run_cli("qualify", stage, "--candidate", target, fails=True)
    assert not stage.exists() and not git(repo, "status", "--porcelain")


def test_failed_or_silent_verification_is_never_promoted(deployment, monkeypatch):
    repo, stage, candidate, api = deployment
    for result in ("fail", "silent", "duplicate"):
        monkeypatch.setenv("SMOKE", result)
        run_cli("qualify", stage, "--candidate", candidate, fails=True)
        assert not stage.exists()
    monkeypatch.delenv("SMOKE")
    run_cli("qualify", stage, "--candidate", candidate)
    for result in ("fail", "silent", "conflict"):
        monkeypatch.setenv("SMOKE", result)
        run_cli("promote", stage, fails=True)
        assert not git(repo, "status", "--porcelain")
        assert not (stage / "verified.tar").exists()
        assert not (stage / "rollback.json").exists()
    api.assert_not_called()


def test_stages_are_external_and_never_overwritten(deployment):
    repo, stage, candidate, _ = deployment
    run_cli("qualify", repo / "stage", "--candidate", candidate, fails=True)
    run_cli("qualify", stage, "--candidate", candidate)
    run_cli("qualify", stage, "--candidate", candidate, fails=True)
    for name in ("verified.tar", "rollback.json"):
        path = stage / name
        path.write_text("existing")
        run_cli("promote", stage, fails=True)
        assert path.read_text() == "existing"
        path.unlink()
    assert (stage.parent / "calls").read_text().count("build") == 1
    assert not git(repo, "status", "--porcelain")


def test_pinned_build_recomputes_candidate_digest(deployment):
    repo, stage, _, _ = deployment
    run_cli("qualify", stage)
    # Even consistent edits to both stage files cannot bypass pinned packaging.
    for name in ("qualification.json", "overlay.json"):
        path = stage / name
        data = json.loads(path.read_bytes())
        data.get("dashboard", data)["context_sha256"] = "0" * 64
        path.write_text(json.dumps(data, indent=2) + "\n")
    run_cli("promote", stage, fails=True)
    assert not git(repo, "status", "--porcelain")
    assert not (stage / "verified.tar").exists()
    assert not (stage / "rollback.json").exists()


def test_promotion_rejects_missing_stale_or_changed_inputs(deployment, source):
    repo, stage, candidate, _ = deployment
    run_cli("qualify", stage)
    receipt = stage / "qualification.json"
    proposed = stage / "overlay.json"
    saved = receipt.read_bytes()
    receipt.unlink()
    run_cli("promote", stage, fails=True)
    record = json.loads(saved)
    del record["smoke"]
    receipt.write_text(json.dumps(record))
    run_cli("promote", stage, fails=True)
    receipt.write_bytes(saved)
    overlay = proposed.read_bytes()
    proposed.write_bytes(overlay.replace(candidate.encode(), b"0" * 40))
    run_cli("promote", stage, fails=True)
    proposed.write_bytes(overlay)
    remote = source.parent / (source.name + "-upstream.git")
    git(remote, "tag", "-f", "v1.2.3", "HEAD")
    run_cli("promote", stage, fails=True)
    git(remote, "tag", "-f", "v1.2.3", candidate)
    (repo / "deploy/smoke.py").write_text("changed")
    run_cli("promote", stage, fails=True)
    commit(repo)
    run_cli("promote", stage, fails=True)
    assert (stage.parent / "calls").read_text().count("build") == 1
    assert not (stage / "verified.tar").exists()
    assert not git(repo, "status", "--porcelain")


@pytest.mark.parametrize("report", ["", "echo \"$(printf '%064d' 0)  $2\""])
def test_missing_or_disagreeing_verified_digest(deployment, report):
    repo, stage, _, _ = deployment
    run_cli("qualify", stage)
    checksum = stage.parent / "sha256sum"
    checksum.write_text(f"#!/bin/bash\n{report}\n")
    checksum.chmod(0o755)
    run_cli("promote", stage, fails=True)
    assert not git(repo, "status", "--porcelain")
    assert not (stage / "verified.tar").exists()
    assert not (stage / "rollback.json").exists()
