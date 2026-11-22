<div align="center">

# BBPL Weight Balance

**A smart industrial weighing and pass/fail inspection system**

[![Platform: WT32-ETH01](https://img.shields.io/badge/platform-WT32--ETH01-0052CC?logo=espressif&logoColor=white)](https://www.espressif.com/)
[![Framework: Arduino](https://img.shields.io/badge/framework-Arduino-00979D?logo=arduino&logoColor=white)](https://www.arduino.cc/)
[![Server: Flask](https://img.shields.io/badge/server-Flask-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![Python](https://img.shields.io/badge/python-3.8+-3776AB?logo=python&logoColor=white)](https://www.python.org/)

</div>

> An Ethernet-connected WT32-ETH01 reads a calibrated digital scale, sends every result to a Flask dashboard, and controls pass/fail lamps, a buzzer, and relays in real time.

---

## At a glance

| Feature | Details |
|---|---|
| Scale interface | Serial, **9600 baud**, 8N1 |
| Controller | WT32-ETH01 with LAN8720 Ethernet |
| Display | 16x2 I2C LCD |
| Outputs | Separate PASS/FAIL signals and active buzzer |
| Calibration | Linear `corrected = m × raw + c`, with range-specific models |
| Inspection limits | Multiple named samples with lower and upper limits |
| Dashboard | Live verdict, sample selection, history, calibration, and network settings |
| Persistence | WT32 settings survive restarts; Flask samples and points are stored in JSON |

```mermaid
flowchart LR
    SCALE["Digital weighing scale"] -->|"9600 baud serial"| WT32["WT32-ETH01"]
    WT32 -->|"HTTP GET /send_weight"| SERVER["Flask server"]
    SERVER -->|"PASS or FAIL"| WT32
    WT32 --> LCD["I2C LCD"]
    WT32 --> OUT["PASS lamp / FAIL lamp / buzzer"]
    USER["Operator"] -->|"Configure limits & calibration"| DASH["Web dashboard"]
    DASH --> SERVER
```

---

## Recommended setup

For the most complete implementation, use:

- **Firmware:** [`weight_checker_calibrated_fine_tuned/weight_checker_calibrated_fine_tuned.ino`](weight_checker_calibrated_fine_tuned/weight_checker_calibrated_fine_tuned.ino)
- **Server and dashboard:** [`flask_server_app_home.py`](flask_server_app_home.py)

This combination supports range-specific calibration, live sample limits, persistent WT32 network settings, least-squares calibration from certified weights, and a responsive web interface.

<p align="center">
  <img src="Raspberry-Pi-3-B-Pin-out-Diagram-From-Fig-3-out-of-40-pins-26-are-used-as-a-digital.webp" alt="Raspberry Pi GPIO pinout reference" width="720">
</p>

---

## Hardware

### WT32-ETH01 connections

| Component | WT32-ETH01 pin | Notes |
|---|---:|---|
| Scale serial RX | GPIO 5 | Connect to the scale TX |
| Scale serial TX | GPIO 17 | Connect only if bidirectional control is needed |
| LCD SDA | GPIO 15 | I2C data |
| LCD SCL | GPIO 14 | I2C clock |
| PASS output | GPIO 32 | Active-low relay/LED |
| FAIL output | GPIO 33 | Active-low relay/LED |
| Buzzer | GPIO 4 | Active-low |
| Recovery button | GPIO 2 | Hold low during boot to restore network defaults |

The LAN8720 Ethernet pins are fixed for the WT32-ETH01: PHY address `1`, power `16`, MDC `23`, and MDIO `18`.

### Raspberry Pi optional controller

The Raspberry Pi variant reads the scale through its serial port and operates GPIO outputs:

| Function | BCM GPIO |
|---|---:|
| PASS relay | 22 |
| FAIL relay | 27 |
| Buzzer | 17 |

> Confirm relay voltage/current ratings and add appropriate isolation or flyback protection. Never power loads directly from board logic pins.

---

## Getting started

### 1. Configure the Flask server

```bash
cd BBPL_weight_balance_project

python3 -m pip install --upgrade pip
python3 -m pip install flask requests

python3 flask_server_app_home.py
```

Open:

```text
http://localhost:5000
```

The server listens on `0.0.0.0:5000`. From another device, use the host computer's LAN IP.

### 2. Configure the WT32 firmware

Open the fine-tuned `.ino` file in Arduino IDE, then install:

- **Arduino core for ESP32**
- **ArduinoJson**
- **LiquidCrystal I2C**

Use an ESP32 board profile and confirm the WT32-ETH01 is selected by your Arduino ESP32 core. Before uploading, review these values near the top of the sketch:

```cpp
const char* CAL_API_KEY = "change-me";

const IPAddress DEF_IP(192, 168, 0, 50);
const IPAddress DEF_MASK(255, 255, 255, 0);
const IPAddress DEF_GW(192, 168, 0, 1);
const IPAddress DEF_DNS(192, 168, 0, 1);
const char* DEF_SERVER_HOST = "192.168.0.142";
const uint16_t DEF_SERVER_PORT = 5000;
const char* DEF_SERVER_PATH = "/send_weight";
```

Set all addresses to match the actual network. The Flask dashboard can update the WT32 network configuration after the device is reachable.

The WT32 and Flask API key must match. Change the default key on both sides before deployment.

### 3. Run an inspection

1. Start `flask_server_app_home.py`.
2. Power and connect the WT32.
3. Create or select a sample in the dashboard.
4. Set the lower and upper acceptable limits.
5. Send a weight from the scale.

The WT32 applies calibration, sends the corrected and raw values to the server, and returns `pass` or `fail`. The dashboard updates the verdict and recent history.

---

## Calibration

The firmware uses:

```text
corrected weight = m × raw weight + c
```

Calibration can be:

- A **default linear calibration**.
- A **range-specific calibration** for a raw-weight interval.
- A least-squares fit generated from one or more certified standard weights.

Use **certified weights** and repeatable placement for reliable results:

1. Place a standard weight on the scale and allow it to settle.
2. Add its certified value in the dashboard calibration panel.
3. Repeat with standards across the required range.
4. Apply the fitted `m` and `c` values.

The Flask dashboard exposes calibration and network controls through the WT32's local API on port `80`.

---

## Dashboard capabilities

- Real-time PASS / FAIL verdict
- Active sample and acceptable limits
- Raw and corrected weight display
- Add, edit, select, and delete named samples
- Measurement history
- WT32 connection status
- Range-specific calibration management
- Least-squares calibration fit
- WT32 IP, subnet, gateway, DNS, server host, port, and path configuration
- Network configuration reset

---

## Serial-only tools

These scripts are useful for testing or data capture without the Flask/WT32 workflow.

| Script | Purpose |
|---|---|
| [`serial_reader.py`](serial_reader.py) | Cross-platform continuous reader with optional CSV logging |
| [`laptop_serial_reader.py`](laptop_serial_reader.py) | Interactive laptop reader with port selection |
| [`code.py`](code.py) | Raspberry Pi serial listener with GPIO pass/fail indicators |

Install PySerial:

```bash
python3 -m pip install pyserial
```

List ports:

```bash
python3 serial_reader.py --list
```

Read and log a Windows serial port:

```bash
python3 serial_reader.py --port COM5 --csv measurements.csv
```

Read and log a Linux serial port:

```bash
python3 serial_reader.py --port /dev/ttyUSB0 --csv measurements.csv
```

---

## Other firmware and server variants

| File | Intended use |
|---|---|
| [`flask_server_app.py`](flask_server_app.py) | Basic sample limits and linear calibration server |
| [`flask_server_app_home.py`](flask_server_app_home.py) | Fine-tuned WT32 setup with range calibration and persistent network controls |
| [`server.py`](server.py) | Bottle/class-based calibration with factor fitting |
| [`weight_checker_calibrated_modular.ino`](weight_checker_calibrated_modular.ino) | Modular WT32 implementation |
| [`weight_checker_calibrated_fine_tuned/weight_checker_calibrated_fine_tuned.ino`](weight_checker_calibrated_fine_tuned/weight_checker_calibrated_fine_tuned.ino) | Recommended fine-tuned implementation |
| [`Wt32_balance_with_cal/Wt32_balance_with_cal.ino`](Wt32_balance_with_cal/Wt32_balance_with_cal.ino) | Bottle/class calibration variant |
| [`wt32_bottle_weight/wt32_bottle_weight.ino`](wt32_bottle_weight/wt32_bottle_weight.ino) | Bottle-weight firmware variant |

Check IP addresses, API keys, pin assignments, and calibration limits in both the selected firmware and server before mixing variants.

---

## Key HTTP endpoints

### Flask server

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/send_weight?weight=<value>&raw=<value>` | Submit a corrected weight and receive PASS/FAIL |
| `GET` | `/api/state` | Read dashboard state and recent measurements |
| `POST` | `/api/samples` | Add or update sample limits |
| `POST` | `/api/active` | Select the active sample |
| `POST` | `/api/points` | Add a certified calibration point |

### WT32 local API

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/calibration` | Read the active calibration |
| `POST` | `/calibrate` | Set calibration values |
| `POST` | `/calibration/reset` | Reset calibration |
| `GET` | `/ranges` | Read calibration ranges |
| `POST` | `/ranges` | Replace calibration ranges |
| `GET` | `/config` | Read network and server settings |
| `POST` | `/config` | Update network and server settings |

Write endpoints require the `X-API-Key` header to match `CAL_API_KEY`.

---

## Persistent data

| File | Description |
|---|---|
| [`weight_db.json`](weight_db.json) | Flask samples, active sample, and calibration points |
| [`measurements.csv`](measurements.csv) | Weight checks logged by the server |
| [`measurements.csv`](measurements.csv) | Timestamped measurement log from the Flask variants |

The WT32 also stores calibration and network configuration in ESP32 **Preferences** (flash storage).

---

## Project structure

```text
.
├── flask_server_app_home.py                 # Recommended Flask server + dashboard
├── flask_server_app.py                      # Basic Flask server variant
├── server.py                                # Bottle/class calibration variant
├── code.py                                  # Raspberry Pi serial + GPIO controller
├── serial_reader.py                         # Desktop serial reader
├── laptop_serial_reader.py                  # Interactive desktop serial reader
├── weight_db.json                           # Flask sample and calibration state
├── measurements.csv                         # Server measurement log
├── Wt32_balance_with_cal/                   # WT32 class-calibration firmware
├── weight_checker_calibrated/               # Early WT32 calibration firmware
├── weight_checker_calibrated_fine_tuned/    # Recommended WT32 firmware
├── weight_checker_calibrated_home/          # WT32 home-network variant
├── wt32_bottle_weight/                      # Bottle-weight WT32 firmware
└── Raspberry-Pi-3-B-Pin-out-Diagram-...webp
```

---

## Troubleshooting

| Symptom | Check |
|---|---|
| WT32 cannot join Ethernet | Cable, PHY power, static IP, subnet, gateway, and DNS |
| Scale data is not received | Scale baud, scale TX to WT32 RX, GPIO 5 wiring, and 8N1 settings |
| LCD is blank | I2C address, SDA/SCL pins, and 5 V/3.3 V compatibility |
| PASS/FAIL is reversed | Output wiring and active-low relay configuration |
| Flask cannot reach WT32 | WT32 IP, firewall, Ethernet subnet, and Flask host/port |
| Calibration API is rejected | Match `CAL_API_KEY` and `X-API-Key` |
| Measurements are not saved | Directory write permission and `measurements.csv` |
| Dashboard opens but no verdict arrives | WT32 server host, port, and `/send_weight` path |

---

## Safety and deployment

- Use the system only as a process aid unless it has been formally verified and calibrated for its intended use.
- Secure physical and network access to the WT32 and Flask server.
- Replace the default API key and do not expose the dashboard publicly without authentication.
- Use a grounded, protected enclosure for mains-powered relays and indicators.
- Recalibrate after load-cell, scale, or firmware changes.

---

<div align="center">

Built for reliable weight inspection, calibration, and traceable measurements.

</div>
