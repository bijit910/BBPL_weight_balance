# BBPL Weight Balance

Smart weighing and bottle inspection system for a WT32-ETH01 board connected to a digital scale.

The system provides:

- bottle categories with inclusive lower and upper weight limits;
- a Windows desktop dashboard for checks, records, and configuration;
- calibrated PASS/FAIL output handling;
- SQLite storage and Excel/PDF reports;
- range-based WT32 calibration;
- Ethernet configuration and output testing for the WT32-ETH01.

```mermaid
flowchart LR
    SCALE[Digital scale] -->|9600 baud, 8N1| WT32[WT32-ETH01]
    WT32 -->|corrected and raw weight| PC[Windows desktop app]
    PC -->|Pass or Fail| WT32
    WT32 --> LCD[16x2 I2C LCD]
    WT32 --> OUTPUTS[PASS / FAIL / buzzer]
    PC --> DB[(SQLite scale.db)]
```

## Repository layout

| Path | Purpose |
|---|---|
| [`Server/Server.py`](Server/Server.py) | Windows desktop application, Flask weight API, SQLite database, dashboard, and reports |
| [`Server/run_smart_weighing_scale.bat`](Server/run_smart_weighing_scale.bat) | Windows launcher and one-time dependency setup |
| [`Server/license_prompt.py`](Server/license_prompt.py) | License-key prompt used by the desktop app |
| [`Server/assets/`](Server/assets/) | Application and PDF report logos |
| [`Server/scale.db`](Server/scale.db) | Bundled SQLite database copy; do not overwrite a client's database |
| [`wt32_weight_checker_final/wt32_weight_checker_final.ino`](wt32_weight_checker_final/wt32_weight_checker_final.ino) | WT32-ETH01 firmware |
| [`serial_reader.py`](serial_reader.py) | Cross-platform scale serial monitor and optional CSV logger |
| [`Original_RaspberryPI_code.py`](Original_RaspberryPI_code.py) | Legacy Raspberry Pi serial/API/GPIO controller |
| [`Server/UPDATE_INSTRUCTIONS.txt`](Server/UPDATE_INSTRUCTIONS.txt) | Client application update notes |
| [`Smart_Weighing_Scale_User_Guide.pdf`](Smart_Weighing_Scale_User_Guide.pdf) | End-user guide |

The `.ino` file must remain in a directory with the same name:

```text
wt32_weight_checker_final/
  wt32_weight_checker_final.ino
```

## Windows desktop application

### Requirements

- Windows 10 or 11
- Python 3 with Tkinter support
- Internet access for first-time package installation
- Administrator access only for adding the Windows Firewall rule

The launcher creates `.venv` in `Server/`, then installs:

- Flask
- pandas
- openpyxl
- Pillow
- ttkbootstrap
- reportlab

### Start the application

Keep the repository's `Server` folder at the deployment folder level expected by the scripts.

```bat
cd Server
run_smart_weighing_scale.bat
```

To repeat first-time setup or add missing packages:

```bat
run_smart_weighing_scale.bat /setup
```

> **Current workspace note:** [`Server/run_smart_weighing_scale.bat`](Server/run_smart_weighing_scale.bat) expects a file named `v8.py`, while the source currently present is [`Server/Server.py`](Server/Server.py). Rename or copy `Server.py` to `v8.py`, or update the `.bat` file, before using the launcher. The bat file also defines a Windows deployment folder and database path that must match the installation.

The application starts:

- a Tkinter desktop dashboard;
- a Flask server on `0.0.0.0:5000`.

The desktop app should remain running while the WT32 posts readings.

> The current scripts contain Windows-specific database and license paths. Review `DB_PATH`, `DB_DIR`, `APP_FOLDER`, and license paths before deploying on a new machine.

### Application features

