#!/usr/bin/env python3
"""
Bottle weight calibration and check server
==========================================

What it does
  1. Web UI (http://<this-pc>:5000) to manage weight classes and calibrate each
     class with ONE certified standard weight (regression model, see analyze()).
  2. Pushes the calibration factors of all classes to the WT32-ETH01
     (POST /calibration), which stores them in its flash ("EEPROM").
  3. Receives corrected weights from the WT32 on /send_weight, decides
     PASS / FAIL and logs every measurement (measurements.csv).

Run
  pip install flask requests
  python server.py
"""
import csv
import json
import math
import os
import statistics
import threading
import time
from collections import deque
from datetime import datetime

import requests
from flask import Flask, Response, jsonify, request

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WT32_URL = "http://169.254.120.150"   # IP of the WT32-ETH01
API_KEY = "change-me-123"             # must match CAL_API_KEY in the WT32 firmware
HOST, PORT = "0.0.0.0", 5000

DB_FILE = "calibration_db.json"       # classes, factors, calibration records
LOG_FILE = "measurements.csv"         # every measurement received

FACTOR_MIN, FACTOR_MAX = 0.98, 1.02   # must match FACTOR_MIN/MAX in the firmware
MAX_CLASSES = 12                      # must match MAX_CLASSES in the firmware
MAX_CV = 0.0005                       # readings spread above 0.05 % -> warning
MAX_DEV_PCT = 2.0                     # mean reading > 2 % from standard -> warning
HTTP_TIMEOUT = 3                      # seconds, requests to the WT32
NO_DATA_TIMEOUT = 25                  # seconds without a new reading -> capture fails

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Database (JSON file)
# ---------------------------------------------------------------------------
db_lock = threading.RLock()
DEFAULT_SETTINGS = {"window_pct": 5.0, "readings": 10, "skip": 2}


def load_db():
    data = {"settings": dict(DEFAULT_SETTINGS), "classes": []}
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            data["settings"].update(loaded.get("settings", {}))
            data["classes"] = loaded.get("classes", [])
        except Exception as e:  # corrupt file: keep a copy, start clean
            print(f"[!] Could not read {DB_FILE}: {e}")
            os.replace(DB_FILE, DB_FILE + ".corrupt")
    return data


def save_db():
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2)
    os.replace(tmp, DB_FILE)


db = load_db()


def find_class(nominal):
    for c in db["classes"]:
        if abs(c["nominal"] - nominal) < 1e-6:
            return c
    return None


def compute_windows():
    """Match window of every class: nominal +/- window_pct, never overlapping a
    neighbour (the border between two classes is the midpoint of their nominals)."""
    cls = sorted(db["classes"], key=lambda c: c["nominal"])
    w = db["settings"]["window_pct"] / 100.0
    out = {}
    for i, c in enumerate(cls):
        n = c["nominal"]
        lo, hi = n * (1 - w), n * (1 + w)
        if i > 0:
            lo = max(lo, (cls[i - 1]["nominal"] + n) / 2)
        if i < len(cls) - 1:
            hi = min(hi, (cls[i + 1]["nominal"] + n) / 2)
        out[n] = (round(lo, 3), round(hi, 3))
    return out


def class_for_weight(weight):
    wins = compute_windows()
    cls = sorted(db["classes"], key=lambda c: c["nominal"])
    for i, c in enumerate(cls):
        lo, hi = wins[c["nominal"]]
        last = i == len(cls) - 1
        if weight >= lo and (weight < hi or (last and weight <= hi)):
            return c
    return None


def build_payload():
    """Calibration table sent to the WT32 (calibrated classes only)."""
    wins = compute_windows()
    items = []
    for c in sorted(db["classes"], key=lambda c: c["nominal"]):
        if c.get("factor") is None:
            continue
        lo, hi = wins[c["nominal"]]
        items.append({"nominal": c["nominal"], "min": lo, "max": hi, "factor": c["factor"]})
    return {"classes": items}


# ---------------------------------------------------------------------------
# Calibration maths
# ---------------------------------------------------------------------------
def analyze(readings, standard):
    """Regression through the origin of the balance reading (y) on the certified
    standard weight (x):   y = slope * x

    All readings are taken at the same standard weight, so
        slope  = sum(x*y) / sum(x*x) = mean(y) / x
    and the calibration factor is the inverse:  factor = 1 / slope = x / mean(y).
    The regression also gives the residual scatter and the standard error of the
    slope, which become the repeatability and the uncertainty (k = 1) of the factor.
    """
    ys = [float(v) for v in readings]
    if len(ys) < 3:
        raise ValueError("At least 3 readings are needed.")

    # Reject gross outliers (e.g. a reading taken while the weight was being placed)
    med = statistics.median(ys)
    mad = statistics.median([abs(y - med) for y in ys])
    limit = max(4 * 1.4826 * mad, 0.001 * standard)
    used = [y for y in ys if abs(y - med) <= limit]
    rejected = len(ys) - len(used)
    n = len(used)
    if n < 3:
        raise ValueError("Readings are too scattered to calibrate. Check the balance and repeat.")

    xs = [standard] * n
    sxx = sum(x * x for x in xs)
    sxy = sum(x * y for x, y in zip(xs, used))
    slope = sxy / sxx
    resid = [y - slope * x for x, y in zip(xs, used)]
    s = math.sqrt(sum(r * r for r in resid) / (n - 1))
    se_slope = s / math.sqrt(sxx)

    factor = 1.0 / slope
    mean_raw = slope * standard
    u_rel = se_slope / slope
    cv = s / mean_raw
    dev_pct = (mean_raw - standard) / standard * 100.0

    warnings = []
    if abs(dev_pct) > MAX_DEV_PCT:
        warnings.append(f"The balance reads {dev_pct:+.2f} % away from the standard. "
                        "Check the standard weight value and the class.")
    if cv > MAX_CV:
        warnings.append(f"Readings vary by {cv * 100:.3f} %. Let the balance settle, "
                        "remove drafts and vibration, then capture again.")
    if rejected:
        warnings.append(f"{rejected} outlier reading(s) were ignored.")
    acceptable = FACTOR_MIN <= factor <= FACTOR_MAX
    if not acceptable:
        warnings.append(f"The factor {factor:.5f} is outside the allowed range "
                        f"{FACTOR_MIN} to {FACTOR_MAX}. It cannot be saved.")

    return {
        "factor": factor, "mean_raw": mean_raw, "std": s, "u_rel": u_rel,
        "cv": cv, "dev_pct": dev_pct, "n_used": n, "n_rejected": rejected,
        "used_readings": used, "warnings": warnings, "acceptable": acceptable,
    }


