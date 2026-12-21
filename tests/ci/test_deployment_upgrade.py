"""Probe real Git objects in a synthetic repository without network or Docker."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile

import pytest

from deploy.package import ROOT, UPSTREAM, build_context, context
from tests.ci.test_deployment_overlay import checkout as checkout, commit


@pytest.fixture
def lab(checkout, monkeypatch):
    if not shutil.which("bash") or not shutil.which("python3"):
        pytest.skip("deployment verification requires Bash and python3")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for name in ("package.py", "verify.sh", "Dockerfile.pnpm"):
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


@pytest.fixture
def pnpm(lab):
    (lab / "package-lock.json").unlink()
    files = {
        "pnpm-lock.yaml": "lockfileVersion: '9.0'",
        "pnpm-workspace.yaml": "packages: [web, apps/*]",
        "pm/lock.json": '{"packages":{"pnpm":{"version":"12.15.0"}}}',
        ".npmrc": "# Enforce engines\nengine-strict=true\n",
        "web/.npmrc": "engine-strict=true",
        "apps/shared/.npmrc": "engine-strict=true",
        "web/package.json": "{}",
        "apps/shared/package.json": "{}",
        "web/src/lib/api.test.ts": "test",
        "web/public/favicon.ico": "icon",
        "web/public/fonts-terminal/JetBrainsMono-OFL.txt": "font license",
        "scripts/build/web.mjs": "build",
        "scripts/build/frontend-common.mjs": "shared",
        "scripts/build/freshness.mjs": "receipt",
    }
    for name, content in files.items():
        path = lab / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (lab / "scripts/build/unrelated.mjs").write_text("excluded")
    (lab / "pm/unrelated.json").write_text("{}")
    return files


def test_fetched_pnpm_tag_uses_reviewed_inputs_and_same_runtime(lab, pnpm, monkeypatch):
    lock = (lab / "deploy/overlay.json").read_bytes()
    helper = "scripts/vitest-worker-slots.mjs"
    pnpm[helper] = "export function workerSlotLimit() {}"
    (lab / helper).write_text(pnpm[helper])
    target = commit(lab)
    payload = build_context(lab, target)
    with tarfile.open(fileobj=io.BytesIO(payload)) as package:
        assert set(package.getnames()) == {
            *pnpm,
            "Dockerfile.caprover",
            "captain-definition",
            "package.json",
            "web/src/main.ts",
            "apps/shared/src/index.ts",
        }
        recipe = package.extractfile("Dockerfile.caprover").read()
        runtime = (
            (lab / "Dockerfile.caprover").read_bytes().split(b"FROM nousresearch/")[1]
        )
        assert recipe.endswith(b"FROM nousresearch/" + runtime)
        assert b"pnpm install --frozen-lockfile" in recipe
        assert b"pnpm test src/lib/api.test.ts" in recipe
        assert b"pnpm run build" in recipe
        for name, content in pnpm.items():
            assert package.extractfile(name).read() == content.encode()
    upstream = lab / "upstream.git"
    subprocess.run(["git", "clone", "--bare", "-q", lab, upstream], check=True)
    subprocess.run(["git", "tag", "v3"], cwd=upstream, check=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{upstream.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", UPSTREAM)
    (lab / "pm/lock.json").write_text("dirty")
    result = probe(lab, "v3", "--context-only")
    assert result.returncode == 0, result.stderr
    assert (
        target in result.stdout and hashlib.sha256(payload).hexdigest() in result.stdout
    )
    assert (lab / "pm/lock.json").read_text() == "dirty"
    assert not (lab / ".git/FETCH_HEAD").exists()
    assert not subprocess.check_output(["git", "tag"], cwd=lab)
    assert (lab / "deploy/overlay.json").read_bytes() == lock


@pytest.mark.parametrize(
    "path",
    ["pnpm-lock.yaml", "pnpm-workspace.yaml", "pm/lock.json", "scripts/build/web.mjs"],
)
def test_pnpm_promotion_checks_tracked_inputs(lab, pnpm, path):
    target = commit(lab)
    payload = context(lab, target)
    lock = lab / "deploy/overlay.json"
    data = json.loads(lock.read_bytes())
    data["dashboard"].update(
        upstream=target, context_sha256=hashlib.sha256(payload).hexdigest()
    )
    lock.write_text(json.dumps(data))
    assert context(lab) == payload
    (lab / path).write_text("dirty")
    with pytest.raises(ValueError, match="differs from upstream"):
        context(lab)


@pytest.mark.parametrize(
    "path,content,match",
    [
        ("package-lock.json", "{}", "both npm and pnpm"),
        ("pnpm-workspace.yaml", None, "missing dashboard inputs"),
        ("scripts/build/freshness.mjs", None, "missing dashboard inputs"),
        ("web/src/lib/api.test.ts", None, "missing dashboard inputs"),
        (
            "pm/lock.json",
            '{"packages":{"pnpm":{"version":"latest"}}}',
            "exact pnpm version",
        ),
        ("web/.npmrc", "registry=https://example.invalid", "unreviewed npm settings"),
        ("web/src/.npmrc", "engine-strict=true", "unreviewed dashboard input"),
        ("web/public/fonts-terminal/other.txt", "unexpected", "unreviewed dashboard input"),
        ("web/extra.yaml", "unexpected", "unreviewed dashboard input"),
        ("deploy/Dockerfile.pnpm", "FROM node:latest", "digest-pinned"),
    ],
)
def test_incompatible_pnpm_candidate_stops_before_build(
    lab, pnpm, path, content, match
):
    if content is None:
        (lab / path).unlink()
    else:
        (lab / path).write_text(content)
    result = probe(lab, commit(lab), "--context-only")
    assert result.returncode != 0 and match in result.stderr


def test_pnpm_allowlist_does_not_admit_symlinks(lab, pnpm):
    path = lab / "pnpm-lock.yaml"
    path.unlink()
    try:
        path.symlink_to("pnpm-workspace.yaml")
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError, match="unreviewed dashboard input"):
        context(lab, commit(lab))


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


@pytest.mark.skipif(not all(map(shutil.which, ("bash", "jq"))), reason="Linux installer workflow")
def test_installer_dispatch_works_without_fork_tags(tmp_path):
    import yaml

    root = ROOT
    job = yaml.safe_load((root / ".github/workflows/compatibility.yml").read_text())["jobs"]["upgrade"]
    step = next(s for s in job["steps"] if s.get("id") == "start")
    pin = json.loads((root / "deploy/overlay.json").read_bytes())["dashboard"]["upstream"]
    output = tmp_path / "outputs"
    for ref, expected in [("", pin), ("a" * 40, "a" * 40), ("v1.0.8", "v1.0.8"),
                          ("v2026.1.1.2", "v2026.1.1.2"), ("-x", None), ("v1.0.8\nref=other", None)]:
        output.unlink(missing_ok=True)
        result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root,
                                env=dict(os.environ, REF=ref, GITHUB_OUTPUT=str(output)))
        assert (result.returncode == 0) == bool(expected)
        if expected:
            assert output.read_text() == f"ref={expected}\n"
        else:
            assert not output.exists()