- **Dashboard:** live corrected weight, raw weight, selected bottle category, PASS/FAIL state, and today's totals.
- **Bottle categories:** view categories or import `Category`, `Lower Limit`, and `Upper Limit` columns from Excel.
- **Records:** filter by date and time, view readings, and export to Excel or PDF.
- **Device - Calibration:** set default calibration and range calibration.
- **Device - Network:** change the WT32 IP and server settings, or run a handshake test.
- **Device - Outputs:** configure PASS, FAIL, and buzzer pins, active-low behavior, timing, and buzzer mode.

A reading passes only when:

```text
lower_limit <= corrected_weight <= upper_limit
```

## WT32-ETH01 firmware

The firmware reads scale values through UART2, applies a linear calibration, sends the corrected and raw values to the PC, and controls local outputs.

### Arduino setup

Use Arduino IDE or Arduino CLI with ESP32 board support for the WT32-ETH01.

Install these Arduino libraries:

- **ArduinoJson** version 7
- **LiquidCrystal I2C**

Open:

```text
wt32_weight_checker_final/wt32_weight_checker_final.ino
```

Compile for an ESP32 board profile compatible with Ethernet and then upload the sketch.

### Default firmware settings

| Setting | Default |
|---|---|
| Board IP | `192.168.0.50` |
| Subnet | `255.255.255.0` |
| Gateway | `192.168.0.1` |
| DNS | `192.168.0.1` |
| PC/server host | `192.168.0.142` |
| Server port | `5000` |
| Server path | `/send_weight` |
| API key | `change-me` |
| Scale baud | `9600`, 8 data bits, no parity, 1 stop bit |

Change `DEF_IP`, `DEF_MASK`, `DEF_GW`, `DEF_DNS`, `DEF_SERVER_HOST`, `DEF_SERVER_PORT`, `DEF_SERVER_PATH`, and `CAL_API_KEY` in the `.ino` before deployment.

### Wiring

| Function | WT32-ETH01 pin |
|---|---:|
| Scale TX to board RX | GPIO 5 |
| Board TX to scale RX (optional) | GPIO 17 |
| LCD SDA | GPIO 15 |
| LCD SCL | GPIO 14 |
| PASS output | GPIO 32 |
| FAIL output | GPIO 33 |
| Buzzer | GPIO 4 |
| Recovery button | GPIO 2 |

The WT32-ETH01 LAN8720 pins are fixed in firmware: PHY address `1`, power `16`, MDC `23`, MDIO `18`.

The LCD is detected at I2C address `0x27` or `0x3F`. PASS, FAIL, and buzzer outputs are active-low by default.

Hold GPIO 2 low while applying power to clear saved network/server settings and restore firmware defaults.

## Calibration

The firmware calculates:

```text
corrected weight = m * raw weight + c
```

Range calibration uses the raw reading:

```text
from <= raw < to
```

The highest range includes its upper boundary. A raw reading outside all ranges uses the default `m` and `c`. Up to ten non-overlapping ranges are supported.

Use certified weights and repeatable bottle placement. Calibration values are saved in ESP32 Preferences/NVS.

In the desktop app, open **Device** and use:

- **Calibration** to set or reset `m` and `c`, add range entries, and test raw values;
- **Network** to update board and server settings;
- **Outputs** to configure and test PASS, FAIL, and buzzer behavior.

## WT32 HTTP API

Write endpoints require:

```text
X-API-Key: <CAL_API_KEY>
```

The desktop app connects to the board at `http://<board-ip>`.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/calibration` | Read default `m` and `c` |
| `POST` | `/calibrate` | Set default calibration |
| `POST` | `/calibration/reset` | Reset default calibration |
| `GET/POST` | `/ranges` | Read or replace all ranges |
| `POST` | `/range` | Add or update a range |
| `POST` | `/range/delete` | Delete a range |
| `POST` | `/ranges/clear` | Clear all ranges |
| `GET/POST` | `/config` | Read or update network/server settings |
| `POST` | `/config/reset` | Restore firmware defaults |
| `GET/POST` | `/outputs` | Read or update PASS/FAIL/buzzer settings |
| `POST` | `/outputs/test` | Test one output |
| `POST` | `/outputs/reset` | Restore output defaults |
| `GET` | `/handshake` | Ask the board to reach the Flask `/ping` endpoint |

PC API:

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/send_weight?weight=<corrected>&raw=<raw>` | Submit a reading and receive PASS/FAIL |
| `GET` | `/ping` | Check that the Flask server is reachable |

