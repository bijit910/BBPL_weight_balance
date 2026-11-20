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
4. Calibration: this server talks to the calibration API of the WT32 sketch
   (weight_checker_calibrated.ino):
        GET  /calibration          read m and c
        POST /calibrate            set m and c   (corrected = m * raw + c)
        POST /calibration/reset    back to m = 1, c = 0
   The page can also CALCULATE m and c from standard (certified) weights by
   least-squares regression and send them to the WT32.

Run:   pip install flask requests
       python app.py
Open:  http://localhost:5000
"""
import csv
import json
import math
import os
import threading
import time
from collections import deque
from datetime import datetime

import requests
from flask import Flask, Response, jsonify, request

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WT32_URL = "http://169.254.120.50"    # IP of the WT32-ETH01 (localIP in the sketch)
CAL_API_KEY = "change-me"             # same as CAL_API_KEY in the sketch
HOST, PORT = "0.0.0.0", 5000

DB_FILE = "weight_db.json"            # samples, selected sample, calibration points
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
            "active": DEFAULT_SAMPLES[0]["name"], "points": [], "next_id": 1}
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


@app.get("/send_weight")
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
# 3. Calibration: talk to the WT32 sketch
# ---------------------------------------------------------------------------
def wt32(method, path, body=None, auth=False):
    """Returns (http_status, json). Raises requests.RequestException if unreachable."""
    headers = {"X-API-Key": CAL_API_KEY} if auth else {}
    r = requests.request(method, WT32_URL + path, json=body, headers=headers, timeout=WT32_TIMEOUT)
    try:
        data = r.json()
    except ValueError:
        data = {"error": r.text[:120]}
    return r.status_code, data


def wt32_reply(method, path, body=None, auth=False):
    try:
        status, data = wt32(method, path, body, auth)
    except requests.RequestException:
        return jsonify(error=f"Cannot reach the WT32 at {WT32_URL}."), 502
    if status != 200:
        return jsonify(error=data.get("error", f"The WT32 replied HTTP {status}.")), 502
    return jsonify(data)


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
    with lock:
        f = fit_points(db["points"])
    if f is None:
        return jsonify(error="Add at least one standard weight reading first."), 400
    if "error" in f:
        return jsonify(error=f["error"]), 400
    if not f["ok"]:
        return jsonify(error=f"m = {f['m']:.5f} is outside {M_MIN} to {M_MAX}. Not sent."), 400
    return wt32_reply("POST", "/calibrate", {"m": round(f["m"], 8), "c": round(f["c"], 6)}, auth=True)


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
                       log=list(recent)[:25], stale=STALE_SECONDS, wt32_url=WT32_URL)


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
.v-side{display:grid;grid-template-columns:auto auto;gap:3px 18px;font-size:.98rem;opacity:.95}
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
input[type=number]{width:9rem}
.kv{display:grid;grid-template-columns:auto 1fr;gap:3px 16px;margin:8px 0}
.kv dt{color:var(--muted)} .kv dd{margin:0;text-align:right}
.notes{list-style:none;margin:8px 0;padding:0}
.notes li{background:var(--amber-bg);border-left:4px solid var(--amber);padding:6px 10px;margin-bottom:6px;font-size:.92rem}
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
          <label>Name <input id="sName" type="text" maxlength="40" required style="width:12rem"></label>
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
    </div>

    <div>
      <section class="panel">
        <h2>Calibration of the WT32</h2>
        <p class="hint">The WT32 shows and sends: corrected weight = m &times; raw + c</p>

        <h3 class="first">Stored in the WT32</h3>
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
          <dt>Fitted m</dt><dd id="fitM"></dd>
          <dt>Fitted c</dt><dd id="fitC"></dd>
          <dt>R&sup2;</dt><dd id="fitR2"></dd>
        </dl>
        <ul class="notes" id="fitNotes"></ul>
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
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.className = ''; }, 3800);
}
const ago = s => s < 90 ? Math.round(s) + ' s ago' : Math.round(s / 60) + ' min ago';

let S = null, sampleKey = '', pointKey = '';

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

/* ---------- calibration ---------- */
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
$('#btnRead').addEventListener('click', () => readCal(false));
$('#btnSet').addEventListener('click', async () => {
  try { await api('/api/calibration', 'POST', { m: $('#setM').value, c: $('#setC').value }); toast('Saved in the WT32.'); readCal(true); }
  catch (e) { toast(e.message, true); }
});
$('#btnReset').addEventListener('click', async () => {
  if (!confirm('Reset the WT32 to m = 1 and c = 0?')) return;
  try { await api('/api/calibration/reset', 'POST'); toast('WT32 reset to m = 1, c = 0.'); readCal(true); }
  catch (e) { toast(e.message, true); }
});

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
  $('#btnApply').disabled = !F || !F.ok;
  $('#btnClear').disabled = !S.points.length;
}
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
  try { const d = await api('/api/fit/apply', 'POST'); toast('Sent to the WT32: m = ' + fmt(d.m, 6) + ', c = ' + fmt(d.c, 4)); readCal(true); }
  catch (e) { toast(e.message, true); }
});

/* ---------- loop ---------- */
async function poll() {
  try { S = await api('/api/state'); } catch (e) { return; }
  $('#foot').textContent = 'Weight check address for the WT32: http://<this-pc>:5000/send_weight. WT32 calibration API: ' + S.wt32_url;
  renderVerdict(); renderSamples(); renderLog(); renderPoints();
}
poll(); readCal(true);
setInterval(poll, 1000);
setInterval(() => readCal(true), 15000);
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")


if __name__ == "__main__":
    print(f"[i] Web page:            http://localhost:{PORT}")
    print(f"[i] WT32 calls:          http://<this-pc-ip>:{PORT}/send_weight")
    print(f"[i] WT32 calibration API: {WT32_URL}")
    app.run(host=HOST, port=PORT, threaded=True)
