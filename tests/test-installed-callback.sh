#!/usr/bin/env bash
# Tests for the Appbox installed callback, run against a local mock API (needs
# bash, curl and python3; no Docker):
#   - root/usr/local/bin/appbox-installed-callback retries network errors,
#     408, 429 and 5xx, stops after one try on any other status and never logs
#     the callback token carried in INSTANCE_ID;
#   - the appbox-callback s6 service sends a pending callback once and clears
#     the flag, and 30-config no longer calls the API itself;
#   - with ENABLE_VUETORRENT=qui the same service sends it: as soon as the qui
#     proxy answers, or after a bounded wait when qui set-up never finishes;
#   - no callback flag lives under /run, which Appbox mounts as tmpfs, and
#     appbox-qui.py no longer sends the callback itself.
#
# Usage: tests/test-installed-callback.sh
set -u

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
helper="${repo_root}/root/usr/local/bin/appbox-installed-callback"
token_id='999?callback_token=querytoken0123456789'
header_token='headertoken0123456789'

# Answers GET with 200 (readiness) and each POST with the next status from a
# comma-separated list, logging what it received.
mock_server='
import http.server, json, os, sys
port, codes, log = int(sys.argv[1]), [int(c) for c in sys.argv[2].split(",")], sys.argv[3]
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
    def do_POST(self):
        seen = sum(1 for _ in open(log)) if os.path.exists(log) else 0
        code = codes[min(seen, len(codes) - 1)]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        with open(log, "a") as f:
            f.write(json.dumps({"path": self.path, "code": code, "body": body,
                                "token": self.headers.get("X-Cylo-Callback-Token", "")}) + "\n")
        self.send_response(code)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()
'

failures=0
work=""
server=""

pass() { echo "ok   $*"; }
fail() {
    echo "FAIL $*"
    [[ -f "${work}/output" ]] && sed 's/^/     /' "${work}/output"
    failures=$((failures + 1))
}

start_mock() {
    work="$(mktemp -d)"
    port=$((20000 + RANDOM % 20000))
    python3 -c "${mock_server}" "${port}" "$1" "${work}/requests" &
    server=$!
    for _ in $(seq 1 50); do
        curl -s -o /dev/null "http://127.0.0.1:${port}/" && return 0
        sleep 0.1
    done
    echo "mock API did not start" >&2
    exit 2
}

stop_mock() {
    kill "${server}" 2>/dev/null
    wait "${server}" 2>/dev/null
    rm -rf "${work}"
}

# Run a command, killing it (exit 124) if it is still running after $1 seconds,
# so a callback that never stops fails the test instead of hanging it.
run_limited() {
    local limit=$1 pid ticks=0
    shift
    "$@" &
    pid=$!
    while kill -0 "${pid}" 2>/dev/null && [[ "${ticks}" -lt $((limit * 10)) ]]; do
        sleep 0.1
        ticks=$((ticks + 1))
    done
    if kill -0 "${pid}" 2>/dev/null; then
        kill "${pid}" 2>/dev/null
        wait "${pid}" 2>/dev/null
        return 124
    fi
    wait "${pid}"
}

request_count() { cat "${work}/requests" 2>/dev/null | wc -l | tr -d ' '; }
token_logged() { grep -cE 'querytoken|headertoken' "${work}/output"; }

# --- helper ------------------------------------------------------------------

helper_case() {
    local codes=$1 want_exit=$2 want_requests=$3
    shift 3
    start_mock "${codes}"
    run_limited 20 env INSTANCE_ID="${token_id}" CALLBACK_TOKEN="${header_token}" \
        APPBOX_CALLBACK_BASE="http://127.0.0.1:${port}" \
        APPBOX_CALLBACK_RETRY_DELAY=1 \
        "$@" "${helper}" >"${work}/output" 2>&1
    local rc=$? requests leaked
    requests=$(request_count)
    leaked=$(token_logged)
    if [[ "${rc}" == "${want_exit}" && "${requests}" == "${want_requests}" && "${leaked}" == 0 ]]; then
        pass "helper codes=${codes} exit=${rc} requests=${requests}"
    else
        fail "helper codes=${codes} exit=${rc}/${want_exit} requests=${requests}/${want_requests} token_logged=${leaked}"
    fi
    stop_mock
}

helper_case 200 0 1
helper_case 401 1 1
helper_case 404 1 1
helper_case 409 1 1
helper_case 422 1 1
helper_case 503,502,200 0 3
helper_case 429,408,204 0 3
helper_case 500,401 1 2
helper_case 200 0 0 SKIP_APPBOX_CALLBACK=1

