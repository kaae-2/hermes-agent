"""Qualify, promote or roll back a dashboard pin in the exported repository."""

import argparse
from contextlib import closing
import hashlib
import http.client
import json
from pathlib import Path
import re
import subprocess
import tempfile

from dashboard import ROOT, UPSTREAM

LOCK = Path("deploy/overlay.json")
SHA = re.compile("[0-9a-f]{40}")
DIGEST = re.compile("[0-9a-f]{64}")
# Hermes stable SemVer excludes the old four-digit CalVer tags.
STABLE = re.compile(r"v(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]*)){2}")
SMOKE = "Isolated gateway, authenticated dashboard and served JavaScript passed"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def latest() -> str:
    # Ignore all URLs and mutable target branches in the release metadata.
    with closing(http.client.HTTPSConnection("api.github.com", timeout=20)) as api:
        api.request(
            "GET",
            "/repos/NousResearch/hermes-agent/releases/latest",
            headers={"User-Agent": "hermes-dashboard-upgrade"},
        )
        response = api.getresponse()
        if response.status != 200:
            raise ValueError(f"stable release lookup returned HTTP {response.status}")
        release = json.loads(response.read())
    if (
        release["draft"] is not False
        or release["prerelease"] is not False
        or not STABLE.fullmatch(release["tag_name"])
    ):
        raise ValueError("expected a published stable Hermes release")
    return release["tag_name"]


def resolve(target: str) -> str:
    if SHA.fullmatch(target):
        return target
    if not STABLE.fullmatch(target):
        raise ValueError("expected a stable vMAJOR.MINOR.PATCH tag or full commit SHA")
    ref = f"refs/tags/{target}"
    peeled = ref + "^{}"
    rows = git("ls-remote", "--tags", UPSTREAM, ref, peeled).splitlines()
    refs = {}
    for row in rows:
        oid, name = row.split("\t")
        if name not in (ref, peeled) or name in refs or not SHA.fullmatch(oid):
            raise ValueError("unexpected upstream tag response")
        refs[name] = oid
    if ref not in refs:
        raise ValueError(f"missing upstream tag {target}")
    return refs.get(peeled, refs[ref])


def encode(value):
    return (json.dumps(value, indent=2) + "\n").encode()


def clean_head():
    if git("status", "--porcelain"):
        raise ValueError("start from a clean deployment checkout")
    return git("rev-parse", "HEAD")


def verify(
    root: Path, upstream: str, pinned: str, *, output: Path | None = None
) -> str:
    """Require the resolver, package and smoke results from one full verification."""
    args = ["--candidate", upstream] if output is None else [output]
    result = subprocess.run(
        ["bash", "deploy/verify.sh", *args], cwd=root, text=True, stdout=subprocess.PIPE
    )
    print(result.stdout, end="")
    result.check_returncode()
    lines = result.stdout.splitlines()
    resolution = f"Dashboard candidate {upstream} -> {upstream} (pinned {pinned})"
    if [s for s in lines if s.startswith("Dashboard candidate ")] != [resolution]:
        raise ValueError("missing or inconsistent upstream resolution")
    if lines.count(SMOKE) != 1:
        raise ValueError("missing or ambiguous smoke verification")
    reports = [s for s in lines if s.startswith("Candidate context ")]
    if output is None:
        match = re.fullmatch(
            r"Candidate context SHA-256 ([0-9a-f]{64}) \(pins unchanged\)",
            "\n".join(reports),
        )
        if not match:
            raise ValueError("missing or ambiguous candidate digest")
        return match[1]

    # package.py reports the input, then verify.sh hashes the released copy.
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    inputs = [s for s in lines if s.endswith("/context.tar")]
    outputs = [s for s in lines if s.endswith(f"  {output}")]
    if (
        reports
        or len(inputs) != 1
        or not inputs[0].startswith(f"{digest}  ")
        or outputs != [f"{digest}  {output}"]
    ):
        raise ValueError("missing or inconsistent pinned verification digests")
    return digest


def qualify(stage: Path | None, target: str) -> None:
    deployment = clean_head()
    overlay = json.loads((ROOT / LOCK).read_bytes())
    pin = overlay["dashboard"]
    if not SHA.fullmatch(pin["upstream"]) or not DIGEST.fullmatch(
        pin["context_sha256"]
    ):
        raise ValueError("invalid dashboard pin")
    upstream = resolve(target)
    print(f"{target} -> {upstream} (pinned {pin['upstream']})", flush=True)
    if upstream == pin["upstream"]:
        print("Already pinned. Skipping verification.")
        return
    if stage is None:
        return
    if stage.exists() or stage.is_symlink():
        raise ValueError("choose a new staging directory")
    digest = verify(ROOT, upstream, pin["upstream"])
    if deployment != clean_head():
        raise ValueError("deployment changed during qualification")
    pin.update(upstream=upstream, context_sha256=digest)
    stage.mkdir(mode=0o700)
    (stage / "overlay.json").write_bytes(encode(overlay))
    (stage / "qualification.json").write_bytes(
        encode({
            "deployment": deployment,
            "target": target,
            "upstream": upstream,
            "context_sha256": digest,
            "smoke": SMOKE,
        })
    )
    print(f"Qualified {target} in {stage}. Pins unchanged.")


