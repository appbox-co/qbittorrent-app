#!/usr/bin/env python3
"""Test the exact image with disposable volumes and a synthetic torrent."""
import atexit
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.parse

IMAGE = "repo.cylo.net/qbittorrent:5.2.4_2.0.15.0-7"
# 5.2.4_2.0.15.0-6, the release this one replaces: the upgrade and rollback baseline.
OLD = "repo.cylo.net/qbittorrent@sha256:7694de6a270893380b81a682a9bbc7b27744d19326c9370681adc7f4e6bdd865"
# 5.2.4_2.0.15.0-5, which paused private torrents under a translated WebUI.
QBTCHECK_OLD = "repo.cylo.net/qbittorrent@sha256:757ae20ba44a289f03c760281d0ec36c831f598b75f8b62dea0f4a19dda7935a"
# How long the appbox-callback service waits for qui before calling back anyway.
QUI_CALLBACK_WAIT = 300
if len(sys.argv) != 2 or sys.argv[1] != IMAGE:
    raise SystemExit("Unexpected image reference")
# The builder's job id, if given, labels every container and volume.
CYLO_JOB = os.environ.get("CYLO_JOB", "")
if CYLO_JOB and not CYLO_JOB.replace("-", "").replace("_", "").isalnum():
    raise SystemExit("Unexpected CYLO_JOB value")
LABELS = ["--label", "cylo.job=" + CYLO_JOB] if CYLO_JOB else []
PASSWORD = "GateA1! " + secrets.token_urlsafe(24) + " ' \" $"
callback_count = 0
# Appbox appends the per-install callback token to INSTANCE_ID.
INSTANCE_ID = "41416?callback_token=" + secrets.token_hex(32)
prefix = "qbittorrent-gate-" + secrets.token_hex(6)
containers, volumes = [], []
stage = tempfile.TemporaryDirectory(prefix=prefix + "-")
os.chmod(stage.name, 0o777)

def run(args, *, data=None, timeout=120):
    result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        detail = (result.stderr or result.stdout)[-1000:].replace(PASSWORD, "[REDACTED]")
        raise RuntimeError(f"{args[0]} {args[1]} failed: {detail}")
    return result.stdout.strip()

def cleanup():
    for name in containers:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    for name in volumes:
        subprocess.run(["docker", "volume", "rm", name], capture_output=True)
    stage.cleanup()
atexit.register(cleanup)

def volume(label):
    name = prefix + "-" + label
    run(["docker", "volume", "create", "--label", f"appbox.release-gate={prefix}"] + LABELS + [name])
    volumes.append(name)
    return name

def api(name, path, data=None, extra=None):
    run(["docker", "exec", "-i", name, "/usr/bin/curl", "-fsS", "--max-time", "10",
         "--cookie-jar", "/tmp/release-gate-cookie", "--data-binary", "@-",
         "http://127.0.0.1:8080/api/v2/auth/login"],
        data=urllib.parse.urlencode({"username":"admin","password":PASSWORD}), timeout=20)
    args = ["docker", "exec", "-i", name, "/usr/bin/curl", "-fsS", "--max-time", "10",
            "--cookie", "/tmp/release-gate-cookie"]
    if data is not None:
        args.extend(["--data-binary", "@-"])
    args.extend(extra or [])
    args.append("http://127.0.0.1:8080/api/v2/" + path)
    return run(args, data=data, timeout=20)

def ready(name, version):
    for _ in range(150):
        try:
            if api(name, "app/version") == version:
                return
        except RuntimeError:
            diagnostics = subprocess.run(["docker", "logs", "--tail", "40", name], capture_output=True, text=True)
            logs = diagnostics.stdout + diagnostics.stderr
            if "qui initialization failed" in logs:
                raise RuntimeError("qui initialization failed; see redacted logs: " + logs[-2000:].replace(PASSWORD, "[REDACTED]"))
        time.sleep(2)
    raise RuntimeError("qBittorrent readiness timed out")

