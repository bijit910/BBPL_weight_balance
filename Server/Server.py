import tkinter as tk
from tkinter import filedialog, messagebox
import ttkbootstrap as ttk
from ttkbootstrap.style import ThemeDefinition
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageTk
import sqlite3
from datetime import datetime, timedelta
import pandas as pd
import threading
import os
import webbrowser
import json
import time
import socket
import ipaddress
import urllib.request
import urllib.error
from flask import Flask, request, jsonify
import subprocess

# WT32-ETH01 defaults (must match DEF_IP / CAL_API_KEY in the .ino); editable in the Device tab
DEFAULT_DEVICE_IP = "192.168.0.50"
DEFAULT_DEVICE_KEY = "change-me"
CONFIG_FIELDS = [("ip", "Board IP"), ("subnet", "Subnet mask"), ("gateway", "Gateway"), ("dns", "DNS"),
                 ("server_host", "Server (this PC) host"), ("server_port", "Server port"), ("server_path", "Server path")]
OUTPUT_NAMES = [("pass", "PASS LED"), ("fail", "FAIL LED"), ("buzzer", "Buzzer")]
BUZZER_MODES = {"every reading": "each", "FAIL / no reply only": "fail"}   # label -> device value


def local_ips():
    """IPv4 addresses of this PC (used to check the device is sending to us)."""
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)})
    except OSError:
        return []

LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "emc-logo.png")  # from labemc.org
CONTACTS = (("+91 7003355266", "tel:+917003355266"),
            ("iotlab@labemc.org", "mailto:iotlab@labemc.org"),
            ("saptarshi.das@emclab.in", "mailto:saptarshi.das@emclab.in"))
RECORD_COLUMNS = ("Timestamp", "Captured value (kg)", "Bottle category", "Remark", "Raw value")
# PDF report (same template as v6): its colours and logos (assets\coca_logo.png, assets\bengal_beverages.png)
PDF_PRIMARY_COLOR = "#E41E2B"
PDF_SUBTEXT_COLOR = "#555555"
PDF_LOGO_DIR = os.path.dirname(LOGO_PATH)

# ---------------------- Glass look ----------------------
# Tk cannot blur what is behind a widget, so the "glass" is painted: one aurora image for the whole
# window, and every container is a canvas that shows its own slice of it. Cards draw a rounded,
# shadowed, edge-lit panel on that slice; their content sits on the panel's solid colour (GLASS).
THEME = "glass"
FONT = "Segoe UI"
GLASS = "#1d2347"            # panel colour = theme background, so every widget blends in
AURORA_BASE = (11, 14, 38)
AURORA_BLOBS = (              # (x, y, radius) as fractions of the window, colour
    (0.10, 0.15, 0.32, (64, 46, 170)),
    (0.85, 0.10, 0.30, (20, 120, 160)),
    (0.65, 0.85, 0.38, (120, 40, 140)),
    (0.20, 0.95, 0.30, (16, 110, 110)),
)
GLASS_COLORS = {"primary": "#7c6cff", "secondary": "#4b5578", "success": "#2dd4a7", "info": "#38bdf8",
                "warning": "#fbbf24", "danger": "#fb6f92", "light": "#cbd5e1", "dark": "#151a36",
                "bg": GLASS, "fg": "#e8ecf8", "selectbg": "#7c6cff", "selectfg": "#ffffff",
                "border": "#3d4670", "inputfg": "#e8ecf8", "inputbg": "#151a37", "active": "#2c3463"}
MUTED = "#98a2c8"
NAV_HOVER = "#272e58"
NAV_ACTIVE = "#30386a"
CARD_MARGIN = 6               # canvas edge -> panel edge (room for the shadow)
CARD_PAD = 22                 # canvas edge -> content


def make_aurora(w, h):
    small = Image.new("RGB", (96, 60), AURORA_BASE)
    d = ImageDraw.Draw(small)
    for fx, fy, fr, col in AURORA_BLOBS:
        x, y, r = fx * 96, fy * 60, fr * 96
        d.ellipse((x - r, y - r * 0.7, x + r, y + r * 0.7), fill=col)
    small = small.filter(ImageFilter.GaussianBlur(12))
    return small.resize((max(w, 1), max(h, 1)), Image.BICUBIC)


