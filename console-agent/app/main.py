#!/usr/bin/env python3
"""Console Agent: push this HAOS host's state to a console ingest endpoint.

The endpoint is yours to choose: set `ingest_url`, `ingest_token` and
`host_id` in the add-on's Configuration tab. Nothing here is tied to a
particular console deployment.

Host CPU/RAM come from /proc via psutil -- inside a container those files
describe the HOST, so no API is needed for the two numbers that matter most.
Disk, uptime, versions and the add-on list come from the Supervisor API.
HA's own automatic backup comes from the Backup integration's entities, read
through the Supervisor's proxy to HA's API (config.yaml homeassistant_api).

Network throughput is NOT reported. /proc/net/dev is per network namespace,
and this add-on deliberately has no host_network, so a psutil counter here
would measure the add-on's own traffic rather than the host's. The contract
requires net_rx_bps/net_tx_bps, so they are sent as 0: an honest zero beats
a plausible-looking wrong number on a dashboard.

Never exits on a push failure: the console's SIGNAL LOST is the liveness
signal. Only GET calls are made to the Supervisor.

With the `pulse` option on (the default), a second thread posts a small
live-graph sample (CPU, memory, swap, load, temperature) every 2 s to
<ingest_url>/pulse over one kept-alive connection, beside the 30 s snapshot.
Network is 0 there too, for the same reason as above.

With the `mqtt` option on (the default) and Home Assistant's MQTT broker
present, both are published to that broker instead (fleet/<host_id>/snapshot,
/pulse, retained; /status online/offline as the last will), using the broker
login the Supervisor hands this add-on (config.yaml `services: mqtt:want`).
Each message is a signed envelope (fleet_envelope): the body plus an
HMAC-SHA256 keyed with the ingest token, so whoever relays it to the console
can refuse a forgery. The same format as serverconfig's console-agent.py; the
relay is its fleet-forward.py. If the broker can't be reached the add-on POSTs
as before: the snapshot at once, the pulse after MQTT_FALLBACK_S without it.
"""
import glob
import hashlib
import hmac
import json
import os
import sys
import threading
import time
from datetime import timezone

import psutil
import requests

SUPERVISOR = "http://supervisor"
OPTIONS = "/data/options.json"
# Placeholder, not a working endpoint: example.com is reserved by RFC 2606 and
# can never resolve to a real console, so an unconfigured add-on cannot post
# this host's metrics to somebody else's server.
DEFAULT_INGEST_URL = "https://console.example.com/api/ingest"
# The console identifies hosts by this id and binds each ingest token to one,
# so it must match the id the token was issued for or the push is rejected.
DEFAULT_HOST_ID = "homeassistant"
# Host thermal sensors are visible inside add-on containers on HAOS
# generic-x86-64 (verified 2026-09-07: acpitz, x86_pkg_temp, iwlwifi zones and
# a coretemp hwmon). Module-level so the tests can point them at a fake tree.
THERMAL_GLOB = "/sys/class/thermal/thermal_zone*"
HWMON_GLOB = "/sys/class/hwmon/hwmon*"


def cpu_temp_c():
    """CPU package temperature in °C (1 dp), or None when no CPU sensor is
    visible. The x86_pkg_temp thermal zone first; else the coretemp hwmon's
    temp1_input (the package reading on Intel). acpitz/iwlwifi are not the CPU."""
    for z in sorted(glob.glob(THERMAL_GLOB)):
        try:
            if open(f"{z}/type").read().strip() == "x86_pkg_temp":
                return round(int(open(f"{z}/temp").read()) / 1000.0, 1)
        except (OSError, ValueError):
            continue
    for h in sorted(glob.glob(HWMON_GLOB)):
        try:
            if open(f"{h}/name").read().strip() == "coretemp":
                return round(int(open(f"{h}/temp1_input").read()) / 1000.0, 1)
        except (OSError, ValueError):
            continue
    return None