def launch(label, image, vol, interface="0"):
    name = prefix + "-" + label
    containers.append(name)
    run(["docker", "run", "-d", "--platform", "linux/amd64", "--name", name,
         # Appbox bind-mounts an empty directory; do not copy the image's /torrents.
         "--label", f"appbox.release-gate={prefix}", *LABELS,
         "--mount", f"type=volume,source={vol},target=/torrents,volume-nocopy",
         # As on Appbox (cylo-serverapi containerTmpfs): a restart empties these.
         "--tmpfs", "/run:rw,exec,mode=1777,size=256m",
         "--tmpfs", "/tmp:rw,exec,mode=1777,size=8g",
         "--tmpfs", "/var/tmp:rw,exec,mode=1777,size=8g",
         "-v", stage.name + "/curl:/usr/local/bin/curl:ro", "-v", stage.name + ":/release-gate",
         "-e", "INSTANCE_ID=" + INSTANCE_ID, "-e", "PUID=1000", "-e", "PGID=1000",
         "-e", "LISTENING_PORT=6881", "-e", "TRACKER_PORT=9000", "-e", "WEBUI_PORT=8080",
         "-e", "ENABLE_VUETORRENT=" + interface, "-e", "PASSWORD=" + PASSWORD,
         image], timeout=180)
    return name

def start(label, image, vol, version, interface="0"):
    global callback_count
    name = launch(label, image, vol, interface)
    ready(name, version)
    callback_count += 1
    for _ in range(30):
        if callback_lines() == callback_count:
            return name
        time.sleep(1)
    raise RuntimeError("Installation callback did not complete")