def render_glass(w, h, radius):
    """RGBA glass panel (transparent outside): soft shadow, rounded body, top sheen, light edge."""
    m, s = CARD_MARGIN, 2              # s = supersampling for smooth corners
    q = 4                              # shadow is drawn at 1/4 size and blurred there (cheap)
    shadow = Image.new("L", (max(w // q, 1), max(h // q, 1)), 0)
    ImageDraw.Draw(shadow).rounded_rectangle(((m + 2) / q, (m + 6) / q, (w - m - 2) / q, (h - m + 3) / q),
                                             radius / q, fill=150)
    shadow = shadow.filter(ImageFilter.GaussianBlur(1.6)).resize((w, h), Image.BILINEAR)
    out = Image.new("RGBA", (w, h), (3, 5, 20, 0))
    out.putalpha(shadow)

    box = (m * s, m * s, (w - m) * s - 1, (h - m) * s - 1)
    mask = Image.new("L", (w * s, h * s), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius * s, fill=255)
    mask = mask.resize((w, h), Image.BILINEAR)
    out.paste(Image.new("RGBA", (w, h), GLASS), (0, 0), mask)

    sheen = Image.new("RGBA", (w, h), (255, 255, 255, 0))   # light falling on the top edge
    alpha = Image.new("L", (w, h), 0)
    ad = ImageDraw.Draw(alpha)
    for i in range(14):
        ad.line((m, m + i, w - m, m + i), fill=int(22 * (1 - i / 14)))
    sheen.putalpha(ImageChops.multiply(alpha, mask))       # keep it inside the rounded panel
    out = Image.alpha_composite(out, sheen)

    edge = Image.new("L", (w * s, h * s), 0)
    ImageDraw.Draw(edge).rounded_rectangle(box, radius * s, outline=48, width=s)
    edge_rgba = Image.new("RGBA", (w, h), (255, 255, 255, 0))
    edge_rgba.putalpha(edge.resize((w, h), Image.BILINEAR))
    return Image.alpha_composite(out, edge_rgba)


SLICE = 40                             # corner tile: covers margin + radius + shadow
_templates, _panels = {}, {}


def glass_photo(w, h, radius):
    """Glass panel of any size as a PhotoImage, assembled from one pre-rendered template
    (corners copied, edges stretched, centre filled): a few ms instead of a full render."""
    key = (w, h, radius)
    if key in _panels:
        return _panels[key]
    if len(_panels) > 200:             # ponytail: crude cap; sizes churn only while resizing
        _panels.clear()
    c = SLICE
    if w < 2 * c + 1 or h < 2 * c + 1:
        img = render_glass(w, h, radius)
    else:
        if radius not in _templates:
            _templates[radius] = render_glass(2 * c + 1, 2 * c + 1, radius)
        t, T = _templates[radius], 2 * c + 1
        img = Image.new("RGBA", (w, h), t.getpixel((c, c)))
        img.paste(t.crop((0, 0, c, c)), (0, 0))
        img.paste(t.crop((c + 1, 0, T, c)), (w - c, 0))
        img.paste(t.crop((0, c + 1, c, T)), (0, h - c))
        img.paste(t.crop((c + 1, c + 1, T, T)), (w - c, h - c))
        img.paste(t.crop((c, 0, c + 1, c)).resize((w - 2 * c, c), Image.NEAREST), (c, 0))
        img.paste(t.crop((c, c + 1, c + 1, T)).resize((w - 2 * c, c), Image.NEAREST), (c, h - c))
        img.paste(t.crop((0, c, c, c + 1)).resize((c, h - 2 * c), Image.NEAREST), (0, c))
        img.paste(t.crop((c + 1, c, T, c + 1)).resize((c, h - 2 * c), Image.NEAREST), (w - c, c))
    _panels[key] = ImageTk.PhotoImage(img)
    return _panels[key]


class Backdrop(tk.Canvas):
    """A container that shows the slice of the aurora behind it; glass=True adds a card panel.
    Pack/grid children into it as usual (pack propagates their size to it)."""
    all = []

    # Painting is cheap: every Backdrop shows the SAME aurora image, shifted to its own position, and
    # a card adds its cached transparent panel on top - so it can run on every step of a resize.
    def __init__(self, parent, app, glass=False, radius=18, **kw):
        super().__init__(parent, highlightthickness=0, bd=0, bg="#0b0e26", **kw)
        self.app, self.glass, self.radius, self._photo = app, glass, radius, None
        self.dirty = True
        Backdrop.all.append(self)
        self.create_image(0, 0, anchor="nw", image=app.aurora_photo, tags="aurora")
        if glass:
            self.create_image(0, 0, anchor="nw", tags="panel")
        self.bind("<Configure>", lambda e: self.paint())

    def paint(self):
        w, h = self.winfo_width(), self.winfo_height()
        root = self.app.master
        if w < 4 or h < 4:
            return
        if not self.winfo_viewable():     # on a page that is not shown: paint when it is
            self.dirty = True
            return
        self.dirty = False
        self.coords("aurora", root.winfo_rootx() - self.winfo_rootx(), root.winfo_rooty() - self.winfo_rooty())
        if self.glass:
            self._photo = glass_photo(w, h, self.radius)
            self.itemconfigure("panel", image=self._photo)
            self.tag_lower("panel")
        self.tag_lower("aurora")


def freeze_redraw(root, frozen):
    """Windows: stop/restart drawing of the whole window (WM_SETREDRAW), so a re-layout appears
    in one go. On thaw everything is invalidated and redrawn. No-op elsewhere."""
    if getattr(root, "_frozen", False) == frozen:
        return
    try:
        import ctypes
        hwnd = int(root.wm_frame(), 16)
        ctypes.windll.user32.SendMessageW(hwnd, 0x000B, int(not frozen), 0)          # WM_SETREDRAW
        if not frozen:   # RDW_ERASE | RDW_FRAME | RDW_INVALIDATE | RDW_ALLCHILDREN | RDW_UPDATENOW
            ctypes.windll.user32.RedrawWindow(hwnd, None, None, 0x4 | 0x400 | 0x1 | 0x80 | 0x100)
        root._frozen = frozen
    except Exception:
        pass


def dark_title_bar(root):
    """Windows 10/11: dark window title bar to match the theme (ignored elsewhere)."""
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
    except Exception:
        pass


def make_window():
    root = ttk.Window()
    root.style.register_theme(ThemeDefinition(THEME, GLASS_COLORS, "dark"))
    root.style.theme_use(THEME)
    return root


class SmartWeighingScale:
    DB_PATH = r"D:\bengalbevsmartweighingscalebottle\scale.db"  # Define as class attribute #mention the database path

    def __init__(self, master):
        self.master = master
        self.create_database()
        self.check_license()

    def check_license(self):
        try:
            # Fetch the current license key
            self.cursor.execute("SELECT license_key FROM current_license_key ORDER BY id DESC LIMIT 1")
            current_result = self.cursor.fetchone()
            if not current_result:
                self.run_license_program()
                return

            current_license_key = current_result[0]
            
            # Check if the current license key exists in license_keys and get its expiry date
            self.cursor.execute("SELECT expiry_date FROM license_keys WHERE license_key = ?", (current_license_key,))
            license_result = self.cursor.fetchone()
            
            if license_result:
                expiry_date_str = license_result[0]
                try:
                    expiry_date = datetime.strptime(expiry_date_str, "%Y-%m-%d").date()
                    current_date = datetime.now().date()
                    if current_date <= expiry_date:
                        # Valid license, proceed with UI and Flask
                        self.create_style()
                        self.app = Flask(__name__)
                        self.setup_flask_routes()
                        flask_thread = threading.Thread(target=self.app.run, kwargs={"host": "0.0.0.0", "port": 5000}, daemon=True)
                        flask_thread.start()
                        self.create_main_window()
                    else:
                        # Expired license, run license prompt
                        self.run_license_program()
                except Exception:
                    # Invalid date format or other error, run license prompt
                    self.run_license_program()
            else:
                # Current license key not found in license_keys, run license prompt
                self.run_license_program()
        except Exception:
            # Database error or other issue, run license prompt
            self.run_license_program()

    def run_license_program(self):
        try:
            subprocess.run(["python", r"bengalbevsmartweighingscalebottle/license_prompt.py"], check=True)
            # After license prompt completes, recheck license
            self.check_license()
        except subprocess.CalledProcessError:
            # If license prompt fails or is closed, exit the application
            self.master.destroy()

    def create_database(self):
        # Ensure the directory for the database exists
        db_dir = os.path.join(os.path.expanduser("~"), ".smart_weighing_scale")
        os.makedirs(db_dir, exist_ok=True)
        full_db_path = os.path.join(db_dir, self.DB_PATH)

        self.conn = sqlite3.connect(full_db_path, check_same_thread=False)
        self.cursor = self.conn.cursor()
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS records
            (timestamp TEXT, weight REAL, category TEXT, remark TEXT)
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS categories
            (name TEXT PRIMARY KEY, lower_limit REAL, upper_limit REAL)
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS license_keys
            (id INTEGER PRIMARY KEY, license_key TEXT, expiry_date TEXT)
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS current_license_key
            (id INTEGER PRIMARY KEY, license_key TEXT)
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS device_settings
            (key TEXT PRIMARY KEY, value TEXT)
        """)
        # WT32 also sends the raw (uncalibrated) reading; keep it next to the corrected weight
        self.cursor.execute("PRAGMA table_info(records)")
        if "raw" not in [r[1] for r in self.cursor.fetchall()]:
            self.cursor.execute("ALTER TABLE records ADD COLUMN raw REAL")

        # Insert initial categories if table is empty
        self.cursor.execute("SELECT COUNT(*) FROM categories")
        if self.cursor.fetchone()[0] == 0:
            self.cursor.executemany("""
                INSERT INTO categories (name, lower_limit, upper_limit)
                VALUES (?, ?, ?)
            """, [
                ("Bottle category 1", 220.0, 260.0),
                ("Bottle category 2", 220.0, 260.0),
                ("Bottle category 3", 220.0, 260.0)
            ])

        # Insert initial license keys if table is empty
        self.cursor.execute("SELECT COUNT(*) FROM license_keys")
        if self.cursor.fetchone()[0] == 0:
            self.cursor.executemany("INSERT INTO license_keys (license_key, expiry_date) VALUES (?, ?)",
                                   [("LICENSE_KEY_BEFORE_AUG_2025", "2025-08-02"),
                                    ("LICENSE_KEY_AFTER_AUG_2025", "2099-12-31")])

        # Insert initial current license key if table is empty
        self.cursor.execute("SELECT COUNT(*) FROM current_license_key")
        if self.cursor.fetchone()[0] == 0:
            self.cursor.execute("INSERT INTO current_license_key (license_key) VALUES (?)",
                               ("LICENSE_KEY_BEFORE_AUG_2025",))
        self.conn.commit()

    # ---------------------- WT32-ETH01 device (calibration / ranges / network config) ----------------------
    def get_device_setting(self, key, default):
        self.cursor.execute("SELECT value FROM device_settings WHERE key = ?", (key,))
        row = self.cursor.fetchone()
        return row[0] if row else default

    def save_device_settings(self):
        self.cursor.executemany("INSERT OR REPLACE INTO device_settings (key, value) VALUES (?, ?)",
                                [("ip", self.dev_ip_var.get().strip()), ("api_key", self.dev_key_var.get())])
        self.conn.commit()

    def device_call(self, path, method="GET", body=None, timeout=5, quiet_404=False):
        """Calls the WT32 API. Returns the parsed JSON, or None after showing the error.
        self.last_http_status = HTTP code of the failure (404 = older firmware without this API)."""
        self.last_http_status = None
        url = f"http://{self.dev_ip_var.get().strip()}{path}"
        data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-API-Key": self.dev_key_var.get(), "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            self.last_http_status = e.code
            if e.code == 404:
                if not quiet_404:
                    messagebox.showwarning("Not supported", f"The device firmware has no {path} API.\n"
                                                            "Upload wt32_weight_checker.ino to use this feature.")
                return None
            try:
                msg = json.loads(e.read().decode()).get("error", e.reason)
            except Exception:
                msg = e.reason
            hint = "\n\nCheck the API key." if e.code == 401 else ""
            messagebox.showerror("Device error", f"{path}: {e.code} {msg}{hint}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            messagebox.showerror("Device not reachable", f"Could not reach {url}\n{e}")
        return None

    # ---- Outputs ----
    def show_outputs(self, data):
        pins = [str(p) for p in data.get("allowed_pins", [])]
        for box in self.out_pin_boxes:
            box["values"] = pins
        for name, _ in OUTPUT_NAMES:
            v, o = self.out_vars[name], data[name]
            v["enabled"].set(o["enabled"])
            v["pin"].set(str(o["pin"]))
            v["active_low"].set(o["active_low"])
            v["ms"].set(str(o["ms"]))
        mode = data["buzzer"].get("mode", "each")
        self.buzzer_mode_var.set(next(k for k, m in BUZZER_MODES.items() if m == mode))

    def save_outputs(self):
        if not self.buzzer_mode_var.get():
            messagebox.showinfo("Info", "Read the settings from the device first")
            return
        body = {}
        for name, label in OUTPUT_NAMES:
            v = self.out_vars[name]
            try:
                ms, pin = int(v["ms"].get()), int(v["pin"].get())
            except ValueError:
                messagebox.showerror("Invalid value", f"{label}: pin and on time must be whole numbers")
                return
            body[name] = {"enabled": v["enabled"].get(), "pin": pin, "active_low": v["active_low"].get(), "ms": ms}
        body["buzzer"]["mode"] = BUZZER_MODES[self.buzzer_mode_var.get()]
        data = self.device_call("/outputs", "POST", body)
        if data is not None:
            self.show_outputs(data)
            messagebox.showinfo("Saved", "Output settings saved on the device")

    def test_output(self, name):
        self.device_call("/outputs/test", "POST", {"name": name})

    def reset_outputs(self):
        if not messagebox.askyesno("Confirm", "Reset outputs to defaults (PASS=32, FAIL=33, buzzer=4, active low)?"):
            return
        data = self.device_call("/outputs/reset", "POST")
        if data is not None:
            self.show_outputs(data)

    # ---- Guided IP change ----
    @staticmethod
    def ping(ip):
        """One ICMP ping (Windows). 'TTL=' filters out 'Destination host unreachable' replies, which exit 0."""
        try:
            out = subprocess.run(["ping", "-n", "1", "-w", "1000", ip], capture_output=True, text=True, timeout=5,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            return False
        return out.returncode == 0 and "ttl=" in out.stdout.lower()

    @staticmethod
    def valid_ip(text):
        try:
            ipaddress.IPv4Address(text)
            return True
        except ValueError:
            return False

    def wizard_push_device_ip(self):
        new_ip, old_ip = self.wiz_dev_ip.get().strip(), self.dev_ip_var.get().strip()
        if not self.valid_ip(new_ip):
            messagebox.showerror("Invalid value", "Enter a valid IP address, e.g. 192.168.0.60")
            return
        if new_ip == old_ip:
            messagebox.showinfo("Info", "That is already the device's IP")
            return
        if self.ping(new_ip):
            messagebox.showerror("IP in use", f"Something already answers at {new_ip}.\nPick a free address.")
            return
        if not messagebox.askyesno("Confirm", f"Change the device IP from {old_ip} to {new_ip}?\n"
                                              "The device restarts; the PC then looks for it on the new IP."):
            return
        if self.device_call("/config", "POST", {"ip": new_ip}) is None:
            return
        self.wiz_status.set(f"Device is restarting. Waiting for {new_ip} to answer ping...")
        threading.Thread(target=self._wait_for_device, args=(new_ip,), daemon=True).start()

    def _wait_for_device(self, ip):
        """Background thread: ping the new IP, then confirm the API answers there."""
        time.sleep(2)                     # let the device go down first
        deadline = time.time() + 45
        while time.time() < deadline:
            if self.ping(ip):
                try:
                    with urllib.request.urlopen(f"http://{ip}/config", timeout=3) as r:
                        cfg = json.loads(r.read().decode())
                    if cfg.get("ip") == ip:
                        self.master.after(0, self._device_moved, ip, cfg)
                        return
                except (urllib.error.URLError, OSError, ValueError):
                    pass                  # pings, but the web API is not up yet
            time.sleep(1)
        self.master.after(0, self.wiz_status.set,
                          f"No answer from {ip} within 45 s.\nCheck that this PC is in the same subnet. "
                          "To recover: hold IO2 to GND while powering the device (back to 192.168.0.50).")

    def _device_moved(self, ip, cfg):
        self.dev_ip_var.set(ip)
        self.save_device_settings()
        self.show_config(cfg)
        self.wiz_status.set(f"Step 1 OK: device answers ping and API at {ip}.\n"
                            f"It still sends weights to {cfg.get('server_url')}.\nNext: step 2.")

    def wizard_push_pc_ip(self):
        pc_ip = self.wiz_pc_ip.get().strip()
        if not self.valid_ip(pc_ip):
            messagebox.showerror("Invalid value", "Enter a valid IP address for this PC")
            return
        if not messagebox.askyesno("Confirm", f"Tell the device to send weights to {pc_ip}?\n"
                                              "Weights reach this app again only after this PC has that IP."):
            return
        cfg = self.device_call("/config", "POST", {"server_host": pc_ip})
        if cfg is None:
            return
        self.show_config(cfg)
        self.wiz_status.set(f"Step 2 OK: device now sends weights to {cfg.get('server_url')}.\n"
                            f"Now set this PC's IP to {pc_ip} (Windows network settings), "
                            "then press 'Test handshake'.")

    def wizard_handshake(self):
        cfg = self.device_call("/config")                       # PC -> device
        if cfg is None:
            self.wiz_status.set("PC -> device: FAILED (see message). Check the device IP and cable.")
            return
        lines = [f"PC -> device: OK (device at {cfg.get('ip')})"]
        hs = self.device_call("/handshake", timeout=12, quiet_404=True)   # device -> PC
        if hs is not None:
            if hs.get("ok"):
                lines.append(f"Device -> PC: OK ({hs['url']}, {hs['ms']} ms)")
            else:
                lines.append(f"Device -> PC: FAILED ({hs['url']}, code {hs['http_code']}). "
                             "Check this PC's IP and that Windows Firewall allows port 5000.")
        elif self.last_http_status == 404:
            lines.append("Device -> PC: not testable, the device runs older firmware without /handshake.")
        pc_ips = local_ips()
        lines.append(f"This PC's IPs: {', '.join(pc_ips) or 'unknown'}")
        if cfg.get("server_host") not in pc_ips:
            lines.append(f"WARNING: the device sends to {cfg.get('server_host')}, which is not an IP of this PC.")
        self.wiz_status.set("\n".join(lines))

    def show_calibration(self, cal):
        self.cal_m_var.set(f"{cal['m']:g}")
        self.cal_c_var.set(f"{cal['c']:g}")

    def show_ranges(self, data):
        self.range_tree.delete(*self.range_tree.get_children())
        # ponytail: values kept exactly as the device sent them; delete matches from/to with ==
        for r in data.get("ranges", []):
            self.range_tree.insert("", tk.END, values=(r["index"], r["from"], r["to"], r["m"], r["c"]))

    def show_config(self, cfg):
        self.cfg_loaded = {k: str(cfg.get(k, "")) for k, _ in CONFIG_FIELDS}
        for k, v in self.cfg_loaded.items():
            self.cfg_vars[k].set(v)

    def _numbers(self, names_vars):
        """Reads entries as floats; shows an error and returns None if any is invalid."""
        out = {}
        for name, var in names_vars:
            try:
                out[name] = float(var.get())
            except ValueError:
                messagebox.showerror("Invalid value", f"'{name}' must be a number")
                return None
        return out

    def save_calibration(self):
        vals = self._numbers([("m", self.cal_m_var), ("c", self.cal_c_var)])
        if vals is None:
            return
        cal = self.device_call("/calibrate", "POST", vals)
        if cal is not None:
            self.show_calibration(cal)
            messagebox.showinfo("Saved", f"Default calibration saved on device: m={cal['m']:g}, c={cal['c']:g}")

    def reset_calibration(self):
        if not messagebox.askyesno("Confirm", "Reset default calibration to m=1, c=0?"):
            return
        cal = self.device_call("/calibration/reset", "POST")
        if cal is not None:
            self.show_calibration(cal)

    def on_range_select(self, _event=None):
        sel = self.range_tree.selection()
        if sel:
            _, f, t, m, c = self.range_tree.item(sel[0], "values")
            for k, v in zip(("from", "to", "m", "c"), (f, t, m, c)):
                self.rng_vars[k].set(v)

    def save_range(self):
        vals = self._numbers([(k, self.rng_vars[k]) for k in ("from", "to", "m", "c")])
        if vals is None:
            return
        data = self.device_call("/range", "POST", vals)
        if data is not None:
            self.show_ranges(data)

    def delete_range(self):
        sel = self.range_tree.selection()
        if not sel:
            messagebox.showinfo("Info", "Select a range first")
            return
        _, f, t, _, _ = self.range_tree.item(sel[0], "values")
        if not messagebox.askyesno("Confirm", f"Delete range {f} - {t}?"):
            return
        data = self.device_call("/range/delete", "POST", {"from": float(f), "to": float(t)})
        if data is not None:
            self.show_ranges(data)

    def clear_ranges(self):
        if not messagebox.askyesno("Confirm", "Delete ALL ranges on the device?"):
            return
        data = self.device_call("/ranges/clear", "POST")
        if data is not None:
            self.show_ranges(data)

    def test_raw(self):
        vals = self._numbers([("raw", self.test_raw_var)])
        if vals is None:
            return
        data = self.device_call(f"/ranges?weight={vals['raw']}")
        if data is not None:
            mt = data["match"]
            src = f"range #{mt['range_index']}" if mt["source"] == "range" else "default"
            self.test_result_var.set(f"Uses {src}: m={mt['m']:g} c={mt['c']:g} -> corrected {mt['corrected']:.2f}")

    def save_device_config(self):
        if not self.cfg_loaded:
            messagebox.showinfo("Info", "Read the settings from the device first")
            return
        # Send only the fields that changed
        changed = {k: self.cfg_vars[k].get().strip() for k, _ in CONFIG_FIELDS
                   if self.cfg_vars[k].get().strip() != self.cfg_loaded[k]}
        if not changed:
            messagebox.showinfo("Info", "Nothing changed")
            return
        if "server_port" in changed:
            if not changed["server_port"].isdigit():
                messagebox.showerror("Invalid value", "Server port must be a number")
                return
            changed["server_port"] = int(changed["server_port"])
        restarts = any(k in changed for k in ("ip", "subnet", "gateway", "dns"))
        if restarts and not messagebox.askyesno("Confirm", "Network settings changed. The device will restart. Continue?"):
            return
        cfg = self.device_call("/config", "POST", changed)
        if cfg is None:
            return
        self.show_config(cfg)
        if cfg.get("restarting"):
            self.dev_ip_var.set(cfg["ip"])   # reach the board on its new address from now on
            self.save_device_settings()
            messagebox.showinfo("Saved", f"Saved. Device is restarting at {cfg['ip']}.\n"
                                         "Make sure this PC can reach that address.")
        else:
            messagebox.showinfo("Saved", f"Saved. Device now sends weights to {cfg['server_url']}")

    def reset_device_config(self):
        if not messagebox.askyesno("Confirm", "Reset the device's network/server settings to factory defaults?\n"
                                              "The device will restart at its default IP."):
            return
        cfg = self.device_call("/config/reset", "POST")
        if cfg is not None:
            self.show_config(cfg)
            self.dev_ip_var.set(cfg["ip"])
            self.save_device_settings()
            messagebox.showinfo("Reset", f"Device is restarting at {cfg['ip']}")

    # ====================== UI (glass theme: aurora backdrop + glass cards) ======================
    def create_style(self):
        s = ttk.Style()
        self.colors = c = s.colors
        s.configure(".", font=(FONT, 10))
        s.configure("CardTitle.TLabel", foreground="white", font=(FONT, 12, "bold"))
        s.configure("Muted.TLabel", foreground=MUTED, font=(FONT, 10))
        s.configure("Big.TLabel", foreground="white", font=(FONT, 58, "bold"))
        s.configure("Stat.TLabel", foreground="white", font=(FONT, 28, "bold"))
        s.configure("StatPass.TLabel", foreground=c.success, font=(FONT, 28, "bold"))
        s.configure("StatFail.TLabel", foreground=c.danger, font=(FONT, 28, "bold"))
        s.configure("Treeview", rowheight=30, font=(FONT, 10), background=GLASS_COLORS["inputbg"],
                    fieldbackground=GLASS_COLORS["inputbg"], bordercolor=GLASS, lightcolor=GLASS, darkcolor=GLASS)
        s.configure("Treeview.Heading", font=(FONT, 10, "bold"), background=GLASS, foreground=MUTED,
                    bordercolor=GLASS, lightcolor=GLASS, darkcolor=GLASS, relief="flat")
        s.map("Treeview.Heading", background=[("active", GLASS)])
        s.configure("TButton", font=(FONT, 10, "bold"), padding=(14, 7))

    def repaint(self, *_, only_dirty=False):
        for b in Backdrop.all:
            if b.winfo_exists() and (b.dirty or not only_dirty):
                b.paint()

    def _on_root_configure(self, e):
        """Window resized/maximised: children move without their own <Configure>, so shift every
        visible aurora once the new layout is in place (cheap: no images are rebuilt)."""
        if e.widget is not self.master:
            return
        # Freeze drawing while Tk re-lays out ~200 widgets, then show the result in one go;
        # otherwise each widget visibly redraws on its own and the page "breaks apart".
        freeze_redraw(self.master, True)
        if getattr(self, "_thaw_job", None):
            self.master.after_cancel(self._thaw_job)
        self._thaw_job = self.master.after(60, self._thaw)

    def _thaw(self):
        self._thaw_job = None
        try:
            self.master.update_idletasks()      # finish the layout while still frozen
            self.repaint()
            self.master.update_idletasks()
        finally:
            freeze_redraw(self.master, False)

    def _set_visible(self):
        """Only the current page (and device sub-page) is placed; the rest are taken off screen so
        resizing only has to re-lay out what you see."""
        shown = [self.pages[self.current_page][0]]
        if hasattr(self, "dev_page_var"):
            shown.append(self.dev_pages[self.dev_page_var.get()])
        for p in [p for p, _ in self.pages.values()] + list(getattr(self, "dev_pages", {}).values()):
            if p in shown:
                p.place(relx=0, rely=0, relwidth=1, relheight=1)
            else:
                p.place_forget()
        self.master.update_idletasks()
        self.repaint(only_dirty=True)

    def card(self, parent, title=None, subtitle=None):
        """Glass card. Returns (outer, body): place outer, put widgets in body."""
        outer = Backdrop(parent, self, glass=True)
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True, padx=CARD_PAD, pady=CARD_PAD)
        if title or subtitle:
            head = ttk.Frame(body)
            head.pack(fill="x", pady=(0, 12))
            if title:
                ttk.Label(head, text=title, style="CardTitle.TLabel").pack(anchor="w")
            if subtitle:
                ttk.Label(head, text=subtitle, style="Muted.TLabel").pack(anchor="w", pady=(2, 0))
            inner = ttk.Frame(body)
            inner.pack(fill="both", expand=True)
            return outer, inner
        return outer, body

    def create_main_window(self):
        m = self.master
        m.title("Smart Weighing Scale - Bottle Checker")
        m.geometry("1240x800")
        m.minsize(1100, 720)
        dark_title_bar(m)
        # One aurora for the whole app, screen-sized so resizing never has to rebuild it
        self.aurora_photo = ImageTk.PhotoImage(make_aurora(m.winfo_screenwidth(), m.winfo_screenheight()))

        stage = Backdrop(m, self)
        stage.pack(fill="both", expand=True)

        # Sidebar (glass)
        side_outer, side = self.card(stage)
        side_outer.pack(side="left", fill="y", padx=(14, 0), pady=14)
        side.configure(width=200)
        if os.path.exists(LOGO_PATH):
            logo = Image.open(LOGO_PATH)
            self._logo = ImageTk.PhotoImage(logo.resize((logo.width * 13 // 10, logo.height * 13 // 10), Image.LANCZOS))
            ttk.Label(side, image=self._logo).pack(anchor="w", pady=(0, 14))
            self._icon = ImageTk.PhotoImage(logo)
            m.iconphoto(True, self._icon)                       # window / taskbar icon
        ttk.Label(side, text="Smart Weighing", foreground="white", font=(FONT, 16, "bold")).pack(anchor="w")
        ttk.Label(side, text="Bottle weight checker", style="Muted.TLabel").pack(anchor="w", pady=(2, 22))

        # Contact us (bottom of the sidebar); phone and e-mails open the default app
        ttk.Label(side, text="Server listening on :5000", style="Muted.TLabel", font=(FONT, 9)).pack(side="bottom", anchor="w")
        contact = ttk.Frame(side)
        contact.pack(side="bottom", fill="x", pady=(0, 16))
        ttk.Separator(contact).pack(fill="x", pady=(0, 12))
        ttk.Label(contact, text="Contact us", foreground="white", font=(FONT, 11, "bold")).pack(anchor="w", pady=(0, 6))
        for text, url in CONTACTS:
            link = ttk.Label(contact, text=text, foreground=self.colors.info, font=(FONT, 9), cursor="hand2")
            link.pack(anchor="w", pady=1)
            link.bind("<Button-1>", lambda e, u=url: webbrowser.open(u))

        # Content: header + stacked pages
        content = Backdrop(stage, self)
        content.pack(side="left", fill="both", expand=True, padx=14, pady=(14, 8))
        header = Backdrop(content, self, height=58)
        header.pack(fill="x")
        self._title_item = header.create_text(8, 30, anchor="w", fill="white", font=(FONT, 22, "bold"))
        self._status_item = header.create_text(0, 30, anchor="e", fill=MUTED, font=(FONT, 10))
        header.bind("<Configure>", lambda e: (header.coords(self._status_item, e.width - 10, 30), header.paint()), add="")
        self.header = header
        host = Backdrop(content, self)
        host.pack(fill="both", expand=True)

        self.pages, self.nav = {}, {}
        for key, label, builder in (("dash", "Dashboard", self.setup_main_tab),
                                    ("cats", "Categories", self.setup_settings_tab),
                                    ("records", "Records", self.setup_records_tab),
                                    ("device", "Device", self.setup_device_tab)):
            page = Backdrop(host, self)
            page.place(relx=0, rely=0, relwidth=1, relheight=1)
            builder(page)
            self.pages[key] = (page, label)
            item = tk.Label(side, text=label, bg=GLASS, fg=MUTED, font=(FONT, 11), anchor="w",
                            padx=16, pady=11, cursor="hand2", width=18)
            item.pack(fill="x", pady=2)
            item.bind("<Button-1>", lambda e, k=key: self.show_page(k))
            item.bind("<Enter>", lambda e, k=key: self._nav_paint(k, hover=True))
            item.bind("<Leave>", lambda e, k=key: self._nav_paint(k))
            self.nav[key] = item

        self.dev_ip_var.trace_add("write", lambda *a: self._update_header())
        self.current_page = None
        self.show_page("dash")
        self._update_header()
        # Read-only dropdowns: dark field, no purple fill (after the widgets exist, as ttkbootstrap
        # (re)builds a widget style when the first widget of that kind is created)
        inp, fg = GLASS_COLORS["inputbg"], GLASS_COLORS["fg"]
        ttk.Style().map("TCombobox", fieldbackground=[("readonly", inp)], selectbackground=[("readonly", inp)],
                        selectforeground=[("readonly", fg)], foreground=[("readonly", fg)])
        m.bind("<Configure>", self._on_root_configure, add="+")
        m.after(200, self.repaint)          # once sizes have settled

    def _nav_paint(self, key, hover=False):
        item = self.nav[key]
        active = key == self.current_page
        item.configure(bg=NAV_ACTIVE if active else (NAV_HOVER if hover else GLASS),
                       fg="white" if active or hover else MUTED,
                       font=(FONT, 11, "bold" if active else "normal"))

    def show_page(self, key):
        self.current_page = key
        page, label = self.pages[key]
        self._set_visible()
        self.header.itemconfigure(self._title_item, text=label)
        for k in self.nav:
            self._nav_paint(k)
        if key == "dash":
            self.refresh_dashboard()

    def _update_header(self):
        status = self.dev_status_var.get()
        self.header.itemconfigure(self._status_item,
                                  text=f"Device {self.dev_ip_var.get()}  |  {status}      {datetime.now():%d %b %Y}",
                                  fill=self.colors.success if status.startswith("Connected") else MUTED)

    # ---------------- Dashboard ----------------
    def setup_main_tab(self, page):
        page.columnconfigure(0, weight=3)
        page.columnconfigure(1, weight=2)
        page.rowconfigure(1, weight=1)

        outer, body = self.card(page, "Current weight", "Calibrated on the device  |  raw value straight from the balance")
        outer.grid(row=0, column=0, sticky="nsew", padx=(0, 12), pady=(0, 12))
        body.columnconfigure(0, weight=1)
        self.weight_var = tk.StringVar(value="--.-- g")
        ttk.Label(body, textvariable=self.weight_var, style="Big.TLabel").grid(row=0, column=0, sticky="w")
        self.result_label = tk.Label(body, text="WAITING", font=(FONT, 18, "bold"), bg=NAV_ACTIVE, fg=MUTED,
                                     padx=30, pady=12)
        self.result_label.grid(row=0, column=1, sticky="e", padx=(12, 0))
        self.raw_var = tk.StringVar(value="Raw: -")
        self.last_time_var = tk.StringVar(value="No reading yet")
        ttk.Label(body, textvariable=self.raw_var, style="Muted.TLabel", font=(FONT, 12)).grid(row=1, column=0, sticky="w")
        ttk.Label(body, textvariable=self.last_time_var, style="Muted.TLabel").grid(row=1, column=1, sticky="e")

        right = Backdrop(page, self)
        right.grid(row=0, column=1, sticky="nsew", pady=(0, 12))
        right.columnconfigure(0, weight=1)
        outer, body = self.card(right, "Bottle category")
        outer.grid(row=0, column=0, sticky="nsew", pady=(0, 12))
        self.category_var = tk.StringVar()
        self.category_dropdown = ttk.Combobox(body, textvariable=self.category_var, values=self.get_categories(),
                                              state="readonly", font=(FONT, 11))
        self.category_dropdown.pack(fill="x")
        self.category_dropdown.bind("<<ComboboxSelected>>", lambda e: self._show_limits())
        self.limits_var = tk.StringVar()
        ttk.Label(body, textvariable=self.limits_var, style="Muted.TLabel").pack(anchor="w", pady=(8, 0))
        if self.category_dropdown["values"]:
            self.category_var.set(self.category_dropdown["values"][0])
        self._show_limits()

        outer, body = self.card(right, "Today")
        outer.grid(row=1, column=0, sticky="nsew")
        self.stat_vars = {}
        for i, (key, label, style) in enumerate((("total", "Checked", "Stat.TLabel"),
                                                  ("Pass", "Pass", "StatPass.TLabel"),
                                                  ("Fail", "Fail", "StatFail.TLabel"))):
            body.columnconfigure(i, weight=1)
            self.stat_vars[key] = tk.StringVar(value="0")
            ttk.Label(body, textvariable=self.stat_vars[key], style=style).grid(row=0, column=i)
            ttk.Label(body, text=label, style="Muted.TLabel").grid(row=1, column=i)

        outer, body = self.card(page, "Recent readings")
        outer.grid(row=1, column=0, columnspan=2, sticky="nsew")
        cols = ("Time", "Weight (g)", "Raw (g)", "Category", "Result")
        self.recent_tree = ttk.Treeview(body, columns=cols, show="headings", height=6)
        for col, w in zip(cols, (180, 120, 120, 220, 100)):
            self.recent_tree.heading(col, text=col, anchor="w")
            self.recent_tree.column(col, width=w, anchor="w")
        self.recent_tree.tag_configure("Pass", foreground=self.colors.success)
        self.recent_tree.tag_configure("Fail", foreground=self.colors.danger)
        self.recent_tree.pack(fill="both", expand=True)

    def _show_limits(self):
        row = self.conn.execute("SELECT lower_limit, upper_limit FROM categories WHERE name = ?",
                                (self.category_var.get(),)).fetchone()
        self.limits_var.set(f"Accepted range:  {row[0]:g} - {row[1]:g} g" if row else "No category selected")

    def refresh_dashboard(self):
        today = datetime.now().strftime("%Y-%m-%d 00:00:00")
        counts = dict(self.conn.execute("SELECT remark, COUNT(*) FROM records WHERE timestamp >= ? GROUP BY remark",
                                        (today,)).fetchall())
        self.stat_vars["Pass"].set(str(counts.get("Pass", 0)))
        self.stat_vars["Fail"].set(str(counts.get("Fail", 0)))
        self.stat_vars["total"].set(str(sum(counts.values())))
        self.recent_tree.delete(*self.recent_tree.get_children())
        for ts, w, raw, cat, remark in self.conn.execute(
                "SELECT timestamp, weight, raw, category, remark FROM records ORDER BY rowid DESC LIMIT 12"):
            self.recent_tree.insert("", tk.END, values=(ts, f"{w:.2f}", "-" if raw is None else f"{raw:.2f}", cat, remark),
                                    tags=(remark,))

    def display_remote_weight(self, weight, remark, raw=None):
        self.weight_var.set(f"{weight:.2f} g")   # WT32 sends 2 decimals
        self.raw_var.set(f"Raw: {raw:.2f} g" if raw is not None else "Raw: -")
        self.last_time_var.set(f"at {datetime.now():%H:%M:%S}")
        color = self.colors.success if remark == "Pass" else self.colors.danger
        self.result_label.config(text=remark.upper(), bg=color, fg="#0b0e26")
        self.refresh_dashboard()

    # ---------------- Categories ----------------
    def setup_settings_tab(self, page):
        outer, body = self.card(page, "Bottle categories",
                                "A reading passes when it lies between the lower and upper limit (inclusive).")
        outer.pack(fill="both", expand=True)
        bar = ttk.Frame(body)
        bar.pack(fill="x", pady=(0, 12))
        ttk.Label(bar, text="Excel columns: Category, Lower Limit, Upper Limit", style="Muted.TLabel").pack(side="left")
        ttk.Button(bar, text="Import from Excel", bootstyle="primary", command=self.upload_excel).pack(side="right")
        self.cat_tree = ttk.Treeview(body, columns=("Category Name", "Lower Limit", "Upper Limit"), show="headings")
        for col in self.cat_tree["columns"]:
            self.cat_tree.heading(col, text=col, anchor="w")
            self.cat_tree.column(col, width=220, anchor="w")
        self.cat_tree.pack(fill="both", expand=True)
        self.refresh_category_tree()

    # ---------------- Records ----------------
    def setup_records_tab(self, page):
        outer, body = self.card(page, "Filter")
        outer.pack(fill="x", pady=(0, 12))
        self.from_date = ttk.DateEntry(body, dateformat="%d-%m-%Y", bootstyle="primary", width=11)
        self.to_date = ttk.DateEntry(body, dateformat="%d-%m-%Y", bootstyle="primary", width=11)
        self.from_time = ttk.Entry(body, width=9)
        self.to_time = ttk.Entry(body, width=9)
        self.from_time.insert(0, "00:00:00")
        self.to_time.insert(0, "23:59:59")
        widgets = (ttk.Label(body, text="From", style="Muted.TLabel"), self.from_date, self.from_time,
                   ttk.Label(body, text="To", style="Muted.TLabel"), self.to_date, self.to_time)
        for i, w in enumerate(widgets):
            w.grid(row=0, column=i, padx=(28 if i == 3 else (0 if i == 0 else 8), 0))
        body.columnconfigure(6, weight=1)
        ttk.Button(body, text="Show records", bootstyle="primary", command=self.show_records).grid(row=0, column=7, padx=8)
        ttk.Button(body, text="Export to Excel", bootstyle="success-outline", command=self.export_to_excel).grid(row=0, column=8)
        ttk.Button(body, text="Export to PDF", bootstyle="danger-outline", command=self.export_to_pdf).grid(row=0, column=9, padx=(8, 0))

        outer, body = self.card(page)
        outer.pack(fill="both", expand=True)
        self.records_summary = tk.StringVar(value="Choose a period and press Show records.")
        ttk.Label(body, textvariable=self.records_summary, style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        tbl = ttk.Frame(body)
        tbl.pack(fill="both", expand=True)
        self.records_tree = ttk.Treeview(tbl, columns=RECORD_COLUMNS, show="headings")
        for col, w in zip(RECORD_COLUMNS, (190, 175, 210, 100, 110)):
            self.records_tree.heading(col, text=col, anchor="w")
            self.records_tree.column(col, width=w, anchor="w")
        self.records_tree.tag_configure("Pass", foreground=self.colors.success)
        self.records_tree.tag_configure("Fail", foreground=self.colors.danger)
        sb = ttk.Scrollbar(tbl, orient="vertical", command=self.records_tree.yview, bootstyle="round")
        self.records_tree.configure(yscrollcommand=sb.set)
        self.records_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _record_range(self):
        """(from, to) as 'YYYY-MM-DD HH:MM:SS', or None after showing an error."""
        try:
            f = datetime.strptime(self.from_time.get().strip(), "%H:%M:%S").time()
            t = datetime.strptime(self.to_time.get().strip(), "%H:%M:%S").time()
            fd = datetime.strptime(self.from_date.entry.get().strip(), "%d-%m-%Y").date()
            td = datetime.strptime(self.to_date.entry.get().strip(), "%d-%m-%Y").date()
        except ValueError:
            messagebox.showerror("Invalid date/time", "Dates must be DD-MM-YYYY and times HH:MM:SS")
            return None
        return (datetime.combine(fd, f).strftime("%Y-%m-%d %H:%M:%S"),
                datetime.combine(td, t).strftime("%Y-%m-%d %H:%M:%S"))

    def _fetch_records(self, rng):
        return self.conn.execute("""
            SELECT timestamp, weight, category, remark, raw FROM records
            WHERE timestamp BETWEEN ? AND ?
            ORDER BY timestamp DESC
        """, rng).fetchall()

    def show_records(self):
        rng = self._record_range()
        if rng is None:
            return
        rows = self._fetch_records(rng)
        self.records_tree.delete(*self.records_tree.get_children())
        for ts, w, cat, remark, raw in rows:
            self.records_tree.insert("", tk.END, values=(ts, w, cat, remark, "" if raw is None else raw), tags=(remark,))
        n_pass = sum(1 for r in rows if r[3] == "Pass")
        self.records_summary.set(f"{len(rows)} records      Pass {n_pass}      Fail {len(rows) - n_pass}")

    def export_to_excel(self):
        rng = self._record_range()
        if rng is None:
            return
        data = self._fetch_records(rng)
        if not data:
            messagebox.showinfo("Info", "No data to export")
            return
        n_pass = sum(1 for r in data if r[3] == "Pass")
        df = pd.DataFrame(data, columns=list(RECORD_COLUMNS))
        summary_df = pd.DataFrame([["", "", "Summary", "", ""],
                                   ["", "", "Number of Pass", n_pass, ""],
                                   ["", "", "Number of Fail", len(data) - n_pass, ""]], columns=list(RECORD_COLUMNS))
        df = pd.concat([df, summary_df], ignore_index=True)
        file_path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel files", "*.xlsx")])
        if file_path:
            df.to_excel(file_path, index=False)
            messagebox.showinfo("Success", "Data exported successfully")

    def export_to_pdf(self):
        rng = self._record_range()
        if rng is None:
            return
        from_dt, to_dt = rng
        rows = self._fetch_records(rng)
        if not rows:
            messagebox.showinfo("Info", "No data to export")
            return

        # Summary counts
        total_bottles = len(rows)
        total_pass = sum(1 for r in rows if r[3] == "Pass")
        total_fail = sum(1 for r in rows if r[3] == "Fail")

        out_path = filedialog.asksaveasfilename(defaultextension=".pdf",
                                                filetypes=[("PDF files", "*.pdf")])
        if not out_path:
            return

        try:
            # Imported here so the rest of the app still runs if reportlab is not installed
            from reportlab.lib.pagesizes import A4
            from reportlab.pdfgen import canvas
            from reportlab.lib import colors
            from reportlab.lib.units import mm
            from reportlab.lib.utils import ImageReader

            page_w, page_h = A4
            margin_l, margin_r, margin_b = 15 * mm, 15 * mm, 18 * mm
            header_h = 22 * mm
            row_h = 8.0 * mm
            max_rows_per_page = 25  # Show 25 rows/page

            cols = [
                ("Timestamp", 0.34),
                ("Captured value (g)", 0.20),
                ("Bottle category", 0.26),
                ("Remark", 0.20),
            ]

            table_w = page_w - margin_l - margin_r
            c = canvas.Canvas(out_path, pagesize=A4)

            # Load logos if present
            try:
                coca_reader = ImageReader(os.path.join(PDF_LOGO_DIR, "coca_logo.png"))
            except Exception:
                coca_reader = None
            try:
                bengal_reader = ImageReader(os.path.join(PDF_LOGO_DIR, "bengal_beverages.png"))
            except Exception:
                bengal_reader = None

            def draw_page_header():
                """Draws main page banner/header."""
                c.setFillColor(colors.HexColor(PDF_PRIMARY_COLOR))
                c.rect(0, page_h - header_h, page_w, header_h, fill=1, stroke=0)

                c.setFillColor(colors.white)
                c.setFont("Helvetica-Bold", 14)
                c.drawString(margin_l, page_h - header_h + 12 * mm, "Smart Weighing Scale \u2014 Report")

                c.setFont("Helvetica", 9)
                c.drawString(margin_l, page_h - header_h + 8 * mm, f"From: {from_dt}   To: {to_dt}")
                c.drawString(margin_l, page_h - header_h + 4 * mm,
                             datetime.now().strftime("Generated: %Y-%m-%d %H:%M:%S"))

                if coca_reader:
                    c.drawImage(coca_reader, page_w - margin_r - 35 * mm, page_h - header_h + 5 * mm,
                                width=35 * mm, height=12 * mm, mask='auto')
                if bengal_reader:
                    c.drawImage(bengal_reader, page_w - margin_r - 50 * mm, page_h - header_h + 5 * mm,
                                width=12 * mm, height=12 * mm, mask='auto')

            def draw_table_header(y):
                """Draws table column headers (repeated each page)."""
                c.setFillColor(colors.HexColor(PDF_PRIMARY_COLOR))
                c.rect(margin_l, y - row_h, table_w, row_h, fill=1, stroke=0)

                c.setFillColor(colors.white)
                c.setFont("Helvetica-Bold", 9)
                x = margin_l
                for title, frac in cols:
                    w = table_w * frac
                    c.drawString(x + 2.5 * mm, y - row_h + 2.8 * mm, title)
                    x += w

            def draw_row(y, row, odd):
                """Draws single row with alternating background colors."""
                bg_color = colors.HexColor("#FFF5F5") if odd else colors.white
                c.setFillColor(bg_color)
                c.rect(margin_l, y - row_h, table_w, row_h, fill=1, stroke=0)

                c.setFillColor(colors.black)
                c.setFont("Helvetica", 9)
                x = margin_l
                data = [str(row[0]), f"{row[1]:.4f}", str(row[2]), str(row[3])]
                for (_, frac), idx in zip(cols, range(len(cols))):
                    w = table_w * frac
                    c.drawString(x + 2.5 * mm, y - row_h + 2.8 * mm, data[idx])
                    x += w

            total = len(rows)
            pages = (total + max_rows_per_page - 1) // max_rows_per_page
            idx = 0

            for page_num in range(pages):
                draw_page_header()
                y = page_h - header_h - 10 * mm
                draw_table_header(y)

                y_start = y - 2
                for rnum in range(max_rows_per_page):
                    if idx >= total:
                        break
                    y_row = y_start - rnum * row_h
                    draw_row(y_row, rows[idx], odd=bool(rnum % 2))
                    idx += 1

                # Footer with page number
                c.setFont("Helvetica", 9)
                c.setFillColor(colors.HexColor(PDF_SUBTEXT_COLOR))
                c.drawRightString(page_w - margin_r, margin_b / 2, f"Page {page_num+1}/{pages+1}")
                c.showPage()

            # Summary Page
            draw_page_header()
            c.setFillColor(colors.black)
            c.setFont("Helvetica-Bold", 14)
            top_y = page_h - header_h - 15 * mm
            c.drawString(margin_l, top_y, "Summary")

            box_top = top_y - 5 * mm
            box_h = 35 * mm
            c.setFillColor(colors.HexColor("#F8F9FA"))
            c.rect(margin_l, box_top - box_h, page_w - margin_l - margin_r, box_h, fill=1, stroke=0)

            c.setFillColor(colors.black)
            c.setFont("Helvetica", 11)
            line_y = box_top - 8 * mm
            line_gap = 9 * mm

            c.drawString(margin_l + 5 * mm, line_y, "Total Number of Bottle:")
            c.setFont("Helvetica-Bold", 12)
            c.drawString(margin_l + 80 * mm, line_y, str(total_bottles))

            c.setFont("Helvetica", 11)
            line_y -= line_gap
            c.drawString(margin_l + 5 * mm, line_y, "Number of Pass:")
            c.setFont("Helvetica-Bold", 12)
            c.setFillColor(colors.HexColor("#28A745"))
            c.drawString(margin_l + 80 * mm, line_y, str(total_pass))

            c.setFont("Helvetica", 11)
            c.setFillColor(colors.black)
            line_y -= line_gap
            c.drawString(margin_l + 5 * mm, line_y, "Number of Fail:")
            c.setFont("Helvetica-Bold", 12)
            c.setFillColor(colors.HexColor(PDF_PRIMARY_COLOR))
            c.drawString(margin_l + 80 * mm, line_y, str(total_fail))

            # Summary footer
            c.setFont("Helvetica", 9)
            c.setFillColor(colors.HexColor(PDF_SUBTEXT_COLOR))
            c.drawRightString(page_w - margin_r, margin_b / 2, f"Page {pages+1}/{pages+1}")

            c.showPage()
            c.save()
            messagebox.showinfo("Success", "PDF exported successfully")

        except Exception as e:
            messagebox.showerror("Error", f"Failed to export PDF: {e}")

    # ---------------- Device (WT32) ----------------
    def setup_device_tab(self, page):
        outer, body = self.card(page)
        outer.pack(fill="x", pady=(0, 12))
        self.dev_ip_var = tk.StringVar(value=self.get_device_setting("ip", DEFAULT_DEVICE_IP))
        self.dev_key_var = tk.StringVar(value=self.get_device_setting("api_key", DEFAULT_DEVICE_KEY))
        self.dev_status_var = tk.StringVar(value="Not connected")
        ttk.Label(body, text="IP", style="Muted.TLabel").grid(row=0, column=0, padx=(0, 8))
        ttk.Entry(body, textvariable=self.dev_ip_var, width=16).grid(row=0, column=1)
        ttk.Label(body, text="Key", style="Muted.TLabel").grid(row=0, column=2, padx=(16, 8))
        ttk.Entry(body, textvariable=self.dev_key_var, width=12, show="*").grid(row=0, column=3)
        ttk.Button(body, text="Connect", bootstyle="primary", command=self.refresh_device).grid(row=0, column=4, padx=14)
        self.dev_status_var.trace_add("write", lambda *a: self._update_header())   # status shows in the header
        body.columnconfigure(5, weight=1)
        # Segmented switch between the three device pages
        self.dev_page_var = tk.StringVar(value="Calibration")
        seg = ttk.Frame(body)
        seg.grid(row=0, column=6, sticky="e")
        host = Backdrop(page, self)
        host.pack(fill="both", expand=True)
        self.dev_pages = {}
        for title, builder in (("Calibration", self.setup_calibration_page),
                               ("Network", self.setup_network_page),
                               ("Outputs", self.setup_outputs_page)):
            p = Backdrop(host, self)
            p.place(relx=0, rely=0, relwidth=1, relheight=1)
            builder(p)
            self.dev_pages[title] = p
            ttk.Radiobutton(seg, text=title, value=title, variable=self.dev_page_var, bootstyle="primary-outline-toolbutton",
                            command=self._set_visible).pack(side="left")

    def setup_calibration_page(self, page):
        outer, body = self.card(page, "Default calibration", "corrected = m x raw + c    "
                                "(used when the raw reading is outside every range)")
        outer.pack(fill="x", pady=(0, 12))
        self.cal_m_var, self.cal_c_var = tk.StringVar(), tk.StringVar()
        for i, (lbl, var) in enumerate((("m", self.cal_m_var), ("c", self.cal_c_var))):
            ttk.Label(body, text=lbl, style="Muted.TLabel").grid(row=0, column=i * 2, padx=(0 if i == 0 else 20, 8))
            ttk.Entry(body, textvariable=var, width=14).grid(row=0, column=i * 2 + 1)
        ttk.Button(body, text="Save", bootstyle="primary", command=self.save_calibration).grid(row=0, column=4, padx=(20, 8))
        ttk.Button(body, text="Reset (m=1, c=0)", bootstyle="light-outline",
                   command=self.reset_calibration).grid(row=0, column=5)

        outer, body = self.card(page, "Range calibration", "from <= raw < to    max 10 ranges, no overlaps")
        outer.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.range_tree = ttk.Treeview(body, columns=("#", "From", "To", "m", "c"), show="headings", height=5)
        for col, w in (("#", 40), ("From", 110), ("To", 110), ("m", 120), ("c", 120)):
            self.range_tree.heading(col, text=col)
            self.range_tree.column(col, width=w, anchor="center")
        self.range_tree.grid(row=0, column=0, sticky="nsew")
        self.range_tree.bind("<<TreeviewSelect>>", self.on_range_select)

        side = ttk.Frame(body)
        side.grid(row=0, column=1, sticky="n", padx=(20, 0))
        self.rng_vars = {k: tk.StringVar() for k in ("from", "to", "m", "c")}
        for i, k in enumerate(("from", "to", "m", "c")):
            ttk.Label(side, text=k, style="Muted.TLabel").grid(row=i // 2 * 2, column=i % 2, sticky="w", padx=(0, 8))
            ttk.Entry(side, textvariable=self.rng_vars[k], width=11).grid(row=i // 2 * 2 + 1, column=i % 2,
                                                                          padx=(0, 8), pady=(0, 8), sticky="w")
        ttk.Button(side, text="Add / Update", bootstyle="primary", command=self.save_range).grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(4, 6))
        ttk.Button(side, text="Delete selected", bootstyle="danger-outline", command=self.delete_range).grid(
            row=5, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(side, text="Clear all", bootstyle="light-outline", command=self.clear_ranges).grid(
            row=5, column=1, sticky="ew")
        ttk.Separator(side).grid(row=6, column=0, columnspan=2, sticky="ew", pady=12)
        self.test_raw_var, self.test_result_var = tk.StringVar(), tk.StringVar()
        ttk.Label(side, text="Test a raw value", style="Muted.TLabel").grid(row=7, column=0, columnspan=2, sticky="w")
        ttk.Entry(side, textvariable=self.test_raw_var, width=11).grid(row=8, column=0, padx=(0, 8), sticky="w")
        ttk.Button(side, text="Check", bootstyle="info-outline", command=self.test_raw).grid(row=8, column=1, sticky="ew")
        ttk.Label(side, textvariable=self.test_result_var, style="Muted.TLabel", wraplength=230).grid(
            row=9, column=0, columnspan=2, sticky="w", pady=(6, 0))

    def setup_network_page(self, page):
        page.columnconfigure(0, weight=1)
        page.columnconfigure(1, weight=1)
        page.rowconfigure(0, weight=1)

        outer, body = self.card(page, "Change IP addresses", "Device first, then this PC, then test")
        outer.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        body.columnconfigure(1, weight=1)
        self.wiz_dev_ip, self.wiz_pc_ip = tk.StringVar(), tk.StringVar()
        steps = (("1", "Device IP", self.wiz_dev_ip, "Push & wait", self.wizard_push_device_ip),
                 ("2", "PC IP", self.wiz_pc_ip, "Push", self.wizard_push_pc_ip))
        for r, (n, text, var, btn, cmd) in enumerate(steps):
            tk.Label(body, text=n, bg=self.colors.primary, fg="white", font=(FONT, 10, "bold"), width=2).grid(
                row=r, column=0, padx=(0, 10), pady=6)
            ttk.Label(body, text=text).grid(row=r, column=1, sticky="w")
            ttk.Entry(body, textvariable=var, width=16).grid(row=r, column=2, padx=8)
            ttk.Button(body, text=btn, bootstyle="primary", command=cmd, width=11).grid(row=r, column=3)
        tk.Label(body, text="3", bg=self.colors.primary, fg="white", font=(FONT, 10, "bold"), width=2).grid(
            row=2, column=0, padx=(0, 10), pady=6)
        ttk.Label(body, text="Set this PC's IP, then").grid(row=2, column=1, columnspan=2, sticky="w")
        ttk.Button(body, text="Handshake", bootstyle="success", command=self.wizard_handshake, width=11).grid(row=2, column=3)
        self.wiz_status = tk.StringVar(value="Press 'Connect' first.")
        tk.Label(body, textvariable=self.wiz_status, bg=GLASS_COLORS["inputbg"], fg=GLASS_COLORS["fg"], font=(FONT, 10),
                 justify="left", anchor="nw", wraplength=460, padx=12, pady=10, height=7).grid(
            row=3, column=0, columnspan=4, sticky="nsew", pady=(14, 0))

        outer, body = self.card(page, "All network / server settings",
                                "Network changes restart the device")
        outer.grid(row=0, column=1, sticky="nsew")
        body.columnconfigure(1, weight=1)
        self.cfg_vars, self.cfg_loaded = {}, {}
        for i, (key, label) in enumerate(CONFIG_FIELDS):
            ttk.Label(body, text=label, style="Muted.TLabel").grid(row=i, column=0, sticky="w", pady=3)
            self.cfg_vars[key] = tk.StringVar()
            ttk.Entry(body, textvariable=self.cfg_vars[key]).grid(row=i, column=1, sticky="ew", padx=(12, 0), pady=3)
        btns = ttk.Frame(body)
        btns.grid(row=len(CONFIG_FIELDS), column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(btns, text="Reset to defaults", bootstyle="danger-outline",
                   command=self.reset_device_config).pack(side="right")
        ttk.Button(btns, text="Save settings", bootstyle="primary",
                   command=self.save_device_config).pack(side="right", padx=8)

    def setup_outputs_page(self, page):
        outer, body = self.card(page, "PASS LED, FAIL LED and buzzer",
                                "On time 0 = PASS/FAIL stays on until the next reading.   "
                                "Active low = relay on when the pin is LOW.")
        outer.pack(fill="x")
        for c, h in enumerate(("Output", "Enabled", "Pin (GPIO)", "Active low", "On time (ms)", "")):
            ttk.Label(body, text=h, style="Muted.TLabel", font=(FONT, 10, "bold")).grid(
                row=0, column=c, padx=12, pady=(0, 6), sticky="w")
        self.out_vars, self.out_pin_boxes = {}, []
        for r, (name, label) in enumerate(OUTPUT_NAMES, start=1):
            v = {"enabled": tk.BooleanVar(), "pin": tk.StringVar(), "active_low": tk.BooleanVar(), "ms": tk.StringVar()}
            self.out_vars[name] = v
            ttk.Label(body, text=label, font=(FONT, 10, "bold")).grid(row=r, column=0, sticky="w", padx=12, pady=6)
            ttk.Checkbutton(body, variable=v["enabled"], bootstyle="success-round-toggle").grid(row=r, column=1, padx=12)
            box = ttk.Combobox(body, textvariable=v["pin"], width=6, state="readonly")
            box.grid(row=r, column=2, padx=12, sticky="w")
            self.out_pin_boxes.append(box)
            ttk.Checkbutton(body, variable=v["active_low"], bootstyle="round-toggle").grid(row=r, column=3, padx=12)
            ttk.Entry(body, textvariable=v["ms"], width=10).grid(row=r, column=4, padx=12, sticky="w")
            ttk.Button(body, text="Test", bootstyle="info-outline", command=lambda n=name: self.test_output(n)).grid(
                row=r, column=5, padx=12)
        self.buzzer_mode_var = tk.StringVar()
        ttk.Separator(body).grid(row=4, column=0, columnspan=6, sticky="ew", pady=12)
        ttk.Label(body, text="Buzzer sounds on", font=(FONT, 10, "bold")).grid(row=5, column=0, sticky="w", padx=12)
        ttk.Combobox(body, textvariable=self.buzzer_mode_var, values=list(BUZZER_MODES), width=24,
                     state="readonly").grid(row=5, column=1, columnspan=3, sticky="w", padx=12)
        btns = ttk.Frame(body)
        btns.grid(row=5, column=4, columnspan=2, sticky="e")
        ttk.Button(btns, text="Reset to defaults", bootstyle="danger-outline", command=self.reset_outputs).pack(side="right")
        ttk.Button(btns, text="Save outputs", bootstyle="primary", command=self.save_outputs).pack(side="right", padx=8)
        self.out_status = tk.StringVar()
        ttk.Label(body, textvariable=self.out_status, style="Muted.TLabel").grid(row=6, column=0, columnspan=6,
                                                                                sticky="w", padx=12, pady=(10, 0))

    def refresh_device(self):
        self.save_device_settings()
        cal = self.device_call("/calibration")
        if cal is None:
            self.dev_status_var.set("Not connected")
            return
        self.show_calibration(cal)
        rng = self.device_call("/ranges", quiet_404=True)
        if rng is not None:
            self.show_ranges(rng)
        cfg = self.device_call("/config", quiet_404=True)
        if cfg is not None:
            self.show_config(cfg)
            self.wiz_dev_ip.set(cfg.get("ip", ""))
            self.wiz_pc_ip.set(cfg.get("server_host", ""))
            self.wiz_status.set(f"Device at {cfg.get('ip')} sends weights to {cfg.get('server_url')}")
        out = self.device_call("/outputs", quiet_404=True)
        if out is not None:
            self.show_outputs(out)
            fw = "new firmware"
        else:
            fw = "older firmware"
            if self.last_http_status == 404:
                self.out_status.set("This device runs older firmware without output settings "
                                    "(upload wt32_weight_checker.ino to use this page).")
        self.dev_status_var.set(f"Connected  ({fw})")

    def get_categories(self):
        self.cursor.execute("SELECT name FROM categories")
        return [row[0] for row in self.cursor.fetchall()]

    def refresh_category_tree(self):
        for item in self.cat_tree.get_children():
            self.cat_tree.delete(item)
        self.cursor.execute("SELECT name, lower_limit, upper_limit FROM categories")
        for row in self.cursor.fetchall():
            self.cat_tree.insert("", tk.END, values=row)

    def upload_excel(self):
        file_path = filedialog.askopenfilename(filetypes=[("Excel files", "*.xlsx")])
        if file_path:
            try:
                df = pd.read_excel(file_path)
                expected = ["Category", "Lower Limit", "Upper Limit"]
                if not all(col in df.columns for col in expected):
                    messagebox.showerror("Error", "Missing columns in Excel file")
                    return
                for _, row in df.iterrows():
                    self.cursor.execute('''
                        INSERT OR REPLACE INTO categories (name, lower_limit, upper_limit)
                        VALUES (?, ?, ?)
                    ''', (row['Category'], row['Lower Limit'], row['Upper Limit']))
                self.conn.commit()
                messagebox.showinfo("Success", "Categories updated successfully")
                self.refresh_category_tree()
                self.category_dropdown['values'] = self.get_categories()
            except Exception as e:
                messagebox.showerror("Error", str(e))

    def setup_flask_routes(self):
        SCALE = self

        @self.app.route('/ping', methods=['GET'])
        def ping():
            # Used by the WT32 /handshake API to check it can reach this PC
            return jsonify({"ok": True, "app": "smart-weighing-scale"})

        @self.app.route('/send_weight', methods=['GET'])
        def receive_weight():
            try:
                weight = float(request.args.get('weight'))   # calibrated on the WT32
                raw = request.args.get('raw')
                raw = float(raw) if raw else None
                category = SCALE.category_var.get()
                if not category:
                    return jsonify({"result": "fail", "error": "No category selected"}), 400

                SCALE.cursor.execute("SELECT lower_limit, upper_limit FROM categories WHERE name = ?", (category,))
                limits = SCALE.cursor.fetchone()
                if not limits:
                    return jsonify({"result": "fail", "error": "Category not found"}), 400

                lower_limit, upper_limit = limits
                remark = "Pass" if lower_limit <= weight <= upper_limit else "Fail"

                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                SCALE.cursor.execute('''
                    INSERT INTO records (timestamp, weight, category, remark, raw)
                    VALUES (?, ?, ?, ?, ?)
                ''', (timestamp, weight, category, remark, raw))
                SCALE.conn.commit()
                SCALE.master.after(0, SCALE.display_remote_weight, weight, remark, raw)
                return jsonify({"result": remark.lower()})
            except Exception as ex:
                return jsonify({"result": "fail", "error": str(ex)}), 400

if __name__ == "__main__":
    root = make_window()
    app = SmartWeighingScale(root)
    root.mainloop()