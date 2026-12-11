#!/usr/bin/env python3
"""Report pn_update_all status to psrmon. Never fails: always exits 0.

The start event clears the previous loop error without clearing pulsar history.

Environment:
  PSRMON_API_KEY            required (unset => do nothing)
  PSRMON_BASE_URL           default http://psrweb.ast.man.ac.uk/psrmon
  PSRMON_MODULE_ID          default pn-update-<hostname>
  PSRMON_TIMEOUT_SECONDS    default 28800 (module goes stale if no report in this time)
  PSRMON_WARN_QUEUE / PSRMON_ERROR_QUEUE   thresholds on pending pulsars with >5 TOAs (20 / 50)
  PSRMON_STATE_FILE         default ~/.cache/pn_update_all_state.json
  TIMING_API_KEY, TIMING_WEB_BASE_URL (or TIMING_WEB_STATE_URL)   for queue metrics
"""

import argparse
import json
import os
import socket
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

WEEK = 7 * 86400
MIN_TOAS = 5
RANK = {"OK": 0, "WARNING": 1, "ERROR": 2}


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"events": []}


def save_state(path, state):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(state, f)
    except OSError:
        pass


def queue_metrics():
    base = os.environ.get("TIMING_WEB_BASE_URL", "").strip().rstrip("/")
    url = os.environ.get("TIMING_WEB_STATE_URL", "").strip() or (base + "/api/state.php" if base else "")
    key = os.environ.get("TIMING_API_KEY", "").strip()
    if not url or not key:
        return None
    try:
        with urllib.request.urlopen(url + "?" + urllib.parse.urlencode({"key": key}), timeout=20) as r:
            data = json.load(r)
    except Exception:
        return None
    pending = {}
    for run in data.get("runs", []):
        if run.get("status") == "pending":
            pending[run.get("pulsar")] = max(
                pending.get(run.get("pulsar"), 0), int(run.get("new_observations") or 0)
            )
    return {
        "pending_pulsars": len(pending),
        "pending_pulsars_gt5_toas": sum(1 for n in pending.values() if n > MIN_TOAS),
        "manual_pulsars": len(data.get("manual_pulsars") or []),
        "postponed_pulsars": len(data.get("active_postponed_pulsars") or []),
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--event", choices=["start", "pulsar", "idle", "error"], required=True)
    p.add_argument("--pulsar", default="")
    p.add_argument("--result", choices=["ok", "fail", "timeout"], default="ok")
    p.add_argument("--message", default="")
    args = p.parse_args()

    api_key = os.environ.get("PSRMON_API_KEY", "")
    if not api_key:
        return
    host = socket.gethostname()
    base = os.environ.get("PSRMON_BASE_URL", "http://psrweb.ast.man.ac.uk/psrmon").rstrip("/")
    module_id = os.environ.get("PSRMON_MODULE_ID", f"pn-update")
    timeout_s = env_int("PSRMON_TIMEOUT_SECONDS", 28800)
    warn_q = env_int("PSRMON_WARN_QUEUE", 20)
    err_q = env_int("PSRMON_ERROR_QUEUE", 50)
    state_file = os.environ.get("PSRMON_STATE_FILE", os.path.expanduser("~/.cache/pn_update_all_state.json"))

    now = time.time()
    state = load_state(state_file)
    state["events"] = [e for e in state.get("events", []) if now - e["t"] < WEEK]
    if args.event == "pulsar":
        state["events"].append({"t": now, "pulsar": args.pulsar, "result": args.result})
        state["last_pulsar"] = args.pulsar
        state["last_result"] = args.result
    state["last_event"] = args.event
    if args.event == "error":
        state["last_error"] = args.message
    elif args.event in ("start", "idle"):
        state["last_error"] = ""
    save_state(state_file, state)

    ok_week = [e for e in state["events"] if e["result"] == "ok"]
    data = {
        "pulsars_processed_7d": len(ok_week),
        "unique_pulsars_processed_7d": len({e["pulsar"] for e in ok_week}),
        "failures_7d": len(state["events"]) - len(ok_week),
        "last_pulsar": state.get("last_pulsar", ""),
        "last_result": state.get("last_result", ""),
    }

    loop_state, loop_detail = "OK", f"last: {state.get('last_pulsar', '-')} {state.get('last_result', '')}".strip()
    if state.get("last_result") in ("fail", "timeout") and args.event == "pulsar":
        loop_state = "WARNING"
    if args.event == "error" or state.get("last_error"):
        loop_state, loop_detail = "ERROR", state.get("last_error") or args.message

    components = [{"key": "loop", "state": loop_state, "detail": loop_detail}]
    summary = f"{data['pulsars_processed_7d']} processed/7d"

    q = queue_metrics()
    if q:
        data.update(q)
        n = q["pending_pulsars"]
        n_gt = q["pending_pulsars_gt5_toas"]
        qstate = "ERROR" if n_gt >= err_q else "WARNING" if n_gt >= warn_q else "OK"
        components.append({
            "key": "queue",
            "state": qstate,
            "detail": f"{n} pending ({q['pending_pulsars_gt5_toas']} >{MIN_TOAS} TOAs), "
                      f"{q['manual_pulsars']} manual, {q['postponed_pulsars']} postponed",
        })
        summary += f", {n} pending ({q['pending_pulsars_gt5_toas']} >{MIN_TOAS} TOAs)"

    overall = max((c["state"] for c in components), key=RANK.get)
    ts = datetime.now(timezone.utc)
    payload = {
        "module_id": module_id,
        "module_type": "pn_tracking",
        "host": host,
        "timestamp": ts.isoformat(),
        "timeout_timestamp": (ts + timedelta(seconds=timeout_s)).isoformat(),
        "overall_state": overall,
        "summary": summary,
        "diagnostics_ok": True,
        "payload_version": "1.0",
        "components": components,
        "data": data,
    }
    req = urllib.request.Request(
        f"{base}/api/modules/{module_id}/state",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as exc:
        print(f"psrmon report failed: {exc}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"psrmon report failed: {exc}")