def verify(name):
    info = json.loads(api(name, "app/buildInfo"))
    if info["libtorrent"] != "2.0.15.0":
        raise RuntimeError("Unexpected libtorrent version: " + info["libtorrent"])
    uid = run(["docker", "exec", name, "sh", "-c",
               "pid=$(pidof qbittorrent-nox); awk '/^Uid:/{print $2}' /proc/$pid/status"])
    if uid != "1000":
        raise RuntimeError("qBittorrent process is not UID 1000")
    # Exercise authentication through the container address, outside the localhost bypass.
    ip = run(["docker", "inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name])
    login = ["docker", "exec", "-i", name, "/usr/bin/curl", "-sS", "--max-time", "10",
             "-o", "/dev/null", "-w", "%{http_code}",
             "--data-binary", "@-", "http://" + ip + ":8080/api/v2/auth/login"]
    if run(login, data="username=admin&password=incorrect-release-gate-password") not in ("401", "403"):
        raise RuntimeError("Incorrect password was accepted")
    if run(login, data=urllib.parse.urlencode({"username":"admin","password":PASSWORD})) not in ("200", "204"):
        raise RuntimeError("Configured password login failed")
    if run(["docker", "exec", name, "stat", "-c", "%u:%g", "/torrents/config/qBittorrent/qBittorrent.conf"]) != "1000:1000":
        raise RuntimeError("Configuration ownership mismatch")
    run(["docker", "exec", name, "/usr/bin/curl", "-fsS", "-o", "/dev/null", "http://127.0.0.1:8080/"])
    run(["docker", "exec", name, "python3", "-c",
         "import os,qbittorrentapi; c=qbittorrentapi.Client(host='localhost:8080',username='admin',password=os.environ['PASSWORD']); c.auth_log_in(); assert c.app.version=='v5.2.4'"])

def verify_auth_boundary(name, interface):
    """Reject unauthenticated API access through every public request path."""
    script = r"""
ip=$(hostname -i | cut -d' ' -f1)
paths="http://$ip:8080"
[ "$1" = qui ] && paths="$paths http://127.0.0.1:8080"
for base in $paths; do
  for xff in '' 127.0.0.1 8.8.8.8; do
    code=$(/usr/bin/curl -s -o /dev/null -w '%{http_code}' --max-time 10 ${xff:+-H "X-Forwarded-For: $xff"} "$base/api/v2/app/preferences")
    [ "$code" = 403 ] || { echo "Anonymous API access via $base xff=${xff:-none}: $code"; exit 1; }
  done
done
"""
    run(["docker", "exec", "-i", name, "bash", "-s", "--", interface], data=script)
    preferences = json.loads(api(name, "app/preferences"))
    proxies = preferences["web_ui_reverse_proxies_list"].split(";")
    if len(proxies) < 2:
        raise RuntimeError("Trusted reverse proxy list was truncated: " + ";".join(proxies))
    if interface == "qui" and ("127.0.0.1" not in proxies or preferences["bypass_local_auth"]):
        raise RuntimeError("qui proxy does not require qBittorrent authentication")

def disk_io(name):
    """Return the saved DiskIOType line and the WebAPI disk_io_type value."""
    line = run(["docker", "exec", name, "sh", "-c",
                r"grep -E '^Session\\DiskIOType=' /torrents/config/qBittorrent/qBittorrent.conf || true"])
    return line, json.loads(api(name, "app/preferences"))["disk_io_type"]

POSIX = (r"Session\DiskIOType=Posix", 2)
UNSET = ("", 0)

def callback_lines():
    path = Path(stage.name, "callback.log")
    return len(path.read_text().splitlines()) if path.exists() else 0

def stop(name):
    run(["docker", "stop", "-t", "30", name], timeout=45)
    run(["docker", "rm", name])
    containers.remove(name)

def exists(name, path):
    return subprocess.run(["docker", "exec", name, "test", "-e", path], capture_output=True).returncode == 0

def interrupted_first_start(interface):
    """Restart after first-run setup but before the API accepts the callback.

    A Cylo restart in that window used to lose the callback for good, leaving
    the instance stuck as updating. In qui mode -6 kept the pending flag in
    /run, which is tmpfs on Appbox, so a restart before qui was ready lost it
    (instance 266315)."""
    global callback_count
    down = Path(stage.name, "callback-down")
    down.touch()
    name = launch("interrupted-" + interface, IMAGE, volume("interrupted-" + interface), interface)
    for _ in range(150):
        if exists(name, "/etc/app_configured"):
            break
        time.sleep(1)
    else:
        raise RuntimeError("First-run setup did not finish")
    time.sleep(5)
    run(["docker", "restart", "-t", "30", name], timeout=45)
    # qBittorrent must start while the API is unreachable.
    ready(name, "v5.2.4")
    if callback_lines() != callback_count:
        raise RuntimeError("Callback recorded while the API was unreachable")
    down.unlink()
    callback_count += 1
    for _ in range(120):
        if callback_lines() == callback_count:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Restart before the callback lost it")
    for _ in range(15):
        if not exists(name, "/etc/appbox_callback_pending"):
            break
        time.sleep(1)
    else:
        raise RuntimeError("Pending callback flag was not cleared")
    stop(name)
    print("PASS: restart before the callback (" + interface + ") still sent it once", flush=True)

def qui_setup_fails_after_update():
    """Update a qui instance whose qBittorrent login no longer matches.

    On instance 266315 the WebUI credentials had been changed inside
    qBittorrent. After the update appbox-qui.py could not log in as admin,
    qBittorrent banned 127.0.0.1, qui set-up failed for days and the update
    was never confirmed. The callback must still arrive once its wait for qui
    runs out, and the qui proxy must stay closed."""
    global callback_count
    vol = volume("qui-setup-fails")
    name = start("qui-setup-fails-before", OLD, vol, "v5.2.4", "qui")
    # 30-config resets the WebUI password on every start, but not the username.
    api(name, "app/setPreferences", 'json={"web_ui_username":"renamed-admin"}')
    stop(name)
    name = launch("qui-setup-fails-after", IMAGE, vol, "qui")
    callback_count += 1
    for _ in range(QUI_CALLBACK_WAIT + 120):
        if callback_lines() == callback_count:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Update with failing qui set-up was never confirmed")
    # appbox-qui.py --wait-qbt gives up about 300 s after the services start,
    # the same time the callback's wait runs out, so either can come first.
    for _ in range(60):
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=30)
        logs = logs.stdout + logs.stderr
        if "qui initialization failed" in logs:
            break
        time.sleep(1)
    if "qui initialization failed" not in logs or "qui is configured and ready" in logs:
        raise RuntimeError("qui set-up did not fail as intended")
    if "qui is not ready after" not in logs:
        raise RuntimeError("Callback did not report that it stopped waiting for qui")
    if exists(name, "/etc/appbox_callback_pending"):
        raise RuntimeError("Pending callback flag was not cleared")
    # No open qui setup page: the proxy stays closed until set-up succeeds.
    # curl exits non-zero on a refused connection, so run() is not used here.
    code = subprocess.run(["docker", "exec", name, "/usr/bin/curl", "-s", "-o", "/dev/null",
                           "-w", "%{http_code}", "--max-time", "5", "http://127.0.0.1:8080/"],
                          capture_output=True, text=True, timeout=30).stdout.strip()
    if code != "000":
        raise RuntimeError("qui proxy answered while set-up had failed: HTTP " + code)
    run(["docker", "restart", "-t", "30", name], timeout=45)
    time.sleep(20)
    if callback_lines() != callback_count:
        raise RuntimeError("Restart repeated the install callback")
    stop(name)
    print("PASS: update with failing qui set-up confirmed after the qui wait, proxy closed, not repeated", flush=True)


def verify_qui(name, *, rename=False, renamed=False, torrent_hash=None):
    script = r"""
import http.cookiejar, json, os, urllib.request, urllib.error, time
class Jar(http.cookiejar.CookieJar):
    def set_cookie(self,cookie):
        cookie.secure=False
        super().set_cookie(cookie)
base='http://127.0.0.1:8080'
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPCookieProcessor(Jar()))
def req(path,data=None,method=None):
    headers={'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'}
    body=json.dumps(data).encode() if data is not None else None
    response=opener.open(urllib.request.Request(base+path,body,headers,method=method),timeout=20)
    return json.loads(response.read())
try:
    req('/api/instances/')
    raise AssertionError('Anonymous qui access was accepted')
except urllib.error.HTTPError as error:
    assert error.code in (401,403)
assert req('/api/auth/check-setup')['setupRequired'] is False
try:
    req('/api/auth/login',{'username':'admin','password':'incorrect-test-password'})
    raise AssertionError('Incorrect qui password was accepted')
except urllib.error.HTTPError as error:
    assert error.code==401
req('/api/auth/login',{'username':'admin','password':os.environ['PASSWORD']})
items=req('/api/instances/')
assert len(items)==1
instance=items[0]
assert instance['host']=='http://127.0.0.1:9080'
assert instance['hasLocalFilesystemAccess'] is True
if os.environ.get('QUI_GATE_RENAME')=='1':
    req('/api/instances/'+str(instance['id'])+'/',{'name':'Preserved qui name','host':instance['host'],'username':'admin','password':os.environ['PASSWORD']},'PUT')
if os.environ.get('QUI_GATE_RENAMED')=='1':
    assert instance['name']=='Preserved qui name'
for _ in range(45):
    result=req('/api/instances/'+str(instance['id'])+'/test',{},'POST')
    if result['connected'] is True:
        break
    time.sleep(2)
else:
    raise AssertionError('qui connection did not recover: ' + result.get('error','unknown').replace(os.environ['PASSWORD'],'[REDACTED]'))
if os.environ.get('QUI_GATE_HASH'):
    for _ in range(30):
        response=req('/api/instances/'+str(instance['id'])+'/torrents')
        if os.environ['QUI_GATE_HASH'] in json.dumps(response):
            break
        time.sleep(1)
    else:
        raise AssertionError('qui could not read the preserved torrent')
print('qui authentication, automatic qBittorrent connection and persistence verified')
"""
    env = ["-e", "QUI_GATE_RENAME=" + ("1" if rename else "0"),
           "-e", "QUI_GATE_RENAMED=" + ("1" if renamed else "0"),
           "-e", "QUI_GATE_HASH=" + (torrent_hash or "")]
    run(["docker", "exec", "-i"] + env + [name, "python3", "-"], data=script, timeout=200)
    for process in ("qui", "nginx"):
        uids = run(["docker", "exec", name, "ps", "-C", process, "-o", "uid="]).split()
        if not uids or set(uids) != {"1000"}:
            raise RuntimeError(process + " is not UID 1000")
    if run(["docker", "exec", name, "stat", "-c", "%u:%g", "/torrents/config/qui/qui.db"]) != "1000:1000":
        raise RuntimeError("qui database ownership mismatch")
    if "1.30.0" not in run(["docker", "exec", name, "/usr/local/bin/qui", "--version"]):
        raise RuntimeError("Unexpected qui version")

# Both root init and the UID 1000 qui helper use the synthetic callback sink.
callback_log = Path(stage.name, "callback.log")
callback_log.touch()
callback_log.chmod(0o666)

mock = Path(stage.name) / "curl"
# appbox-installed-callback reads the status from `-w %{http_code}`; the
# baseline image still greps a response header from api.cylo.io.
# /release-gate/callback-down makes the API unreachable.
mock.write_text('#!/bin/bash\nfor arg in "$@"; do\n'
                ' if [[ "$arg" == "https://api.cylo.net/v1/apps/installed/' + INSTANCE_ID + '" ]]; then\n'
                '  [[ ! -e /release-gate/callback-down ]] || exit 7\n'
                '  printf "callback\\n" >> /release-gate/callback.log\n'
                '  printf "200"\n'
                '  exit 0\n fi\n'
                ' if [[ "$arg" == "https://api.cylo.io/v1/apps/installed/' + INSTANCE_ID + '" ]]; then\n'
                '  printf "callback\\n" >> /release-gate/callback.log\n'
                '  printf "HTTP/1.1 200 OK\\r\\n\\r\\n"\n'
                '  exit 0\n fi\n'
                ' [[ "$arg" != https://api.cylo.io/* && "$arg" != https://api.cylo.net/* ]] || exit 88\n'
                'done\nexec /usr/bin/curl "$@"\n')
mock.chmod(0o755)
if run(["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", IMAGE]) != "linux/amd64":
    raise RuntimeError("Wrong image platform")
if run(["docker", "run", "--rm", "--platform", "linux/amd64", "--entrypoint", "/usr/bin/qbittorrent-nox", IMAGE, "--version"]) != "qBittorrent v5.2.4":
    raise RuntimeError("Wrong binary version")

for interface in ("qui", "0", "1"):
    fresh_volume = volume("fresh-data-" + interface)
    fresh = start("fresh-" + interface, IMAGE, fresh_volume, "v5.2.4", interface)
    verify(fresh)
    verify_auth_boundary(fresh, interface)
    if disk_io(fresh) != UNSET:
        raise RuntimeError("Fresh install set a disk I/O type")
    expected_vue = interface == "1"
    if json.loads(api(fresh, "app/preferences"))["alternative_webui_enabled"] != expected_vue:
        raise RuntimeError("Web interface selection did not match")
    if interface == "qui":
        verify_qui(fresh, rename=True)
        original_state = run(["docker", "exec", fresh, "sha256sum", "/torrents/config/qui/.appbox-state.json"]).split()[0]
    run(["docker", "restart", "-t", "30", fresh], timeout=45)
    ready(fresh, "v5.2.4")
    verify(fresh)
    verify_auth_boundary(fresh, interface)
    if interface == "qui":
        verify_qui(fresh, renamed=True)
        restarted_state = run(["docker", "exec", fresh, "sha256sum", "/torrents/config/qui/.appbox-state.json"]).split()[0]
        if original_state != restarted_state:
            raise RuntimeError("Restart replaced qui state")
    if interface == "1":
        api(fresh, "app/setPreferences", 'json={"disk_io_type":1}')
        run(["docker", "restart", "-t", "30", fresh], timeout=45)
        ready(fresh, "v5.2.4")
        if disk_io(fresh) != (r"Session\DiskIOType=MMap", 1):
            raise RuntimeError("Restart replaced the chosen disk I/O type")
    if interface == "0":
        # POSIX chosen after the one-time clear must survive restarts.
        api(fresh, "app/setPreferences", 'json={"disk_io_type":2}')
        run(["docker", "restart", "-t", "30", fresh], timeout=45)
        ready(fresh, "v5.2.4")
        if disk_io(fresh) != POSIX:
            raise RuntimeError("Restart cleared a chosen POSIX disk I/O type")
    if callback_lines() != callback_count:
        raise RuntimeError("Restart repeated the install callback")
    if interface == "qui":
        stop(fresh)
        PASSWORD = "ChangedA1! " + secrets.token_urlsafe(24) + " ' \" $"
        fresh = start("changed-password", IMAGE, fresh_volume, "v5.2.4", "qui")
        verify(fresh)
        verify_auth_boundary(fresh, "qui")
        verify_qui(fresh, renamed=True)
        changed_state = run(["docker", "exec", fresh, "sha256sum", "/torrents/config/qui/.appbox-state.json"]).split()[0]
        if changed_state == original_state:
            raise RuntimeError("App password change did not update qui state")
        print("PASS: app password change synchronized qui and its qBittorrent connection", flush=True)
    stop(fresh)
    print("PASS: fresh " + interface + ", restart, authentication, UID 1000, callback", flush=True)

run(["docker", "pull", "--platform", "linux/amd64", OLD], timeout=300)
for interface in ("0", "qui"):
    interrupted_first_start(interface)
qui_setup_fails_after_update()

upgrade_vol = volume("upgrade-data")
baseline = start("baseline", OLD, upgrade_vol, "v5.2.4")
api(baseline, "app/setPreferences", 'json={"max_active_downloads":17}')
payload = b"release gate synthetic payload\n"
piece = hashlib.sha1(payload).digest()
info = b'd6:lengthi' + str(len(payload)).encode() + b'e4:name23:release-gate-marker.txt12:piece lengthi16384e6:pieces20:' + piece + b'e'
info_hash = hashlib.sha1(info).hexdigest()
torrent = b'd4:info' + info + b'e'
Path(stage.name, "fixture.torrent").write_bytes(torrent)
run(["docker", "exec", baseline, "/usr/bin/curl", "-fsS", "--max-time", "10",
     "--cookie", "/tmp/release-gate-cookie", "-F", "torrents=@/release-gate/fixture.torrent", "-F", "stopped=true",
     "-F", "savepath=/torrents/completed", "http://127.0.0.1:8080/api/v2/torrents/add"])
for _ in range(30):
    if any(t["hash"] == info_hash for t in json.loads(api(baseline, "torrents/info"))):
        break
    time.sleep(1)
else:
    raise RuntimeError("Synthetic torrent was not added")
run(["docker", "exec", "--user", "1000:1000", baseline, "touch", "/torrents/completed/release-gate-preserved"])
if disk_io(baseline) != UNSET:
    raise RuntimeError("Baseline set a disk I/O type")
# A POSIX choice made on -6 must survive the upgrade.
api(baseline, "app/setPreferences", 'json={"disk_io_type":2}')
stop(baseline)
upgrade = start("upgrade", IMAGE, upgrade_vol, "v5.2.4", "qui")
verify(upgrade)
verify_auth_boundary(upgrade, "qui")
if json.loads(api(upgrade, "app/preferences"))["max_active_downloads"] != 17:
    raise RuntimeError("Upgrade replaced existing preferences")
if not any(t["hash"] == info_hash for t in json.loads(api(upgrade, "torrents/info"))):
    raise RuntimeError("Upgrade lost the existing torrent")
run(["docker", "exec", upgrade, "test", "-f", "/torrents/completed/release-gate-preserved"])
if disk_io(upgrade) != POSIX:
    raise RuntimeError("Upgrade replaced the chosen POSIX disk I/O type")
# Recheck reads the payload through the chosen POSIX disk I/O backend.
Path(stage.name, "release-gate-marker.txt").write_bytes(payload)
run(["docker", "exec", "--user", "1000:1000", upgrade, "cp", "/release-gate/release-gate-marker.txt", "/torrents/completed/"])
api(upgrade, "torrents/recheck", "hashes=" + info_hash)
for _ in range(60):
    if any(t["hash"] == info_hash and t["progress"] == 1 for t in json.loads(api(upgrade, "torrents/info"))):
        break
    time.sleep(1)
else:
    raise RuntimeError("Recheck did not verify the synthetic payload")
verify_qui(upgrade, torrent_hash=info_hash)
stop(upgrade)
rollback = start("rollback", OLD, upgrade_vol, "v5.2.4")
verify(rollback)
if not any(t["hash"] == info_hash for t in json.loads(api(rollback, "torrents/info"))):
    raise RuntimeError("Downgrade lost the existing torrent")
run(["docker", "exec", rollback, "test", "-f", "/torrents/config/qui/qui.db"])
if disk_io(rollback) != POSIX:
    raise RuntimeError("Downgrade replaced the chosen POSIX disk I/O type")
stop(rollback)
print("PASS: upgrade from 5.2.4_2.0.15.0-6 to qui, torrent/preferences/files and chosen POSIX disk I/O preserved, downgrade preserved state", flush=True)

# --- qbtcheck: the no-public-seeding check -----------------------------------
# Unit tests against the exact script and Python in the image.
unit = prefix + "-qbtcheck-unit"
containers.append(unit)
run(["docker", "run", "--rm", "--platform", "linux/amd64", "--name", unit,
     "--label", f"appbox.release-gate={prefix}", *LABELS,
     "--entrypoint", "python3", "-e", "QBTCHECK_PATH=/defaults/qbtcheck",
     "-v", str(Path(__file__).resolve().with_name("tests") / "test-qbtcheck.py") + ":/tmp/test-qbtcheck.py:ro",
     IMAGE, "/tmp/test-qbtcheck.py"], timeout=120)
containers.remove(unit)
print("PASS: qbtcheck unit tests in the image", flush=True)

# A private torrent (private flag set, passkey after /announce/, no query
# string) and a public one, with the WebUI in French. -5 paused the private
# torrent: its tracker message was translated and its URL matched neither
# pattern. The new image must keep it seeding over several checks.
QBTCHECK_KEY = secrets.token_hex(16)
if QBTCHECK_KEY.startswith("an"):
    QBTCHECK_KEY = "0" + QBTCHECK_KEY[1:]
QBTCHECK_PRIVATE_ANNOUNCE = "https://tracker.qbtcheck-gate.invalid/announce/" + QBTCHECK_KEY
QBTCHECK_PUBLIC_ANNOUNCE = "http://tracker.qbtcheck-gate.invalid:6969/announce"
QBTCHECK_FRENCH_MSG = "Ce torrent est privé"
SEEDING = ("uploading", "stalledUP", "forcedUP", "queuedUP")
STOPPED = ("stoppedUP", "pausedUP")

def bencoded_torrent(file_name, payload, announce, private):
    """Return (info hash, .torrent bytes) for a single-piece, single-file torrent."""
    info = (b"d6:lengthi%de4:name%d:%s12:piece lengthi16384e6:pieces20:%s"
            % (len(payload), len(file_name), file_name, hashlib.sha1(payload).digest()))
    if private:
        info += b"7:privatei1e"
    info += b"e"
    return hashlib.sha1(info).hexdigest(), b"d8:announce%d:%s4:info%se" % (len(announce), announce, info)

def torrent_states(name):
    return {t["hash"]: t for t in json.loads(api(name, "torrents/info"))}

def qbtcheck_fixture(label, image):
    name = start("qbtcheck-" + label, image, volume("qbtcheck-" + label), "v5.2.4")
    api(name, "app/setPreferences", 'json={"locale":"fr"}')
    # qBittorrent loads its translation when it starts.
    run(["docker", "restart", "-t", "30", name], timeout=45)
    ready(name, "v5.2.4")
    if json.loads(api(name, "app/preferences"))["locale"] != "fr":
        raise RuntimeError("French locale was not kept")
    torrents = {}
    for kind, announce, private in (("private", QBTCHECK_PRIVATE_ANNOUNCE, True),
                                    ("public", QBTCHECK_PUBLIC_ANNOUNCE, False)):
        file_name = f"qbtcheck-{label}-{kind}.bin"
        payload = f"qbtcheck release gate {label} {kind} {secrets.token_hex(32)}\n".encode()
        info_hash, torrent = bencoded_torrent(file_name.encode(), payload, announce.encode(), private)
        if private and b"7:privatei1e" not in torrent:
            raise RuntimeError("Private fixture lacks the private flag")
        Path(stage.name, file_name).write_bytes(payload)
        Path(stage.name, file_name + ".torrent").write_bytes(torrent)
        run(["docker", "exec", "--user", "1000:1000", name, "cp", "/release-gate/" + file_name, "/torrents/completed/"])
        api(name, "app/version")  # refresh the session cookie used below
        run(["docker", "exec", name, "/usr/bin/curl", "-fsS", "--max-time", "10",
             "--cookie", "/tmp/release-gate-cookie", "-F", f"torrents=@/release-gate/{file_name}.torrent",
             "-F", "savepath=/torrents/completed", "-F", "skip_checking=true", "-F", "stopped=false",
             "http://127.0.0.1:8080/api/v2/torrents/add"])
        torrents[kind] = (info_hash, file_name)
    for _ in range(60):
        states = torrent_states(name)
        if all(h in states and states[h]["progress"] == 1 and states[h]["state"] in SEEDING
               for h, _ in torrents.values()):
            break
        time.sleep(1)
    else:
        raise RuntimeError("qbtcheck fixtures did not start seeding")
    if states[torrents["private"][0]]["private"] is not True or states[torrents["public"][0]]["private"] is not False:
        raise RuntimeError("qBittorrent did not report the fixtures' private flags")
    trackers = json.loads(api(name, "torrents/trackers?hash=" + torrents["private"][0]))
    sticky = {t["msg"] for t in trackers if t["url"].startswith("** [")}
    if sticky != {QBTCHECK_FRENCH_MSG}:
        raise RuntimeError("Private tracker message was not translated: " + repr(sticky))
    if QBTCHECK_PRIVATE_ANNOUNCE not in [t["url"] for t in trackers]:
        raise RuntimeError("Private torrent lost its announce URL")
    return name, torrents

def qbtcheck_log(name, torrent, decision):
    """Count checks that logged `decision` right after evaluating `torrent` as active and completed."""
    info_hash, file_name = torrent
    result = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=30)
    lines = (result.stdout + result.stderr).splitlines()
    seen = f"{info_hash[-6:]}: {file_name} active: (True) completed: (True)"
    return sum(1 for i, line in enumerate(lines[:-1]) if line == seen and lines[i + 1] == decision)

