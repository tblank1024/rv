#!/usr/bin/env python3
"""Keep the last 20 min of RV-C frames in RAM; when the inverter/charger (source
address 0x42) goes silent while the bus is still alive, write the buffered frames,
the next 3 min, and CAN/ip counters to ~/canlogs/. Stdlib only, no SD writes until
an event (a few hundred KB per event, newest 6 kept). Born from the 2026-12-27 03:05
inverter dropout, where no raw frames existed to explain it.
"""
import collections, os, socket, struct, subprocess, sys, time
from pathlib import Path

IFACE = os.environ.get("CAN_IFACE", "can0")
TARGET_SA = int(os.environ.get("CAN_TARGET_SA", "0x42"), 0)   # inverter/charger
SILENCE_S = 120          # target quiet this long, with other traffic still flowing = event
POST_S = 180             # keep recording this long after the trigger
RING_S = 1200            # RAM history kept
OUT = Path.home() / "canlogs"
KEEP = 6

ring = collections.deque()     # (t, can_id, data)
last_target = None
last_other = 0.0
pending = None                 # dict while recording an event


def fmt(t, cid, data):
    return f"({t:.6f}) {IFACE} {cid:08X}#{data.hex().upper()}"


def snap():
    return subprocess.run(["ip", "-details", "-statistics", "link", "show", IFACE],
                          capture_output=True, text=True).stdout


def finish(ev):
    OUT.mkdir(exist_ok=True)
    p = OUT / time.strftime("inv-silent-%Y%m%d-%H%M%S.log", time.localtime(ev["t0"]))
    with open(p, "w") as f:
        f.write(f"# SA 0x{TARGET_SA:02X} silent {SILENCE_S}s at {time.ctime(ev['t0'])}; "
                f"last frame from it {time.ctime(ev['last'])}\n")
        f.write("# --- ip stats at trigger ---\n" + "".join("# " + l + "\n" for l in ev["snap0"].splitlines()))
        f.write("# --- ip stats at end ---\n" + "".join("# " + l + "\n" for l in snap().splitlines()))
        f.write("# --- frames (candump -L format) ---\n")
        f.write("\n".join(fmt(*x) for x in ev["frames"]) + "\n")
    for old in sorted(OUT.glob("inv-silent-*.log"))[:-KEEP]:
        old.unlink()
    print("wrote", p, flush=True)


def note(msg):
    OUT.mkdir(exist_ok=True)
    with open(OUT / "events.log", "a") as f:
        f.write(f"{time.strftime('%F %T')} {msg}\n")
    print(msg, flush=True)


armed = True
s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
s.bind((IFACE,)); s.settimeout(5)
while True:
    now = time.time()
    try:
        d = s.recv(16)
        cid = struct.unpack("<I", d[:4])[0] & 0x1FFFFFFF
        data = bytes(d[8:8 + d[4]])
        ring.append((now, cid, data))
        if pending is not None:
            pending["frames"].append((now, cid, data))
        if cid & 0xFF == TARGET_SA:
            last_target = now
            if not armed:
                armed = True
                note(f"SA 0x{TARGET_SA:02X} back on the bus")
        else:
            last_other = now
    except socket.timeout:
        pass
    while ring and ring[0][0] < now - RING_S:
        ring.popleft()
    if armed and pending is None and last_target and now - last_target > SILENCE_S and now - last_other < 10:
        pending = {"t0": now, "last": last_target, "snap0": snap(), "frames": list(ring)}
        armed = False
        note(f"SA 0x{TARGET_SA:02X} silent since {time.ctime(last_target)}; capturing")
    if pending and now - pending["t0"] > POST_S:
        finish(pending); pending = None
