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
INPUTS = ("package.json", "package-lock.json", "apps/shared", "web")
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
    # Refuse to silently discard a fork change when reconstructing from upstream.
    git = ["git", "-C", str(root)]
    subprocess.run([*git, "cat-file", "-e", base + "^{commit}"], check=True)
    if subprocess.run([*git, "diff", "--quiet", base, "--", *INPUTS]).returncode:
        raise ValueError(
            "dashboard differs from upstream pin; review the source delta before packaging"
        )
    return _archive_context(root, root, base)


def _archive_context(root: Path, repo: Path, base: str) -> bytes:
    recipe = (root / "Dockerfile.caprover").read_bytes()
    images = re.findall(rb"^FROM (\S+)", recipe, re.MULTILINE)
    names = (b"node:22-bookworm-slim", b"nousresearch/hermes-agent")
    if len(images) != len(names) or not all(
        re.fullmatch(name + rb"@sha256:[0-9a-f]{64}", image)
        for name, image in zip(names, images)
    ):
        raise ValueError("expected digest-pinned Node and Hermes images")
    descriptor = (root / "captain-definition").read_bytes()
    if json.loads(descriptor) != {
        "schemaVersion": 2,
        "dockerfilePath": "./Dockerfile.caprover",
        "containerHttpPort": 9119,
    }:
        raise ValueError("unexpected CapRover descriptor or dashboard port")

    git = ["git", "-C", str(repo)]
    paths = subprocess.check_output(
        [*git, "ls-tree", "--name-only", base, "--", *INPUTS, "pnpm-lock.yaml"],
        text=True,
    ).splitlines()
    missing = sorted(set(INPUTS) - set(paths))
    if missing:
        detail = (
            " (found pnpm-lock.yaml, recipe requires npm ci)"
            if "package-lock.json" in missing and "pnpm-lock.yaml" in paths
            else ""
        )
        raise ValueError(f"missing dashboard inputs: {', '.join(missing)}{detail}")
    archive = subprocess.check_output([*git, "archive", base, "--", *INPUTS])
    files = {"Dockerfile.caprover": recipe, "captain-definition": descriptor}
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        for entry in source:
            if entry.isdir():
                continue
            path = Path(entry.name)
            if (
                not entry.isfile()
                or path.is_absolute()
                or any(p.startswith(".") for p in path.parts)
                or "node_modules" in path.parts
                or path.suffix not in SUFFIXES
            ):
                raise ValueError(f"unreviewed dashboard input: {entry.name}")
            files[entry.name] = source.extractfile(entry).read()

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
