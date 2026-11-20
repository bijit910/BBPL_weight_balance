#!/usr/bin/env python3
"""
Continuous serial reader for a laptop (Windows / Linux / macOS).

Uses the same serial settings as the Raspberry Pi script (code.py):
    9600 baud, 8 data bits, no parity, 1 stop bit, 1 s read timeout.

Every line that arrives is printed immediately with a timestamp - no
buzzer/LED/API triggering. Optionally logs to CSV.

Install:  pip install pyserial
Examples:
    python serial_reader.py                 # auto-detect port
    python serial_reader.py --list          # show available ports
    python serial_reader.py -p COM5         # Windows
    python serial_reader.py -p /dev/ttyUSB0 --csv weights.csv
"""
import argparse
import csv
import sys
import time
from datetime import datetime

import serial
from serial import SerialException
from serial.tools import list_ports

# ---------------------
# Serial configuration (extracted from code.py)
# ---------------------
BAUDRATE = 9600
BYTESIZE = serial.EIGHTBITS      # pyserial default, used by code.py
PARITY = serial.PARITY_NONE      # pyserial default, used by code.py
STOPBITS = serial.STOPBITS_ONE   # pyserial default, used by code.py
SERIAL_TIMEOUT = 1               # seconds
RETRY_DELAY = 5                  # seconds between reconnect attempts


def list_available_ports():
    ports = list(list_ports.comports())
    if not ports:
        print("No serial ports found.")
    for p in ports:
        print(f"{p.device:<15} {p.description}")
    return ports


def auto_detect_port():
    """Pick the first USB-serial style port, else the first port found."""
    ports = list(list_ports.comports())
    if not ports:
        return None
    for p in ports:
        text = f"{p.device} {p.description}".lower()
        if any(k in text for k in ("usb", "ch340", "cp210", "ftdi", "serial")):
            return p.device
    return ports[0].device


def open_serial(port, baud):
    """Keep trying until the port opens."""
    while True:
        target = port or auto_detect_port()
        if target is None:
            print(f"[!] No serial port found. Retrying in {RETRY_DELAY}s...")
            time.sleep(RETRY_DELAY)
            continue
        try:
            ser = serial.Serial(
                target,
                baudrate=baud,
                bytesize=BYTESIZE,
                parity=PARITY,
                stopbits=STOPBITS,
                timeout=SERIAL_TIMEOUT,
            )
            ser.reset_input_buffer()
            print(f"[+] Connected to {target} @ {baud} bps "
                  f"(8N1, timeout={SERIAL_TIMEOUT}s)")
            return ser
        except (SerialException, OSError) as e:
            print(f"[!] Cannot open {target}: {e}. Retrying in {RETRY_DELAY}s...")
            time.sleep(RETRY_DELAY)


def main():
    ap = argparse.ArgumentParser(description="Continuous serial reader")
    ap.add_argument("-p", "--port", help="Port name, e.g. COM5 or /dev/ttyUSB0")
    ap.add_argument("-b", "--baud", type=int, default=BAUDRATE)
    ap.add_argument("--csv", help="Also append readings to this CSV file")
    ap.add_argument("--list", action="store_true", help="List ports and exit")
    args = ap.parse_args()

    if args.list:
        list_available_ports()
        return

    csv_file = writer = None
    if args.csv:
        csv_file = open(args.csv, "a", newline="")
        writer = csv.writer(csv_file)
        if csv_file.tell() == 0:
            writer.writerow(["timestamp", "raw", "value"])

    ser = open_serial(args.port, args.baud)
    count = 0
    print("[i] Streaming... press Ctrl+C to stop.\n")

    try:
        while True:
            try:
                raw = ser.readline()
            except (SerialException, OSError) as e:
                print(f"[!] Serial read failed: {e}. Reconnecting...")
                try:
                    ser.close()
                except Exception:
                    pass
                ser = open_serial(args.port, args.baud)
                continue

            if not raw:
                continue  # timeout, nothing received - keep listening

            text = raw.decode(errors="ignore").replace("\x00", "").strip()
            if not text:
                continue

            ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            try:
                value = float(text)
                count += 1
                print(f"[{ts}] #{count:<6} {value:10.2f}")
            except ValueError:
                value = ""
                print(f"[{ts}] (non-numeric) {text!r}")

            if writer:
                writer.writerow([datetime.now().isoformat(), text, value])
                csv_file.flush()

    except KeyboardInterrupt:
        print(f"\n[+] Stopped. {count} numeric readings received.")
    finally:
        try:
            ser.close()
        except Exception:
            pass
        if csv_file:
            csv_file.close()


if __name__ == "__main__":
    sys.exit(main())