class Supervisor:
    def __init__(self, token: str):
        self.h = {"Authorization": f"Bearer {token}"}

    def _get(self, path: str):
        r = requests.get(SUPERVISOR + path, headers=self.h, timeout=10)
        r.raise_for_status()
        return r.json()["data"]

    def host_info(self):
        return self._get("/host/info")

    def core_info(self):
        return self._get("/core/info")

    def addons(self):
        try:
            return self._get("/addons")["addons"]
        except requests.HTTPError as e:
            # The Supervisor CLI deprecates "addons" in favour of "apps", so a
            # 404 here plausibly means the REST path was renamed too. Anything
            # else (401/403 from a missing hassio_role, a 5xx) is a real error
            # about /addons and must surface with its own status rather than
            # being masked by a second failing request.
            if e.response is not None and e.response.status_code == 404:
                return self._get("/apps")["apps"]
            raise

    def addon_stats(self, slug: str):
        return self._get(f"/addons/{slug}/stats")

    def ha_state(self, entity_id: str):
        """One entity from Home Assistant's own API (config.yaml homeassistant_api), or None if it has none."""
        r = requests.get(f"{SUPERVISOR}/core/api/states/{entity_id}", headers=self.h, timeout=10)
        self.ha_status = r.status_code
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def mqtt_service(self):
        """The broker the Supervisor offers (host, port, username, password), or None without one."""
        try:
            return self._get("/services/mqtt")
        except requests.RequestException:
            return None


MQTT_FALLBACK_S = 120      # the pulse POSTs directly once the broker has been gone this long


def fleet_envelope(kind: str, body: bytes, token: str, host_id: str, ts_ms: int = None) -> bytes:
    """A signed MQTT message: the body plus an HMAC-SHA256 over v1, host, kind,
    ms time and body, keyed with the ingest token. Must match serverconfig's
    console-agent.py fleet_envelope and fleet-forward.py verify()."""
    ts = int(time.time() * 1000) if ts_ms is None else ts_ms
    text = body.decode()
    sig = hmac.new(token.encode(), f"v1\n{host_id}\n{kind}\n{ts}\n{text}".encode(), hashlib.sha256).hexdigest()
    return json.dumps({"v": 1, "host": host_id, "kind": kind, "ts": ts, "body": text, "sig": sig},
                      separators=(",", ":")).encode()


class FleetMqtt:
    """One broker connection shared by the snapshot and the pulse (paho's
    publish is thread-safe). Reconnects by itself; publish() is False while
    the broker is away, and `seen` is when a publish last went through."""

    def __init__(self, conf: dict, host_id: str, token: str):
        import paho.mqtt.client as mqtt
        self.host_id, self.token, self.seen = host_id, token, time.monotonic()
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"console-agent-{host_id}")
        self.c.username_pw_set(conf.get("username"), conf.get("password"))
        self.c.will_set(f"fleet/{host_id}/status", "offline", qos=1, retain=True)
        self.c.on_connect = lambda c, *a, **k: c.publish(f"fleet/{host_id}/status", "online", qos=1, retain=True)
        self.c.reconnect_delay_set(1, 30)
        self.c.connect_async(conf["host"], int(conf.get("port") or 1883), keepalive=30)
        self.c.loop_start()

    def connected(self) -> bool:
        return self.c.is_connected()

    def publish(self, kind: str, body: bytes, qos: int) -> bool:
        if not self.c.is_connected():
            return False
        info = self.c.publish(f"fleet/{self.host_id}/{kind}", fleet_envelope(kind, body, self.token, self.host_id),
                              qos=qos, retain=True)
        if qos:
            info.wait_for_publish(timeout=10)
        ok = info.is_published() if qos else info.rc == 0
        if ok:
            self.seen = time.monotonic()
        return ok


def _safe(fn, default):
    try:
        return fn()
    except Exception as e:                    # noqa: BLE001 -- degrade, never crash
        print(f"console-agent: supervisor call failed: {e}", flush=True)
        return default


_last_note = None


def _note(msg: str) -> None:
    """Log a line only when it changes, so a steady state does not flood the log every snapshot."""
    global _last_note
    if msg != _last_note:
        _last_note = msg
        print(f"console-agent: {msg}", flush=True)


