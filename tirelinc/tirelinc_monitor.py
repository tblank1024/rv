#!/usr/bin/env python3
"""
TireLinc TPMS Monitor - GATT to MQTT bridge
Connects to Lippert TireLinc repeater via GATT, decodes tire pressure/temp
notifications, and publishes to MQTT.

Requires: Lippert display unplugged (repeater allows only 1 GATT connection)

Usage:
    sudo venv/bin/python3 tirelinc_monitor.py
    sudo ADAPTER=hci1 venv/bin/python3 tirelinc_monitor.py
    sudo TIRE_0=FL TIRE_1=RL_out venv/bin/python3 tirelinc_monitor.py

    # Production (new USB dongle pinned by MAC):
    sudo BT_ADAPTER_MAC=XX:XX:XX:XX:XX:XX venv/bin/python3 tirelinc_monitor.py

Note: env vars must come AFTER sudo:
    CORRECT:   sudo ADAPTER=hci2 venv/bin/python3 ...
    INCORRECT: ADAPTER=hci2 sudo venv/bin/python3 ...  (sudo strips the var)

MQTT output:
    Topic:   RVC/TIRE_STATUS/<position>
    Payload: {"instance": <n>, "name": "<position>", "pressure_psi": <n>,
              "temp_f": <n>, "sensor_id": "<hex>", "timestamp": <unix>}
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from collections import deque
from datetime import datetime

from bleak import BleakClient, BleakScanner, BleakError

# ---------------------------------------------------------------------------
# Configuration (defaults are authoritative; env vars override for special cases)
# ---------------------------------------------------------------------------
TIRELINC_MAC    = os.environ.get('TIRELINC_MAC',    'F4:CF:A2:85:D0:62')
MQTT_HOST       = os.environ.get('MQTT_HOST',       'localhost')
MQTT_PORT       = int(os.environ.get('MQTT_PORT',   '1883'))
DEBUG           = int(os.environ.get('DEBUG_LEVEL', '0'))
RECONNECT_DELAY = int(os.environ.get('RECONNECT_DELAY', '45'))  # seconds between reconnect attempts
STALE_MINUTES   = int(os.environ.get('TIRE_STALE_MINUTES', '15'))  # warn when no tire data this long
# A failed Docker healthcheck does NOT restart a container, it only marks it
# unhealthy, so the process has to exit for `restart: unless-stopped` to act.
# This is the hard limit at which we give up reconnecting and do that.
STALE_EXIT_MIN  = int(os.environ.get('TIRE_STALE_EXIT_MINUTES', '45'))
HEARTBEAT_FILE  = os.environ.get('HEARTBEAT_FILE', '/tmp/tirelinc.alive')

# Adapter selection: pin by MAC (default), or explicit hci name override
ADAPTER         = os.environ.get('ADAPTER', '').strip()
BT_ADAPTER_MAC  = os.environ.get('BT_ADAPTER_MAC', 'C8:7F:54:97:71:1B').upper().strip()

# Tire position names by index (0-5).
# Ambiguous tires (indices 2, 5 all read 54 PSI) use placeholder names.
# Override when pressures differ to disambiguate, e.g.:
#   sudo TIRE_2=FR TIRE_3=RL_in TIRE_5=RR_in venv/bin/python3 tirelinc_monitor.py
TIRE_NAMES = {
    0: os.environ.get('TIRE_0', 'FL'),
    1: os.environ.get('TIRE_1', 'RL_out'),
    2: os.environ.get('TIRE_2', 'RL_in'),
    3: os.environ.get('TIRE_3', 'FR'),
    4: os.environ.get('TIRE_4', 'RR_out'),
    5: os.environ.get('TIRE_5', 'RR_in'),
}

# GATT UUIDs (Lippert TireLinc repeater)
TIRELINC_SERVICE       = '00000000-00b7-4807-beee-e0b0879cf3dd'
CHAR_TIRE_DATA         = '00000002-00b7-4807-beee-e0b0879cf3dd'  # read + notify
CHAR_CONFIG_WRITE      = '00000001-00b7-4807-beee-e0b0879cf3dd'  # read + write
CHAR_FIRMWARE          = '00000004-00b7-4807-beee-e0b0879cf3dd'  # read only

# Packet types
PKT_DATA   = 0x00  # live tire data: [0]=0x00 [1]=0x0E [2-3]=sensorID [7]=tempF [8-9]=psiBE
PKT_CONFIG = 0x02  # config packet:  [0]=0x02 [1]=0x0E [2-3]=sensorID [14-15]=indexBE

# ---------------------------------------------------------------------------
# Validation limits (overridable via environment)
# ---------------------------------------------------------------------------
MIN_PRESSURE_PSI  = int(os.environ.get('MIN_PRESSURE_PSI',  '50'))
MAX_PRESSURE_PSI  = int(os.environ.get('MAX_PRESSURE_PSI',  '75'))
MAX_TEMP_F        = int(os.environ.get('MAX_TEMP_F',        '150'))
MAX_TEMP_CHANGE_F = int(os.environ.get('MAX_TEMP_CHANGE_F', '60'))

# ---------------------------------------------------------------------------
# MQTT topics (see README "MQTT topic convention")
# ---------------------------------------------------------------------------
TOPIC_BUZZER_CMD      = 'rv/tire/buzzer/command'   # to alarm: JSON start / "stop"
TOPIC_SILENCE_CMD     = 'rv/tire/alarm/command'    # from webserver: "silence"
TOPIC_SYS_ERRORS      = 'RVC/SYS_ERRORS'           # staleness warnings (dashboard alerts)

# ---------------------------------------------------------------------------
# Globals
# ---------------------------------------------------------------------------
mqtt_client = None

# Sensor map built from config packets: sensorID_hex -> {"index": n, "name": str}
sensor_map = {}

# Track last published values to suppress duplicate publishes
last_published = {}  # sensorID_hex -> (psi, temp_f)

# Track last raw (unmodified) values for temperature-change detection
last_raw_values: dict = {}  # sensorID_hex -> (raw_psi, raw_temp_f)

# Tire fault silence tracking
_silenced_until: float = 0.0   # epoch time when 12-hour silence expires
_silenced_tires: set   = set() # tire names faulted at time of silence
_current_faults: set   = set() # tire names currently in fault state

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def ts():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

_RECENT_LOG = deque(maxlen=400)   # in-memory ring, dumped when the data stream stalls

def log(msg, level=0):
    if level <= DEBUG or level == 0:
        line = f"[{ts()}] {msg}"
        _RECENT_LOG.append(line)
        print(line, flush=True)

def dbg(msg):
    log(msg, level=1)

# ---------------------------------------------------------------------------
# Adapter detection
# ---------------------------------------------------------------------------
def detect_adapter():
    """Return adapter to use.
    Priority:
      1. ADAPTER env var (explicit hci name override)
      2. BT_ADAPTER_MAC (default: tirelinc dongle C8:7F:54:97:71:1B)
    """
    if ADAPTER:
        log(f"Using explicit ADAPTER={ADAPTER}")
        return ADAPTER

    try:
        result = subprocess.run(['hciconfig', '-a'], capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            log("hciconfig failed - falling back to hci1")
            return 'hci1'

        current_hci = None
        for line in result.stdout.split('\n'):
            if line.startswith('hci'):
                current_hci = line.split(':')[0].strip()
            if 'BD Address:' in line and current_hci:
                mac = line.strip().split()[2].upper()
                if mac == BT_ADAPTER_MAC:
                    log(f"Found adapter by MAC {BT_ADAPTER_MAC}: {current_hci}")
                    return current_hci
                current_hci = None

        log(f"WARNING: Adapter with MAC {BT_ADAPTER_MAC} not found - falling back to hci1")
        return 'hci1'

    except Exception as e:
        log(f"Adapter detection failed: {e} - falling back to hci1")
        return 'hci1'

# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------
def on_mqtt_message(client, userdata, msg):
    """Handle incoming MQTT messages (e.g. silence command)."""
    global _silenced_until, _silenced_tires
    payload = msg.payload.decode('utf-8', errors='replace').strip()
    if msg.topic == TOPIC_SILENCE_CMD and payload == 'silence':
        _silenced_until = time.time() + 12 * 3600
        _silenced_tires = _current_faults.copy()
        log(f"Tire fault silenced for 12 hours. Faults at silence: {_silenced_tires}")
        # Stop the alarm buzzer immediately
        if mqtt_client:
            try:
                mqtt_client.publish(TOPIC_BUZZER_CMD, 'stop')
            except Exception as e:
                log(f"  Buzzer stop publish error: {e}")


def on_mqtt_connect(client, userdata, flags, rc, *args):
    """Callback signatures differ between paho v1/v2 APIs; *args absorbs both.
    Subscribing here (not after connect()) renews the subscription on every
    reconnect, so a broker restart can't silently drop the silence command."""
    log(f"MQTT connected to {MQTT_HOST}:{MQTT_PORT}")
    client.subscribe(TOPIC_SILENCE_CMD)


