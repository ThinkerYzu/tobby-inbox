#!/usr/bin/env bash
set -euo pipefail

app_id=io.github.ThinkerYzu.TobbyInbox
python=/app/venv/bin/python
# Without --die-with-parent, stopping flatpak run would leave the sandboxed server running.
run=(flatpak run --user --no-documents-portal --die-with-parent)
version=${1:?Usage: smoke-test.sh VERSION}
token=flatpak-release-test
work_dir=$(mktemp -d)
app_pid=
cleanup() {
    if [[ -n "$app_pid" ]]; then
        kill "$app_pid" 2>/dev/null || true
        wait "$app_pid" 2>/dev/null || true
    fi
    rm -rf -- "$work_dir"
}
trap cleanup EXIT

"${run[@]}" "$app_id" --help > "$work_dir/help"
grep -q -- '--agent' "$work_dir/help"
"${run[@]}" --command=/app/venv/bin/tabbraid "$app_id" --help > "$work_dir/tabbraid-help"
grep -q -- '--mcp-stdio' "$work_dir/tabbraid-help"
"${run[@]}" --command="$python" "$app_id" - "$version" <<'PYTHON'
from importlib.metadata import version
import runpy
import sys

from r2d2box import AgentConfig
from tobbyinbox.viewer import has_parent_transport

assert version("tobbyinbox") == sys.argv[1]
assert has_parent_transport(), "The bundled TabBraid wheel is missing parent transport"
assert AgentConfig(agent="opencode").agent == "opencode"
sys.path.insert(0, "/app/bin")
launcher = runpy.run_path("/app/bin/tobbyinbox-flatpak")
assert launcher["supports_opencode"](), "The launcher cannot use the bundled OpenCode backend"
assert launcher["supports_codex"](), "The launcher cannot use the bundled Codex backend"
menu = [(number, agent) for number, agent, _ in launcher["AGENT_MENU"]]
assert menu == [("1", "claude"), ("2", "opencode"), ("3", "codex")], menu
PYTHON

# A saved backend this bundle cannot run must stop the launch before any
# download and leave the saved preferences untouched.
"${run[@]}" --command=/bin/sh "$app_id" -c '
    state=$(mktemp -d)
    printf "{\"agent\": \"retired\"}" > "$state/agent-backend.json"
    if TOBBYINBOX_STATE_DIR=$state tobbyinbox-flatpak < /dev/null > "$state/out" 2>&1; then
        echo "The launcher accepted an unknown saved backend" >&2; exit 1
    fi
    grep -q "unavailable in this bundle" "$state/out"
    test "$(cat "$state/agent-backend.json")" = "{\"agent\": \"retired\"}"
    rm -rf -- "$state"
'

"${run[@]}" --command="$python" \
    --env=TOBBYINBOX_ACCESS_TOKEN="$token" \
    --env=TOBBYINBOX_STATE_DIR=/tmp/tobbyinbox-release-smoke \
    "$app_id" /app/bin/tobbyinbox_server.py --scheduler external --login-id release-check \
    > "$work_dir/server.log" 2>&1 &
app_pid=$!

origin=
for (( attempt=0; attempt<50; attempt++ )); do
    kill -0 "$app_pid" 2>/dev/null || break
    origin=$(sed -n 's|^Open TobbyInbox at \(http://127\.0\.0\.1:[0-9]*\)/ .*|\1|p' "$work_dir/server.log")
    [[ -n "$origin" ]] && break
    sleep 0.2
done
cat "$work_dir/server.log"
test -n "$origin"

status=$(curl --silent --show-error --retry 10 --retry-connrefused --max-time 5 \
    --output /dev/null --write-out '%{http_code}' "$origin/")
test "$status" = 401
curl --fail --silent --show-error --max-time 5 --user "release-check:$token" \
    --cookie-jar "$work_dir/cookies" "$origin/" > "$work_dir/home.html"
grep -q '<h1>TobbyInbox</h1>' "$work_dir/home.html"
grep -q '/static/workspace-socket.js?v=' "$work_dir/home.html"
curl --fail --silent --show-error --max-time 5 --user "release-check:$token" \
    --cookie "$work_dir/cookies" "$origin/chat/sessions/inbox" > /dev/null
curl --fail --silent --show-error --max-time 5 --user "release-check:$token" \
    "$origin/browser" > /dev/null
curl --fail --silent --show-error --max-time 5 --user "release-check:$token" \
    "$origin/schedule" > /dev/null