# Network errors are retried: nothing listens on the port for the first try.
work="$(mktemp -d)"
port=$((20000 + RANDOM % 20000))
(
    sleep 1.5
    exec python3 -c "${mock_server}" "${port}" 200 "${work}/requests"
) &
server=$!
run_limited 20 env INSTANCE_ID="${token_id}" APPBOX_CALLBACK_BASE="http://127.0.0.1:${port}" \
    APPBOX_CALLBACK_RETRY_DELAY=1 "${helper}" >"${work}/output" 2>&1
rc=$?
if [[ "${rc}" == 0 ]] && grep -q 'HTTP 000, retrying' "${work}/output" && [[ "$(request_count)" == 1 ]]; then
    pass "helper retries a network error"
else
    fail "helper network error exit=${rc} requests=$(request_count)"
fi
stop_mock

# An invalid APPBOX_CALLBACK_RETRY_DELAY falls back to the 5s default.
start_mock 503,200
run_limited 20 env INSTANCE_ID="${token_id}" APPBOX_CALLBACK_BASE="http://127.0.0.1:${port}" \
    APPBOX_CALLBACK_RETRY_DELAY='1;x' "${helper}" >"${work}/output" 2>&1
rc=$?
if [[ "${rc}" == 0 ]] && grep -q 'retrying in 5s' "${work}/output" && [[ "$(request_count)" == 2 ]]; then
    pass "helper ignores an invalid retry delay"
else
    fail "helper invalid retry delay exit=${rc} requests=$(request_count)"
fi
stop_mock

# Token header, query string and optional body reach the API.
start_mock 200
run_limited 20 env INSTANCE_ID="${token_id}" CALLBACK_TOKEN="${header_token}" \
    APPBOX_CALLBACK_BASE="http://127.0.0.1:${port}" \
    "${helper}" '{"custom_fields":[{"key":"ADMIN_PANEL","value":"https://example.test/"}]}' \
    >"${work}/output" 2>&1
if python3 - "${work}/requests" "${header_token}" <<'PY'
import json, sys
req = json.loads(open(sys.argv[1]).readline())
assert req["path"] == "/v1/apps/installed/999?callback_token=querytoken0123456789", req
assert req["token"] == sys.argv[2], req
assert json.loads(req["body"])["custom_fields"][0]["key"] == "ADMIN_PANEL", req
PY
then
    pass "helper sends path, X-Cylo-Callback-Token and body"
else
    fail "helper request contents"
fi
stop_mock


# --- appbox-callback service and cont-init ------------------------------------

# Copy the appbox-callback service to ${work}/run with test paths and a
# pending flag. $1 is the qui readiness URL and $2 the qui wait in seconds.
# Returns 1 if the service no longer has those settings to replace.
make_service() {
    sed -e '1s|.*|#!/usr/bin/env bash|' \
        -e "s|/etc/appbox_callback_pending|${work}/callback_pending|g" \
        -e "s|/usr/local/bin/appbox-installed-callback|${helper}|" \
        -e 's|^exec s6-pause$|echo paused|' \
        -e "s|^qui_ready_url=.*|qui_ready_url=$1|" \
        -e "s|^qui_wait_seconds=.*|qui_wait_seconds=$2|" \
        "${repo_root}/root/etc/services.d/appbox-callback/run" >"${work}/run"
    chmod +x "${work}/run"
    touch "${work}/callback_pending"
    grep -qx "qui_ready_url=$1" "${work}/run" && grep -qx "qui_wait_seconds=$2" "${work}/run"
}

service_case() {
    local codes=$1 want_requests=$2
    start_mock "${codes}"
    make_service "http://127.0.0.1:${port}/healthz/readiness" 20
    run_limited 20 env INSTANCE_ID="${token_id}" APPBOX_CALLBACK_BASE="http://127.0.0.1:${port}" \
        APPBOX_CALLBACK_RETRY_DELAY=1 "${work}/run" >"${work}/output" 2>&1
    local rc=$? requests
    requests=$(request_count)
    if [[ "${rc}" == 0 && "${requests}" == "${want_requests}" && ! -f "${work}/callback_pending" ]] \
        && grep -q '^paused$' "${work}/output" && [[ "$(token_logged)" == 0 ]]; then
        pass "service codes=${codes}: requests=${requests}, flag cleared, service idles"
    else
        fail "service codes=${codes}: exit=${rc} requests=${requests}/${want_requests}"
    fi
    stop_mock
}

