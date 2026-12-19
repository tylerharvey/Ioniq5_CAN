#!/usr/bin/env python3
"""Record WiCAN GVRET streams with automatic reconnect and timestamped human notes.

100% slop. Work in progress.

Each frame is written to <out>/<ip>.csv as
    host_unix,dev_us,bus,id,data
where host_unix is the host clock (seconds since epoch) and dev_us is the device's
own microsecond counter (resets on every device reboot).

While it runs, type a note and press Enter -- e.g. after pressing a climate button --
to stamp the current time. Notes are stored in <out>/metadata.json together with the
capture's start/end times and per-bus frame counts. Press Enter on an empty line for
an unlabelled timestamp, or Ctrl-C to stop.

Usage:
    python3 gvret_record.py                                   # .223 -> ./gvret_<stamp>/
    python3 gvret_record.py --hosts 192.168.0.223,192.168.0.248 --out ~/my_capture
    python3 gvret_record.py --out ~/my_capture --label "auto press"   # pre-note at t=0
"""
import argparse
import csv
import datetime
import json
import os
import socket
import sys
import threading
import time

HANDSHAKE = bytes([0xE7, 0xE7, 0xF1, 0x0C, 0xF1, 0x06, 0xF1, 0x07, 0xF1, 0x01, 0xF1, 0x09])
DEFAULT_HOSTS = ["192.168.0.223"]


def iso(ts):
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="milliseconds")


def reader(ip, path, stop, counts, reconnects):
    """Decode GVRET frames from one device into a CSV, reconnecting forever until stop."""
    f = open(path, "w", newline="")
    w = csv.writer(f)
    w.writerow(["host_unix", "dev_us", "bus", "id", "data"])
    f.flush()
    s = None
    while not stop.is_set():
        try:
            s = socket.create_connection((ip, 23), timeout=5)
            s.sendall(HANDSHAKE)
            s.settimeout(0.5)
            buf = bytearray()
            while not stop.is_set():
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    idx = buf.find(b"\xF1")
                    if idx < 0:
                        buf.clear()
                        break
                    del buf[:idx]
                    if len(buf) < 2:
                        break
                    if buf[1] != 0x00:
                        del buf[:2]
                        continue
                    if len(buf) < 11:
                        break
                    dlc = buf[10] & 0x0F
                    if len(buf) < 12 + dlc:
                        break
                    fr = bytes(buf[: 12 + dlc])
                    del buf[: 12 + dlc]
                    ts = int.from_bytes(fr[2:6], "little")
                    fid = int.from_bytes(fr[6:10], "little") & 0x1FFFFFFF
                    bus = fr[10] >> 4
                    data = fr[11 : 11 + dlc].hex().upper()
                    w.writerow([f"{time.time():.4f}", ts, bus, f"{fid:X}", data])
                    key = f"{ip} bus{bus}"
                    counts[key] = counts.get(key, 0) + 1
                f.flush()
        except Exception as e:
            if not stop.is_set():
                print(f"\n  [{ip}] connection lost: {e}", flush=True)
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
                s = None
        if stop.is_set():
            break
        reconnects[ip] = reconnects.get(ip, 0) + 1
        print(f"  [{ip}] reconnect #{reconnects[ip]} at {time.strftime('%H:%M:%S')}", flush=True)
        time.sleep(1)
    f.close()


def note_loop(stop, notes, meta_path, save):
    """Read notes from stdin and append them (with a wall-clock timestamp) to metadata."""
    print("Type a note + Enter at any time to stamp the current time (Ctrl-C to stop).")
    while not stop.is_set():
        try:
            line = sys.stdin.readline()
        except Exception:
            return
        if not line:
            return
        text = line.strip() or "(unlabelled)"
        t = time.time()
        notes.append({"unix": t, "iso": iso(t), "note": text})
        save()
        print(f"  note @ {time.strftime('%H:%M:%S', time.localtime(t))}.{int((t % 1) * 1000):03d}  {text}", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Record WiCAN GVRET streams with reconnect and timestamped notes.")
    ap.add_argument("--hosts", default=",".join(DEFAULT_HOSTS), help="comma-separated WiCAN IPs (default: 192.168.0.223)")
    ap.add_argument("--out", default=None, help="output directory (default: ./gvret_<YYYYmmdd_HHMMSS>)")
    ap.add_argument("--label", default=None, help="optional note to stamp at t=0")
    ap.add_argument("--no-notes", action="store_true", help="don't read notes from stdin (non-interactive)")
    args = ap.parse_args()

    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
    out = args.out or os.path.join(os.getcwd(), "gvret_" + time.strftime("%Y%m%d_%H%M%S"))
    os.makedirs(out, exist_ok=True)
    meta_path = os.path.join(out, "metadata.json")

    t0 = time.time()
    notes = []
    meta = {
        "started": iso(t0),
        "started_unix": t0,
        "hosts": hosts,
        "columns": ["host_unix", "dev_us", "bus", "id", "data"],
        "notes": notes,
        "frames": {},
    }
    if args.label:
        notes.append({"unix": t0, "iso": iso(t0), "note": args.label})

    def save():
        meta["updated"] = iso(time.time())
        meta["frames"] = dict(counts)
        with open(meta_path + ".tmp", "w") as f:
            json.dump(meta, f, indent=1)
        os.replace(meta_path + ".tmp", meta_path)

    stop = threading.Event()
    counts = {}
    reconnects = {}
    save()

    threads = []
    for ip in hosts:
        t = threading.Thread(target=reader, args=(ip, os.path.join(out, ip + ".csv"), stop, counts, reconnects), daemon=True)
        t.start()
        threads.append(t)

    if not args.no_notes:
        threading.Thread(target=note_loop, args=(stop, notes, meta_path, save), daemon=True).start()

    print(f"RECORDING {', '.join(hosts)} -> {out}")
    print("  (Ctrl-C to stop)")
    try:
        while not stop.is_set():
            time.sleep(5)
            total = sum(counts.values())
            print(f"  {time.time() - t0:6.0f}s  frames={total}  {counts}", flush=True)
            save()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=2)
        meta["ended"] = iso(time.time())
        meta["ended_unix"] = time.time()
        meta["reconnects"] = reconnects
        save()
        print(f"\nSTOPPED  {sum(counts.values())} frames  {out}")
        print(f"metadata: {meta_path}")


if __name__ == "__main__":
    main()