def linearity():
    """Diagnostic only: line  raw = m * standard + c  through all calibrated classes."""
    pts = sorted((c["cal"]["standard"], c["cal"]["mean_raw"])
                 for c in db["classes"] if c.get("cal"))
    if len(pts) < 3:
        return None
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    if sxx == 0:
        return None
    m = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx
    c = my - m * mx
    res = [{"standard": x, "residual": y - (m * x + c)} for x, y in pts]
    return {"slope": m, "intercept": c, "residuals": res,
            "max_abs_residual": max(abs(r["residual"]) for r in res)}


# ---------------------------------------------------------------------------
# WT32 helpers
# ---------------------------------------------------------------------------
def wt32_get(path, timeout=HTTP_TIMEOUT):
    r = requests.get(WT32_URL + path, timeout=timeout)
    r.raise_for_status()
    return r.json()


def wt32_post(path, payload):
    return requests.post(WT32_URL + path, json=payload,
                         headers={"X-API-Key": API_KEY}, timeout=HTTP_TIMEOUT)


def set_cal_mode(on):
    r = wt32_post("/mode", {"calibration": bool(on)})
    r.raise_for_status()
    return r.json()


def same_table(stored, expected):
    if len(stored) != len(expected):
        return False
    for a, b in zip(stored, expected):
        if (abs(a["nominal"] - b["nominal"]) > 1e-3 or abs(a["min"] - b["min"]) > 1e-2
                or abs(a["max"] - b["max"]) > 1e-2 or abs(a["factor"] - b["factor"]) > 1e-5):
            return False
    return True


# ---------------------------------------------------------------------------
# Capture (background thread collecting readings from the WT32)
# ---------------------------------------------------------------------------
cap_lock = threading.Lock()
cap_cancel = threading.Event()
capture = {}


def cap_reset():
    with cap_lock:
        capture.clear()
        capture.update({"state": "idle", "nominal": None, "standard": None, "target": 0,
                        "skip": 0, "readings": [], "message": "", "result": None})


def cap_set(**kw):
    with cap_lock:
        capture.update(kw)


cap_reset()


def capture_worker(nominal, standard, n_readings, skip):
    total = n_readings + skip
    try:
        set_cal_mode(True)
        last_seq = wt32_get("/raw", 2).get("seq")      # ignore anything older than "Start"
    except Exception as e:
        cap_set(state="error", message=f"Cannot reach the WT32: {e}")
        return

    last_new = time.time()
    while not cap_cancel.is_set():
        try:
            d = wt32_get("/raw", 2)
        except Exception:
            d = None
        if d is not None:
            if not d.get("cal"):
                cap_set(state="error", message="The WT32 left calibration mode (timeout). Start again.")
                return
            seq, raw = d.get("seq"), d.get("raw")
            if raw is not None and seq != last_seq:
                last_seq = seq
                last_new = time.time()
                with cap_lock:
                    capture["readings"].append(float(raw))
                    got = len(capture["readings"])
                if got >= total:
                    break
        if time.time() - last_new > NO_DATA_TIMEOUT:
            cap_set(state="error", message=f"No new reading from the balance for {NO_DATA_TIMEOUT} s. "
                                           "Check the serial cable, or press PRINT on the balance.")
            return
        time.sleep(0.15)

    if cap_cancel.is_set():
        cap_set(state="cancelled", message="Capture cancelled.")
        return
    with cap_lock:
        used = list(capture["readings"][skip:])
    try:
        cap_set(state="done", result=analyze(used, standard), message="")
    except ValueError as e:
        cap_set(state="error", message=str(e))


# ---------------------------------------------------------------------------
# Measurements
# ---------------------------------------------------------------------------
log_lock = threading.Lock()
recent = deque(maxlen=200)


def log_measurement(entry):
    with log_lock:
        recent.appendleft(entry)
        new_file = not os.path.exists(LOG_FILE)
        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["time", "raw_g", "corrected_g", "class_g", "error_g", "result", "reason"])
            w.writerow([entry["time"], entry["raw"], entry["weight"], entry["class"],
                        entry["error"], entry["result"], entry["reason"]])


# ---------------------------------------------------------------------------
# Routes: measuring (called by the WT32)
# ---------------------------------------------------------------------------
@app.get("/send_weight")
def send_weight():
    """PASS / FAIL decision. Rule used here: the corrected weight must be within
    +/- tolerance of the nominal weight of its class. Replace this rule if your
    plant uses a different one."""
    try:
        weight = float(request.args.get("weight", ""))
    except ValueError:
        return jsonify(result="fail", reason="invalid weight"), 400
    raw = request.args.get("raw", type=float)
    nominal_arg = request.args.get("nominal", type=float)

    with db_lock:
        cls = find_class(nominal_arg) if nominal_arg is not None else None
        if cls is None:
            cls = class_for_weight(weight)
        if cls is None:
            result, reason, nominal, err = "fail", "no matching class", None, None
        else:
            nominal = cls["nominal"]
            err = round(weight - nominal, 3)
            if abs(err) <= cls["tolerance"]:
                result, reason = "pass", ""
            else:
                result, reason = "fail", "out of tolerance"

    log_measurement({"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "raw": raw,
                     "weight": weight, "class": nominal, "error": err,
                     "result": result, "reason": reason})
    return jsonify(result=result, class_nominal=nominal, error=err, reason=reason)