service_case 401 1
service_case 503,200 2

if grep -q 'apps/installed' "${repo_root}/root/etc/cont-init.d/30-config"; then
    fail "30-config still calls the installed callback"
else
    pass "30-config only marks the callback pending"
fi

# --- appbox-callback service with ENABLE_VUETORRENT=qui -------------------------

# $1: when the qui proxy starts answering (now, later or never); $2: the
# service's qui wait; $3/$4: the allowed seconds before the service is done;
# $5: whether it must log that it gave up waiting for qui.
qui_service_case() {
    local readiness=$1 wait_seconds=$2 min_seconds=$3 max_seconds=$4 want_gave_up=$5
    start_mock 200
    local ready_port=$((port + 1)) ready_server="" ready_url started elapsed rc requests gave_up=no
    ready_url="http://127.0.0.1:${ready_port}/healthz/readiness"
    case "${readiness}" in
        now) ready_url="http://127.0.0.1:${port}/healthz/readiness" ;;
        later)
            (
                sleep 2
                exec python3 -c "${mock_server}" "${ready_port}" 200 "${work}/ready_requests"
            ) &
            ready_server=$!
            ;;
        never) ;; # nothing listens on ready_port: qui set-up never finishes
    esac
    if ! make_service "${ready_url}" "${wait_seconds}"; then
        fail "qui service, proxy ready ${readiness}: appbox-callback run has no qui_ready_url/qui_wait_seconds"
        [[ -z "${ready_server}" ]] || { kill "${ready_server}" 2>/dev/null; wait "${ready_server}" 2>/dev/null; }
        stop_mock
        return
    fi
    started=${SECONDS}
    run_limited 30 env ENABLE_VUETORRENT=qui INSTANCE_ID="${token_id}" \
        APPBOX_CALLBACK_BASE="http://127.0.0.1:${port}" APPBOX_CALLBACK_RETRY_DELAY=1 \
        "${work}/run" >"${work}/output" 2>&1
    rc=$?
    elapsed=$((SECONDS - started))
    requests=$(request_count)
    grep -q 'qui is not ready after' "${work}/output" && gave_up=yes
    if [[ "${rc}" == 0 && "${requests}" == 1 && ! -f "${work}/callback_pending" ]] \
        && [[ "${elapsed}" -ge "${min_seconds}" && "${elapsed}" -le "${max_seconds}" ]] \
        && [[ "${gave_up}" == "${want_gave_up}" ]] \
        && grep -q '^paused$' "${work}/output" && [[ "$(token_logged)" == 0 ]]; then
        pass "qui service, proxy ready ${readiness}: callback sent once after ${elapsed}s, flag cleared"
    else
        fail "qui service, proxy ready ${readiness}: exit=${rc} requests=${requests}/1 elapsed=${elapsed}s (${min_seconds}-${max_seconds}) gave_up=${gave_up}/${want_gave_up}"
    fi
    if [[ -n "${ready_server}" ]]; then
        kill "${ready_server}" 2>/dev/null
        wait "${ready_server}" 2>/dev/null
    fi
    stop_mock
}

qui_service_case now 20 0 3 no
qui_service_case later 20 2 10 no
# The failure path seen on instance 266315: qui set-up never finished after an
# update, and the callback must still be sent once the wait runs out.
qui_service_case never 3 3 10 yes

if grep -rqs 'callback-pending' "${repo_root}/root"; then
    fail "a callback flag still lives under /run, which a restart empties"
else
    pass "the only callback flag is /etc/appbox_callback_pending"
fi

# The flag must be set unconditionally, on the line right before the
# configured marker and at the same depth, not inside a per-mode branch.
if awk '/^ *touch \/etc\/app_configured$/ { print prev; exit } { prev = $0 }' \
    "${repo_root}/root/etc/cont-init.d/30-config" | grep -qx '  touch /etc/appbox_callback_pending' \
    && grep -q '^  touch /etc/app_configured$' "${repo_root}/root/etc/cont-init.d/30-config"; then
    pass "30-config marks the callback pending in every mode"
else
    fail "30-config does not mark /etc/appbox_callback_pending in every mode before /etc/app_configured"
fi

if grep -qE 'appbox-installed-callback|apps/installed' "${repo_root}/root/defaults/appbox-qui.py"; then
    fail "appbox-qui.py still sends the installed callback"
else
    pass "appbox-qui.py leaves the callback to the appbox-callback service"
fi

exit "${failures}"