def replace_lock(expected, replacement):
    lock = ROOT / LOCK
    with tempfile.TemporaryDirectory(dir=lock.parent) as lab:
        new = Path(lab) / lock.name
        new.write_bytes(replacement)
        if lock.is_symlink() or lock.read_bytes() != expected:
            raise ValueError("deployment pins changed")
        new.replace(lock)


def promote(stage: Path) -> None:
    for path in (stage / "verified.tar", stage / "rollback.json"):
        if path.exists() or path.is_symlink():
            raise ValueError(f"refusing to overwrite {path}")
    record = json.loads((stage / "qualification.json").read_bytes())
    deployment = clean_head()
    if record["deployment"] != deployment or record["smoke"] != SMOKE:
        raise ValueError("missing or stale qualification")
    upstream = resolve(record["target"])
    digest = record["context_sha256"]
    if upstream != record["upstream"] or not DIGEST.fullmatch(digest):
        raise ValueError("candidate no longer matches qualification")

    original = (ROOT / LOCK).read_bytes()
    overlay = json.loads(original)
    pin = overlay["dashboard"]
    if upstream == pin["upstream"]:
        raise ValueError("already pinned")
    pin.update(upstream=upstream, context_sha256=digest)
    proposed = encode(overlay)
    if (stage / "overlay.json").read_bytes() != proposed:
        raise ValueError("proposed pins disagree with qualification")

    # Run only the deployment checkout's own scripts, never code from the stage.
    # The ordinary pinned verifier emits its tar only after the runtime probe.
    with tempfile.TemporaryDirectory() as lab:
        repo = Path(lab) / "deployment"
        git("checkout-index", "--all", f"--prefix={repo}/")
        git("init", "-q", "--template=", repo)
        (repo / LOCK).write_bytes(proposed)
        output = Path(lab) / "verified.tar"
        if verify(repo, upstream, upstream, output=output) != digest:
            raise ValueError("candidate and pinned verification disagree")
        if clean_head() != deployment:
            raise ValueError("deployment changed during verification")
        with (stage / "verified.tar").open("xb") as dest:
            dest.write(output.read_bytes())
    with (stage / "rollback.json").open("xb") as dest:
        dest.write(
            encode({
                "deployment": deployment,
                "previous_sha256": hashlib.sha256(original).hexdigest(),
                "promoted_sha256": hashlib.sha256(proposed).hexdigest(),
            })
        )
    replace_lock(original, proposed)
    print(f"Promoted {upstream}. Review {LOCK}.")
    print(f"{digest}  {stage / 'verified.tar'}")


def rollback(stage: Path) -> None:
    record = json.loads((stage / "rollback.json").read_bytes())
    deployment = record["deployment"]
    current = (ROOT / LOCK).read_bytes()
    if (
        not SHA.fullmatch(deployment)
        or hashlib.sha256(current).hexdigest() != record["promoted_sha256"]
    ):
        raise ValueError("current pins do not match this promotion")
    git("merge-base", "--is-ancestor", deployment, "HEAD")
    git("diff", "--cached", "--quiet", "--", LOCK)
    previous = subprocess.check_output(
        ["git", "show", f"{deployment}:{LOCK}"], cwd=ROOT
    )
    if hashlib.sha256(previous).hexdigest() != record["previous_sha256"]:
        raise ValueError("previous pins disagree with rollback record")
    replace_lock(current, previous)
    print(f"Restored {LOCK} from {deployment}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("check", "resolve a candidate without building"),
        ("qualify", "build and smoke-test a candidate in a new stage"),
        ("promote", "verify the proposed pins and update the local overlay"),
        ("rollback", "restore the previous local overlay from Git"),
    ):
        command = commands.add_parser(action, help=help_text)
        if action != "check":
            command.add_argument("stage", type=Path)
        if action in ("check", "qualify"):
            command.add_argument(
                "--candidate", help="stable tag or full SHA (default: latest stable)"
            )
    args = parser.parse_args()
    try:
        stage = args.stage.absolute() if args.action != "check" else None
        if stage and stage.resolve().is_relative_to(ROOT):
            raise ValueError("stage outside the deployment checkout")
        if args.action in ("check", "qualify"):
            qualify(stage, args.candidate if args.candidate is not None else latest())
        elif args.action == "promote":
            promote(stage)
        else:
            rollback(stage)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        http.client.HTTPException,
        subprocess.CalledProcessError,
    ) as error:
        parser.exit(1, f"Cannot {args.action}: {error}\n")


if __name__ == "__main__":
    main()
