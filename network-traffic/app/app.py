"""The add-on's own service: a capture supervisor, an upload lifecycle loop,
and a small status dashboard.

Both loops run on their own daemon threads from main(), the same shape
addon-watchdog's scanner()/io_sampler() use: capture keeps tcpdump alive,
lifecycle turns what it produces into MinIO objects, and neither has to wait
on the other or on a page load.
"""
from __future__ import annotations

import ipaddress
import json
import os
import threading
import time

from flask import Flask, Response, jsonify, render_template, request

import capture
import lifecycle
import status

OPTIONS_PATH = "/data/options.json"

# Ingress passes the authenticated Home Assistant user's ID in this header —
# the same convention the trackers and Detection Hub use.
INGRESS_USER_ID_HEADER = "X-Remote-User-ID"

# Where a request has to come FROM before its headers are worth reading.
#
# `host_network: true` puts this container in the host's own network namespace,
# so a socket bound to 0.0.0.0 here is bound to every interface the host has,
# the LAN included. There is no `ports` mapping to omit and no Docker bridge in
# the way — "no published host port" is true of config.yaml and false of the
# socket, which is the gap this closes.
#
# It matters more here than anywhere else in this repository: the endpoints
# behind this gate pause a capture and irreversibly delete a MinIO prefix, and
# the credential in front of them is a header the caller writes itself. Ingress
# always arrives from the Supervisor's address on the hassio bridge, so
# anything from outside that network did not come through Home Assistant.
SUPERVISOR_NETWORK = ipaddress.ip_network("172.30.32.0/23")


def _from_supervisor(remote_addr):
    """True for the hassio bridge and for loopback.

    Loopback is allowed so the add-on can be run and tested outside Home
    Assistant, where there is no bridge at all; on the host that address is not
    reachable from another machine, so it costs nothing here.
    """
    if not remote_addr:
        return False
    try:
        addr = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    return addr.is_loopback or addr in SUPERVISOR_NETWORK


# Addresses already named in the log, so a refused caller is reported once
# rather than on every retry — both to keep the log readable and so that
# something on the LAN cannot flood it by polling.
_refused_sources = set()
_REFUSED_LOG_CAP = 50


def _log_refusal(remote_addr):
    """Name a refused source once.

    This exists for the case where the assumption above is wrong for somebody's
    installation — if ingress ever arrives from an address outside the bridge
    network, this add-on goes quiet, and the difference between "broken" and
    "add that address" is whether the log says which one was turned away.
    """
    if remote_addr in _refused_sources:
        return
    if len(_refused_sources) < _REFUSED_LOG_CAP:
        _refused_sources.add(remote_addr)
    _log(
        f"refused a request from {remote_addr or 'an unknown address'}: not on "
        f"{SUPERVISOR_NETWORK} or loopback, so it did not come through "
        f"Home Assistant's ingress"
    )


app = Flask(__name__)

_options = {}
_capture: capture.Capture | None = None
_lifecycle: lifecycle.Lifecycle | None = None
_started_at = time.time()