def _when(iso):
    """An HA timestamp state as a datetime, or None for unknown/unavailable."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None


def ha_backup(sup):
    """HA's own automatic backup (Settings > System > Backups) as one console backup
    job, from the Backup integration's entities; None when HA has no such entities."""
    st = {k: sup.ha_state(k) for k in (
        "sensor.backup_last_attempted_automatic_backup", "sensor.backup_last_successful_automatic_backup",
        "sensor.backup_next_scheduled_automatic_backup", "sensor.backup_last_successful_automatic_backup_size",
        "event.backup_automatic_backup")}
    val = lambda k: (st[k] or {}).get("state")
    tried, done = _when(val("sensor.backup_last_attempted_automatic_backup")), _when(val("sensor.backup_last_successful_automatic_backup"))
    last = tried or done
    if last is None:
        _note(f"no HA backup entities to report (last HTTP status {getattr(sup, 'ha_status', None)}, "
              f"states {[val(k) for k in st]})")
        return None
    _note("reporting HA's automatic backup")
    nxt = _when(val("sensor.backup_next_scheduled_automatic_backup"))
    ev = (st["event.backup_automatic_backup"] or {}).get("attributes") or {}
    # HA's own verdict on its last automatic run; a run that never happens shows as overdue instead.
    ok = ev.get("event_type") != "failed"
    z = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fmt = lambda d: d.astimezone().strftime("%b %-d, %-I:%M %p")
    detail = {}
    try:
        detail["Size"] = f"{float(val('sensor.backup_last_successful_automatic_backup_size')) / 1024:.1f} GB"
    except (TypeError, ValueError):
        pass
    if nxt:
        detail["Next scheduled"] = fmt(nxt)
    if ev.get("failed_reason"):
        detail["Failure"] = str(ev["failed_reason"])[:200]
    # Overdue once the next scheduled run is 6 h late; 36 h when HA has no schedule.
    stale = int((nxt - last).total_seconds()) + 21600 if nxt and nxt > last else 129600
    return {"name": "HA automatic backup", "kind": "ha", "ok": ok, "last_run_at": z(last),
            "last_success_at": z(done) if done else None, "stale_after_s": max(60, stale), "detail": detail}


def build_snapshot(sup, addon_stats: bool = True, sample_seconds: float = 1.0,
                   host_id: str = DEFAULT_HOST_ID) -> dict:
    cpu = psutil.cpu_percent(interval=sample_seconds)
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    host = _safe(sup.host_info, {})
    core = _safe(sup.core_info, {})
    boot_us = host.get("boot_timestamp")
    uptime = int(time.time() - boot_us / 1e6) if boot_us else int(time.time() - psutil.boot_time())
    load = os.getloadavg()
    kernel = " · ".join(x for x in [
        host.get("kernel"),
        (host.get("operating_system") or "").replace("Home Assistant OS", "HAOS") or None,
        f"Core {core['version']}" if core.get("version") else None] if x)
    containers = []
    for a in _safe(sup.addons, []):
        slug = a.get("slug", "")
        state = a.get("state") or "unknown"
        version = str(a.get("version") or "")
        # The console's container table renders name/status/stats but not
        # `image`, so the version would be invisible if it lived only there.
        # Keep `image` (the contract requires it) and repeat the version here.
        status = " · ".join([state] + ([f"v{version}"] if version else []) + [slug])
        c = {"name": a.get("name") or slug, "image": version,
             "state": state, "health": "none", "status": status}
        if addon_stats and state == "started":
            st = _safe(lambda: sup.addon_stats(slug), None)
            if st:
                c["cpu_pct"] = round(float(st.get("cpu_percent") or 0), 2)
                c["mem_mb"] = round(float(st.get("memory_usage") or 0) / 2**20)
        containers.append(c)
    return {
        "schema": 1, "host": host_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "kernel": kernel or "unknown",
        "metrics": {
            "cpu_pct": round(min(100.0, cpu), 1),
            "load1": round(load[0], 2), "load5": round(load[1], 2), "load15": round(load[2], 2),
            "mem_total_mb": round(vm.total / 2**20), "mem_used_mb": round((vm.total - vm.available) / 2**20),
            "swap_used_mb": round(sw.used / 2**20), "swap_total_mb": round(sw.total / 2**20),
            "disk_root_total_gb": float(host.get("disk_total") or 0),
            "disk_root_used_gb": float(host.get("disk_used") or 0),
            # Namespaced counters would measure this container, not the host --
            # see the module docstring. Zero, not a wrong number.
            "net_rx_bps": 0, "net_tx_bps": 0,
            "cpu_temp_c": cpu_temp_c(), "top_process": None, "uptime_s": max(0, uptime),
        },
        "containers": sorted(containers, key=lambda c: c["name"].lower()),
        "timers": [], "failed_units": [], "heartbeats": [], "logs": {},
    } | ({"backups": [b]} if (b := _safe(lambda: ha_backup(sup), None)) else {})


