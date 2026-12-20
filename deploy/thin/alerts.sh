#!/usr/bin/env bash
# Verify only the public compatibility patch, outside the deployment checkout.
set -euo pipefail
mode=${1:-public}
if (( $# > 1 )) || [[ $mode != public && $mode != --check-only ]]; then
    echo "usage: bash $0 [public | --check-only]" >&2
    exit 2
fi
root=$(git rev-parse --show-toplevel)
artifact="$root/backports/readable-alerts-v017"
lock="$root/deploy/overlay.json"
base=$(jq -er '.readable_alerts_v017.upstream | select(test("^[0-9a-f]{40}$"))' "$lock")
target=(cli.py gateway/run.py tools/process_registry.py tui_gateway/server.py)
(
    cd "$artifact"
    jq -er '.readable_alerts_v017 |
        select(.patch_sha256 and .public_output_manifest_sha256) |
        select([.patch_sha256, .public_output_manifest_sha256] | all(test("^[0-9a-f]{64}$"))) |
        (.patch_sha256 + "  compatibility.patch"),
        (.public_output_manifest_sha256 + "  PUBLIC-OUTPUT-SHA256")' "$lock" |
        sha256sum --strict -c -
    diff -u <(printf '%s\n' "${target[@]}") <(cut -c67- PUBLIC-OUTPUT-SHA256)
)

lab=$(mktemp -d)
trap 'rm -rf -- "$lab"' EXIT
old="$lab/old"
patch="$artifact/compatibility.patch"
git init -q "$old"
git -C "$old" fetch --no-tags --depth=1 https://github.com/NousResearch/hermes-agent.git "$base"
git -C "$old" checkout -q --detach "$base"
diff -u <(printf '%s\n' "${target[@]}") <(git -C "$old" apply --numstat "$patch" | cut -f3)
git -C "$old" apply --check --whitespace=error-all "$patch"
git -C "$old" apply --whitespace=error-all "$patch"
(cd "$old" && sha256sum --strict -c "$artifact/PUBLIC-OUTPUT-SHA256")
git -C "$old" apply --reverse --check --whitespace=error-all "$patch"
if [[ $mode == --check-only ]]; then
    echo "Patch checks passed. Offline behavior tests skipped."
    exit 0
fi

mkdir "$lab/home" "$lab/profile" "$lab/tmp"
cp "$artifact/test_readable_alerts.py" "$old/tests/test_readable_alerts.py"
cp "$artifact/alert_guard.py" "$old/"
cd "$old"
uv sync --frozen --extra dev --no-install-project --python 3.12
env -i PATH=/usr/bin:/bin HOME="$lab/home" bash scripts/run_tests.sh \
    tests/test_readable_alerts.py -j 1 -- -p alert_guard -q --tb=no --color=no \
    --basetemp "$lab/pytest-tmp"
