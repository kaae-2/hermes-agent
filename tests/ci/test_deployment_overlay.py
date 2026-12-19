"""Public deployment checks using only temporary Git data and synthetic files."""

import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile

import pytest

from deploy.package import ROOT, build_context, context


def commit(root):
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "Synthetic upstream"], cwd=root, check=True)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()


@pytest.fixture
def checkout(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for key, value in (
        ("user.name", "Test"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(
            ["git", "config", "--local", key, value], cwd=tmp_path, check=True
        )
    for name in (
        "package.json",
        "package-lock.json",
        "web/src/main.ts",
        "apps/shared/src/index.ts",
        ".github/workflows/test.yml",
        "scripts/example.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    base = commit(tmp_path)
    for name in ("Dockerfile.caprover", "captain-definition"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    (tmp_path / "deploy").mkdir()
    lock = json.loads((ROOT / "deploy/overlay.json").read_bytes())
    lock["dashboard"]["upstream"] = base
    (tmp_path / "deploy/overlay.json").write_text(json.dumps(lock))
    return tmp_path


def test_reproducible_context_is_limited_to_pinned_inputs(checkout):
    pin = checkout / "deploy/overlay.json"
    lock = json.loads(pin.read_bytes())
    with pytest.raises(ValueError, match="context SHA-256"):
        context(checkout)
    first = build_context(checkout, lock["dashboard"]["upstream"])
    lock["dashboard"]["context_sha256"] = hashlib.sha256(first).hexdigest()
    pin.write_text(json.dumps(lock))
    (checkout / "web/.env").write_text("UNTRACKED=marker")
    (checkout / "web/src/extra.ts").write_text("untracked")
    assert context(checkout) == first
    with tarfile.open(fileobj=io.BytesIO(first)) as package:
        assert set(package.getnames()) == {
            "Dockerfile.caprover",
            "captain-definition",
            "package.json",
            "package-lock.json",
            "web/src/main.ts",
            "apps/shared/src/index.ts",
        }
        assert all(m.isfile() and m.mtime == 0 for m in package)


@pytest.mark.parametrize(
    "name,match",
    [
        ("web/src/main.ts", "differs from upstream"),
        ("package-lock.json", "differs from upstream"),
        ("captain-definition", "descriptor"),
        ("Dockerfile.caprover", "digest-pinned"),
    ],
)
def test_unreviewed_upgrade_rejected(checkout, name, match):
    (checkout / name).write_text(
        "FROM node:latest" if name.startswith("Dockerfile") else "[]"
    )
    with pytest.raises(ValueError, match=match):
        context(checkout)


def test_mutable_source_ref_and_symlink_are_rejected(checkout):
    with pytest.raises(ValueError, match="full Git commit"):
        build_context(checkout, "HEAD")
    link = checkout / "web/src/alias.ts"
    try:
        link.symlink_to("main.ts")
    except OSError:
        pytest.skip("symlinks unavailable")
    base = commit(checkout)
    with pytest.raises(ValueError, match="unreviewed dashboard input"):
        build_context(checkout, base)


@pytest.mark.parametrize("name", ["compatibility.patch", "PUBLIC-OUTPUT-SHA256"])
def test_alert_drift_stops_before_fetch_or_install(checkout, name):
    if not all(shutil.which(tool) for tool in ("bash", "jq", "sha256sum")):
        pytest.skip("public alert verification requires bash, jq and sha256sum")
    folder = Path("backports/readable-alerts-v017")
    artifact = shutil.copytree(ROOT / folder, checkout / folder)
    (artifact / name).write_text("unexpected change\n")
    result = subprocess.run(
        ["bash", artifact / "verify.sh", "public"],
        cwd=checkout,
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert f"{name}: FAILED" in result.stdout