def on_mqtt_disconnect(client, userdata, *args):
    log("MQTT disconnected - reconnecting in background")


def setup_mqtt():
    """Initialize MQTT client.

    Uses connect_async + loop_start so paho's network thread retries the
    initial connect forever with capped backoff (2s -> 30s) and reconnects
    automatically after any later broker drop. The tire fault buzzer depends
    on this link, so it must never be silently disabled by a slow broker start.
    """
    global mqtt_client
    try:
        import paho.mqtt.client as mqtt
        try:
            mqtt_client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        except (AttributeError, TypeError):
            mqtt_client = mqtt.Client()
        mqtt_client.on_message = on_mqtt_message
        mqtt_client.on_connect = on_mqtt_connect
        mqtt_client.on_disconnect = on_mqtt_disconnect
        mqtt_user = os.environ.get('MQTT_USER')
        if mqtt_user:
            mqtt_client.username_pw_set(mqtt_user, os.environ.get('MQTT_PASS', ''))
        mqtt_client.reconnect_delay_set(min_delay=2, max_delay=30)
        mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, 60)
        mqtt_client.loop_start()
        log(f"MQTT connecting to {MQTT_HOST}:{MQTT_PORT} (auto-retry enabled)")
        return True
    except ImportError:
        log("WARNING: paho-mqtt not installed - MQTT disabled")
        return False
    except Exception as e:
        log(f"MQTT setup failed: {e}")
        return False

