# Readable background alerts: v0.17 compatibility receipt

- Registered worktree: `readable-alerts-20261216` (`fix/readable-background-alerts`).
- Registered base: `c32c6e8ac102d56cf26ad4e92a50fc50afa05cbe`.
- Starting HEAD and behavior reference: `884325af649ca106dd8b5ed4a3d92f0c1d96bb8d`.
- Target source of truth: the four byte-exact files in `.rk1-alert-backport-input`, not the files at HEAD or the upstream v0.17.0 tag.
- SHA-256 of `compatibility.patch`: `427f3369608c772395e706a2cbfef9a9462a9ff07160a4ac1f1cdca8f134b0ab`.
- SHA-256 of the supplied `SOURCE-SHA256`: `8f301baec7b65f11be14b5a79c223e304f9647ce90e28c36316335b6df52f81f`. `OUTPUT-SHA256` lists the four expected patched files.

## Scope

The patch changes only four paths in the v0.17 package: `gateway/run.py`,
`tools/process_registry.py`, `cli.py`, and `tui_gateway/server.py`. Both the
direct Discord notice and the synthetic process turn use a status and process
ID, without the command or output. The ID still works with the existing
`process(action="log", session_id="proc_...")` path; use that in the intended
session rather than posting logs to a shared channel. Explicit watch matches
and `all`-mode running updates still show their existing output. Defaults,
filters, reply anchors, thread selection, non-conversational send metadata,
queue handling, checkpointing, log retrieval, and security settings are not
changed. There is no version bump or dependency change.

Single and batch delegation still hand the full child summaries (including
partial results when provided) and existing failure details to the parent
turn, without formatting original dispatch goals, context, toolsets, model,
role, timing, or API counts. The CLI scrollback preview and TUI status event
display only the delegation ID and verdict. Discord delegation still uses
the existing internal turn, not a direct adapter send.

**Delegation gap:** The old async queue is process-local and has no durable
result store or authenticated lookup by delegation ID. This patch does not add
either or change claim/delivery state. The old transcript/history paths can
still contain the agent-facing child result; the compact preview is not a
privacy boundary for those views. The parent is instructed to report only the
useful outcome, but that is not an output filter. Do not treat this as a
backport of private durable delegation handoff or transcript projection.

## Verification

Run only in the registered worktree with its staged inputs and existing `.venv`:

```bash
bash backports/readable-alerts-v017/verify.sh red
bash backports/readable-alerts-v017/verify.sh green
bash backports/readable-alerts-v017/verify.sh legacy
```

The harness builds a disposable package inside the worktree using local
v0.17-era Git support files from `41c85fb9469bbde7c5446cc5386b2e2438936fb5`.
It overlays the four hash-verified input files and the three supplied tests.
This verifies the exact target files with matching-era support code, not a
copy of the whole installed environment. It uses the old package's canonical
runner, empty inherited credentials, in-worktree home/profile/temp dirs, an
offline Python audit hook, and recording adapters only. No live adapter or
model provider was used.

- Red before patch: **17 failed, 6 passed**. Expected failures covered raw completion text, dispatch metadata, and the missing CLI/TUI projection.
- Green after patch: **23 passed**. Covers direct and synthetic Discord success/failure, mode and consumed behavior, thread routing and reply anchors, explicit watches and `all` updates, log retrieval, single/batch delegation, CLI preview, and both TUI poller drains.
- Selected supplied regressions: **39 passed** (24 gateway, 9 registry, 6 async delegation). These are the unchanged behavior checks selected in `verify.sh`; this is not a full legacy-suite run. Old final-message and rich-format assertions describe the superseded output.
- Exact application verified with `git apply --check --whitespace=error-all`, the same apply without `--check`, four post-apply SHA-256 matches, and a reverse-apply check on the patched test copy. The patch's path list was checked against the four allowed targets. The package source diff passed `git diff --check`.

No production path was read or edited. No production contact, restart, push,
PR, merge, or deployment was performed. The staged input directory remains
unmodified and outside the commit.

## Public compatibility check

Run `bash backports/readable-alerts-v017/verify.sh public` with Git, jq,
sha256sum and uv. The [overlay lock](../../deploy/overlay.json) pins the public
source commit, patch and output manifest. CI checks the patch against this
clean base, verifies all four outputs and reverse application, then runs the
offline alert tests. The original deployed inputs differed in `cli.py` and `gateway/run.py`.
Keep the staged-input checks and their separate `OUTPUT-SHA256` for exact
deployment verification.
