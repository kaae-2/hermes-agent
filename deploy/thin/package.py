"""Use upstream Git trees for both pinned builds and dashboard probes."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

from dashboard import ROOT, context


def package(output: Path, candidate: str | None) -> None:
    pin = json.loads((ROOT / "deploy/overlay.json").read_bytes())["dashboard"]
    if not re.fullmatch("[0-9a-f]{40}", pin["upstream"]):
        raise ValueError("dashboard upstream must be a full Git commit")
    # The fork's candidate resolver fetches missing objects in a temporary
    # bare repo. Its normal build path would require a full Hermes checkout.
    payload = context(ROOT, pin["upstream"] if candidate is None else candidate)
    digest = hashlib.sha256(payload).hexdigest()
    if candidate is None and digest != pin["context_sha256"]:
        raise ValueError(f"unexpected dashboard context SHA-256 {digest}")
    with output.open("xb") as dest:
        dest.write(payload)
    if candidate is None:
        print(f"{digest}  {output}")
    else:
        print(f"Candidate context SHA-256 {digest} (pins unchanged)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--candidate")
    args = parser.parse_args()
    try:
        package(args.output, args.candidate)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
    ) as error:
        parser.exit(1, f"Cannot package dashboard: {error}\n")