def publish_tire(sensor_id_hex, index, name, psi, temp_f):
    """Publish tire data to MQTT. Suppresses duplicates unless value changed.
    Out-of-range pressure or temperature is flagged by negating the value."""
    global last_published, last_raw_values

    prev = last_published.get(sensor_id_hex)
    if prev == (psi, temp_f):
        dbg(f"  [{name}] no change ({psi} PSI / {temp_f}F) - skipping publish")
        return

    last_published[sensor_id_hex] = (psi, temp_f)

    # --- Validate pressure ---
    pub_psi = psi
    if psi < MIN_PRESSURE_PSI or psi > MAX_PRESSURE_PSI:
        log(f"  WARNING [{name}] pressure {psi} PSI out of range "
            f"[{MIN_PRESSURE_PSI}-{MAX_PRESSURE_PSI}] - flagging")
        pub_psi = -abs(psi) or -1  # use -1 when psi==0 so negative flag is preserved

    # --- Validate temperature ---
    pub_temp = temp_f
    if temp_f > MAX_TEMP_F:
        log(f"  WARNING [{name}] temp {temp_f}F exceeds max {MAX_TEMP_F}F - flagging")
        pub_temp = -abs(temp_f) or -1  # use -1 when temp==0 so negative flag is preserved
    else:
        prev_raw = last_raw_values.get(sensor_id_hex)
        if prev_raw is not None:
            _, prev_temp = prev_raw
            delta = abs(temp_f - prev_temp)
            if delta > MAX_TEMP_CHANGE_F:
                log(f"  WARNING [{name}] temp change {delta}F exceeds max "
                    f"{MAX_TEMP_CHANGE_F}F - flagging")
                pub_temp = -abs(temp_f) or -1  # use -1 when temp==0 so negative flag is preserved

    # Store raw values for next change-detection pass
    last_raw_values[sensor_id_hex] = (psi, temp_f)

    # Track current fault state
    was_faulted = name in _current_faults
    if pub_psi < 0 or pub_temp < 0:
        _current_faults.add(name)
    else:
        _current_faults.discard(name)

    # Trigger buzzer indefinitely on fault, unless this tire is currently silenced
    if (pub_psi < 0 or pub_temp < 0) and mqtt_client:
        now = time.time()
        if now >= _silenced_until or name not in _silenced_tires:
            try:
                buzzer_payload = json.dumps({"seconds": 0, "tire": name})
                mqtt_client.publish(TOPIC_BUZZER_CMD, buzzer_payload)
                log(f"  Tire fault buzzer triggered indefinitely for [{name}]")
            except Exception as e:
                log(f"  Buzzer publish error: {e}")
        else:
            log(f"  Tire fault [{name}] suppressed — silenced until {_silenced_until:.0f}")
    elif was_faulted and mqtt_client:
        # Fault cleared — stop the buzzer
        try:
            mqtt_client.publish(TOPIC_BUZZER_CMD, 'stop')
            log(f"  Tire fault cleared for [{name}] - buzzer stopped")
        except Exception as e:
            log(f"  Buzzer stop publish error: {e}")

    payload = {
        "instance":     index + 1,  # 1-based for RVC convention
        "name":         name,
        "pressure_psi": pub_psi,
        "temp_f":       pub_temp,
        "sensor_id":    sensor_id_hex,
        "timestamp":    int(time.time()),
    }
    topic = f"RVC/TIRE_STATUS/{name}"

    if mqtt_client:
        try:
            mqtt_client.publish(topic, json.dumps(payload))
        except Exception as e:
            log(f"MQTT publish error: {e}")

    log(f"  Published [{name}] {pub_psi} PSI / {pub_temp}F  -> {topic}")

