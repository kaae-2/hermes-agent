# Hermes deployment source

This small Git repository builds a CapRover upload and separately verifies
the readable-alerts backport for v0.17. Neither command deploys. The upstream
source is [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent).
The build fetches the selected Git objects into disposable directories.
It needs no fork checkout, fork remote, running installation or credentials.

## Create the repository from the fork

Skip this section if you already have the export. From the fork root run

```sh
python3 deploy/thin_export.py ../hermes-deployment
cd ../hermes-deployment
git log -1
git status --short
```

Choose a new directory outside the fork. The exporter reads only selected
regular files from the current commit. Commit reviewed changes first.
It creates a local `main` branch with one independent commit, records the
source SHA in its message and prints the new commit ID. Repeating the export
from the same revision produces the same ID. No remote, workflow, fork
history, staged-input receipt or runtime data is included. Review the
tracked example environment file before distribution. Keep real values
outside Git.

## Verify and build from the deployment repository

Use Linux, Python 3.10+, Git 2.28+, Bash, jq and GNU coreutils. Full checks
also use Docker, OpenSSL and uv with Python 3.12. Public Git objects, pinned
images and locked dependencies require network access or local mirrors
and caches. Run from the repository root with new output paths.

```sh
# Quick checks without Docker or dependency installation
python3 deploy/package.py ../inspect.tar
bash backports/readable-alerts-v017/verify.sh --check-only

# Full checks
bash backports/readable-alerts-v017/verify.sh public
bash deploy/verify.sh ../verified.tar
```

Only use the verified tar for CapRover. The quick tar checks the normalized
context against `deploy/overlay.json`. The full build also runs the dashboard
API tests and probes gateway authorization, dashboard login and served
JavaScript with no network or persistent data mounted in the test container.
Omit the output path to discard the tar. The source commit and both Docker
image digests are independent pins. Only the dashboard bundle replaces
files in the published runtime.

The alerts check verifies the patch, exact four target paths, patched hashes
and reverse application. Full mode runs the offline behavior tests against
the clean public base. The patch is separate from the image. Compact notices
can still leave details in agent history and logs.

## Review upgrades

```sh
# Baseline. Substitute a release tag or full candidate SHA for the first probe.
pin=$(jq -r .dashboard.upstream deploy/overlay.json)
bash deploy/verify.sh --candidate "$pin" --context-only
# After reviewing the resolved upstream commit, run its build scripts.
bash deploy/verify.sh --candidate "$pin"
```

Compare the resolved SHA with upstream. Local Git objects and tags take
precedence. Check the workspace manifests, lockfile, shared package, web
tree and recipe together. Stop on unknown inputs or a package manager
mismatch. Candidate checks print a digest and leave pins untouched.
Review any image changes by digest. Record the approved full SHA and
context SHA-256 together in `deploy/overlay.json`, then repeat both full
checks before committing. A recipe change at the same pin reports the
proposed digest on failure. Review the diff before accepting it.

For an alerts port, review the new public base and patch separately. Check
the four file diffs, regenerate `PUBLIC-OUTPUT-SHA256` in the patched tree
in its original path order and update both artifact hashes and the commit
in the lock. Require a passing full alerts check. Retire a workaround once
the stock release passes its behavior checks.

## Release and recovery

Keep the verified tar, its SHA-256, the deployment commit and a separate
backup of the app settings and `/opt/data` volume for each release. For an
independent offline copy of deployment history run
`git bundle create ../deployment.bundle --all`. This excludes upstream
objects, Docker layers and dependencies. Keep the tar and built image
available if upstream access is lost.

Use one CapRover instance, HTTP port 9119, persistent storage at `/opt/data`,
HTTPS and authenticated dashboard access. Configure the app separately
using `.env.caprover.example`. Disable the dashboard after setup if unused.
Keep the Docker socket unmounted and the API off unless explicitly needed.

To recover source, run `git clone ../deployment.bundle recovered` and check
out the recorded deployment commit there. Rebuild and compare the tar
digest to the release record, or verify the saved tar directly with
`sha256sum`. Roll back using the last verified package and compatible
settings. If a migration changed the volume format, stop writes and restore
a matching backup before starting the old version. Confirm gateway health,
login and state in an isolated restore before switching traffic.