def push(url: str, token: str, body: bytes, host_id: str = DEFAULT_HOST_ID) -> None:
    try:
        r = requests.post(url, data=body, timeout=10,
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                   # No version here on purpose: the only
                                   # version of record is config.yaml, and a
                                   # copy in this file would drift from it
                                   # silently.
                                   "User-Agent": f"console-agent ({host_id})"})
        if r.status_code == 204:
            print(f"console-agent: 204 ({len(body)} bytes)", flush=True)
        else:
            print(f"console-agent: HTTP {r.status_code} from console: {r.text[:500]}", flush=True)
    except requests.RequestException as e:
        print(f"console-agent: console unreachable: {e}", flush=True)


PULSE_EVERY = float(os.environ.get("CONSOLE_PULSE_INTERVAL", "2"))


def pulse_sample(state: dict, host_id: str = DEFAULT_HOST_ID) -> dict:
    """One 2 s live-graph sample. CPU comes from this function's OWN
    cpu_times() deltas, never psutil.cpu_percent(None): that keeps shared
    "since the last call" state, and the snapshot's cpu_percent(interval=...)
    on the main thread would reset it under us, skewing both."""
    now = time.time()
    t = psutil.cpu_times()
    total, idle = sum(t), t.idle + getattr(t, "iowait", 0.0)
    prev = state.get("prev")
    cpu = 100.0 * (1 - (idle - prev[1]) / (total - prev[0])) if prev and total > prev[0] else 0.0
    state["prev"] = (total, idle)
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    return {
        "host": host_id, "t": int(now * 1000),
        "cpu_pct": round(max(0.0, min(100.0, cpu)), 1),
        "mem_used_mb": round((vm.total - vm.available) / 2**20), "mem_total_mb": round(vm.total / 2**20),
        "swap_used_mb": round(sw.used / 2**20), "swap_total_mb": round(sw.total / 2**20),
        "net_rx_bps": 0, "net_tx_bps": 0,      # no host network: see the module docstring
        "load1": round(os.getloadavg()[0], 2),
        "cpu_temp_c": cpu_temp_c(),
    }


