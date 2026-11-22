#!/usr/bin/env python3
"""
Weight check server (Flask)
===========================

1. The WT32-ETH01 calls   GET /send_weight?weight=<corrected>&raw=<raw>
2. The server compares the weight with the lower and upper limit of the
   SELECTED sample (limits are set on the web page).
3. Weight inside the limits (limits included) -> {"result": "pass", "led": "green"}
   anything else                              -> {"result": "fail", "led": "red"}
   The WT32 sketch switches its PASS (green) / FAIL (red) outputs from "result".
4. The WT32 sketch (weight_checker_calibrated_fine_tuned.ino) serves its own API on
   port 80. This server calls it for you and the page has a panel for each group:

     Default calibration    GET /calibration   POST /calibrate   POST /calibration/reset
     Ranges (own m and c    GET /ranges        POST /ranges      POST /range
     per part of the        POST /range/delete                   POST /ranges/clear
     balance's range)
     Network + server       GET /config        POST /config      POST /config/reset

   corrected weight = m * raw + c, where m and c come from the range that holds the
   RAW reading (from <= raw < to), or from the default calibration if no range does.
   m and c can also be CALCULATED from standard (certified) weights by least-squares
   regression and sent to the WT32 as the default or as one range.

   If the WT32's IP address is changed through this page, the server remembers the
   new address by itself (it is stored in weight_db.json).

Run:   pip install flask requests
       python app.py
Open:  http://localhost:5000
"""
import csv
import json
import math
import os
import re
import threading
import time
from collections import deque
from datetime import datetime

import requests
from flask import Flask, Response, jsonify, request

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WT32_URL = "http://192.168.0.50"      # first-start address of the WT32 (DEF_IP in the sketch)
CAL_API_KEY = "change-me"             # same as CAL_API_KEY in the sketch
HOST, PORT = "0.0.0.0", 5000
SEND_PATH = "/send_weight"            # the WT32's server_path must be this

DB_FILE = "weight_db.json"            # samples, selected sample, points, WT32 address
LOG_FILE = "measurements.csv"         # every check received from the WT32

M_MIN, M_MAX = 0.9, 1.1               # a fitted slope outside this is refused (wrong weight?)
STALE_SECONDS = 120                   # "Add point" only accepts a reading newer than this
WT32_TIMEOUT = 3                      # seconds

# First start only. Placeholder limits: replace them on the web page.
DEFAULT_SAMPLES = [
    {"name": "Sample 100 g", "lower": 98.0, "upper": 102.0},
    {"name": "Sample 500 g", "lower": 495.0, "upper": 505.0},
]

app = Flask(__name__)
lock = threading.RLock()

# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def load_db():
    data = {"samples": [dict(s) for s in DEFAULT_SAMPLES],
            "active": DEFAULT_SAMPLES[0]["name"], "points": [], "next_id": 1,
            "wt32_url": None}
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                data.update(json.load(f))
        except Exception as e:
            print(f"[!] Could not read {DB_FILE}: {e}")
            os.replace(DB_FILE, DB_FILE + ".corrupt")
    return data


def save_db():
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2)
    os.replace(tmp, DB_FILE)


db = load_db()
last_check = None          # last request from the WT32 (dict)
last_raw = None            # {"raw": float, "t": epoch} newest raw reading
recent = deque(maxlen=100)


def active_sample():
    for s in db["samples"]:
        if s["name"] == db["active"]:
            return s
    return None


def wt32_base():
    """Address this server uses to reach the WT32."""
    return db.get("wt32_url") or WT32_URL


# ---------------------------------------------------------------------------
# 1. The WT32 asks: is this weight OK?
# ---------------------------------------------------------------------------
def judge(weight):
    s = active_sample()
    if s is None:
        return "fail", "no sample selected", None
    if weight < s["lower"]:
        return "fail", "below lower limit", s
    if weight > s["upper"]:
        return "fail", "above upper limit", s
    return "pass", "", s


@app.get(SEND_PATH)
def send_weight():
    global last_check, last_raw
    try:
        weight = float(request.args.get("weight", ""))
        if not math.isfinite(weight):
            raise ValueError
    except ValueError:
        return jsonify(result="fail", led="red", reason="invalid weight"), 400
    raw = request.args.get("raw", type=float)

    with lock:
        result, reason, s = judge(weight)
        now = time.time()
        entry = {
            "t": now, "time": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
            "weight": weight, "raw": raw, "result": result, "reason": reason,
            "sample": s["name"] if s else None,
            "lower": s["lower"] if s else None, "upper": s["upper"] if s else None,
        }
        last_check = entry
        recent.appendleft(entry)
        if raw is not None and math.isfinite(raw):
            last_raw = {"raw": raw, "t": now}

    new_file = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "raw", "weight", "sample", "lower", "upper", "result", "reason"])
        w.writerow([entry["time"], raw, weight, entry["sample"], entry["lower"],
                    entry["upper"], result, reason])

    return jsonify(result=result, led="green" if result == "pass" else "red", reason=reason,
                   sample=entry["sample"], lower=entry["lower"], upper=entry["upper"], weight=weight)


# ---------------------------------------------------------------------------
# 2. Samples (limits)
# ---------------------------------------------------------------------------
def number(value, label):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number.")
    if not math.isfinite(v):
        raise ValueError(f"{label} must be a number.")
    return v


@app.post("/api/samples")
def api_save_sample():
    d = request.get_json(silent=True) or {}
    name = str(d.get("name", "")).strip()
    try:
        lower, upper = number(d.get("lower"), "Lower limit"), number(d.get("upper"), "Upper limit")
    except ValueError as e:
        return jsonify(error=str(e)), 400
    if not name or len(name) > 40:
        return jsonify(error="Enter a sample name (up to 40 characters)."), 400
    if lower >= upper:
        return jsonify(error="The lower limit must be smaller than the upper limit."), 400
    with lock:
        for s in db["samples"]:
            if s["name"] == name:
                s["lower"], s["upper"] = lower, upper
                break
        else:
            db["samples"].append({"name": name, "lower": lower, "upper": upper})
        if db["active"] is None:
            db["active"] = name
        save_db()
    return jsonify(ok=True)


