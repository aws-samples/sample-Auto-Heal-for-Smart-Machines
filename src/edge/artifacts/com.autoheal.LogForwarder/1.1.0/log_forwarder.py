#!/usr/bin/env python3
"""Tail gst_webrtc_master.log and publish new lines to the ACTIVE backend's IoT Core.

The IoT rule auto_heal_logs_to_cloudwatch (ObservabilityStack, every region) writes each
message on auto-heal/logs/webrtc to the CloudWatch log group
/auto-heal/robot/gst-webrtc-master, where the robot metric filters and alarms read it.

1.1.0 fixes why robot logs stopped reaching CloudWatch:
  - 1.0.0 hardcoded the us-east-2 IoT endpoint, so it could not connect once the robot
    moved to another backend (its certificate is only valid in the active backend). The
    endpoint, certificate, key, CA and thing name now come from the active backend
    (backend_config.py, the same resolver the other edge scripts use), and a backend
    switch restarts this component (switch-backend.sh).
  - 1.0.0 exited on the first connection error (DNS not ready at boot), and three fast
    restarts hit systemd's start limit, leaving it dead. It now retries with backoff
    for as long as it runs, and paho reconnects after a drop.
  - unique MQTT client id (<thing>-logfwd), so it never kicks another client off.
  - log rotation is detected by inode change as well as truncation.
"""
import json
import os
import ssl
import sys
import time

import paho.mqtt.client as mqtt

sys.path.insert(0, "/etc/auto-heal")
from backend_config import load_backend_config  # noqa: E402

TOPIC = "auto-heal/logs/webrtc"
LOG_FILE = "/var/log/auto-heal/gst_webrtc_master.log"
BATCH_INTERVAL = 5          # seconds between publishes
MAX_LINES_PER_BATCH = 40
MAX_LINE_CHARS = 2000       # keep each message well under the 128 KB MQTT limit
IOT_PORT = 8883


def log(msg):
    print(f"log_forwarder: {msg}", flush=True)


def connect():
    """Connect to the active backend, retrying with backoff until it works."""
    delay = 2
    while True:
        try:
            cfg = load_backend_config()
            client_id = f"{cfg['thing_name']}-logfwd"
            client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311)
            client.tls_set(ca_certs=cfg["ca_path"], certfile=cfg["cert_path"],
                           keyfile=cfg["key_path"], tls_version=ssl.PROTOCOL_TLSv1_2)
            client.on_connect = lambda c, u, f, rc: log(
                f"MQTT {'connected' if rc == 0 else f'connect failed rc={rc}'} "
                f"({cfg['iot_data_endpoint']}, {cfg['region']})")
            client.on_disconnect = lambda c, u, rc: log(f"MQTT disconnected rc={rc}; paho will reconnect")
            client.reconnect_delay_set(min_delay=2, max_delay=60)
            client.connect(cfg["iot_data_endpoint"], IOT_PORT, keepalive=60)
            client.loop_start()
            return client
        except Exception as e:  # noqa: BLE001 - DNS not ready, network down, bad backend...
            log(f"connect failed ({e}); retrying in {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 60)


def open_log():
    while not os.path.exists(LOG_FILE):
        log(f"waiting for {LOG_FILE}")
        time.sleep(5)
    f = open(LOG_FILE, "r", errors="replace")
    return f, os.fstat(f.fileno()).st_ino


def main():
    log("starting")
    client = connect()
    f, inode = open_log()
    f.seek(0, 2)  # start at the end: only new lines
    log(f"tailing {LOG_FILE}")
    while True:
        lines = []
        for _ in range(MAX_LINES_PER_BATCH):
            line = f.readline()
            if not line:
                break
            line = line.strip()
            if line:
                lines.append(line[:MAX_LINE_CHARS])
        if lines:
            payload = json.dumps({"timestamp": time.time(), "host": "orin-nano",
                                  "source": "gst_webrtc_master", "lines": lines})
            info = client.publish(TOPIC, payload, qos=0)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                log(f"publish rc={info.rc} (not connected yet; {len(lines)} lines dropped)")
        # Rotation: a new file (inode change) or the same file truncated.
        try:
            st = os.stat(LOG_FILE)
            if st.st_ino != inode or st.st_size < f.tell():
                log("log rotated; reopening")
                f.close()
                f, inode = open_log()
        except FileNotFoundError:
            pass
        if not lines:
            time.sleep(BATCH_INTERVAL)


if __name__ == "__main__":
    main()