def pulse_loop(url: str, token: str, host_id: str, fm: "FleetMqtt" = None) -> None:
    """Send a pulse every 2 s: published over MQTT when `fm` is up, else
    POSTed over one kept-alive session (and POSTed anyway once the broker has
    been gone MQTT_FALLBACK_S). A failed send drops that sample; failures log
    once and then once a minute; nothing raises."""
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                            "User-Agent": f"console-pulse ({host_id})"})
    state, failing, backoff = {}, 0, PULSE_EVERY
    pulse_sample(state, host_id)
    nxt = time.monotonic() + PULSE_EVERY
    while True:
        time.sleep(max(0.0, nxt - time.monotonic()))
        body = json.dumps(pulse_sample(state, host_id), separators=(",", ":")).encode()
        via_http = fm is None or (not fm.connected() and time.monotonic() - fm.seen > MQTT_FALLBACK_S)
        try:
            if not via_http:
                if not fm.publish("pulse", body, 0):
                    raise RuntimeError("MQTT broker unreachable")   # drop the sample until the fallback starts
            else:
                r = session.post(url, data=body, timeout=5)
                if r.status_code != 204:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
            if failing:
                print(f"console-pulse: recovered after {failing} failed posts", flush=True)
            failing, backoff = 0, PULSE_EVERY
        except Exception as e:                # noqa: BLE001 -- degrade, never crash
            failing += 1
            if failing == 1 or failing % max(1, int(60 / PULSE_EVERY)) == 0:
                print(f"console-pulse: {'post' if via_http else 'publish'} failed ({failing} in a row): {e}", flush=True)
            backoff = PULSE_EVERY if not via_http else min(30.0, backoff * 2)   # keep sampling while the broker is away
        nxt += PULSE_EVERY if not failing else backoff
        if time.monotonic() - nxt > 10 * PULSE_EVERY:   # suspended: resync, don't burst
            nxt = time.monotonic()


def load_options(path: str = OPTIONS):
    """Returns the options dict, or None if the file is unreadable/not JSON."""
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"console-agent: cannot read {path}: {e}", flush=True)
        return None


def main() -> int:
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        print("console-agent: SUPERVISOR_TOKEN missing; is hassio_api set in config.yaml?", flush=True)
        return 2
    opts = load_options(OPTIONS)
    if opts is None:
        # A corrupt options file is a misconfiguration, not a transient fault:
        # exit non-zero so the Supervisor shows the add-on as failed.
        print("console-agent: options file is unusable; not starting.", flush=True)
        return 2
    ingest_token = opts.get("ingest_token", "")
    if not ingest_token:
        print("console-agent: ingest_token option is empty; set it in the add-on configuration. Idling.", flush=True)
    ingest_url = opts.get("ingest_url") or DEFAULT_INGEST_URL
    host_id = (opts.get("host_id") or "").strip() or DEFAULT_HOST_ID
    if ingest_url == DEFAULT_INGEST_URL:
        print("console-agent: ingest_url is still the example placeholder; "
              "set it to your own console in the add-on configuration. Idling.", flush=True)
    sup = Supervisor(token)
    interval = int(opts.get("interval_seconds", 30))
    fm = None
    if ingest_token and opts.get("mqtt", True):
        conf = sup.mqtt_service()
        if conf and conf.get("host"):
            fm = FleetMqtt(conf, host_id, ingest_token)
            print(f"console-agent: publishing to the MQTT broker at {conf['host']} as fleet/{host_id}", flush=True)
        else:
            print("console-agent: mqtt is on but the Supervisor offers no MQTT broker; POSTing.", flush=True)
    if ingest_token and ingest_url != DEFAULT_INGEST_URL and opts.get("pulse", True):
        pulse_url = ingest_url.rstrip("/") + "/pulse"
        threading.Thread(target=pulse_loop, args=(pulse_url, ingest_token, host_id, fm), name="pulse", daemon=True).start()
        print(f"console-agent: pulse every {PULSE_EVERY:g}s to {pulse_url}", flush=True)
    while True:
        started = time.time()
        if ingest_token and ingest_url != DEFAULT_INGEST_URL:
            # A bug in build_snapshot must not become a Supervisor restart loop:
            # one log line per interval is far easier to diagnose than a
            # container that keeps dying before its own log can be read.
            try:
                body = json.dumps(build_snapshot(sup, bool(opts.get("addon_stats", True)),
                                                 host_id=host_id),
                                  separators=(",", ":")).encode()
                if fm is not None and fm.publish("snapshot", body, 1):
                    print(f"console-agent: published over MQTT ({len(body)} bytes)", flush=True)
                else:
                    push(ingest_url, ingest_token, body, host_id)
            except Exception as e:            # noqa: BLE001 -- degrade, never crash
                print(f"console-agent: snapshot failed: {e!r}", flush=True)
        time.sleep(max(1.0, interval - (time.time() - started)))


if __name__ == "__main__":
    sys.exit(main())