@app.post("/api/samples/delete")
def api_delete_sample():
    name = (request.get_json(silent=True) or {}).get("name")
    with lock:
        db["samples"] = [s for s in db["samples"] if s["name"] != name]
        if db["active"] == name:
            db["active"] = db["samples"][0]["name"] if db["samples"] else None
        save_db()
    return jsonify(ok=True)


@app.post("/api/active")
def api_select_sample():
    name = (request.get_json(silent=True) or {}).get("name")
    with lock:
        if not any(s["name"] == name for s in db["samples"]):
            return jsonify(error="Sample not found."), 404
        db["active"] = name
        save_db()
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# 3. Talking to the WT32 sketch
# ---------------------------------------------------------------------------
def wt32(method, path, body=None, auth=False, params=None):
    """Returns (http_status, json). Raises requests.RequestException if unreachable."""
    headers = {"X-API-Key": CAL_API_KEY} if auth else {}
    r = requests.request(method, wt32_base() + path, json=body, params=params,
                         headers=headers, timeout=WT32_TIMEOUT)
    try:
        data = r.json()
    except ValueError:
        data = {"error": r.text[:120]}
    return r.status_code, data


def wt32_error(status, data):
    msg = data.get("error") or data.get("msg") or f"The WT32 replied HTTP {status}."
    return jsonify(error=msg), (status if 400 <= status < 500 else 502)


def wt32_reply(method, path, body=None, auth=False, params=None):
    """Forward a request to the WT32 and hand its answer (or its error) to the page."""
    try:
        status, data = wt32(method, path, body, auth, params)
    except requests.RequestException:
        return jsonify(error=f"Cannot reach the WT32 at {wt32_base()}."), 502
    if status != 200:
        return wt32_error(status, data)
    return jsonify(data)


def remember_wt32_ip(ip):
    """The WT32 now answers on a new IP address: use it from now on."""
    if ip and re.fullmatch(r"[0-9.]{7,15}", str(ip)):
        with lock:
            db["wt32_url"] = f"http://{ip}"
            save_db()


@app.post("/api/wt32_address")
def api_wt32_address():
    """Tell the server where the WT32 is (use this if it was moved by hand)."""
    addr = str((request.get_json(silent=True) or {}).get("address", "")).strip().rstrip("/")
    if addr and not addr.lower().startswith("http"):
        addr = "http://" + addr
    if not re.fullmatch(r"https?://[A-Za-z0-9.\-]{1,63}(:[0-9]{1,5})?", addr):
        return jsonify(error="Enter an IP address or host name, for example 192.168.0.50."), 400
    with lock:
        db["wt32_url"] = addr
        save_db()
    return jsonify(ok=True, wt32_url=addr)


# ---- default calibration ----
@app.get("/api/calibration")
def api_cal_read():
    return wt32_reply("GET", "/calibration")


@app.post("/api/calibration")
def api_cal_set():
    d = request.get_json(silent=True) or {}
    try:
        m, c = number(d.get("m"), "m"), number(d.get("c"), "c")
    except ValueError as e:
        return jsonify(error=str(e)), 400
    if m == 0:
        return jsonify(error="m must not be 0."), 400
    return wt32_reply("POST", "/calibrate", {"m": m, "c": c}, auth=True)


@app.post("/api/calibration/reset")
def api_cal_reset():
    return wt32_reply("POST", "/calibration/reset", auth=True)


# ---- ranges (own m and c for each part of the balance's range) ----
def range_body(d):
    """Validated {"from","to","m","c"} for the WT32, or raises ValueError."""
    body = {"from": number(d.get("from"), "From"), "to": number(d.get("to"), "To"),
            "m": number(d.get("m"), "m"), "c": number(d.get("c"), "c")}
    if body["from"] >= body["to"]:
        raise ValueError("From must be smaller than To.")
    if body["m"] == 0:
        raise ValueError("m must not be 0.")
    return body


@app.get("/api/ranges")
def api_ranges_read():
    """Optional ?weight=<raw> asks the WT32 which range (or default) would apply."""
    weight = request.args.get("weight")
    if weight not in (None, ""):
        try:
            return wt32_reply("GET", "/ranges", params={"weight": number(weight, "Weight")})
        except ValueError as e:
            return jsonify(error=str(e)), 400
    return wt32_reply("GET", "/ranges")


@app.post("/api/ranges")
def api_ranges_replace():
    """Replace ALL ranges at once: {"ranges":[{"from":0,"to":500,"m":1.01,"c":-0.2}, ...]}"""
    d = request.get_json(silent=True) or {}
    items = d.get("ranges")
    if not isinstance(items, list):
        return jsonify(error='Send {"ranges":[{"from":..,"to":..,"m":..,"c":..}, ...]}.'), 400
    try:
        body = {"ranges": [range_body(i if isinstance(i, dict) else {}) for i in items]}
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return wt32_reply("POST", "/ranges", body, auth=True)


