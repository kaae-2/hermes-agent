"""Build the minimal CapRover context without walking the working directory."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile

UPSTREAM = "https://github.com/NousResearch/hermes-agent.git"
ROOT = Path(__file__).resolve().parents[1]
# tsc includes tests and Tailwind scans even non-imported files in web/.
COMMON_INPUTS = ("package.json", "apps/shared", "web")
NPM_INPUTS = ("package-lock.json",)
PNPM_OPTIONAL = ("scripts/vitest-worker-slots.mjs",)
PNPM_INPUTS = (
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "pm/lock.json",
    ".npmrc",
    "scripts/build/web.mjs",
    "scripts/build/frontend-common.mjs",
    "scripts/build/freshness.mjs",
)
NPMRC = {".npmrc", "web/.npmrc", "apps/shared/.npmrc"}
SUFFIXES = {
    ".md",
    ".js",
    ".mjs",
    ".json",
    ".html",
    ".ts",
    ".tsx",
    ".css",
    ".woff2",
    ".ico",
}


def build_context(root: Path, base: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("dashboard upstream must be a full Git commit")
    git = ["git", "-C", str(root)]
    subprocess.run([*git, "cat-file", "-e", base + "^{commit}"], check=True)
    return _archive_context(root, root, base, check_checkout=True)


def _recipe(root: Path, pnpm: bool) -> bytes:
    recipe = (root / "Dockerfile.caprover").read_bytes()
    node = b"node:22-bookworm-slim"
    if pnpm:
        # Share the entire runtime stage, including its image pin and entrypoint.
        builder = (root / "deploy/Dockerfile.pnpm").read_bytes()
        _, marker, runtime = recipe.partition(b"\nFROM nousresearch/")
        recipe = builder + marker + runtime
        node = b"node:26-bookworm-slim"
    images = re.findall(rb"^FROM (\S+)", recipe, re.MULTILINE)
    names = (node, b"nousresearch/hermes-agent")
    if len(images) != len(names) or not all(
        re.fullmatch(name + rb"@sha256:[0-9a-f]{64}", image)
        for name, image in zip(names, images)
    ):
        raise ValueError("expected digest-pinned Node and Hermes images")
    return recipe


def _archive_context(
    root: Path, repo: Path, base: str, *, check_checkout: bool = False
) -> bytes:
    git = ["git", "-C", str(repo)]
    candidates = (*COMMON_INPUTS, *NPM_INPUTS, *PNPM_INPUTS, *PNPM_OPTIONAL)
    paths = subprocess.check_output(
        [*git, "ls-tree", "--name-only", base, "--", *candidates],
        text=True,
    ).splitlines()
    pnpm = "pnpm-lock.yaml" in paths
    if pnpm and "package-lock.json" in paths:
        raise ValueError("ambiguous dashboard inputs: both npm and pnpm lockfiles")
    inputs = COMMON_INPUTS + (PNPM_INPUTS if pnpm else NPM_INPUTS)
    if pnpm:
        inputs += tuple(name for name in PNPM_OPTIONAL if name in paths)
    missing = sorted(set(inputs) - set(paths))
    if missing:
        raise ValueError(f"missing dashboard inputs: {', '.join(missing)}")
    # Also reject a tracked switch of package manager in the release checkout.
    other_lock = "package-lock.json" if pnpm else "pnpm-lock.yaml"
    diff = [*git, "diff", "--quiet", base, "--", *inputs, *PNPM_OPTIONAL, other_lock]
    if check_checkout and subprocess.run(diff).returncode:
        raise ValueError(
            "dashboard differs from upstream pin; review the source delta before packaging"
        )
    recipe = _recipe(root, pnpm)
    descriptor = (root / "captain-definition").read_bytes()
    if json.loads(descriptor) != {
        "schemaVersion": 2,
        "dockerfilePath": "./Dockerfile.caprover",
        "containerHttpPort": 9119,
    }:
        raise ValueError("unexpected CapRover descriptor or dashboard port")

    archive = subprocess.check_output([*git, "archive", base, "--", *inputs])
    files = {"Dockerfile.caprover": recipe, "captain-definition": descriptor}
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        for entry in source:
            if entry.isdir():
                continue
            path = Path(entry.name)
            allowed = path.suffix in SUFFIXES and not any(
                p.startswith(".") for p in path.parts
            )
            # Keep the license with the bundled JetBrains Mono web fonts.
            if entry.name == "web/public/fonts-terminal/JetBrainsMono-OFL.txt":
                allowed = True
            if pnpm and (entry.name in PNPM_INPUTS or entry.name in NPMRC):
                allowed = True
            if (
                not entry.isfile()
                or path.is_absolute()
                or "node_modules" in path.parts
                or not allowed
            ):
                raise ValueError(f"unreviewed dashboard input: {entry.name}")
            data = source.extractfile(entry).read()
            if entry.name in NPMRC:
                settings = [
                    line
                    for line in data.splitlines()
                    if line and not line.startswith(b"#")
                ]
                if settings != [b"engine-strict=true"]:
                    raise ValueError(f"unreviewed npm settings: {entry.name}")
            files[entry.name] = data

    if pnpm:
        required = {
            *PNPM_INPUTS,
            *NPMRC,
            "web/package.json",
            "apps/shared/package.json",
            "web/src/lib/api.test.ts",
            "web/public/favicon.ico",
        }
        missing = sorted(required - files.keys())
        if missing:
            raise ValueError(f"missing dashboard inputs: {', '.join(missing)}")
        pin = json.loads(files["pm/lock.json"])["packages"]["pnpm"]
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", pin["version"]):
            raise ValueError("expected an exact pnpm version in pm/lock.json")

    # Fixed ordering, permissions, uid/gid and mtime independent of checkout.
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as package:
        for name, data in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            package.addfile(member, io.BytesIO(data))
    return output.getvalue()


def _resolve_candidate(root: Path, target: str, lab: Path) -> tuple[Path, str]:
    ref = target
    if not re.fullmatch("[0-9a-f]{40}", target):
        ref = f"refs/tags/{target}"
        if subprocess.run(["git", "check-ref-format", ref]).returncode:
            raise ValueError("expected an upstream tag or full commit SHA")

    local = subprocess.run(
        ["git", "-C", root, "rev-parse", "--verify", "--quiet", ref + "^{commit}"],
        capture_output=True,
        text=True,
    )
    if local.returncode == 0:
        return root, local.stdout.strip()

    # Keep FETCH_HEAD, shallow boundaries and tags out of the checkout.
    subprocess.run(["git", "init", "--bare", "-q", lab], check=True)
    git = ["git", "-C", lab]
    subprocess.run([*git, "fetch", "--no-tags", "--depth=1", UPSTREAM, ref], check=True)
    base = subprocess.check_output(
        [*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"], text=True
    ).strip()
    return lab, base


def context(root: Path, candidate: str | None = None) -> bytes:
    pin = json.loads((root / "deploy/overlay.json").read_bytes())["dashboard"]
    base = pin["upstream"]
    if candidate is None:
        payload = build_context(root, base)
    else:
        with tempfile.TemporaryDirectory() as lab:
            repo, base = _resolve_candidate(root, candidate, Path(lab))
            print(
                f"Dashboard candidate {candidate} -> {base} (pinned {pin['upstream']})",
                flush=True,
            )
            payload = _archive_context(root, repo, base)

    digest = hashlib.sha256(payload).hexdigest()
    if base == pin["upstream"] and digest != pin["context_sha256"]:
        raise ValueError(
            f"review the changed inputs and recipe before pinning context SHA-256 {digest}"
        )
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new .tar file")
    parser.add_argument(
        "--candidate", help="test a tag or full SHA against the local recipe"
    )
    args = parser.parse_args()
    try:
        payload = context(ROOT, args.candidate)
        with args.output.open("xb") as dest:
            dest.write(payload)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
    ) as error:
        parser.exit(1, f"Cannot package dashboard: {error}\n")
    digest = hashlib.sha256(payload).hexdigest()
    if args.candidate is None:
        print(f"{digest}  {args.output}")
    else:
        print(f"Candidate context SHA-256 {digest} (pins unchanged)")
