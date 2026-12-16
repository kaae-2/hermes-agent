#!/usr/bin/env bash
# Run only from the registered worktree with its staged input and local venv.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
artifact="$root/backports/readable-alerts-v017"
input="$root/.rk1-alert-backport-input"
phase=${1:-green}
case "$phase" in
    red|green|legacy) ;;
    *) printf 'usage: bash %s [red|green|legacy]\n' "$0" >&2; exit 2 ;;
esac
test -x "$root/.venv/bin/python"
target=(cli.py gateway/run.py tools/process_registry.py tui_gateway/server.py)
lab=$(mktemp -d "$root/.rk1-alert-verify.XXXXXXXX")
trap 'rm -rf -- "$lab"' EXIT
mkdir "$lab/old" "$lab/home" "$lab/profile" "$lab/tmp"
old="$lab/old"
(cd "$input" && sha256sum --strict -c SOURCE-SHA256)
git -C "$root" archive 41c85fb9469bbde7c5446cc5386b2e2438936fb5 | tar -xf - -C "$old"
(cd "$input" && cp --parents -- "${target[@]}" "$old")
cp -a "$input/tests/." "$old/tests/"
cp "$artifact/test_readable_alerts.py" "$old/tests/test_rk1_readable_alerts.py"
cp "$artifact/rk1_alert_guard.py" "$old/"
ln -s "$root/.venv" "$old/.venv"
(cd "$old" && sha256sum --strict -c "$input/SOURCE-SHA256")

if [[ "$phase" != red ]]; then
    # A nested directory without its own Git root can silently skip these paths.
    git -C "$old" init -q
    patch="$artifact/compatibility.patch"
    diff -u <(printf '%s\n' "${target[@]}") <(git -C "$old" apply --numstat "$patch" | cut -f3)
    git -C "$old" apply --check --whitespace=error-all "$patch"
    git -C "$old" apply --whitespace=error-all "$patch"
    (cd "$old" && sha256sum --strict -c "$artifact/OUTPUT-SHA256")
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