# ---------------------------------------------------------------------------
# Packet decoder
# ---------------------------------------------------------------------------
def decode_packet(data: bytes):
    """
    Decode a 16-byte TireLinc notification packet.

    Type-00 (data):   [0]=0x00 [1]=0x0E [2-3]=sensorID [7]=tempF [8-9]=psiBE
    Type-02 (config): [0]=0x02 [1]=0x0E [2-3]=sensorID [7]=minPSI [8-9]=maxPSI_BE
                      [10-11]=maxTempF_BE [12-13]=maxDtempF_BE [14-15]=tireIndex_BE
    """
    if len(data) < 16:
        dbg(f"  Short packet ({len(data)} bytes) - skipping")
        return

    pkt_type  = data[0]
    sensor_id = int.from_bytes(data[2:4], 'big')
    sensor_hex = f"{sensor_id:04X}"
    spaced    = ' '.join(f'{b:02X}' for b in data)

    dbg(f"  PKT type=0x{pkt_type:02X} sensor={sensor_hex}  [{spaced}]")

    if pkt_type == PKT_CONFIG:
        # Config packet - build sensor map and update validation limits from hardware
        global MIN_PRESSURE_PSI, MAX_PRESSURE_PSI, MAX_TEMP_F, MAX_TEMP_CHANGE_F
        tire_index = int.from_bytes(data[14:16], 'big')
        min_psi    = data[7]
        max_psi    = int.from_bytes(data[8:10], 'big')
        max_temp   = int.from_bytes(data[10:12], 'big')
        max_dtemp  = int.from_bytes(data[12:14], 'big')
        name       = TIRE_NAMES.get(tire_index, f"TIRE_{tire_index}")

        sensor_map[sensor_hex] = {"index": tire_index, "name": name}

        # Propagate hardware limits into software validation globals
        if min_psi != MIN_PRESSURE_PSI or max_psi != MAX_PRESSURE_PSI \
                or max_temp != MAX_TEMP_F or max_dtemp != MAX_TEMP_CHANGE_F:
            log(f"  Updating SW limits from HW: PSI {min_psi}-{max_psi}"
                f"  temp<={max_temp}F  dtemp<={max_dtemp}F")
            MIN_PRESSURE_PSI = min_psi
            MAX_PRESSURE_PSI = max_psi
            MAX_TEMP_F       = max_temp
            MAX_TEMP_CHANGE_F = max_dtemp

        log(f"  CONFIG  [{name}] idx={tire_index} sensor={sensor_hex}"
            f"  limits: PSI {min_psi}-{max_psi}  temp<={max_temp}F  dtemp<={max_dtemp}F")

    elif pkt_type == PKT_DATA:
        # Data packet - decode and publish
        temp_f = data[7]
        psi    = int.from_bytes(data[8:10], 'big')

        entry  = sensor_map.get(sensor_hex)
        if entry:
            name  = entry["name"]
            index = entry["index"]
        else:
            # Config not received yet for this sensor - use sensor ID as name
            name  = f"sensor_{sensor_hex}"
            index = -1
            dbg(f"  WARNING: sensor {sensor_hex} not in config map yet")

        log(f"  DATA    [{name}] {psi} PSI / {temp_f}F  (sensor={sensor_hex})")
        publish_tire(sensor_hex, index, name, psi, temp_f)

    else:
        dbg(f"  Unknown packet type 0x{pkt_type:02X} - ignored")