Example:

```text
http://192.168.0.142:5000/send_weight?weight=245.20&raw=245.35
```

The server returns a JSON result such as:

```json
{"result": "pass"}
```

or:

```json
{"result": "fail"}
```

## Desktop serial monitor

The cross-platform monitor prints scale lines and can append numeric readings to CSV.

```bash
python3 serial_reader.py --list
python3 serial_reader.py --port /dev/ttyUSB0
python3 serial_reader.py --port COM5 --csv weights.csv
```

Default serial settings are `9600` baud and `8N1`. With no `--port`, the script attempts to auto-detect a USB serial device.

On Windows, install the serial package and run it with the local Python:

```bat
py -3 -m pip install pyserial
py -3 serial_reader.py --port COM5
```

## Raspberry Pi controller

[`Original_RaspberryPI_code.py`](Original_RaspberryPI_code.py) is an alternative scale reader with active-low BCM GPIO outputs. It listens on `/dev/ttyUSB0`, `/dev/ttyAMA0`, or `/dev/ttyS0`, then calls the Flask `/send_weight` API.

Before running it, change `API_BASE` if needed and install the Raspberry Pi packages:

```bash
python3 -m pip install pyserial requests RPi.GPIO
python3 Original_RaspberryPI_code.py
```

Default configuration:

```text
API:          http://169.254.120.142:5000/send_weight
PASS relay:   BCM 22
FAIL relay:   BCM 27
Buzzer:       BCM 17
Serial:       9600 baud
```

This script is an alternative controller, not a separate part of the normal WT32 firmware workflow.

## Database and reports

The desktop app stores records and bottle categories in SQLite. The database connection creates these tables when needed:

- `records`
- `categories`
- `license_keys`
- `current_license_key`
- `device_settings`

Each record includes timestamp, calibrated weight, bottle category, PASS/FAIL remark, and raw weight when supplied.

Excel export requires `pandas` and `openpyxl`; PDF export requires `reportlab`. The PDF report uses logos from `Server/assets/` when available.

Do not copy or replace a client's `scale.db` during application updates. Back up the deployed database and application folder before changing software.

## Troubleshooting

| Symptom | Check |
|---|---|
| WT32 does not connect | Ethernet cable, board power, LAN8720 PHY pins, board IP, gateway, and subnet |
| Board cannot reach PC | Server host IP, Flask port `5000`, `/send_weight` path, and Windows Firewall |
| Scale data is missing | Scale baud and TX-to-RX wiring; board GPIO 5 as RX |
| LCD is blank | SDA/SCL wiring, 3.3 V or level compatibility, and I2C address `0x27` or `0x3F` |
| PASS/FAIL output is reversed | Active-low setting and relay module wiring |
| Device API write is rejected | `CAL_API_KEY` must match on the PC and board; write the key in the `X-API-Key` header |
| Desktop app will not open | Python/Tkinter installation and the `.venv` setup |
| Database or export fails | Windows write permissions and required packages |
| Range does not apply | Raw boundaries, overlap, and range values; test the raw reading in the app |

## Safety and deployment

- Use this system only as a validated process aid for its intended application.
- Change the default firmware API key before deployment.
- Protect the Flask API and WT32 configuration endpoint on a controlled local network.
- Use properly isolated mains-rated relays, fuses, enclosures, and flyback protection.
- Recalibrate after changing the load cell, scale, firmware, mounting, or mechanical setup.
- Back up `scale.db` and application files before updates.
