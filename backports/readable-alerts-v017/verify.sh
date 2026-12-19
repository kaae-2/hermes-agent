#!/usr/bin/env bash
# public uses the pinned upstream tree. All other modes require exact staged inputs.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
artifact="$root/backports/readable-alerts-v017"
input="$root/.rk1-alert-backport-input"
phase=${1:-green}
case "$phase" in
    red|green|legacy|public) ;;
    *) printf 'usage: bash %s [red|green|legacy|public]\n' "$0" >&2; exit 2 ;;
esac
target=(cli.py gateway/run.py tools/process_registry.py tui_gateway/server.py)
lab=$(mktemp -d "$root/.rk1-alert-verify.XXXXXXXX")
trap 'rm -rf -- "$lab"' EXIT
mkdir "$lab/old" "$lab/home" "$lab/profile" "$lab/tmp"
old="$lab/old"
if [[ "$phase" == public ]]; then
    lock="$root/deploy/overlay.json"
    base=$(jq -er '.readable_alerts_v017.upstream | select(test("^[0-9a-f]{40}$"))' "$lock")
    (
        cd "$artifact"
        jq -er '.readable_alerts_v017 |
            (.patch_sha256 + "  compatibility.patch"),
            (.public_output_manifest_sha256 + "  PUBLIC-OUTPUT-SHA256")' "$lock" |
            sha256sum --strict -c -
        diff -u <(printf '%s\n' "${target[@]}") <(cut -c67- PUBLIC-OUTPUT-SHA256)
    )
    if ! git -C "$root" cat-file -e "$base^{commit}" 2>/dev/null; then
        git -C "$root" fetch --no-tags --depth=1 origin "$base"
    fi
else
    # The staged-input receipt retains its original support commit.
    base=41c85fb9469bbde7c5446cc5386b2e2438936fb5
fi
git -C "$root" archive "$base" | tar -xf - -C "$old"
if [[ "$phase" != public ]]; then
    test -x "$root/.venv/bin/python"
    (cd "$input" && sha256sum --strict -c SOURCE-SHA256)
    (cd "$input" && cp --parents -- "${target[@]}" "$old")
    cp -a "$input/tests/." "$old/tests/"
    ln -s "$root/.venv" "$old/.venv"
    (cd "$old" && sha256sum --strict -c "$input/SOURCE-SHA256")
fi
cp "$artifact/test_readable_alerts.py" "$old/tests/test_rk1_readable_alerts.py"
cp "$artifact/rk1_alert_guard.py" "$old/"

if [[ "$phase" != red ]]; then
    # A nested directory without its own Git root can silently skip these paths.
    git -C "$old" init -q
    patch="$artifact/compatibility.patch"
    diff -u <(printf '%s\n' "${target[@]}") <(git -C "$old" apply --numstat "$patch" | cut -f3)
    git -C "$old" apply --check --whitespace=error-all "$patch"
    git -C "$old" apply --whitespace=error-all "$patch"
    if [[ "$phase" == public ]]; then
        (cd "$old" && sha256sum --strict -c "$artifact/PUBLIC-OUTPUT-SHA256")
        git -C "$old" apply --reverse --check --whitespace=error-all "$patch"
        (cd "$old" && uv sync --frozen --extra dev --no-install-project --python 3.12)
    else
        (cd "$old" && sha256sum --strict -c "$artifact/OUTPUT-SHA256")
    fi
fi

run() {
    local file=$1
    shift
    env -i PATH=/usr/bin:/bin HOME="$lab/home" bash "$old/scripts/run_tests.sh" \
        "$file" -j 1 -- -p rk1_alert_guard -q --tb=no --color=no \
        --basetemp "$lab/pytest-tmp" "$@"
}

if [[ "$phase" == legacy ]]; then
    run tests/gateway/test_background_process_notifications.py -k 'not test_run_process_watcher_respects_notification_mode'
    run tests/tools/test_process_registry.py -k 'format_watch or drain_notifications or read_full_log or read_with_limit or read_with_offset'
    run tests/tools/test_async_delegation.py -k 'completion_event_lands or crashed_runner or gateway_enriches or gateway_watch_drain or gateway_builds_routable or gateway_cli_origin'
else
    run tests/test_rk1_readable_alerts.py
fi
