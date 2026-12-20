"""Export committed public deployment inputs to a new, unrelated Git repository."""

import argparse
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
ALERTS = "backports/readable-alerts-v017"
OPTIONAL = (
    "Dockerfile.caprover.pnpm",
    "deploy/Dockerfile.caprover.pnpm",
    "deploy/Dockerfile.pnpm",
    "deploy/pnpm.py",
    "deploy/pnpm.sh",
    "deploy/package_pnpm.py",
)
# Source -> destination. In particular, never copy the staged-input verifier,
# its receipt, the whole deploy directory, or the fork's Git configuration.
FILES = {
    name: name
    for name in (
        "LICENSE",
        ".env.caprover.example",
        "captain-definition",
        "Dockerfile.caprover",
        "deploy/overlay.json",
        "deploy/smoke.py",
        "deploy/verify.sh",
        f"{ALERTS}/compatibility.patch",
        f"{ALERTS}/PUBLIC-OUTPUT-SHA256",
        f"{ALERTS}/test_readable_alerts.py",
    )
} | {
    "deploy/package.py": "deploy/dashboard.py",
    "deploy/thin/package.py": "deploy/package.py",
    "deploy/thin/upgrade.py": "deploy/upgrade.py",
    "deploy/thin/gitignore": ".gitignore",
    "docs/deployment/thin.md": "README.md",
    f"{ALERTS}/rk1_alert_guard.py": f"{ALERTS}/alert_guard.py",
    "deploy/thin/alerts.sh": f"{ALERTS}/verify.sh",
}


def export(root: Path, destination: Path) -> str:
    # Ignore ambient Git identities, template hooks, filters and repository
    # overrides (including a parent process's GIT_DIR or GIT_INDEX_FILE).
    env = dict(
        PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull
    )

    def git(repo, *args):
        return subprocess.check_output(["git", "-C", repo, *args], env=env)

    if destination.resolve().is_relative_to(root.resolve()):
        raise ValueError("choose a new directory outside the source checkout")
    revision = git(root, "rev-parse", "HEAD").decode().strip()
    # Resolve exact names only. Include optional pnpm support when present
    # without admitting arbitrary scripts, local overrides or nested trees.
    tree = git(root, "ls-tree", "-z", revision, "--", *FILES, *OPTIONAL)
    blobs = {}
    for entry in tree.split(b"\0")[:-1]:
        info, name = entry.decode().split("\t")
        mode, kind, oid = info.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError(f"non-regular committed input: {name}")
        blobs[name] = (oid, 0o755 if mode == "100755" else 0o644)
    missing = FILES.keys() - blobs.keys()
    if missing:
        raise ValueError(f"missing committed inputs: {sorted(missing)}")

    destination.mkdir()
    git(destination, "init", "-q", "--template=", "-b", "main")
    for name, (oid, mode) in blobs.items():
        path = destination / FILES.get(name, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(git(root, "cat-file", "blob", oid))
        path.chmod(mode)
    git(destination, "add", "-f", "--", *(FILES.get(name, name) for name in blobs))
    stamp = git(root, "show", "-s", "--format=%ct", revision).decode().strip()
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "Hermes deployment export"
        env[f"GIT_{role}_EMAIL"] = "export@example.invalid"
        env[f"GIT_{role}_DATE"] = f"@{stamp} +0000"
    git(destination, "commit", "-qm", f"Export public deployment from {revision}")
    return git(destination, "rev-parse", "HEAD").decode().strip()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    try:
        print(export(ROOT, parser.parse_args().destination))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Cannot export deployment: {error}\n")
