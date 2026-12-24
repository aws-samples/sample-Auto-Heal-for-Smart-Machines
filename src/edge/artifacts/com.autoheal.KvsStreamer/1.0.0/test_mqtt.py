#!/usr/bin/env python3
"""Test MQTT subscription on auto-heal/detect/overlay."""
import json
import os
import ssl
import time
import paho.mqtt.client as mqtt

ENDPOINT = os.environ.get("IOT_ENDPOINT", "<YOUR_IOT_DATA_ENDPOINT>")
PORT = 8883
TOPIC = "auto-heal/detect/overlay"
CERT = "/etc/greengrass/device.pem.crt"
KEY = "/etc/greengrass/private.pem.key"
CA = "/etc/greengrass/AmazonRootCA1.pem"


def on_connect(client, userdata, flags, rc):
    print(f"Connected with rc={rc}")
    if rc == 0:
        client.subscribe(TOPIC, qos=1)
        print(f"Subscribed to: {TOPIC}")
    else:
        print(f"Connection failed! rc={rc}")


def on_message(client, userdata, msg):
    print(f"\n>>> MESSAGE RECEIVED on {msg.topic}:")
    print(f"    Payload: {msg.payload.decode()}")
    print()


def on_disconnect(client, userdata, rc):
    print(f"Disconnected with rc={rc}")


def on_subscribe(client, userdata, mid, granted_qos):
    print(f"Subscribe confirmed. mid={mid}, qos={granted_qos}")


client = mqtt.Client(client_id="mqtt-test-overlay", protocol=mqtt.MQTTv311)
client.tls_set(ca_certs=CA, certfile=CERT, keyfile=KEY, tls_version=ssl.PROTOCOL_TLSv1_2)
client.on_connect = on_connect
client.on_message = on_message
client.on_disconnect = on_disconnect
client.on_subscribe = on_subscribe

print(f"Connecting to {ENDPOINT}:{PORT}...")
try:
    client.connect(ENDPOINT, PORT, keepalive=60)
except Exception as e:
    print(f"FAILED to connect: {e}")
    exit(1)

print("Waiting for messages... (Ctrl+C to exit)")
print(f"Topic: {TOPIC}")
print("-" * 50)

try:
    client.loop_forever()
except KeyboardInterrupt:
    print("\nExiting.")
    client.disconnect()
