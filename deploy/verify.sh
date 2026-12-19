#!/usr/bin/env bash
# Build the upload itself, then probe the inherited entrypoint without host mounts or ports.
set -euo pipefail
context_only=
candidate=()
if [[ ${1:-} == --candidate && ( $# == 2 || ( $# == 3 && $3 == --context-only ) ) ]]; then
    candidate=(--candidate="$2")
    context_only=${3:-}
    shift "$#"
elif (( $# > 1 )) || [[ ${1:-} == --* ]]; then
    echo "usage: bash deploy/verify.sh [new-output.tar | --candidate TAG_OR_SHA [--context-only]]" >&2
    exit 2
fi
cd "$(git rev-parse --show-toplevel)"
if (( $# )) && [[ -e "$1" || -L "$1" ]]; then
    echo "Choose a new output file" >&2
    exit 1
fi
lab=$(mktemp -d)
cleanup() {
    if [[ -s "$lab/container" ]]; then
        docker rm -f "$(cat "$lab/container")" >/dev/null || true
    fi
    rm -rf -- "$lab"
}
trap cleanup EXIT

python3 deploy/package.py "${candidate[@]}" "$lab/context.tar"
if [[ $context_only == --context-only ]]; then
    echo "Context only. Docker build and smoke checks skipped."
    exit 0
fi
docker build --iidfile "$lab/image" -f Dockerfile.caprover - < "$lab/context.tar"
image=$(cat "$lab/image")
docker image inspect "$image" | jq -e '.[0].Config |
    .Cmd == ["gateway", "run"] and (.Entrypoint | length > 0) and
    (.ExposedPorts | has("9119/tcp")) and (.Volumes | has("/opt/data"))' >/dev/null

# Generate disposable credentials locally. Never inherit provider credentials.
export API_SERVER_KEY HERMES_DASHBOARD_BASIC_AUTH_PASSWORD HERMES_DASHBOARD_BASIC_AUTH_SECRET
API_SERVER_KEY=$(openssl rand -hex 32)
HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=$(openssl rand -hex 24)
HERMES_DASHBOARD_BASIC_AUTH_SECRET=$(openssl rand -hex 32)
docker run -d --rm --cidfile "$lab/container" --network none --tmpfs /opt/data \
    -e API_SERVER_KEY -e API_SERVER_ENABLED=true -e API_SERVER_HOST=127.0.0.1 \
    -e HERMES_DASHBOARD_BASIC_AUTH_USERNAME=probe -e HERMES_DASHBOARD_BASIC_AUTH_PASSWORD \
    -e HERMES_DASHBOARD_BASIC_AUTH_SECRET "$image" >/dev/null
docker exec -i "$(cat "$lab/container")" python -I - < deploy/smoke.py

# Only release the exact bytes that passed both the build and runtime checks.
if (( $# )); then
    set -o noclobber
    cat "$lab/context.tar" > "$1"
    sha256sum -- "$1"
fi