# ---------------------------------------------------------------------------
# GATT connection loop
# ---------------------------------------------------------------------------
async def connect_and_monitor(adapter: str):
    """Connect to TireLinc repeater, subscribe to notifications, decode packets."""
    log(f"Scanning for {TIRELINC_MAC} on {adapter}...")
    try:
        device = await BleakScanner.find_device_by_address(
            TIRELINC_MAC, timeout=8.0, bluez={'adapter': adapter}
        )
        if device is None:
            log(f"  Not found in scan - trying direct connect anyway")
        else:
            log(f"  Found: {device.name} ({device.address})")
    except Exception as e:
        err = str(e).lower()
        if 'in progress' in err or 'already' in err:
            log("  Scan busy - proceeding to connect")
        else:
            log(f"  Scan warning: {e} - proceeding to connect")

    log(f"Connecting to {TIRELINC_MAC} on {adapter}...")
    try:
        async with BleakClient(TIRELINC_MAC, bluez={'adapter': adapter}, timeout=20.0) as client:
            log("Connected!")
            await asyncio.sleep(1.5)  # let adapter settle before GATT ops

            # Read firmware version
            try:
                fw = await client.read_gatt_char('00002a26-0000-1000-8000-00805f9b34fb')
                log(f"Firmware: {fw.decode('ascii', errors='replace').strip()}")
            except Exception:
                pass

            # Subscribe to tire data characteristic — retry once on InProgress
            def notification_handler(sender, data: bytearray):
                _beat()
                decode_packet(bytes(data))

            for _attempt in range(2):
                try:
                    await client.start_notify(CHAR_TIRE_DATA, notification_handler)
                    break
                except BleakError as _e:
                    if 'inprogress' in str(_e).lower().replace('.', '').replace(' ', '') and _attempt == 0:
                        log("  start_notify InProgress - waiting 2s and retrying...")
                        await asyncio.sleep(2.0)
                    else:
                        raise
            log(f"Subscribed to notifications on {CHAR_TIRE_DATA}")
            log("Waiting for tire data...")
            log("")

            # Keep alive until disconnected
            while client.is_connected:
                await asyncio.sleep(1.0)

            log("Disconnected from TireLinc repeater")

    except BleakError as e:
        err = str(e)
        if 'le-connection-abort-by-local' in err:
            log(f"Connection failed: {err}")
            log("  -> hci0 (Pi5 internal BLE) cannot make GATT connections.")
            log("  -> Use a USB BT dongle (ADAPTER=hci1 or hci2).")
        elif 'timeout' in err.lower():
            log(f"Connection timed out: {err}")
            log("  -> Is the Lippert display still plugged in (holding the only GATT slot)?")
        else:
            log(f"BLE error: {err}")
    except Exception as e:
        log(f"Connection error: {e}")

# ---------------------------------------------------------------------------
# Staleness watchdog: the repeater can stay connected but stop notifying,
# which otherwise looks identical to "all tires fine".
# ---------------------------------------------------------------------------
_last_data_ts = time.time()


def _beat():
    """Record tire data arriving, for the staleness checks and healthcheck."""
    global _last_data_ts
    _last_data_ts = time.time()
    try:
        with open(HEARTBEAT_FILE, 'w') as handle:
            handle.write(str(int(_last_data_ts)))
    except OSError:
        pass        # a read-only or full /tmp must not take the service down


DIAG_DIR       = os.environ.get('TIRE_DIAG_DIR', '/diag')
DIAG_AFTER_MIN = int(os.environ.get('TIRE_DIAG_AFTER_MINUTES', '8'))   # before the healthcheck (10 min) trips
DIAG_KEEP      = 5


def dump_stall_diagnostics(silent_for):
    """Save the last log lines + adapter state while the stall is happening.

    The container logs live in a RAM-only journal and the restart that follows
    a stall wipes the evidence (four ~36 min outages so far, cause unknown).
    One small file per outage, newest DIAG_KEEP kept, so SD wear is negligible.
    """
    try:
        os.makedirs(DIAG_DIR, exist_ok=True)
        parts = [f"TireLinc stall diagnostics {ts()} (silent {int(silent_for)} s)", "",
                 "== last log lines =="] + list(_RECENT_LOG)
        for title, cmd in (("hciconfig -a", ["hciconfig", "-a"]),
                           ("bluetoothctl list", ["bluetoothctl", "list"]),
                           ("btmgmt info", ["btmgmt", "info"])):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
                parts += ["", f"== {title} ==", (r.stdout + r.stderr).strip()]
            except Exception as e:
                parts += ["", f"== {title} ==", f"failed: {e}"]
        path = os.path.join(DIAG_DIR, f"stall-{datetime.now():%Y%m%d-%H%M%S}.log")
        with open(path, 'w') as fh:
            fh.write("\n".join(parts) + "\n")
        old = sorted(f for f in os.listdir(DIAG_DIR) if f.startswith('stall-'))[:-DIAG_KEEP]
        for f in old:
            os.remove(os.path.join(DIAG_DIR, f))
        log(f"Stall diagnostics saved to {path}")
    except Exception as e:
        log(f"Stall diagnostics failed: {e}")