@app.post("/api/range")
def api_range_set():
    """Add one range, or update the one with the same from/to."""
    try:
        body = range_body(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return wt32_reply("POST", "/range", body, auth=True)


@app.post("/api/range/delete")
def api_range_delete():
    d = request.get_json(silent=True) or {}
    try:
        body = {"from": number(d.get("from"), "From"), "to": number(d.get("to"), "To")}
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return wt32_reply("POST", "/range/delete", body, auth=True)


@app.post("/api/ranges/clear")
def api_ranges_clear():
    return wt32_reply("POST", "/ranges/clear", auth=True)


# ---- network + server settings stored in the WT32 ----
CONFIG_FIELDS = ("ip", "subnet", "gateway", "dns", "server_host", "server_port", "server_path")


@app.get("/api/config")
def api_config_read():
    return wt32_reply("GET", "/config")


@app.post("/api/config")
def api_config_set():
    """Send only the fields that changed. Changing ip/subnet/gateway/dns restarts the WT32."""
    d = request.get_json(silent=True) or {}
    body = {}
    for k in CONFIG_FIELDS:
        v = str(d.get(k, "")).strip() if d.get(k) is not None else ""
        if not v:
            continue
        if len(v) > 63:
            return jsonify(error=f"{k} is too long."), 400
        if k == "server_port":
            if not v.isdigit() or not 1 <= int(v) <= 65535:
                return jsonify(error="server_port must be a number from 1 to 65535."), 400
            body[k] = int(v)
        else:
            body[k] = v
    if not body:
        return jsonify(error="No settings were changed."), 400
    if "server_path" in body and body["server_path"] != SEND_PATH:
        # allowed, but this app only answers on SEND_PATH: the page shows a warning
        pass
    try:
        status, data = wt32("POST", "/config", body, auth=True)
    except requests.RequestException:
        return jsonify(error=f"Cannot reach the WT32 at {wt32_base()}."), 502
    if status != 200:
        return wt32_error(status, data)
    if "ip" in body:                       # the board will answer on this address from now on
        remember_wt32_ip(data.get("ip"))
    return jsonify(ok=True, config=data, restarting=bool(data.get("restarting")), wt32_url=wt32_base())


@app.post("/api/config/reset")
def api_config_reset():
    try:
        status, data = wt32("POST", "/config/reset", auth=True)
    except requests.RequestException:
        return jsonify(error=f"Cannot reach the WT32 at {wt32_base()}."), 502
    if status != 200:
        return wt32_error(status, data)
    remember_wt32_ip(data.get("ip"))
    return jsonify(ok=True, config=data, restarting=True, wt32_url=wt32_base())


# ---------------------------------------------------------------------------
# 4. Calibration from standard weights (regression)
# ---------------------------------------------------------------------------
def fit_points(points):
    """Least-squares line   standard = m * raw + c   (the sketch computes corrected = m*raw + c).
    One point per standard weight is enough; repeat readings of the same weight simply add
    weight to the fit. If all readings are at one weight only m can be fitted (c = 0)."""
    if not points:
        return None
    xs = [p["raw"] for p in points]
    ys = [p["ref"] for p in points]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    notes = []
    if sxx <= 1e-9 * max(1.0, mx * mx):
        sx2 = sum(x * x for x in xs)
        if sx2 == 0:
            return {"error": "The raw readings are all zero."}
        m, c = sum(x * y for x, y in zip(xs, ys)) / sx2, 0.0
        notes.append("All readings are at one weight, so only m is fitted and c is 0. "
                     "Add standard weights of different values to fit c as well.")
    else:
        m = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        c = my - m * mx
    res = [y - (m * x + c) for x, y in zip(xs, ys)]
    ss_res = sum(r * r for r in res)
    ss_tot = sum((y - my) ** 2 for y in ys)
    distinct = len({round(x, 3) for x in xs})
    if distinct < 3:
        notes.append("Use at least 3 different standard weights for a reliable line.")
    ok = M_MIN <= m <= M_MAX
    if not ok:
        notes.append(f"m = {m:.5f} is outside {M_MIN} to {M_MAX}. It will not be sent. "
                     "Check the standard weight values and the readings.")
    return {"m": m, "c": c, "n": n, "ok": ok, "notes": notes,
            "r2": (1 - ss_res / ss_tot) if (distinct >= 3 and ss_tot > 0) else None,
            "residuals": {p["id"]: r for p, r in zip(points, res)}}


@app.post("/api/points")
def api_add_point():
    """Standard weight value + the newest raw reading the WT32 sent."""
    d = request.get_json(silent=True) or {}
    try:
        ref = number(d.get("ref"), "Standard weight")
    except ValueError as e:
        return jsonify(error=str(e)), 400
    if ref <= 0:
        return jsonify(error="The standard weight must be above 0."), 400
    with lock:
        if last_raw is None or time.time() - last_raw["t"] > STALE_SECONDS:
            return jsonify(error="No fresh reading. Put the standard weight on the balance "
                                 "so the WT32 sends a reading, then try again."), 409
        if db.get("last_used") == last_raw["t"]:
            return jsonify(error="That reading was already added. Wait for the next reading "
                                 "from the balance."), 409
        db["points"].append({"id": db["next_id"], "ref": ref, "raw": last_raw["raw"],
                             "time": datetime.now().strftime("%H:%M:%S")})
        db["next_id"] += 1
        db["last_used"] = last_raw["t"]
        save_db()
    return jsonify(ok=True)


@app.post("/api/points/delete")
def api_delete_point():
    pid = (request.get_json(silent=True) or {}).get("id")
    with lock:
        db["points"] = [p for p in db["points"] if p["id"] != pid]
        save_db()
    return jsonify(ok=True)


@app.post("/api/points/clear")
def api_clear_points():
    with lock:
        db["points"] = []
        save_db()
    return jsonify(ok=True)


@app.post("/api/fit/apply")
def api_fit_apply():
    """target "default": fit ALL points, send as the default calibration.
       target "range":   fit only the points whose raw reading is inside from <= raw < to,
                         send as that range (added, or updated if it already exists)."""
    d = request.get_json(silent=True) or {}
    target = d.get("target", "default")
    with lock:
        pts = list(db["points"])

    lo = hi = None
    if target == "range":
        try:
            lo, hi = number(d.get("from"), "From"), number(d.get("to"), "To")
        except ValueError as e:
            return jsonify(error=str(e)), 400
        if lo >= hi:
            return jsonify(error="From must be smaller than To."), 400
        pts = [p for p in pts if lo <= p["raw"] < hi]
        if not pts:
            return jsonify(error=f"No calibration point has a raw reading from {lo:g} to {hi:g} g."), 400
    elif target != "default":
        return jsonify(error="Unknown target."), 400

    f = fit_points(pts)
    if f is None:
        return jsonify(error="Add at least one standard weight reading first."), 400
    if "error" in f:
        return jsonify(error=f["error"]), 400
    if not f["ok"]:
        return jsonify(error=f"m = {f['m']:.5f} is outside {M_MIN} to {M_MAX}. Not sent."), 400

    m, c = round(f["m"], 8), round(f["c"], 6)
    try:
        if target == "range":
            status, data = wt32("POST", "/range", {"from": lo, "to": hi, "m": m, "c": c}, auth=True)
        else:
            status, data = wt32("POST", "/calibrate", {"m": m, "c": c}, auth=True)
    except requests.RequestException:
        return jsonify(error=f"Cannot reach the WT32 at {wt32_base()}."), 502
    if status != 200:
        return wt32_error(status, data)
    return jsonify(ok=True, target=target, m=m, c=c, n=f["n"], notes=f["notes"])


# ---------------------------------------------------------------------------
# 5. Data for the page
# ---------------------------------------------------------------------------
@app.get("/api/state")
def api_state():
    with lock:
        now = time.time()
        last = dict(last_check, age=now - last_check["t"]) if last_check else None
        raw = {"raw": last_raw["raw"], "age": now - last_raw["t"]} if last_raw else None
        return jsonify(samples=db["samples"], active=db["active"], last=last, last_raw=raw,
                       points=db["points"], fit=fit_points(db["points"]),
                       log=list(recent)[:25], stale=STALE_SECONDS, wt32_url=wt32_base(),
                       send_path=SEND_PATH)


# ---------------------------------------------------------------------------
# Web page
# ---------------------------------------------------------------------------
INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Weight check</title>
<style>
:root{
  --bg:#eef2f2; --panel:#fff; --ink:#13302c; --muted:#5a716d; --line:#cfdbd9;
  --green:#1b8a5f; --red:#c0392b; --wait:#0f2c28; --mint:#d6f3e6; --amber:#b87510; --amber-bg:#fbf0d8;
  --focus:#0b6bcb; color-scheme: light dark;
}
@media (prefers-color-scheme: dark){
  :root{--bg:#0b1a17; --panel:#112521; --ink:#dcebe7; --muted:#8ea8a2; --line:#244039;
        --wait:#071d19; --amber:#e3a63b; --amber-bg:#35290f; --focus:#6db6ff}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);line-height:1.45;font-variant-numeric:tabular-nums;
  font-family:Bahnschrift,"DIN Alternate","Segoe UI Variable","Segoe UI",system-ui,-apple-system,Roboto,sans-serif}
h1,h2,h3,p{margin:0}
button,input,select{font:inherit;color:inherit}
:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.wrap{max-width:1180px;margin:0 auto;padding:0 20px 40px}
.bar{display:flex;flex-wrap:wrap;gap:10px 20px;align-items:center;justify-content:space-between;padding:16px 0}
h1{font-size:1.3rem;font-weight:600}
.pill{display:inline-flex;align-items:center;gap:8px;padding:5px 12px;border:1px solid var(--line);
  border-radius:99px;background:var(--panel);font-size:.9rem}
.pill i{width:9px;height:9px;border-radius:50%;background:var(--muted)}
.pill.ok i{background:var(--green)} .pill.bad i{background:var(--red)}

/* verdict: mirrors the green / red lamp on the WT32 */
.verdict{display:flex;flex-wrap:wrap;gap:12px 40px;align-items:center;justify-content:space-between;
  border-radius:10px;padding:22px 28px;margin-bottom:24px;background:var(--wait);color:var(--mint)}
.verdict.pass{background:var(--green);color:#fff} .verdict.fail{background:var(--red);color:#fff}
.v-text{font-size:clamp(2.6rem,8vw,4.6rem);font-weight:600;line-height:1;letter-spacing:.02em}
.v-weight{font-size:1.6rem;margin-top:6px}
.v-side{display:grid;grid-template-columns:auto auto;gap:3px 18px;font-size:.98rem;opacity:.95;margin:0}
.v-side dt{opacity:.8} .v-side dd{margin:0;text-align:right}

.grid{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:26px;align-items:start}
@media (max-width:960px){.grid{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:18px 20px;margin-bottom:24px}
h2{font-size:1.1rem;font-weight:600;margin-bottom:10px}
h3{font-size:1rem;font-weight:600;margin:18px 0 6px;padding-top:14px;border-top:1px solid var(--line)}
h3.first{border-top:0;padding-top:0;margin-top:6px}
.hint{color:var(--muted);font-size:.92rem}
.tablewrap{overflow-x:auto}
table{width:100%;border-collapse:collapse}
th{font-weight:500;color:var(--muted);font-size:.9rem;text-align:left;padding:7px 8px;border-bottom:2px solid var(--ink)}
td{padding:8px;border-bottom:1px solid var(--line)}
th.n,td.n{text-align:right;white-space:nowrap}
td.empty{color:var(--muted);padding:16px 8px}
tr.active td:first-child{border-left:5px solid var(--green)}
tr td:first-child{border-left:5px solid transparent}
.res{display:inline-block;min-width:3.4rem;text-align:center;padding:1px 8px;border-radius:4px;font-weight:600;font-size:.88rem;color:#fff}
.res.pass{background:var(--green)} .res.fail{background:var(--red)}
.btn{border:1px solid var(--line);background:var(--panel);border-radius:6px;padding:7px 14px;cursor:pointer;min-height:38px}
.btn:hover{border-color:var(--ink)} .btn:disabled{opacity:.5;cursor:not-allowed}
.btn.primary{background:var(--green);border-color:var(--green);color:#fff;font-weight:600}
.btn.link{border:0;background:none;padding:6px;text-decoration:underline;text-underline-offset:3px;min-height:0}
.btn.link.danger{color:var(--red)}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.fields{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin:10px 0}
label{display:flex;flex-direction:column;gap:4px;font-size:.9rem;color:var(--muted)}
input,select{padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--panel);min-height:38px}
input[type=number]{width:8.5rem}
input.txt{width:11rem}
.kv{display:grid;grid-template-columns:auto 1fr;gap:3px 16px;margin:8px 0}
.kv dt{color:var(--muted)} .kv dd{margin:0;text-align:right}
.notes{list-style:none;margin:8px 0;padding:0}
.notes li{background:var(--amber-bg);border-left:4px solid var(--amber);padding:6px 10px;margin-bottom:6px;font-size:.92rem}
[hidden]{display:none!important}
#toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);max-width:90vw;padding:10px 18px;border-radius:8px;
  background:var(--ink);color:var(--bg);opacity:0;pointer-events:none;transition:opacity .2s}
#toast.show{opacity:1} #toast.bad{background:var(--red);color:#fff}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<div class="wrap">
  <header class="bar">
    <h1>Weight check</h1>
    <span class="pill" id="pillWt"><i></i><span>WT32: checking</span></span>
  </header>

  <section class="verdict" id="verdict" aria-live="polite">
    <div>
      <div class="v-text" id="vText">WAITING</div>
      <div class="v-weight" id="vWeight">No weight received yet</div>
    </div>
    <dl class="v-side">
      <dt>Sample</dt><dd id="vSample">&ndash;</dd>
      <dt>Limits</dt><dd id="vLimits">&ndash;</dd>
      <dt>Raw reading</dt><dd id="vRaw">&ndash;</dd>
      <dt>Received</dt><dd id="vAge">&ndash;</dd>
    </dl>
  </section>

  <div class="grid">
    <div>
      <section class="panel">
        <h2>Sample being checked</h2>
        <div class="fields" style="margin-top:0">
          <label>Selected sample <select id="activeSel"></select></label>
          <span class="hint" id="activeLimits"></span>
        </div>
        <div class="tablewrap">
          <table>
            <thead><tr><th>Sample</th><th class="n">Lower limit (g)</th><th class="n">Upper limit (g)</th><th></th></tr></thead>
            <tbody id="sampleRows"></tbody>
          </table>
        </div>
        <form class="fields" id="sampleForm">
          <label>Name <input id="sName" type="text" maxlength="40" required class="txt"></label>
          <label>Lower limit (g) <input id="sLow" type="number" step="any" required></label>
          <label>Upper limit (g) <input id="sUp" type="number" step="any" required></label>
          <button class="btn primary" type="submit">Save sample</button>
        </form>
        <p class="hint">A weight passes when it is between the limits or equal to a limit. Saving an existing name changes its limits.</p>
      </section>

      <section class="panel">
        <h2>Latest checks</h2>
        <div class="tablewrap">
          <table>
            <thead><tr><th>Time</th><th class="n">Raw (g)</th><th class="n">Weight (g)</th><th>Sample</th><th>Result</th></tr></thead>
            <tbody id="logRows"><tr><td class="empty" colspan="5">No weights received yet.</td></tr></tbody>
          </table>
        </div>
      </section>

      <section class="panel">
        <h2>WT32 network and server</h2>
        <p class="hint">Stored in the WT32. A new IP address, subnet or gateway makes the WT32 restart. The recovery button on IO2 (held while powering on) restores the sketch defaults.</p>

        <h3 class="first">Where this app finds the WT32</h3>
        <div class="fields">
          <label>WT32 address <input id="wtAddr" type="text" class="txt" placeholder="192.168.0.50"></label>
          <button class="btn" id="btnAddr" type="button">Save address</button>
        </div>
        <p class="hint">Changed automatically when you change the WT32's IP below. Edit it by hand only if the WT32 was changed another way.</p>

        <h3>Settings in the WT32</h3>
        <form id="cfgForm">
          <div class="fields">
            <label>Board IP <input id="cfIp" type="text" class="txt"></label>
            <label>Subnet mask <input id="cfMask" type="text" class="txt"></label>
            <label>Gateway <input id="cfGw" type="text" class="txt"></label>
            <label>DNS <input id="cfDns" type="text" class="txt"></label>
          </div>
          <div class="fields">
            <label>Server host (this PC) <input id="cfHost" type="text" class="txt"></label>
            <label>Server port <input id="cfPort" type="text" inputmode="numeric" style="width:6rem"></label>
            <label>Server path <input id="cfPath" type="text" class="txt"></label>
          </div>
          <p class="hint" id="cfgUrl"></p>
          <ul class="notes" id="cfgWarn"></ul>
          <div class="row">
            <button class="btn primary" type="submit">Save changes</button>
            <button class="btn" id="btnCfgRead" type="button">Read from WT32</button>
            <button class="btn" id="btnCfgReset" type="button">Reset to defaults</button>
          </div>
        </form>
      </section>
    </div>

    <div>
      <section class="panel">
        <h2>Calibration of the WT32</h2>
        <p class="hint">Corrected weight = m &times; raw + c. The raw reading picks a range; outside every range the default is used.</p>

        <h3 class="first">Default calibration</h3>
        <dl class="kv"><dt>m (slope)</dt><dd id="calM">&ndash;</dd><dt>c (offset)</dt><dd id="calC">&ndash;</dd></dl>
        <div class="fields">
          <label>m <input id="setM" type="number" step="any"></label>
          <label>c <input id="setC" type="number" step="any"></label>
        </div>
        <div class="row">
          <button class="btn" id="btnSet" type="button">Set m and c</button>
          <button class="btn" id="btnReset" type="button">Reset to m=1, c=0</button>
          <button class="btn" id="btnRead" type="button">Read from WT32</button>
        </div>

        <h3>Ranges</h3>
        <p class="hint">A separate m and c for each part of the balance's range. The raw reading must satisfy from &le; raw &lt; to.</p>
        <div class="tablewrap">
          <table>
            <thead><tr><th class="n">#</th><th class="n">From (g)</th><th class="n">To (g)</th><th class="n">m</th><th class="n">c</th><th></th></tr></thead>
            <tbody id="rangeRows"><tr><td class="empty" colspan="6">Nothing read yet.</td></tr></tbody>
          </table>
        </div>
        <form class="fields" id="rangeForm">
          <label>From (g) <input id="rFrom" type="number" step="any" required style="width:6.5rem"></label>
          <label>To (g) <input id="rTo" type="number" step="any" required style="width:6.5rem"></label>
          <label>m <input id="rM" type="number" step="any" required style="width:7rem"></label>
          <label>c <input id="rC" type="number" step="any" required style="width:7rem"></label>
          <button class="btn primary" type="submit">Save range</button>
        </form>
        <div class="fields">
          <label>Which range applies to a raw weight of (g) <input id="testW" type="number" step="any"></label>
          <button class="btn" id="btnTest" type="button">Test</button>
          <button class="btn" id="btnClearRanges" type="button">Clear all ranges</button>
        </div>
        <p class="hint" id="testOut"></p>

        <h3>Calibrate with standard weights</h3>
        <p class="hint">Put a certified weight on the balance. When the WT32 has sent its reading, enter the weight's value and add the point. Use 3 or more different weights, for example 100, 500 and 750 g.</p>
        <p class="hint" id="rawInfo" style="margin-top:8px"></p>
        <div class="fields">
          <label>Standard weight value (g) <input id="refVal" type="number" step="any" min="0"></label>
          <button class="btn primary" id="btnAdd" type="button">Add point</button>
        </div>
        <div class="tablewrap">
          <table>
            <thead><tr><th class="n">Standard (g)</th><th class="n">Raw (g)</th><th class="n">Error after fit (g)</th><th></th></tr></thead>
            <tbody id="pointRows"></tbody>
          </table>
        </div>
        <dl class="kv" id="fitBox" hidden>
          <dt>Fitted m (all points)</dt><dd id="fitM"></dd>
          <dt>Fitted c (all points)</dt><dd id="fitC"></dd>
          <dt>R&sup2;</dt><dd id="fitR2"></dd>
        </dl>
        <ul class="notes" id="fitNotes"></ul>
        <div class="fields">
          <label>Send the fitted values to
            <select id="target">
              <option value="default">the default calibration</option>
              <option value="range">one range</option>
            </select>
          </label>
          <label class="rg" hidden>From (g) <input id="tFrom" type="number" step="any" style="width:6.5rem"></label>
          <label class="rg" hidden>To (g) <input id="tTo" type="number" step="any" style="width:6.5rem"></label>
        </div>
        <p class="hint rg" hidden>For a range, only the points whose raw reading is inside it are used.</p>
        <div class="row">
          <button class="btn primary" id="btnApply" type="button">Send fitted m and c to WT32</button>
          <button class="btn" id="btnClear" type="button">Clear points</button>
        </div>
      </section>
    </div>
  </div>
  <p class="hint" id="foot"></p>
</div>
<div id="toast" role="status" aria-live="polite"></div>

<script>
const $ = s => document.querySelector(s);
const num = v => (v === null || v === undefined) ? '\u2013' : String(Number(Number(v).toFixed(4)));
const fmt = (v, d = 2) => (v === null || v === undefined || Number.isNaN(Number(v))) ? '\u2013' : Number(v).toFixed(d);
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

async function api(path, method = 'GET', body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  let data = null;
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((data && (data.error || data.msg)) || ('HTTP ' + r.status));
  return data;
}
let toastTimer;
function toast(msg, bad) {
  const t = $('#toast'); t.textContent = msg; t.className = 'show' + (bad ? ' bad' : '');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.className = ''; }, 4200);
}
const ago = s => s < 90 ? Math.round(s) + ' s ago' : Math.round(s / 60) + ' min ago';

let S = null, sampleKey = '', pointKey = '', cfgOrig = null;

/* ---------- verdict ---------- */
function renderVerdict() {
  const v = $('#verdict'), L = S.last;
  if (!L) { v.className = 'verdict'; return; }
  v.className = 'verdict ' + L.result;
  $('#vText').textContent = L.result.toUpperCase();
  $('#vWeight').textContent = fmt(L.weight, 2) + ' g' + (L.reason ? '  (' + L.reason + ')' : '');
  $('#vSample').textContent = L.sample || '\u2013';
  $('#vLimits').textContent = L.sample ? num(L.lower) + ' to ' + num(L.upper) + ' g' : '\u2013';
  $('#vRaw').textContent = L.raw === null ? '\u2013' : fmt(L.raw, 2) + ' g';
  $('#vAge').textContent = ago(L.age);
}

/* ---------- samples ---------- */
function renderSamples() {
  const key = JSON.stringify([S.samples, S.active]);
  if (key !== sampleKey) {
    sampleKey = key;
    const sel = $('#activeSel');
    sel.innerHTML = S.samples.map(s => '<option value="' + esc(s.name) + '"' + (s.name === S.active ? ' selected' : '') + '>' + esc(s.name) + '</option>').join('');
    sel.disabled = !S.samples.length;
    $('#sampleRows').innerHTML = S.samples.length ? S.samples.map(s =>
      '<tr class="' + (s.name === S.active ? 'active' : '') + '"><td>' + esc(s.name) + '</td><td class="n">' + num(s.lower) +
      '</td><td class="n">' + num(s.upper) + '</td><td class="n">' +
      '<button class="btn link" data-act="edit" data-n="' + esc(s.name) + '">Edit</button>' +
      '<button class="btn link danger" data-act="del" data-n="' + esc(s.name) + '">Delete</button></td></tr>').join('')
      : '<tr><td class="empty" colspan="4">No samples. Add one below.</td></tr>';
  }
  const a = S.samples.find(s => s.name === S.active);
  $('#activeLimits').textContent = a ? 'Pass from ' + num(a.lower) + ' g to ' + num(a.upper) + ' g' : 'No sample selected: every weight fails.';
}
$('#activeSel').addEventListener('change', async e => {
  try { await api('/api/active', 'POST', { name: e.target.value }); poll(); } catch (err) { toast(err.message, true); }
});
$('#sampleRows').addEventListener('click', async e => {
  const b = e.target.closest('button[data-act]'); if (!b) return;
  const s = S.samples.find(x => x.name === b.dataset.n); if (!s) return;
  if (b.dataset.act === 'edit') { $('#sName').value = s.name; $('#sLow').value = s.lower; $('#sUp').value = s.upper; $('#sLow').focus(); return; }
  if (confirm('Delete sample "' + s.name + '"?')) {
    try { await api('/api/samples/delete', 'POST', { name: s.name }); poll(); } catch (err) { toast(err.message, true); }
  }
});
$('#sampleForm').addEventListener('submit', async e => {
  e.preventDefault();
  try {
    await api('/api/samples', 'POST', { name: $('#sName').value, lower: $('#sLow').value, upper: $('#sUp').value });
    toast('Sample saved.'); e.target.reset(); poll();
  } catch (err) { toast(err.message, true); }
});

/* ---------- log ---------- */
function renderLog() {
  const rows = S.log;
  $('#logRows').innerHTML = rows.length ? rows.map(r =>
    '<tr><td>' + esc(r.time.slice(11)) + '</td><td class="n">' + fmt(r.raw, 2) + '</td><td class="n">' + fmt(r.weight, 2) +
    '</td><td>' + esc(r.sample || '\u2013') + '</td><td><span class="res ' + r.result + '">' + r.result.toUpperCase() + '</span>' +
    (r.reason ? ' <span class="hint">' + esc(r.reason) + '</span>' : '') + '</td></tr>').join('')
    : '<tr><td class="empty" colspan="5">No weights received yet.</td></tr>';
}

/* ---------- default calibration ---------- */
async function readCal(quiet) {
  const pill = $('#pillWt');
  try {
    const d = await api('/api/calibration');
    $('#calM').textContent = fmt(d.m, 6); $('#calC').textContent = fmt(d.c, 6);
    if (document.activeElement.id !== 'setM' && document.activeElement.id !== 'setC') { $('#setM').value = d.m; $('#setC').value = d.c; }
    pill.className = 'pill ok'; pill.lastChild.textContent = 'WT32 online';
    if (!quiet) toast('Read m and c from the WT32.');
  } catch (e) {
    pill.className = 'pill bad'; pill.lastChild.textContent = 'WT32 not reachable';
    $('#calM').textContent = '\u2013'; $('#calC').textContent = '\u2013';
    if (!quiet) toast(e.message, true);
  }
}
$('#btnRead').addEventListener('click', () => { readCal(false); readRanges(true); });
$('#btnSet').addEventListener('click', async () => {
  try { await api('/api/calibration', 'POST', { m: $('#setM').value, c: $('#setC').value }); toast('Saved in the WT32.'); readCal(true); }
  catch (e) { toast(e.message, true); }
});
$('#btnReset').addEventListener('click', async () => {
  if (!confirm('Reset the default calibration to m = 1 and c = 0?')) return;
  try { await api('/api/calibration/reset', 'POST'); toast('Default calibration reset to m = 1, c = 0.'); readCal(true); }
  catch (e) { toast(e.message, true); }
});

/* ---------- ranges ---------- */
async function readRanges(quiet) {
  const tb = $('#rangeRows');
  try {
    const d = await api('/api/ranges');
    tb.innerHTML = d.ranges.length ? d.ranges.map(r =>
      '<tr><td class="n">' + r.index + '</td><td class="n">' + num(r.from) + '</td><td class="n">' + num(r.to) +
      '</td><td class="n">' + fmt(r.m, 6) + '</td><td class="n">' + fmt(r.c, 4) + '</td><td class="n">' +
      '<button class="btn link" data-act="edit" data-i="' + (r.index - 1) + '">Edit</button>' +
      '<button class="btn link danger" data-act="del" data-i="' + (r.index - 1) + '">Delete</button></td></tr>').join('')
      : '<tr><td class="empty" colspan="6">No ranges. The default calibration is used for every reading.</td></tr>';
    window._ranges = d.ranges;
    if (!quiet) toast('Read ' + d.count + ' range(s) from the WT32.');
  } catch (e) {
    window._ranges = [];
    tb.innerHTML = '<tr><td class="empty" colspan="6">' + esc(e.message) + '</td></tr>';
  }
}
$('#rangeRows').addEventListener('click', async e => {
  const b = e.target.closest('button[data-act]'); if (!b) return;
  const r = (window._ranges || [])[parseInt(b.dataset.i)]; if (!r) return;
  if (b.dataset.act === 'edit') {
    $('#rFrom').value = r.from; $('#rTo').value = r.to; $('#rM').value = r.m; $('#rC').value = r.c; $('#rM').focus(); return;
  }
  if (confirm('Delete the range ' + num(r.from) + ' to ' + num(r.to) + ' g?')) {
    try { await api('/api/range/delete', 'POST', { from: r.from, to: r.to }); toast('Range deleted.'); readRanges(true); }
    catch (err) { toast(err.message, true); }
  }
});
$('#rangeForm').addEventListener('submit', async e => {
  e.preventDefault();
  try {
    await api('/api/range', 'POST', { from: $('#rFrom').value, to: $('#rTo').value, m: $('#rM').value, c: $('#rC').value });
    toast('Range saved in the WT32.'); e.target.reset(); readRanges(true);
  } catch (err) { toast(err.message, true); }
});
$('#btnClearRanges').addEventListener('click', async () => {
  if (!confirm('Delete ALL ranges in the WT32? The default calibration will apply to every reading.')) return;
  try { await api('/api/ranges/clear', 'POST'); toast('All ranges deleted.'); readRanges(true); }
  catch (e) { toast(e.message, true); }
});
$('#btnTest').addEventListener('click', async () => {
  const out = $('#testOut');
  try {
    const d = await api('/api/ranges?weight=' + encodeURIComponent($('#testW').value));
    const m = d.match;
    out.textContent = 'Raw ' + num(m.raw) + ' g uses ' + (m.source === 'range' ? 'range #' + m.range_index : 'the default calibration') +
      ' (m = ' + fmt(m.m, 6) + ', c = ' + fmt(m.c, 4) + ') and becomes ' + fmt(m.corrected, 3) + ' g.';
  } catch (e) { out.textContent = e.message; }
});

/* ---------- standard-weight calibration ---------- */
function renderPoints() {
  const info = $('#rawInfo'), R = S.last_raw;
  const fresh = R && R.age <= S.stale;
  info.textContent = R ? 'Newest reading from the balance: raw ' + fmt(R.raw, 2) + ' g, ' + ago(R.age) + (fresh ? '.' : '. Too old to use.')
                       : 'No reading received from the balance yet.';
  $('#btnAdd').disabled = !fresh;

  const key = JSON.stringify([S.points, S.fit]);
  if (key === pointKey) return;
  pointKey = key;
  const F = S.fit && !S.fit.error ? S.fit : null;
  $('#pointRows').innerHTML = S.points.length ? S.points.map(p =>
    '<tr><td class="n">' + num(p.ref) + '</td><td class="n">' + fmt(p.raw, 3) + '</td><td class="n">' +
    (F ? (F.residuals[p.id] >= 0 ? '+' : '') + fmt(F.residuals[p.id], 3) : '\u2013') + '</td>' +
    '<td class="n"><button class="btn link danger" data-id="' + p.id + '">Remove</button></td></tr>').join('')
    : '<tr><td class="empty" colspan="4">No points yet.</td></tr>';
  $('#fitBox').hidden = !F;
  if (F) { $('#fitM').textContent = fmt(F.m, 6); $('#fitC').textContent = fmt(F.c, 4) + ' g'; $('#fitR2').textContent = F.r2 === null ? '\u2013' : F.r2.toFixed(6); }
  const notes = S.fit ? (S.fit.error ? [S.fit.error] : S.fit.notes) : [];
  $('#fitNotes').innerHTML = notes.map(n => '<li>' + esc(n) + '</li>').join('');
  $('#btnApply').disabled = !S.points.length;
  $('#btnClear').disabled = !S.points.length;
}
$('#target').addEventListener('change', () => {
  const rg = $('#target').value === 'range';
  document.querySelectorAll('.rg').forEach(el => { el.hidden = !rg; });
});
$('#btnAdd').addEventListener('click', async () => {
  try { await api('/api/points', 'POST', { ref: $('#refVal').value }); $('#refVal').value = ''; toast('Point added. Place the next weight.'); poll(); }
  catch (e) { toast(e.message, true); }
});
$('#pointRows').addEventListener('click', async e => {
  const b = e.target.closest('button[data-id]'); if (!b) return;
  try { await api('/api/points/delete', 'POST', { id: parseInt(b.dataset.id) }); poll(); } catch (err) { toast(err.message, true); }
});
$('#btnClear').addEventListener('click', async () => {
  if (confirm('Remove all calibration points?')) { try { await api('/api/points/clear', 'POST'); poll(); } catch (e) { toast(e.message, true); } }
});
$('#btnApply').addEventListener('click', async () => {
  const range = $('#target').value === 'range';
  const body = range ? { target: 'range', from: $('#tFrom').value, to: $('#tTo').value } : { target: 'default' };
  try {
    const d = await api('/api/fit/apply', 'POST', body);
    toast('Sent to the WT32 as ' + (range ? 'a range' : 'the default') + ': m = ' + fmt(d.m, 6) + ', c = ' + fmt(d.c, 4) + ' (' + d.n + ' points)');
    readCal(true); readRanges(true);
  } catch (e) { toast(e.message, true); }
});

/* ---------- network and server settings ---------- */
const CFG = [['ip', 'cfIp'], ['subnet', 'cfMask'], ['gateway', 'cfGw'], ['dns', 'cfDns'],
             ['server_host', 'cfHost'], ['server_port', 'cfPort'], ['server_path', 'cfPath']];
const NET_KEYS = ['ip', 'subnet', 'gateway', 'dns'];

function fillCfg(c) {
  cfgOrig = { ip: c.ip, subnet: c.subnet, gateway: c.gateway, dns: c.dns,
              server_host: c.server_host, server_port: String(c.server_port), server_path: c.server_path };
  for (const [k, id] of CFG) $('#' + id).value = cfgOrig[k];
  $('#cfgUrl').textContent = 'The WT32 sends weights to ' + c.server_url;
  const w = [];
  if (S && c.server_path !== S.send_path) w.push('This app answers on ' + S.send_path + ' only. Other paths will not work.');
  $('#cfgWarn').innerHTML = w.map(t => '<li>' + esc(t) + '</li>').join('');
}
async function readConfig(quiet) {
  try { fillCfg(await api('/api/config')); if (!quiet) toast('Read the settings from the WT32.'); }
  catch (e) { if (!quiet) toast(e.message, true); }
}
function afterRestart() { setTimeout(() => { readCal(true); readRanges(true); readConfig(true); }, 4500); }

$('#btnCfgRead').addEventListener('click', () => readConfig(false));
$('#cfgForm').addEventListener('submit', async e => {
  e.preventDefault();
  if (!cfgOrig) { toast('Read the settings from the WT32 first.', true); return; }
  const changes = {}; let net = false;
  for (const [k, id] of CFG) {
    const v = $('#' + id).value.trim();
    if (v !== cfgOrig[k]) { changes[k] = v; if (NET_KEYS.includes(k)) net = true; }
  }
  if (!Object.keys(changes).length) { toast('Nothing changed.'); return; }
  if (net && !confirm('Changing the network settings restarts the WT32 and it will answer on the new address. Continue?')) return;
  try {
    const r = await api('/api/config', 'POST', changes);
    fillCfg(r.config); $('#wtAddr').value = r.wt32_url.replace(/^https?:\/\//, '');
    toast(r.restarting ? 'Saved. The WT32 is restarting, give it a few seconds.' : 'Saved in the WT32.');
    if (r.restarting) afterRestart();
  } catch (err) { toast(err.message, true); }
});
$('#btnCfgReset').addEventListener('click', async () => {
  if (!confirm('Reset the WT32 network and server settings to the sketch defaults? The WT32 restarts.')) return;
  try {
    const r = await api('/api/config/reset', 'POST');
    fillCfg(r.config); $('#wtAddr').value = r.wt32_url.replace(/^https?:\/\//, '');
    toast('Reset. The WT32 is restarting, give it a few seconds.'); afterRestart();
  } catch (err) { toast(err.message, true); }
});
$('#btnAddr').addEventListener('click', async () => {
  try {
    const r = await api('/api/wt32_address', 'POST', { address: $('#wtAddr').value });
    toast('Address saved: ' + r.wt32_url); readCal(true); readRanges(true); readConfig(true);
  } catch (e) { toast(e.message, true); }
});

/* ---------- loop ---------- */
let firstState = true;
async function poll() {
  try { S = await api('/api/state'); } catch (e) { return; }
  $('#foot').textContent = 'The WT32 sends weights to http://<this-pc>:5000' + S.send_path + '. This app reaches the WT32 at ' + S.wt32_url + '.';
  if (document.activeElement.id !== 'wtAddr') $('#wtAddr').value = S.wt32_url.replace(/^https?:\/\//, '');
  renderVerdict(); renderSamples(); renderLog(); renderPoints();
  if (firstState) { firstState = false; readConfig(true); }
}
poll(); readCal(true); readRanges(true);
setInterval(poll, 1000);
setInterval(() => { readCal(true); readRanges(true); }, 15000);
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")


if __name__ == "__main__":
    print(f"[i] Web page:    http://localhost:{PORT}")
    print(f"[i] WT32 calls:  http://<this-pc-ip>:{PORT}{SEND_PATH}")
    print(f"[i] WT32 API:    {wt32_base()}")
    app.run(host=HOST, port=PORT, threaded=True)
