#!/usr/bin/env python3
"""
Laptop serial reader - mirrors the serial settings used in the Raspberry Pi code.py

Serial settings (same as Pi):
    Baud rate : 9600
    Data bits : 8
    Parity    : None
    Stop bits : 1
    Flow ctrl : None
    Timeout   : 1 s (readline)
    Data      : one ASCII line per reading, parsed as float

Usage:
    pip install pyserial
    python laptop_serial_reader.py                 # auto-pick port (or ask if several)
    python laptop_serial_reader.py --list          # list available ports
    python laptop_serial_reader.py --port COM6     # Windows
    python laptop_serial_reader.py --port /dev/ttyUSB0 --log weights.csv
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
# Serial configuration (copied from code.py)
# ---------------------
BAUDRATE = 9600
BYTESIZE = serial.EIGHTBITS
PARITY = serial.PARITY_NONE
STOPBITS = serial.STOPBITS_ONE
SERIAL_TIMEOUT = 1      # seconds
RETRY_DELAY = 10        # seconds between reconnect attempts


def list_available_ports():
    ports = list(list_ports.comports())
    if not ports:
        print("No serial ports found.")
    for p in ports:
        print(f"  {p.device:<15} {p.description}")
    return ports


def choose_port(requested):
    """Return the port to use: requested one, the only one found, or ask the user."""
    if requested:
        return requested
    ports = list(list_ports.comports())
    if not ports:
        return None
    if len(ports) == 1:
        return ports[0].device
    print("Multiple serial ports found:")
    for i, p in enumerate(ports):
        print(f"  [{i}] {p.device:<15} {p.description}")
    while True:
        choice = input("Select port number: ").strip()
        if choice.isdigit() and int(choice) < len(ports):
            return ports[int(choice)].device


def open_serial(port, baud):
    """Keep trying until the port opens."""
    while True:
        try:
            ser = serial.Serial(
                port,
                baud,
                bytesize=BYTESIZE,
                parity=PARITY,
                stopbits=STOPBITS,
                timeout=SERIAL_TIMEOUT,
            )
            ser.reset_input_buffer()
            print(f"[+] Connected to {port} at {baud} bps "
                  f"(8N1, timeout {SERIAL_TIMEOUT}s).")
            return ser
        except (SerialException, OSError) as e:
            print(f"[!] Cannot open {port}: {e}. Retrying in {RETRY_DELAY}s...")
            time.sleep(RETRY_DELAY)


def main():
    ap = argparse.ArgumentParser(description="Read weight values from serial.")
    ap.add_argument("--port", help="e.g. COM6 or /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=BAUDRATE)
    ap.add_argument("--list", action="store_true", help="list serial ports and exit")
    ap.add_argument("--log", help="optional CSV file to append readings to")
    args = ap.parse_args()

    if args.list:
        list_available_ports()
        return

    port = choose_port(args.port)
    if not port:
        print("[!] No serial port found. Plug in the adapter or use --port.")
        sys.exit(1)

    log_file = None
    writer = None
    if args.log:
        log_file = open(args.log, "a", newline="")
        writer = csv.writer(log_file)
        if log_file.tell() == 0:
            writer.writerow(["timestamp", "raw", "weight"])

    ser = open_serial(port, args.baud)
    count = 0
    print("[i] Waiting for data... (Ctrl+C to stop)\n")

    try:
        while True:
            try:
                line_raw = ser.readline()
            except (SerialException, OSError) as e:
                print(f"[!] Serial read failed: {e}. Reconnecting...")
                try:
                    ser.close()
                except Exception:
                    pass
                ser = open_serial(port, args.baud)
                continue

            if not line_raw:
                continue

            line = line_raw.decode(errors="ignore").strip().replace("\x00", "")
            if not line:
                continue

            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{ts}] raw={line_raw!r}  cleaned={line!r}", end="  ")

            try:
                weight = float(line)
            except ValueError:
                print("-> invalid float, ignored")
                continue

            count += 1
            print(f"-> weight = {weight:.2f}  (#{count})")

            if writer:
                writer.writerow([ts, line, f"{weight:.2f}"])
                log_file.flush()

    except KeyboardInterrupt:
        print("\n[+] Stopped by user.")
    finally:
        try:
            ser.close()
        except Exception:
            pass
        if log_file:
            log_file.close()


if __name__ == "__main__":
    main()