run(["docker", "pull", "--platform", "linux/amd64", QBTCHECK_OLD], timeout=300)
old_check, old_torrents = qbtcheck_fixture("old", QBTCHECK_OLD)
new_check, new_torrents = qbtcheck_fixture("new", IMAGE)
deadline = time.monotonic() + 600
old_paused = False
while True:
    new_states = torrent_states(new_check)
    if new_states[new_torrents["private"][0]]["state"] not in SEEDING:
        raise RuntimeError("New image stopped the private torrent: " + new_states[new_torrents["private"][0]]["state"])
    if not old_paused:
        old_paused = torrent_states(old_check)[old_torrents["private"][0]]["state"] in STOPPED
    checks = qbtcheck_log(new_check, new_torrents["private"], "Not pausing (private torrent), continuing...")
    if checks >= 3 and old_paused:
        break
    if time.monotonic() > deadline:
        raise RuntimeError(f"qbtcheck timed out: new image checks of the private torrent={checks}, "
                           f"5.2.4_2.0.15.0-5 paused it={old_paused}")
    time.sleep(10)
if new_states[new_torrents["public"][0]]["state"] not in STOPPED:
    raise RuntimeError("New image did not pause the public torrent: " + new_states[new_torrents["public"][0]]["state"])
if qbtcheck_log(new_check, new_torrents["public"], "Public! Pausing...") < 1:
    raise RuntimeError("qbtcheck did not log pausing the public torrent")
if torrent_states(old_check)[old_torrents["public"][0]]["state"] not in STOPPED:
    raise RuntimeError("5.2.4_2.0.15.0-5 did not pause the public torrent")
print(f"PASS: qbtcheck kept the private torrent (French WebUI, /announce/<key>) seeding over {checks} checks "
      "and paused the public one; 5.2.4_2.0.15.0-5 paused the same private torrent", flush=True)
stop(old_check)
stop(new_check)

run([sys.executable, str(Path(__file__).with_name("registry-check.py")), IMAGE])
print("PASS: registry precondition; image is ready to publish", flush=True)
