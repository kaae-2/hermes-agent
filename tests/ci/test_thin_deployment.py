"""Exercise the committed export and its entry points using only local Git."""

import hashlib
import json
import shutil
import subprocess
import sys

import pytest

from deploy.package import ROOT, UPSTREAM, build_context
from deploy.thin_export import ALERTS, FILES, export
from tests.ci.test_deployment_overlay import checkout as checkout, commit


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


@pytest.fixture
def source(checkout, monkeypatch):
    # Reuse a tiny upstream tree, then commit a fork with both public and
    # excluded inputs. Only the upstream object store will be available later.
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    remote = checkout.parent / (checkout.name + "-upstream.git")
    git(checkout, "clone", "-q", "--bare", ".", remote)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{remote.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", UPSTREAM)
    lock = checkout / "deploy/overlay.json"
    data = json.loads(lock.read_bytes())
    pin = data["dashboard"]
    pin["context_sha256"] = hashlib.sha256(
        build_context(checkout, pin["upstream"])
    ).hexdigest()
    lock.write_text(json.dumps(data))
    for name in (*FILES, "deploy/thin_export.py"):
        if not (checkout / name).exists():
            (checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, checkout / name)
    for name in (
        ".env",
        "deploy/pnpm-local.sh",
        f"{ALERTS}/OUTPUT-SHA256",
        f"{ALERTS}/verify.sh",
        f"{ALERTS}/RECEIPT.md",
    ):
        (checkout / name).write_text("excluded marker")
    (checkout / "Dockerfile.caprover.pnpm").write_text("optional recipe")
    commit(checkout)
    (checkout / ".env.caprover.example").write_text("excluded marker")
    return checkout


def test_reproducible_public_history_only(source, tmp_path_factory):
    lab = tmp_path_factory.mktemp("exports")
    repo = lab / "one"
    first = subprocess.check_output(
        [sys.executable, source / "deploy/thin_export.py", repo], text=True
    ).strip()
    assert first == export(source, lab / "two") == git(repo, "rev-parse", "HEAD")
    assert git(repo, "rev-list", "--all", "--count") == "1"
    assert not git(repo, "remote") and not git(repo, "status", "--porcelain")
    assert (repo / "Dockerfile.caprover.pnpm").read_text() == "optional recipe"
    assert (repo / "README.md").is_file()
    for name in git(repo, "ls-files").splitlines():
        assert not name.startswith(("web/", "apps/", ".github/", "scripts/"))
        assert b"excluded marker" not in (repo / name).read_bytes()
    with pytest.raises(FileExistsError):
        export(source, repo)
    with pytest.raises(ValueError, match="outside"):
        export(source, source / "nested")


def test_rejects_committed_links(source, tmp_path_factory):
    path = source / "deploy/smoke.py"
    path.unlink()
    try:
        path.symlink_to("../.env")
    except OSError:
        pytest.skip("symlinks unavailable")
    commit(source)
    with pytest.raises(ValueError, match="non-regular"):
        export(source, tmp_path_factory.mktemp("links") / "out")


def test_pinned_build_and_candidate_use_upstream_only(source, tmp_path_factory):
    if not shutil.which("bash") or not shutil.which("python3"):
        pytest.skip("verification requires Bash and python3")
    lab = tmp_path_factory.mktemp("standalone")
    repo = lab / "deployment"
    export(source, repo)
    lock = repo / "deploy/overlay.json"
    data = json.loads(lock.read_bytes())
    pin = data["dashboard"]
    (source / "web/src/main.ts").write_text("export const candidate = true")
    candidate = commit(source)
    expected = hashlib.sha256(build_context(source, candidate)).hexdigest()
    remote = source.parent / (source.name + "-upstream.git")
    git(remote, "fetch", "-q", source, f"{candidate}:refs/tags/upgrade")
    source.rename(lab / "unavailable")

    package = [sys.executable, "deploy/package.py", lab / "verified-inputs.tar"]
    subprocess.run(package, cwd=repo, check=True)
    assert hashlib.sha256(package[-1].read_bytes()).hexdigest() == pin["context_sha256"]
    result = subprocess.check_output(
        ["bash", "deploy/verify.sh", "--candidate", "upgrade", "--context-only"],
        cwd=repo,
        text=True,
    )
    assert candidate in result and expected in result
    assert not git(repo, "status", "--porcelain")
    assert not git(repo, "tag") and not (repo / ".git/FETCH_HEAD").exists()

    package[-1].unlink()
    for key, value in (("context_sha256", "0" * 64), ("upstream", "upgrade")):
        pin[key] = value
        lock.write_text(json.dumps(data))
        result = subprocess.run(package, cwd=repo, capture_output=True, text=True)
        assert result.returncode and not package[-1].exists()
        assert (
            "context SHA-256" if key == "context_sha256" else "full Git commit"
        ) in result.stderr


def test_public_alerts_reject_drift_before_fetch(source, tmp_path_factory):
    if not all(shutil.which(tool) for tool in ("bash", "jq", "sha256sum")):
        pytest.skip("alerts verification requires Bash, jq and sha256sum")
    repo = tmp_path_factory.mktemp("alerts") / "deployment"
    export(source, repo)
    patch = repo / ALERTS / "compatibility.patch"
    patch.write_text("changed")
    result = subprocess.run(
        ["bash", patch.parent / "verify.sh", "--check-only"],
        cwd=repo,
        text=True,
        capture_output=True,
    )
    assert result.returncode and "compatibility.patch: FAILED" in result.stdout