@app.get("/api/log")
def api_log():
    with log_lock:
        return jsonify(list(recent)[:30])


# ---------------------------------------------------------------------------
# Routes: classes and settings
# ---------------------------------------------------------------------------
def num(value, name, minimum=None, maximum=None):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number.")
    if not math.isfinite(v) or (minimum is not None and v < minimum) or (maximum is not None and v > maximum):
        raise ValueError(f"{name} is out of range.")
    return v


@app.get("/api/state")
def api_state():
    with db_lock:
        wins = compute_windows()
        classes = []
        for c in sorted(db["classes"], key=lambda c: c["nominal"]):
            cal = c.get("cal")
            classes.append({
                "nominal": c["nominal"], "tolerance": c["tolerance"],
                "standard": c.get("standard"), "factor": c.get("factor"),
                "window": list(wins[c["nominal"]]),
                "cal": {k: cal[k] for k in ("date", "n", "mean_raw", "std", "u_rel")} if cal else None,
            })
        return jsonify(settings=db["settings"], classes=classes, linearity=linearity(),
                       limits={"factor_min": FACTOR_MIN, "factor_max": FACTOR_MAX,
                               "max_classes": MAX_CLASSES},
                       wt32_url=WT32_URL)


@app.post("/api/classes")
def api_add_class():
    d = request.get_json(silent=True) or {}
    try:
        nominal = num(d.get("nominal"), "Class weight", 0.001, 100000)
        tol = num(d.get("tolerance"), "Pass tolerance", 0, 100000)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    with db_lock:
        c = find_class(nominal)
        if c:
            c["tolerance"] = tol
        else:
            if len(db["classes"]) >= MAX_CLASSES:
                return jsonify(error=f"At most {MAX_CLASSES} classes are supported."), 400
            db["classes"].append({"nominal": nominal, "tolerance": tol,
                                  "standard": None, "factor": None, "cal": None})
        save_db()
    return jsonify(ok=True)


@app.post("/api/classes/delete")
def api_delete_class():
    d = request.get_json(silent=True) or {}
    try:
        nominal = num(d.get("nominal"), "Class weight")
    except ValueError as e:
        return jsonify(error=str(e)), 400
    with db_lock:
        c = find_class(nominal)
        if not c:
            return jsonify(error="Class not found."), 404
        db["classes"].remove(c)
        save_db()
    return jsonify(ok=True)


