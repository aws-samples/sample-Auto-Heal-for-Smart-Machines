#!/usr/bin/env python3
"""System Health Monitor - publishes metrics to IoT Core MQTT.

IoT endpoint and cert paths are resolved at startup from the active
auto-heal backend (/etc/auto-heal/backend_config.py) — no hardcoded
endpoint. Switching backends is a symlink flip + component restart.
"""
import json, time, ssl, os, sys, glob
import psutil
import paho.mqtt.client as mqtt

sys.path.insert(0, '/etc/auto-heal')  # backend_config.py is deployed here
from backend_config import load_backend_config

IOT_PORT = 8883
TOPIC = "auto-heal/system/health"
INTERVAL = 30

def find_certs(cert_dir):
    certs = glob.glob(os.path.join(cert_dir, "*.pem.crt"))
    keys = glob.glob(os.path.join(cert_dir, "*.pem.key"))
    if certs and keys:
        return certs[0], keys[0]
    raise FileNotFoundError(f"No certs in {cert_dir}")

def get_temp():
    zones = glob.glob("/sys/class/thermal/thermal_zone*/temp")
    temps = []
    for z in zones:
        try:
            with open(z) as f:
                temps.append(int(f.read().strip()) / 1000.0)
        except: pass
    return round(max(temps), 1) if temps else 0

def main():
    print("System Health Monitor starting...", flush=True)
    backend = load_backend_config()
    iot_endpoint = backend['iot_data_endpoint']
    ca_path = backend['ca_path']
    cert_dir = os.path.dirname(ca_path) or "/etc/greengrass"
    cert, key = find_certs(cert_dir)
    print(f"Active backend: region={backend['region']}", flush=True)
    print(f"Using cert: {cert}", flush=True)

    client = mqtt.Client(client_id="orin-nano-health-monitor", protocol=mqtt.MQTTv311)
    client.tls_set(ca_certs=ca_path, certfile=cert, keyfile=key, tls_version=ssl.PROTOCOL_TLSv1_2)
    client.on_connect = lambda c,u,f,rc: print(f"MQTT: {'connected' if rc==0 else f'failed rc={rc}'}", flush=True)

    print(f"MQTT: connecting to {iot_endpoint}:{IOT_PORT}", flush=True)
    client.connect(iot_endpoint, IOT_PORT, keepalive=60)
    client.loop_start()
    time.sleep(2)

    while True:
        try:
            cpu = psutil.cpu_percent(interval=1)
            mem = psutil.virtual_memory()
            disk = psutil.disk_usage("/")
            swap = psutil.swap_memory()
            temp = get_temp()

            metrics = {
                "timestamp": time.time(),
                "host": "orin-nano",
                "cpu_percent": round(cpu, 1),
                "mem_used_percent": round(mem.percent, 1),
                "mem_available_mb": round(mem.available / 1048576, 0),
                "disk_used_percent": round(disk.percent, 1),
                "disk_free_gb": round(disk.free / 1073741824, 2),
                "swap_used_percent": round(swap.percent, 1),
                "temperature_max_c": temp,
            }

            client.publish(TOPIC, json.dumps(metrics), qos=0)
            print(f"cpu={metrics['cpu_percent']}% mem={metrics['mem_used_percent']}% "
                  f"disk={metrics['disk_used_percent']}% temp={temp}C", flush=True)
        except Exception as e:
            print(f"Error: {e}", flush=True)

        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