def _log(message):
    """Local time, so this lines up with the Supervisor log next to it."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    print(f"{stamp} [Network Traffic Monitor] {message}", flush=True)


def load_options():
    defaults = {
        "capture_interfaces": "any",
        "bpf_filter": "",
        "rotate_seconds": 300,
        "retention_files": 12,
        "snap_length": 0,
        "minio_endpoint": "http://172.30.32.1:9000",
        "minio_access_key": "minioadmin",
        "minio_secret_key": "changeme",
        "minio_bucket": "raw",
        "minio_prefix": "network_traffic",
        "datalake_retention_days": 7,
        "capture_label": "",
        "restrict_to_user_ids": "",
        "bind_address": "0.0.0.0",
    }
    try:
        with open(OPTIONS_PATH) as handle:
            defaults.update(json.load(handle))
    except (OSError, ValueError) as exc:
        _log(f"could not read {OPTIONS_PATH} ({exc}); using defaults")
    return defaults


def get_allowed_user_ids():
    raw = (_options or {}).get("restrict_to_user_ids", "") or ""
    return {uid.strip() for uid in raw.replace("\n", ",").replace(" ", ",").split(",") if uid.strip()}


def _access_denied_html(user_id):
    shown = user_id or "unknown"
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Access restricted</title></head><body>"
        "<h1>Access restricted</h1>"
        "<p>This Network Traffic Monitor is limited to specific Home Assistant "
        "users. Your account isn't on the list.</p>"
        f"<p>Your user ID is:<br><code>{shown}</code></p>"
        "<p>Ask whoever set up the add-on to add this ID to "
        "<strong>restrict_to_user_ids</strong> on the add-on's Configuration tab.</p>"
        "</body></html>"
    )


@app.before_request
def _enforce_access():
    """Only one door: ingress — and two things have to hold to come through it.

    **Where from.** `host_network: true` means this add-on listens on the
    host's own interfaces, so the first question is whether the request reached
    us across the hassio bridge or off the LAN. Only the bridge can be ingress.
    This check has to come first, because the one below it trusts a header, and
    a header off the LAN is worth nothing: without it, one curl with a made-up
    user ID could clear the datalake.

    **Who.** The Supervisor's proxy has already authenticated a Home Assistant
    user by the time it forwards, and passes their ID along; the
    `restrict_to_user_ids` option narrows that to named accounts.

    There is no api_token here, unlike the trackers: every byte this add-on
    produces goes to MinIO rather than out over an API, so nothing outside Home
    Assistant has any reason to reach it.

    A refusal is a plain 401/403 rather than a redirect, which is enough for
    the Add-on Watchdog's probe to count this as alive without holding any
    credential of its own — any status under 500 does.
    """
    if not _from_supervisor(request.remote_addr):
        _log_refusal(request.remote_addr)
        return Response(
            json.dumps({
                "error": "forbidden",
                "detail": (
                    "This add-on runs on the host network and answers only on "
                    "Home Assistant's ingress path. Open it from the Home "
                    "Assistant sidebar."
                ),
            }),
            status=403,
            mimetype="application/json",
        )

    user_id = request.headers.get(INGRESS_USER_ID_HEADER)
    if not user_id:
        return Response(
            json.dumps({"error": "unauthorized", "detail": "requires Home Assistant ingress"}),
            status=401,
            mimetype="application/json",
        )
    allowed = get_allowed_user_ids()
    if not allowed or user_id in allowed:
        return None
    return Response(_access_denied_html(user_id), status=403, mimetype="text/html")


def _report_status():
    """Written on the same interval as the lifecycle loop's own poll, so a
    dead capture process or a growing upload backlog reaches the Add-on
    Watchdog within one cycle — the page answering fine is not evidence
    tcpdump is still running, the exact gap this convention exists to close.
    """
    cap = _capture.status() if _capture else {}
    life = _lifecycle.status() if _lifecycle else {}
    # A pause is a deliberate operator action, not a fault — the same
    # distinction ignore_stopped draws for a boot:manual add-on the watchdog
    # finds stopped on purpose. Reporting it as degraded would train whoever
    # paused this to ignore the alert the next time it fires for a real crash.
    if cap.get("paused"):
        ok, details = True, ["capture paused"]
    else:
        ok = bool(cap.get("running"))
        details = [] if ok else ["tcpdump is not running"]
    if life.get("last_error"):
        details.append(life["last_error"])
    status.write_status(ok, "; ".join(details) or "capturing", metrics={**cap, **life})


def status_loop(poll_seconds=5):
    while True:
        try:
            _report_status()
        except Exception as exc:  # noqa: BLE001 - the loop outlives one report
            _log(f"status report raised {type(exc).__name__}: {exc}")
        time.sleep(poll_seconds)


def uptime(seconds):
    if seconds is None:
        return "—"
    if seconds < 90:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


@app.route("/")
def index():
    return render_template(
        "index.html",
        cap=_capture.status() if _capture else {},
        life=_lifecycle.status() if _lifecycle else {},
        options=_options,
        uptime_seconds=int(time.time() - _started_at),
        uptime=uptime,
    )


@app.route("/api/status")
def api_status():
    return jsonify({
        "capture": _capture.status() if _capture else {},
        "lifecycle": _lifecycle.status() if _lifecycle else {},
        "started_at": _started_at,
    })


@app.route("/api/health")
def api_health():
    """What the Add-on Watchdog's probe hits — not `/`, because the
    dashboard answers perfectly well with a dead tcpdump process behind it.

    A pause counts as healthy: it is a deliberate stop, not tcpdump having
    died, and reporting it as degraded would be an alert someone would
    quickly learn to ignore.
    """
    cap = _capture.status() if _capture else {}
    if cap.get("paused"):
        return jsonify({"ok": True, "detail": "capture paused"}), 200
    ok = bool(cap.get("running"))
    detail = "capturing" if ok else "tcpdump is not running"
    return jsonify({"ok": ok, "detail": detail}), (200 if ok else 503)


@app.route("/api/pause", methods=["POST"])
def api_pause():
    """What the dashboard's Pause button calls. Stops tcpdump and keeps it
    stopped — including across a restart — until /api/resume is called.
    """
    if _capture:
        _capture.pause()
    return jsonify({"paused": True})


@app.route("/api/resume", methods=["POST"])
def api_resume():
    if _capture:
        _capture.resume()
    return jsonify({"paused": False})


@app.route("/api/datalake-usage")
def api_datalake_usage():
    """What the dashboard's usage tile and the Clear button's confirmation
    prompt are populated from."""
    if not _lifecycle:
        return jsonify({"count": None, "bytes": None, "error": "not ready yet"}), 503
    count, total_bytes, err = _lifecycle.datalake_usage()
    return jsonify({"count": count, "bytes": total_bytes, "error": err})


@app.route("/api/clear-datalake", methods=["POST"])
def api_clear_datalake():
    """Permanently deletes everything under this add-on's own prefix in
    MinIO. Scoped there in uploader.clear_prefix — never the whole bucket,
    which is shared with the trackers' own data. The dashboard's own
    confirmation dialog is the only thing standing between a click and a
    real, irreversible delete, so this endpoint does not ask twice.
    """
    if not _lifecycle:
        return jsonify({"deleted": None, "bytes": None, "error": "not ready yet"}), 503
    count, freed_bytes, err = _lifecycle.clear_datalake()
    return jsonify({"deleted": count, "bytes": freed_bytes, "error": err}), (200 if not err else 502)


def main():
    global _options, _capture, _lifecycle
    _options = load_options()
    _log(
        f"capturing {_options['capture_interfaces']!r}, rotating every "
        f"{_options['rotate_seconds']}s, keeping {_options['retention_files']} files locally, "
        f"shipping to {_options['minio_endpoint']}/{_options['minio_bucket']}/{_options['minio_prefix']}"
    )

    _capture = capture.Capture(_options, log=_log)
    _lifecycle = lifecycle.Lifecycle(_options, log=_log)
    if _capture.paused:
        _log("starting paused (resume from the dashboard or POST /api/resume)")

    threading.Thread(target=_capture.run_forever, daemon=True).start()
    threading.Thread(target=_lifecycle.run_forever, daemon=True).start()
    threading.Thread(target=status_loop, daemon=True).start()

    port = int(os.environ.get("PORT", "8099"))
    # Defaults to every interface, because with host_network that is the only
    # bind this add-on is known to reach ingress on across every installation,
    # and a wrong bind is a dead add-on rather than a degraded one. The request
    # gate above is what actually keeps the LAN out; narrowing this to
    # 172.30.32.1 closes the port as well, and is worth doing once you have
    # confirmed ingress still opens.
    host = (_options.get("bind_address") or "0.0.0.0").strip()
    from waitress import serve

    _log(
        f"serving on {host}:{port} (waitress); requests accepted only from "
        f"{SUPERVISOR_NETWORK} and loopback"
    )
    serve(app, host=host, port=port, threads=4)


if __name__ == "__main__":
    main()