@app.post("/api/settings")
def api_settings():
    d = request.get_json(silent=True) or {}
    try:
        pct = num(d.get("window_pct"), "Class window", 0.5, 20)
        readings = int(num(d.get("readings"), "Readings", 3, 100))
        skip = int(num(d.get("skip"), "Skipped readings", 0, 20))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    with db_lock:
        db["settings"].update({"window_pct": pct, "readings": readings, "skip": skip})
        save_db()
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Routes: calibration capture
# ---------------------------------------------------------------------------
@app.post("/api/capture/start")
def api_capture_start():
    d = request.get_json(silent=True) or {}
    try:
        nominal = num(d.get("nominal"), "Class weight")
        standard = num(d.get("standard"), "Standard weight", 0.001, 100000)
        n = int(num(d.get("readings", db["settings"]["readings"]), "Readings", 3, 100))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    with db_lock:
        if not find_class(nominal):
            return jsonify(error="Class not found."), 404
        skip = db["settings"]["skip"]
    with cap_lock:
        if capture["state"] == "running":
            return jsonify(error="A capture is already running."), 409
    cap_cancel.clear()
    cap_reset()
    cap_set(state="running", nominal=nominal, standard=standard, target=n, skip=skip,
            message="Waiting for readings from the balance...")
    threading.Thread(target=capture_worker, args=(nominal, standard, n, skip), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/capture")
def api_capture():
    with cap_lock:
        return jsonify(dict(capture, readings=list(capture["readings"])))


@app.post("/api/capture/cancel")
def api_capture_cancel():
    cap_cancel.set()
    with cap_lock:
        running = capture["state"] == "running"
    if not running:
        cap_reset()
    return jsonify(ok=True)


@app.post("/api/capture/accept")
def api_capture_accept():
    with cap_lock:
        if capture["state"] != "done" or not capture["result"]:
            return jsonify(error="There is no finished capture to accept."), 400
        res, nominal, standard = capture["result"], capture["nominal"], capture["standard"]
    if not res["acceptable"]:
        return jsonify(error="The factor is outside the allowed range and cannot be saved."), 400
    with db_lock:
        c = find_class(nominal)
        if not c:
            return jsonify(error="Class not found."), 404
        c["factor"] = round(res["factor"], 6)
        c["standard"] = standard
        c["cal"] = {"date": datetime.now().isoformat(timespec="seconds"), "standard": standard,
                    "n": res["n_used"], "mean_raw": res["mean_raw"], "std": res["std"],
                    "u_rel": res["u_rel"], "readings": res["used_readings"]}
        save_db()
        factor = c["factor"]
    cap_reset()
    return jsonify(ok=True, factor=factor)


# ---------------------------------------------------------------------------
# Routes: talking to the WT32
# ---------------------------------------------------------------------------
@app.get("/api/live")
def api_live():
    try:
        d = wt32_get("/raw", 1.5)
        return jsonify(online=True, raw=d.get("raw"), seq=d.get("seq"), cal=d.get("cal"))
    except Exception:
        return jsonify(online=False)


@app.get("/api/wt32")
def api_wt32():
    out = {"online": False}
    try:
        stored = wt32_get("/calibration")["classes"]
        raw = wt32_get("/raw")
        with db_lock:
            expected = build_payload()["classes"]
        out.update(online=True, stored=stored, cal_mode=bool(raw.get("cal")),
                   in_sync=same_table(stored, expected), expected_count=len(expected))
    except Exception as e:
        out["error"] = str(e)
    return jsonify(out)


@app.post("/api/mode")
def api_mode():
    d = request.get_json(silent=True) or {}
    try:
        return jsonify(set_cal_mode(bool(d.get("on"))))
    except Exception as e:
        return jsonify(error=f"Cannot reach the WT32: {e}"), 502


@app.post("/api/push")
def api_push():
    with db_lock:
        payload = build_payload()
    if not payload["classes"]:
        return jsonify(error="No class has a calibration factor yet."), 400
    try:
        r = wt32_post("/calibration", payload)
    except requests.RequestException as e:
        return jsonify(error=f"Cannot reach the WT32: {e}"), 502
    try:
        body = r.json()
    except ValueError:
        body = {"msg": r.text}
    if r.status_code != 200:
        return jsonify(error=body.get("msg", f"WT32 replied HTTP {r.status_code}")), 502
    return jsonify(ok=True, classes=len(payload["classes"]))


# ---------------------------------------------------------------------------
# Web page
# ---------------------------------------------------------------------------
INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bottle weight calibration</title>
<style>
:root{
  --frost:#edf2f2; --panel:#ffffff; --ink:#12302c; --muted:#58706b; --line:#cddad8;
  --glass:#0d2b27; --glass-line:#285049; --mint:#d6f3e6; --mint-dim:#8db8a9;
  --green:#1d7a60; --green-ink:#ffffff; --amber:#b87510; --amber-bg:#fbf0d8;
  --red:#b13d2c; --red-bg:#f8e2de; --ok-bg:#dcf1e8; --focus:#0b6bcb;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark){
  :root{
    --frost:#0a1a17; --panel:#102421; --ink:#dcebe7; --muted:#8ea8a2; --line:#244039;
    --glass:#061a17; --glass-line:#24473f;
    --green:#3fb894; --green-ink:#04201a; --amber:#e3a63b; --amber-bg:#35290f;
    --red:#ee8372; --red-bg:#3a1c17; --ok-bg:#14372d; --focus:#6db6ff;
  }
}
*{box-sizing:border-box}
html{font-size:16px}
body{margin:0;background:var(--frost);color:var(--ink);
  font-family:Bahnschrift,"DIN Alternate","Segoe UI Variable","Segoe UI",system-ui,-apple-system,Roboto,sans-serif;
  font-variant-numeric:tabular-nums;line-height:1.45}
h1,h2,h3,p{margin:0}
button,input{font:inherit;color:inherit}
:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.wrap{max-width:1240px;margin:0 auto;padding:0 20px}

/* top bar */
.bar{display:flex;flex-wrap:wrap;gap:12px 24px;align-items:center;justify-content:space-between;padding:16px 0}
.bar h1{font-size:1.35rem;font-weight:600;letter-spacing:.01em}
.status{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.pill{display:inline-flex;align-items:center;gap:8px;padding:5px 12px;border:1px solid var(--line);
  border-radius:99px;background:var(--panel);font-size:.9rem}
.pill i{width:9px;height:9px;border-radius:50%;background:var(--muted);display:inline-block}
.pill.ok i{background:var(--green)} .pill.bad i{background:var(--red)} .pill.warn i{background:var(--amber)}

/* balance display: the one dark, loud element */
.display{background:var(--glass);color:var(--mint);border-radius:10px;padding:22px 26px 20px;margin-bottom:22px;
  border:1px solid var(--glass-line)}
.display .top{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px 24px}
.readout{font-size:clamp(3rem,8vw,5.4rem);line-height:1;font-weight:500;letter-spacing:.01em}
.readout small{font-size:.38em;margin-left:.3em;color:var(--mint-dim)}
.readmeta{color:var(--mint-dim);font-size:.95rem;max-width:34ch;text-align:right}
.readmeta.alert{color:#f1c36a}
.ruler{position:relative;height:62px;margin-top:20px}
.ruler .track{position:absolute;left:0;right:0;top:20px;height:2px;background:var(--glass-line)}
.ruler .band{position:absolute;top:12px;height:18px;min-width:5px;border-radius:3px}
.ruler .band.done{background:var(--mint)} .ruler .band.pending{background:transparent;border:2px solid #d9a13a}
.ruler .tick{position:absolute;top:36px;transform:translateX(-50%);font-size:.85rem;color:var(--mint-dim)}
.ruler .needle{position:absolute;top:2px;bottom:18px;width:2px;background:#fff;transform:translateX(-1px)}
.ruler .needle::after{content:"";position:absolute;top:-2px;left:-4px;border:5px solid transparent;border-top-color:#fff}

/* layout */
.grid{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,1fr);gap:26px;align-items:start}
@media (max-width:980px){.grid{grid-template-columns:1fr}}
h2{font-size:1.1rem;font-weight:600;margin-bottom:10px}
.hint{color:var(--muted);font-size:.92rem}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:18px 20px;margin-bottom:22px}
.panel.flat{background:transparent;border:0;padding:0}

/* tables */
.tablewrap{overflow-x:auto}
table{width:100%;border-collapse:collapse}
th{font-weight:500;color:var(--muted);text-align:left;font-size:.9rem;padding:8px 10px;border-bottom:2px solid var(--ink)}
td{padding:10px;border-bottom:1px solid var(--line);vertical-align:middle}
td.num,th.num{text-align:right;white-space:nowrap}
tbody tr td:first-child{border-left:5px solid transparent}
tr.pending td:first-child{border-left-color:#d9a13a}
tr.done td:first-child{border-left-color:var(--green)}
tr.sel{background:var(--ok-bg)}
td.empty{color:var(--muted);padding:22px 10px}
.stat{font-size:.9rem}
.stat.pending{color:var(--amber)} .stat.done{color:var(--green)}
.acts{white-space:nowrap;text-align:right}

/* buttons and fields */
.btn{border:1px solid var(--line);background:var(--panel);border-radius:6px;padding:7px 14px;cursor:pointer;min-height:38px}
.btn:hover{border-color:var(--ink)}
.btn.primary{background:var(--green);color:var(--green-ink);border-color:var(--green);font-weight:600}
.btn.link{border:0;background:none;padding:7px 8px;text-decoration:underline;text-underline-offset:3px}
.btn.link.danger{color:var(--red)}
.btn:disabled{opacity:.5;cursor:not-allowed}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.fields{display:flex;flex-wrap:wrap;gap:14px;align-items:flex-end;margin:12px 0 6px}
label{display:flex;flex-direction:column;gap:4px;font-size:.9rem;color:var(--muted)}
input[type=number]{width:9.5rem;padding:7px 10px;border:1px solid var(--line);border-radius:6px;
  background:var(--panel);color:var(--ink);min-height:38px}
.addrow{margin-top:14px;padding-top:14px;border-top:1px solid var(--line)}

/* calibration steps */
.cls-title{font-size:1.05rem;margin-bottom:6px}
.steps{list-style:none;margin:10px 0 0;padding:0;counter-reset:s}
.steps>li{counter-increment:s;position:relative;padding:0 0 18px 40px}
.steps>li::before{content:counter(s);position:absolute;left:0;top:0;width:26px;height:26px;border-radius:50%;
  border:2px solid var(--green);color:var(--green);text-align:center;line-height:22px;font-weight:600;font-size:.9rem}
.steps h3{font-size:1rem;font-weight:600;margin-bottom:2px}
.progress{height:8px;background:var(--line);border-radius:4px;overflow:hidden;margin:12px 0 8px}
.progress div{height:100%;width:0;background:var(--green);transition:width .25s}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{padding:2px 8px;border:1px solid var(--line);border-radius:4px;font-size:.88rem}
.chip.skip{color:var(--muted);text-decoration:line-through}
.result{display:grid;grid-template-columns:auto 1fr;gap:4px 18px;margin:8px 0 10px}
.result dt{color:var(--muted)} .result dd{margin:0;text-align:right}
.factor{font-size:2.1rem;font-weight:600;line-height:1.1;margin:6px 0 2px}
.warns{margin:8px 0 12px;padding:0;list-style:none}
.warns li{background:var(--amber-bg);border-left:4px solid var(--amber);padding:7px 10px;margin-bottom:6px;font-size:.92rem}
.warns li.err{background:var(--red-bg);border-left-color:var(--red)}

/* chips for results */
.res{display:inline-block;min-width:3.6rem;text-align:center;padding:2px 10px;border-radius:4px;font-weight:600;font-size:.9rem}
.res.pass{background:var(--ok-bg);color:var(--green)} .res.fail{background:var(--red-bg);color:var(--red)}
.mini td,.mini th{padding:6px 8px;font-size:.92rem}

#toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);max-width:90vw;padding:10px 18px;
  border-radius:8px;background:var(--ink);color:var(--frost);opacity:0;pointer-events:none;transition:opacity .2s}
#toast.show{opacity:1} #toast.bad{background:var(--red);color:#fff}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
[hidden]{display:none!important}
footer{padding:6px 0 40px}
</style>
</head>
<body>
<div class="wrap">
  <header class="bar">
    <h1>Bottle weight calibration</h1>
    <div class="status">
      <span class="pill" id="pillWt"><i></i><span>WT32: checking</span></span>
      <span class="pill" id="pillSync"><i></i><span>Calibration: checking</span></span>
      <button class="btn" id="btnMode" type="button">Calibration mode: off</button>
    </div>
  </header>

  <section class="display" aria-label="Live balance reading">
    <div class="top">
      <div class="readout"><span id="liveRaw">&ndash;</span><small>g</small></div>
      <div class="readmeta" id="liveMeta">Waiting for the balance</div>
    </div>
    <div class="ruler" id="ruler" aria-hidden="true"></div>
  </section>

  <div class="grid">
    <div>
      <section class="panel flat" aria-labelledby="hClasses">
        <h2 id="hClasses">Weight classes</h2>
        <div class="tablewrap">
          <table>
            <thead><tr>
              <th class="num">Class (g)</th><th class="num">Pass &plusmn; (g)</th><th class="num">Match window (g)</th>
              <th class="num">Factor</th><th>Calibrated</th><th></th>
            </tr></thead>
            <tbody id="classRows"></tbody>
          </table>
        </div>
        <form class="fields addrow" id="addForm">
          <label>Class weight (g) <input id="addNominal" type="number" step="any" min="0" required></label>
          <label>Pass tolerance &plusmn; (g) <input id="addTol" type="number" step="any" min="0" required></label>
          <button class="btn primary" type="submit">Add class</button>
        </form>
        <form class="fields" id="setForm">
          <label>Match window &plusmn; (%) <input id="setPct" type="number" step="any" min="0.5" max="20"></label>
          <label>Readings per class <input id="setN" type="number" min="3" max="100"></label>
          <label>Skip first readings <input id="setSkip" type="number" min="0" max="20"></label>
          <button class="btn" type="submit">Save settings</button>
        </form>
        <p class="hint">A bottle is assigned to the class whose match window holds its weight. Windows never overlap.</p>
      </section>

      <section class="panel flat" aria-labelledby="hLog">
        <h2 id="hLog">Latest checks</h2>
        <div class="tablewrap">
          <table>
            <thead><tr><th>Time</th><th class="num">Raw (g)</th><th class="num">Corrected (g)</th>
              <th class="num">Class (g)</th><th class="num">Error (g)</th><th>Result</th></tr></thead>
            <tbody id="logRows"><tr><td class="empty" colspan="6">No bottles checked yet.</td></tr></tbody>
          </table>
        </div>
      </section>
    </div>

    <div>
      <section class="panel" aria-labelledby="hCal">
        <h2 id="hCal">Calibrate a class</h2>
        <p class="hint" id="calIdle">Select Calibrate on a class. Have its certified weight ready.</p>
        <div id="calBody" hidden>
          <p class="cls-title">Class <strong id="calClass"></strong> g</p>
          <ol class="steps">
            <li>
              <h3>Place the certified weight</h3>
              <div class="fields">
                <label>Standard weight value (g) <input id="std" type="number" step="any" min="0"></label>
                <label>Readings <input id="nread" type="number" min="3" max="100"></label>
              </div>
              <p class="hint">Enter the value from the weight's certificate. Wait for a stable reading first.</p>
            </li>
            <li>
              <h3>Capture readings</h3>
              <div class="row" style="margin-top:8px">
                <button class="btn primary" id="btnStart" type="button">Start capture</button>
                <button class="btn" id="btnCancel" type="button" hidden>Cancel</button>
              </div>
              <div class="progress"><div id="bar"></div></div>
              <div class="chips" id="chips"></div>
              <p class="hint" id="capMsg"></p>
            </li>
            <li id="stepReview" hidden>
              <h3>Review and accept</h3>
              <div class="factor" id="rFactor"></div>
              <p class="hint">Calibration factor = standard weight &divide; average reading</p>
              <dl class="result">
                <dt>Average reading</dt><dd id="rMean"></dd>
                <dt>Standard deviation</dt><dd id="rStd"></dd>
                <dt>Uncertainty of factor (k=1)</dt><dd id="rU"></dd>
                <dt>Readings used</dt><dd id="rN"></dd>
              </dl>
              <ul class="warns" id="warns"></ul>
              <div class="row">
                <button class="btn primary" id="btnAccept" type="button">Accept factor</button>
                <button class="btn" id="btnDiscard" type="button">Discard</button>
              </div>
            </li>
          </ol>
        </div>
      </section>

      <section class="panel" aria-labelledby="hPush">
        <h2 id="hPush">Calibration in the WT32</h2>
        <p class="hint" id="pushSummary"></p>
        <div class="row" style="margin:12px 0">
          <button class="btn primary" id="btnPush" type="button">Send calibration to WT32</button>
          <button class="btn" id="btnRefresh" type="button">Read back</button>
        </div>
        <div class="tablewrap">
          <table class="mini">
            <thead><tr><th class="num">Class (g)</th><th class="num">Window (g)</th><th class="num">Factor</th></tr></thead>
            <tbody id="wtRows"><tr><td class="empty" colspan="3">Nothing read yet.</td></tr></tbody>
          </table>
        </div>
      </section>

      <section class="panel" id="linPanel" hidden aria-labelledby="hLin">
        <h2 id="hLin">Linearity check</h2>
        <p class="hint">Straight line through the calibrated classes (reading against standard). Informational only; it does not change any factor.</p>
        <dl class="result" id="linBody"></dl>
      </section>
    </div>
  </div>
  <footer class="hint" id="foot"></footer>
</div>
<div id="toast" role="status" aria-live="polite"></div>

<script>
const $ = s => document.querySelector(s);
const num = v => (v === null || v === undefined) ? '\u2013' : String(Number(Number(v).toFixed(3)));
const fmt = (v, d = 2) => (v === null || v === undefined || Number.isNaN(Number(v))) ? '\u2013' : Number(v).toFixed(d);

async function api(path, method = 'GET', body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  let data = null;
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((data && (data.error || data.msg)) || ('HTTP ' + r.status));
  return data;
}

let toastTimer = null;
function toast(msg, bad) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'show' + (bad ? ' bad' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = ''; }, 3800);
}

let S = null, W = { online: false }, C = null;
let selected = null, rulerMax = 100, capTimer = null;
let lastSeq = null, lastChange = Date.now(), lastLive = null;

/* ---------- state ---------- */
async function loadState() {
  S = await api('/api/state');
  $('#foot').textContent = 'WT32 address: ' + S.wt32_url + '. Factors are accepted between ' +
    S.limits.factor_min + ' and ' + S.limits.factor_max + '.';
  if (document.activeElement.tagName !== 'INPUT') {
    $('#setPct').value = S.settings.window_pct;
    $('#setN').value = S.settings.readings;
    $('#setSkip').value = S.settings.skip;
  }
  renderClasses(); renderRuler(); renderLinearity(); renderPush();
}

async function loadWt32() {
  try { W = await api('/api/wt32'); } catch (e) { W = { online: false }; }
  renderStatus(); renderPush();
}

/* ---------- classes ---------- */
function renderClasses() {
  const tb = $('#classRows');
  if (!S.classes.length) {
    tb.innerHTML = '<tr><td class="empty" colspan="6">No weight classes yet. Add the first one below, for example 500 g with a pass tolerance of 5 g.</td></tr>';
    return;
  }
  tb.innerHTML = '';
  for (const c of S.classes) {
    const tr = document.createElement('tr');
    tr.className = c.factor === null ? 'pending' : 'done';
    if (selected === c.nominal) tr.classList.add('sel');
    const when = c.cal ? new Date(c.cal.date).toLocaleString() : '';
    tr.innerHTML =
      '<td class="num"><strong>' + num(c.nominal) + '</strong></td>' +
      '<td class="num">' + num(c.tolerance) + '</td>' +
      '<td class="num">' + num(c.window[0]) + ' to ' + num(c.window[1]) + '</td>' +
      '<td class="num">' + (c.factor === null ? '\u2013' : fmt(c.factor, 5)) + '</td>' +
      '<td><span class="stat ' + tr.className + '">' + (c.factor === null ? 'Not calibrated' : 'Calibrated') +
      '</span><div class="hint">' + when + '</div></td>' +
      '<td class="acts"><button class="btn link" data-act="cal" data-n="' + c.nominal + '">Calibrate</button>' +
      '<button class="btn link danger" data-act="del" data-n="' + c.nominal + '">Delete</button></td>';
    tb.appendChild(tr);
  }
}

$('#classRows').addEventListener('click', async e => {
  const b = e.target.closest('button[data-act]');
  if (!b) return;
  const n = parseFloat(b.dataset.n);
  if (b.dataset.act === 'cal') { selectClass(n); return; }
  if (confirm('Delete the ' + num(n) + ' g class and its calibration?')) {
    try { await api('/api/classes/delete', 'POST', { nominal: n }); if (selected === n) closeCal(); await loadState(); loadWt32(); }
    catch (err) { toast(err.message, true); }
  }
});

$('#addForm').addEventListener('submit', async e => {
  e.preventDefault();
  try {
    await api('/api/classes', 'POST', { nominal: $('#addNominal').value, tolerance: $('#addTol').value });
    $('#addNominal').value = ''; $('#addTol').value = '';
    toast('Class saved.'); await loadState(); loadWt32();
  } catch (err) { toast(err.message, true); }
});

$('#setForm').addEventListener('submit', async e => {
  e.preventDefault();
  try {
    await api('/api/settings', 'POST', { window_pct: $('#setPct').value, readings: $('#setN').value, skip: $('#setSkip').value });
    toast('Settings saved.'); await loadState(); loadWt32();
  } catch (err) { toast(err.message, true); }
});

/* ---------- ruler ---------- */
function renderRuler() {
  const el = $('#ruler');
  rulerMax = S.classes.length ? Math.max(...S.classes.map(c => c.window[1])) * 1.08 : 100;
  let html = '<div class="track"></div>';
  for (const c of S.classes) {
    const l = c.window[0] / rulerMax * 100;
    const w = Math.max((c.window[1] - c.window[0]) / rulerMax * 100, 0.4);
    html += '<div class="band ' + (c.factor === null ? 'pending' : 'done') + '" style="left:' + l + '%;width:' + w + '%"></div>';
    html += '<div class="tick" style="left:' + (c.nominal / rulerMax * 100) + '%">' + num(c.nominal) + '</div>';
  }
  html += '<div class="needle" id="needle" hidden></div>';
  el.innerHTML = html;
  paintNeedle();
}

function paintNeedle() {
  const n = $('#needle');
  if (!n) return;
  if (lastLive === null || lastLive === undefined) { n.hidden = true; return; }
  n.hidden = false;
  n.style.left = Math.min(Math.max(lastLive / rulerMax * 100, 0), 100) + '%';
}

async function pollLive() {
  let d;
  try { d = await api('/api/live'); } catch (e) { d = { online: false }; }
  const meta = $('#liveMeta');
  if (!d.online) {
    $('#liveRaw').textContent = '\u2013'; lastLive = null;
    meta.textContent = 'The WT32 does not answer.'; meta.className = 'readmeta alert';
    paintNeedle(); return;
  }
  if (d.seq !== lastSeq) { lastSeq = d.seq; lastChange = Date.now(); }
  lastLive = d.raw;
  $('#liveRaw').textContent = d.raw === null ? '\u2013' : fmt(d.raw, 2);
  const age = Math.round((Date.now() - lastChange) / 1000);
  let text = d.cal ? 'Calibration mode. Bottles are not being checked.' : 'Checking bottles.';
  const stale = d.raw === null || age > 6;
  if (d.raw === null) text += ' No reading received yet.';
  else if (stale) text += ' Last reading ' + age + ' s ago.';
  meta.textContent = text; meta.className = 'readmeta' + (d.cal ? ' alert' : '');
  paintNeedle();
}

/* ---------- status pills, mode ---------- */
function renderStatus() {
  const wt = $('#pillWt'), sy = $('#pillSync'), bm = $('#btnMode');
  wt.className = 'pill ' + (W.online ? 'ok' : 'bad');
  wt.lastChild.textContent = W.online ? 'WT32 online' : 'WT32 not reachable';
  if (!W.online) { sy.className = 'pill'; sy.lastChild.textContent = 'Calibration: unknown'; }
  else if (W.in_sync) { sy.className = 'pill ok'; sy.lastChild.textContent = 'WT32 matches this table'; }
  else { sy.className = 'pill warn'; sy.lastChild.textContent = 'WT32 differs. Send calibration.'; }
  bm.textContent = 'Calibration mode: ' + (W.cal_mode ? 'on' : 'off');
  bm.classList.toggle('primary', !!W.cal_mode);
  bm.disabled = !W.online;
}

$('#btnMode').addEventListener('click', async () => {
  try { await api('/api/mode', 'POST', { on: !W.cal_mode }); await loadWt32(); pollLive(); }
  catch (e) { toast(e.message, true); }
});

/* ---------- push ---------- */
function renderPush() {
  if (!S) return;
  const total = S.classes.length, done = S.classes.filter(c => c.factor !== null).length;
  let t = done + ' of ' + total + ' classes calibrated.';
  if (total && done < total) t += ' Classes without a factor are measured uncorrected.';
  $('#pushSummary').textContent = t;
  $('#btnPush').disabled = !done || !W.online;
  const tb = $('#wtRows');
  if (!W.online) { tb.innerHTML = '<tr><td class="empty" colspan="3">The WT32 does not answer.</td></tr>'; return; }
  if (!W.stored || !W.stored.length) { tb.innerHTML = '<tr><td class="empty" colspan="3">The WT32 holds no calibration.</td></tr>'; return; }
  tb.innerHTML = W.stored.map(c => '<tr><td class="num">' + num(c.nominal) + '</td><td class="num">' +
    num(c.min) + ' to ' + num(c.max) + '</td><td class="num">' + fmt(c.factor, 5) + '</td></tr>').join('');
}

$('#btnPush').addEventListener('click', async () => {
  try {
    const r = await api('/api/push', 'POST');
    toast('Sent ' + r.classes + ' class(es). The WT32 saved them.');
    await loadWt32();
  } catch (e) { toast(e.message, true); }
});
$('#btnRefresh').addEventListener('click', loadWt32);

/* ---------- linearity ---------- */
function renderLinearity() {
  const p = $('#linPanel');
  if (!S.linearity) { p.hidden = true; return; }
  p.hidden = false;
  const L = S.linearity;
  let h = '<dt>Slope</dt><dd>' + fmt(L.slope, 5) + '</dd><dt>Intercept</dt><dd>' + fmt(L.intercept, 3) + ' g</dd>';
  for (const r of L.residuals) h += '<dt>Residual at ' + num(r.standard) + ' g</dt><dd>' + (r.residual >= 0 ? '+' : '') + fmt(r.residual, 3) + ' g</dd>';
  $('#linBody').innerHTML = h;
}

/* ---------- calibration panel ---------- */
function selectClass(n) {
  const c = S.classes.find(x => x.nominal === n);
  if (!c) return;
  selected = n;
  $('#calIdle').hidden = true; $('#calBody').hidden = false;
  $('#calClass').textContent = num(n);
  $('#std').value = c.standard !== null ? c.standard : n;
  $('#nread').value = S.settings.readings;
  resetCapUi(); renderClasses();
  $('#std').focus();
}
function closeCal() { selected = null; $('#calIdle').hidden = false; $('#calBody').hidden = true; clearInterval(capTimer); renderClasses(); }
function resetCapUi() {
  $('#stepReview').hidden = true; $('#chips').innerHTML = ''; $('#bar').style.width = '0';
  $('#capMsg').textContent = ''; $('#btnStart').disabled = false; $('#btnCancel').hidden = true;
}

$('#btnStart').addEventListener('click', async () => {
  try {
    resetCapUi();
    await api('/api/capture/start', 'POST', { nominal: selected, standard: $('#std').value, readings: $('#nread').value });
    $('#btnStart').disabled = true; $('#btnCancel').hidden = false;
    clearInterval(capTimer); capTimer = setInterval(pollCapture, 400); pollCapture();
    loadWt32();
  } catch (e) { toast(e.message, true); }
});
$('#btnCancel').addEventListener('click', async () => { try { await api('/api/capture/cancel', 'POST'); } catch (e) {} });
$('#btnDiscard').addEventListener('click', async () => { try { await api('/api/capture/cancel', 'POST'); } catch (e) {} resetCapUi(); });

async function pollCapture() {
  try { C = await api('/api/capture'); } catch (e) { return; }
  const total = C.target + C.skip;
  $('#bar').style.width = (total ? Math.min(C.readings.length / total * 100, 100) : 0) + '%';
  $('#chips').innerHTML = C.readings.map((v, i) => '<span class="chip' + (i < C.skip ? ' skip' : '') + '">' + fmt(v, 2) + '</span>').join('');
  $('#capMsg').textContent = C.state === 'running' ? 'Reading ' + C.readings.length + ' of ' + total +
    (C.skip ? ' (the first ' + C.skip + ' are skipped)' : '') + '. ' + C.message : C.message;
  if (C.state !== 'running') {
    clearInterval(capTimer);
    $('#btnStart').disabled = false; $('#btnCancel').hidden = true;
    if (C.state === 'done') showResult(C.result);
    if (C.state === 'error') toast(C.message, true);
  }
}

function showResult(r) {
  $('#stepReview').hidden = false;
  $('#rFactor').textContent = fmt(r.factor, 5);
  $('#rMean').textContent = fmt(r.mean_raw, 3) + ' g';
  $('#rStd').textContent = fmt(r.std, 4) + ' g';
  $('#rU').textContent = '\u00b1 ' + (r.u_rel * 100).toFixed(4) + ' %';
  $('#rN').textContent = r.n_used + (r.n_rejected ? ' (' + r.n_rejected + ' ignored)' : '');
  $('#warns').innerHTML = r.warnings.map(w => '<li' + (/cannot be saved/.test(w) ? ' class="err"' : '') + '>' + w + '</li>').join('');
  $('#btnAccept').disabled = !r.acceptable;
}

$('#btnAccept').addEventListener('click', async () => {
  try {
    const r = await api('/api/capture/accept', 'POST');
    toast('Factor ' + fmt(r.factor, 5) + ' saved for ' + num(selected) + ' g. Send it to the WT32 when all classes are done.');
    closeCal(); await loadState(); loadWt32();
  } catch (e) { toast(e.message, true); }
});

/* ---------- log ---------- */
async function pollLog() {
  try {
    const rows = await api('/api/log');
    if (!rows.length) return;
    $('#logRows').innerHTML = rows.map(r =>
      '<tr><td>' + r.time.slice(11) + '</td><td class="num">' + fmt(r.raw, 2) + '</td><td class="num">' + fmt(r.weight, 2) +
      '</td><td class="num">' + num(r.class) + '</td><td class="num">' + (r.error === null ? '\u2013' : (r.error > 0 ? '+' : '') + fmt(r.error, 2)) +
      '</td><td><span class="res ' + r.result + '">' + r.result.toUpperCase() + '</span>' +
      (r.reason ? ' <span class="hint">' + r.reason + '</span>' : '') + '</td></tr>').join('');
  } catch (e) {}
}

/* ---------- start ---------- */
loadState().then(loadWt32);
setInterval(pollLive, 700);
setInterval(pollLog, 2000);
setInterval(loadWt32, 6000);
pollLive(); pollLog();
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")


if __name__ == "__main__":
    print(f"[i] Web UI:      http://localhost:{PORT}")
    print(f"[i] WT32 target: {WT32_URL}")
    print(f"[i] Weight API:  http://<this-pc-ip>:{PORT}/send_weight   (the WT32 calls this)")
    app.run(host=HOST, port=PORT, threaded=True)
