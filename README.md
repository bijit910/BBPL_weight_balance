# BBPL Weight Balance

This project is a smart weighing and bottle inspection system using a WT32-ETH01 board and a Windows desktop application.

## What It Does

- Measures bottle weight
- Applies WT32 calibration
- Checks weight against bottle category limits
- Displays PASS or FAIL
- Controls PASS, FAIL, and buzzer outputs
- Stores records in SQLite
- Imports bottle categories from Excel
- Exports records to Excel and PDF
- Configures WT32 network, calibration, and outputs

## Project Files

| File / Folder | Description |
|---|---|
| `Server/Server.py` | Desktop dashboard, Flask API, SQLite database, and reports |
| `Server/run_smart_weighing_scale.bat` | Windows application launcher |
| `Server/license_prompt.py` | License key prompt |
| `Server/assets/` | Application and PDF images |
| `Server/scale.db` | SQLite database |
| `wt32_weight_checker_final/wt32_weight_checker_final.ino` | WT32-ETH01 firmware |
| `serial_reader.py` | Serial scale reader |
| `Original_RaspberryPI_code.py` | Raspberry Pi serial and GPIO controller |
| `Smart_Weighing_Scale_User_Guide.pdf` | User guide |

## How It Works

```text
Scale -> WT32-ETH01 -> Flask/Desktop Application -> PASS or FAIL
```

The WT32 sends the calibrated weight and raw weight to the desktop application. The application compares the calibrated weight with the selected bottle category limits and stores the result.

## Requirements

- WT32-ETH01
- Digital weighing scale
- Windows PC
- Python 3
- Arduino IDE or Arduino CLI

## Start the Desktop Application

```bat
cd Server
run_smart_weighing_scale.bat
```

The application runs the dashboard and Flask server on port `5000`.

> The launcher currently expects `v8.py`, but the present desktop source file is `Server/Server.py`. The launcher must be updated or `Server.py` renamed/copied to `v8.py` before it can start.

## Python Packages

- Flask
- pandas
- openpyxl
- Pillow
- ttkbootstrap
- reportlab

## Arduino Libraries

- ArduinoJson
- LiquidCrystal I2C

## Weight API

The WT32 sends readings to:

```text
GET /send_weight?weight=<calibrated_weight>&raw=<raw_weight>
```

## Safety

Use the system only after proper calibration and testing. Secure the local network and change the default firmware API key before deployment.
