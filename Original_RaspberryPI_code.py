#!/usr/bin/env python3
"""
Auto-detecting serial listener for Raspberry Pi UART.
Tries /dev/serial0, /dev/ttyAMA0, /dev/ttyS0, /dev/ttyUSB0 in that order.
"""
import os
import time
import sys
import serial
from serial import SerialException
import requests
import RPi.GPIO as GPIO

# ---------------------
# Configuration
# ---------------------
CANDIDATE_PORTS = [
    '/dev/ttyUSB0',   # preferred (symlink to ttyS0 or ttyAMA0)
    '/dev/ttyAMA0',   # PL011 UART (preferred for stability)
    '/dev/ttyS0',     # mini-UART (might be CPU-freq dependent)
    '/dev/ttyUSB0',   # fallback to USB-serial
]
BAUDRATE = 9600
SERIAL_TIMEOUT = 1            # seconds for readline timeout
RETRY_DELAY = 10              # seconds between serial open attempts
API_BASE = "http://169.254.120.142:5000/send_weight"  # adjust if needed

# Pins (BCM)
PASS_RELAY_PIN = 22  # OK LED (active-low relay)
FAIL_RELAY_PIN = 27  # REJECT LED (active-low relay)
BUZZER_PIN = 17      # Buzzer (active-low)

# Timings
BUZZER_BEEP_SEC = 2
LED_ON_SEC = 3

# ---------------------
# GPIO Setup
# ---------------------
GPIO.setwarnings(False)
GPIO.setmode(GPIO.BCM)
GPIO.setup(PASS_RELAY_PIN, GPIO.OUT)
GPIO.setup(FAIL_RELAY_PIN, GPIO.OUT)
GPIO.setup(BUZZER_PIN, GPIO.OUT)

GPIO.output(PASS_RELAY_PIN, GPIO.HIGH)
GPIO.output(FAIL_RELAY_PIN, GPIO.HIGH)
GPIO.output(BUZZER_PIN, GPIO.HIGH)

def find_serial_port(candidates=CANDIDATE_PORTS):
    """Return the first candidate that exists (string) or None."""
    for p in candidates:
        if os.path.exists(p):
            return p
    return None

def connect_serial_auto(candidates=CANDIDATE_PORTS, baud=BAUDRATE, timeout=SERIAL_TIMEOUT, retry_delay=RETRY_DELAY):
    """
    Try to open serial port from candidates in order.
    If none exist, retry every retry_delay seconds until one appears and opens.
    Returns an opened serial.Serial object and the path used.
    """
    while True:
        for p in candidates:
            if not os.path.exists(p):
                # skip non-existing device nodes
                continue
            try:
                ser = serial.Serial(p, baud, timeout=timeout)
                ser.reset_input_buffer()
                print(f"[+] Connected to {p} at {baud} bps.")
                return ser, p
            except (SerialException, OSError) as e:
                print(f"[!] Found {p} but cannot open: {e}")
                # try next candidate
        print(f"[!] No usable serial device among {candidates}. Retrying in {retry_delay} seconds...")
        time.sleep(retry_delay)

def send_to_api(weight):
    url = f"{API_BASE}?weight={weight:.2f}"
    print(f"[>] Sending to API: {url}")
    try:
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError:
            print("[!] API returned non-JSON response")
            return None
    except requests.RequestException as e:
        print("[!] API request failed:", e)
        return None

def do_pass_sequence():
    GPIO.output(PASS_RELAY_PIN, GPIO.LOW)
    GPIO.output(FAIL_RELAY_PIN, GPIO.HIGH)
    print("Status: ✅ PASS")
    time.sleep(LED_ON_SEC)
    GPIO.output(PASS_RELAY_PIN, GPIO.HIGH)

def do_fail_sequence():
    GPIO.output(PASS_RELAY_PIN, GPIO.HIGH)
    GPIO.output(FAIL_RELAY_PIN, GPIO.LOW)
    print("Status: ❌ FAIL")
    time.sleep(LED_ON_SEC)
    GPIO.output(FAIL_RELAY_PIN, GPIO.HIGH)

def beep_buzzer(duration=BUZZER_BEEP_SEC):
    GPIO.output(BUZZER_PIN, GPIO.LOW)
    time.sleep(duration)
    GPIO.output(BUZZER_PIN, GPIO.HIGH)

if __name__ == "__main__":
    ser = None
    used_port = None
    try:
        ser, used_port = connect_serial_auto()
        print(f"[i] Using serial device: {used_port}")
        while True:
            try:
                line_raw = ser.readline()
            except (SerialException, OSError) as e:
                print(f"[!] Serial read failed: {e}. Attempting reconnect...")
                try:
                    ser.close()
                except Exception:
                    pass
                ser, used_port = connect_serial_auto()
                print(f"[i] Reconnected, now using: {used_port}")
                continue

            if not line_raw:
                continue

            try:
                line = line_raw.decode(errors='ignore').strip().replace('\x00', '')
            except Exception:
                line = str(line_raw).strip()

            if not line:
                continue

            beep_buzzer()
            print(f"Received raw: {line_raw!r}")
            print(f"Received cleaned: {line!r}")

            try:
                weight = float(line)
                print(f"Parsed weight: {weight:.2f}")
            except ValueError:
                print("[!] Invalid float data; ignoring.")
                continue

            data = send_to_api(weight)
            if data is None:
                print("[!] No valid response from API.")
            else:
                result = data.get("result")
                if isinstance(result, str) and result.lower() == "pass":
                    do_pass_sequence()
                else:
                    do_fail_sequence()

            time.sleep(0.5)

    except KeyboardInterrupt:
        print("\n[+] Interrupted by user (Ctrl+C)")

    except Exception as e:
        print("[!] Unexpected error:", e, file=sys.stderr)

    finally:
        try:
            GPIO.output(PASS_RELAY_PIN, GPIO.HIGH)
            GPIO.output(FAIL_RELAY_PIN, GPIO.HIGH)
            GPIO.output(BUZZER_PIN, GPIO.HIGH)
            GPIO.cleanup()
        except Exception:
            pass
        try:
            if ser is not None:
                ser.close()
        except Exception:
            pass
        print("[+] Cleaned up and exited.")

