"""Probe real Git objects in a synthetic repository without network or Docker."""

import hashlib
import json
import shutil
import subprocess

import pytest

from deploy.package import ROOT, UPSTREAM, build_context, context
from tests.ci.test_deployment_overlay import checkout as checkout, commit


@pytest.fixture
def lab(checkout, monkeypatch):
    if not shutil.which("bash") or not shutil.which("python3"):
        pytest.skip("deployment verification requires Bash and python3")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for name in ("package.py", "verify.sh"):
        shutil.copy(ROOT / "deploy" / name, checkout / "deploy")
    lock = checkout / "deploy/overlay.json"
    data = json.loads(lock.read_bytes())
    pin = data["dashboard"]
    pin["context_sha256"] = hashlib.sha256(
        build_context(checkout, pin["upstream"])
    ).hexdigest()
    lock.write_text(json.dumps(data))
    return checkout


def probe(root, ref, *options):
    return subprocess.run(
        ["bash", "deploy/verify.sh", "--candidate", ref, *options],
        cwd=root,
        text=True,
        capture_output=True,
    )


def test_upgrade_reads_selected_tree_and_leaves_checkout_alone(lab):
    lock = (lab / "deploy/overlay.json").read_bytes()
    base = json.loads(lock)["dashboard"]["upstream"]
    assert probe(lab, base, "--context-only").returncode == 0
    source = lab / "web/src/main.ts"
    source.write_text("export const version = 2")
    target = commit(lab)
    expected = hashlib.sha256(build_context(lab, target)).hexdigest()
    subprocess.run(["git", "tag", "-a", "v2", "-m", "release"], cwd=lab, check=True)
    source.write_text("export const version = 3")
    head = commit(lab)
    source.write_text("local edits")
    for ref in (target, "v2"):
        result = probe(lab, ref, "--context-only")
        assert result.returncode == 0, result.stderr
        assert target in result.stdout and expected in result.stdout
        current = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=lab)
        assert current.decode().strip() == head
        assert source.read_text() == "local edits"
        assert (lab / "deploy/overlay.json").read_bytes() == lock
    with pytest.raises(ValueError, match="differs from upstream"):
        context(lab)


def test_fetched_incompatible_tag_never_replaces_pin(lab, monkeypatch):
    lock = (lab / "deploy/overlay.json").read_bytes()
    (lab / "package-lock.json").unlink()
    (lab / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'")
    target = commit(lab)
    upstream = lab / "upstream.git"
    subprocess.run(["git", "clone", "--bare", "-q", lab, upstream], check=True)
    subprocess.run(["git", "tag", "v3"], cwd=upstream, check=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{upstream.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", UPSTREAM)
    result = probe(lab, "v3")
    assert result.returncode != 0
    assert target in result.stdout
    assert "missing dashboard inputs: package-lock.json" in result.stderr
    assert "pnpm-lock.yaml" in result.stderr
    assert not (lab / ".git/FETCH_HEAD").exists()
    assert not subprocess.check_output(["git", "tag"], cwd=lab)
    assert (lab / "deploy/overlay.json").read_bytes() == lock


def test_candidate_still_checks_digest_for_pinned_commit(lab):
    lock = lab / "deploy/overlay.json"
    data = json.loads(lock.read_bytes())
    data["dashboard"]["context_sha256"] = "0" * 64
    lock.write_text(json.dumps(data))
    result = probe(lab, data["dashboard"]["upstream"], "--context-only")
    assert result.returncode != 0 and "context SHA-256" in result.stderr


def test_candidate_rejects_revision_expressions_and_output(lab):
    result = probe(lab, "HEAD~1", "--context-only")
    assert result.returncode != 0 and "tag or full commit SHA" in result.stderr
    assert probe(lab, "v2", "release.tar").returncode == 2
    assert not (lab / "release.tar").exists()