async def staleness_watchdog():
    stale_secs = STALE_MINUTES * 60
    exit_secs = STALE_EXIT_MIN * 60
    warned_at = 0.0
    diag_done_for = 0.0      # _last_data_ts value we already dumped for (one dump per stall)
    while True:
        await asyncio.sleep(60)
        silent_for = time.time() - _last_data_ts
        if silent_for > DIAG_AFTER_MIN * 60 and diag_done_for != _last_data_ts:
            diag_done_for = _last_data_ts
            await asyncio.get_running_loop().run_in_executor(None, dump_stall_diagnostics, silent_for)
        if silent_for > exit_secs:
            log(f"FATAL: no tire data for {int(silent_for // 60)} min "
                f"(limit {STALE_EXIT_MIN} min); exiting so Docker restarts us")
            sys.stdout.flush()
            # flush() only reaches the fd; the line still has to traverse
            # container stdout -> docker -> journald, and os._exit can drop it
            # in flight. Observed 2026-10-19: the watchdog fired on the 45-min
            # mark and left no FATAL line at all.
            time.sleep(1.0)
            os._exit(1)
        if silent_for > stale_secs:
            # Re-warn at most once per stale interval, not every minute
            if time.time() - warned_at > stale_secs:
                warned_at = time.time()
                minutes = int(silent_for // 60)
                msg = f"TPMS: no tire data for {minutes} min"
                log(f"WARNING: {msg}")
                if mqtt_client:
                    try:
                        mqtt_client.publish(TOPIC_SYS_ERRORS, json.dumps({
                            'name': 'SYS_ERRORS',
                            'error': msg,
                            'timestamp': int(time.time()),
                        }))
                    except Exception as e:
                        log(f"  Staleness publish error: {e}")
        else:
            warned_at = 0.0

# ---------------------------------------------------------------------------
# Main loop with reconnect
# ---------------------------------------------------------------------------
async def main():
    adapter = detect_adapter()

    # Reset adapter to clear any stale GATT state from a previous container run
    log(f"Resetting adapter {adapter}...")
    try:
        subprocess.run(['hciconfig', adapter, 'down'], capture_output=True, timeout=5)
        await asyncio.sleep(1.0)
        subprocess.run(['hciconfig', adapter, 'up'], capture_output=True, timeout=5)
        await asyncio.sleep(1.0)
    except Exception as e:
        log(f"Adapter reset warning: {e}")

    log("=" * 70)
    log("TireLinc TPMS Monitor")
    log("=" * 70)
    log(f"Target:     {TIRELINC_MAC}")
    log(f"Adapter:    {adapter}")
    log(f"MQTT:       {MQTT_HOST}:{MQTT_PORT}")
    log(f"Tire names: { {k: v for k,v in TIRE_NAMES.items()} }")
    log("")

    setup_mqtt()
    # No startup seed: the heartbeat file appears only when tire data actually
    # arrives, so a service that never connects reads as unhealthy. Seeding it
    # would have masked the org.bluez.Error.NotReady failure found on
    # 2026-10-19, which had been silently dead with 0 publishes.
    asyncio.create_task(staleness_watchdog())

    attempt = 0
    while True:
        attempt += 1
        log(f"--- Connection attempt {attempt} ---")
        sensor_map.clear()
        last_published.clear()
        last_raw_values.clear()
        # hciN can change if the dongle re-enumerates; the MAC lookup finds it again
        new_adapter = detect_adapter()
        if new_adapter != adapter:
            log(f"Adapter changed {adapter} -> {new_adapter}")
            adapter = new_adapter
        await connect_and_monitor(adapter)
        log(f"Reconnecting in {RECONNECT_DELAY}s...")
        await asyncio.sleep(RECONNECT_DELAY)

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("Stopped by user")
