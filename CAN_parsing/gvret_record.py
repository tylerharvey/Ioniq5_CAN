#!/usr/bin/env python3
"""Record WiCAN GVRET streams with automatic reconnect and timestamped human notes.

100% slop. Work in progress.

Configuration is read from gvret_record.json (next to this script, or the current
directory, or --config): output_dir, filename, hosts (WiCAN IPs), port, metadata
file name, and the stdin metadata prompt.

Each frame is written to <output_dir>/<filename> (default <ip>.csv) in SavvyCAN
CSV format:
    Time Stamp,ID,Extended,Dir,Bus,LEN,D1,D2,D3,D4,D5,D6,D7,D8
where Time Stamp is microseconds since the capture started (host clock), so two
devices recorded together share one time base (started_unix in metadata.json).
IDs are plain (non-extended) and Dir is Rx: the GVRET stream carries received
frames only, and the WiCAN never echoes what it transmits.

While it runs, type metadata and press Enter -- e.g. after pressing a climate
button -- to stamp the current time. The prompt reopens after each entry. Entries
are stored in metadata.json together with the capture's start/end times and
per-bus frame counts. Press Enter on an empty line for an unlabelled timestamp,
or Ctrl-C to stop.

Usage:
    python3 gvret_record.py                                   # uses gvret_record.json
    python3 gvret_record.py --config other.json
    python3 gvret_record.py --hosts 192.168.0.223,192.168.0.248 --out ~/my_capture
    python3 gvret_record.py --label "auto press"              # pre-note at t=0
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
DEFAULT_CONFIG = {
    "output_dir": "gvret_recordings",
    "filename": "{ip}.csv",
    "hosts": DEFAULT_HOSTS,
    "port": 23,
    "metadata_filename": "metadata.json",
    "prompt": "note> ",
    "label": None,
    "no_notes": False,
}


def iso(ts):
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="milliseconds")


SAVVYCAN_HEADER = ["Time Stamp", "ID", "Extended", "Dir", "Bus", "LEN", "D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8"]


def load_config(path):
    candidates = [path] if path else [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "gvret_record.json"),
        os.path.join(os.getcwd(), "gvret_record.json"),
    ]
    cfg = dict(DEFAULT_CONFIG)
    cfg["_config_path"] = None
    for cand in candidates:
        if cand and os.path.isfile(cand):
            with open(cand) as f:
                cfg.update(json.load(f))
            cfg["_config_path"] = os.path.abspath(cand)
            break
    else:
        if path:
            raise SystemExit(f"config file not found: {path}")
    return cfg


def reader(ip, port, path, stop, counts, reconnects, t0):
    """Decode GVRET frames from one device into a CSV, reconnecting forever until stop."""
    f = open(path, "w", newline="")
    w = csv.writer(f)
    w.writerow(SAVVYCAN_HEADER)
    f.flush()
    s = None
    while not stop.is_set():
        try:
            s = socket.create_connection((ip, port), timeout=5)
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
                    cells = [data[i : i + 2] for i in range(0, len(data), 2)]
                    cells += ["00"] * (8 - dlc)
                    w.writerow([int((time.time() - t0) * 1_000_000), f"{fid:08X}", "false", "Rx", bus, dlc, *cells, ""])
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


def metadata_loop(stop, prompt, notes, save):
    """Read metadata from stdin and append it (with a wall-clock timestamp) to metadata."""
    print("Type metadata + Enter at any time to stamp the current time (Ctrl-C to stop).")
    while not stop.is_set():
        try:
            line = input(prompt)
        except (EOFError, KeyboardInterrupt, OSError):
            return
        text = line.strip() or "(unlabelled)"
        t = time.time()
        notes.append({"unix": t, "iso": iso(t), "note": text})
        save()
        print(f"  note @ {time.strftime('%H:%M:%S', time.localtime(t))}.{int((t % 1) * 1000):03d}  {text}", flush=True)


def output_path(out, filename, ip, t0, host_count):
    name = filename.format(ip=ip, host=ip, time=time.strftime("%Y%m%d_%H%M%S", time.localtime(t0)))
    if host_count > 1 and ip not in name:
        stem, ext = os.path.splitext(name)
        name = f"{stem}_{ip}{ext}"
    return os.path.join(out, name)


def main():
    ap = argparse.ArgumentParser(description="Record WiCAN GVRET streams with reconnect and timestamped notes.")
    ap.add_argument("--config", default=None, help="path to gvret_record.json (default: script dir or cwd)")
    ap.add_argument("--hosts", default=None, help="override config hosts: comma-separated WiCAN IPs")
    ap.add_argument("--port", type=int, default=None, help="override config GVRET TCP port")
    ap.add_argument("--out", default=None, help="override config output directory")
    ap.add_argument("--filename", default=None, help="override config output filename template ({ip}, {time})")
    ap.add_argument("--label", default=None, help="optional note to stamp at t=0")
    ap.add_argument("--no-notes", action="store_true", help="don't read metadata from stdin (non-interactive)")
    args = ap.parse_args()

    cfg = load_config(args.config)
    raw_hosts = args.hosts if args.hosts is not None else cfg["hosts"]
    if isinstance(raw_hosts, str):
        hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()]
    else:
        hosts = [str(h).strip() for h in raw_hosts if str(h).strip()]
    port = args.port if args.port is not None else int(cfg["port"])
    out = args.out if args.out is not None else cfg["output_dir"]
    if not os.path.isabs(out):
        base = os.path.dirname(cfg["_config_path"]) if cfg["_config_path"] else os.getcwd()
        out = os.path.join(base, out)
    filename = args.filename if args.filename is not None else cfg["filename"]
    metadata_filename = cfg.get("metadata_filename") or "metadata.json"
    prompt = cfg.get("prompt") or "note> "
    label = args.label if args.label is not None else cfg.get("label")
    no_notes = args.no_notes or bool(cfg.get("no_notes"))

    t0 = time.time()
    out = out.format(time=time.strftime("%Y%m%d_%H%M%S", time.localtime(t0)))
    os.makedirs(out, exist_ok=True)
    meta_path = os.path.join(out, metadata_filename)

    notes = []
    meta = {
        "started": iso(t0),
        "started_unix": t0,
        "hosts": hosts,
        "port": port,
        "config": cfg["_config_path"],
        "output_dir": out,
        "filename": filename,
        "columns": SAVVYCAN_HEADER,
        "time_base": "microseconds since started_unix (host clock)",
        "notes": notes,
        "frames": {},
    }
    if label:
        notes.append({"unix": t0, "iso": iso(t0), "note": label})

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
        path = output_path(out, filename, ip, t0, len(hosts))
        t = threading.Thread(
            target=reader, args=(ip, port, path, stop, counts, reconnects, t0), daemon=True
        )
        t.start()
        threads.append(t)
        meta.setdefault("files", {})[ip] = path

    if not no_notes:
        threading.Thread(target=metadata_loop, args=(stop, prompt, notes, save), daemon=True).start()

    print(f"RECORDING {', '.join(hosts)} (port {port}) -> {out}")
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
