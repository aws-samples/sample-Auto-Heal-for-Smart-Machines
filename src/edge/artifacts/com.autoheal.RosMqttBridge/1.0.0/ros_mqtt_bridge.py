#!/usr/bin/env python3
import json
import time
import threading
import ssl
import glob
import yaml
import rclpy
from rclpy.node import Node
from rclpy.serialization import deserialize_message
from rosidl_runtime_py.utilities import get_message
from rosidl_runtime_py import message_to_ordereddict
import paho.mqtt.client as mqtt

TOPICS = ['/battery', '/imu/data_raw', '/odom_raw', '/scan0', '/scan1', '/arm6_joints', '/arm_joint']
MQTT_PREFIX = 'auto-heal'
PUBLISH_INTERVAL = 2.0
# Per-topic minimum interval between MQTT publishes. /arm6_joints is event-driven
# (one message per arm command, a few per pick) — never throttle it, or the FINAL
# pose of a quick sequence is dropped and the digital twin stays stale.
PUBLISH_INTERVALS = {'/arm6_joints': 0.0, '/arm_joint': 0.0}
ARM_TOPIC = '/arm6_joints'
ARM_HEARTBEAT_S = 5.0   # re-send the latest arm pose so newly opened viewers sync
GG_CONFIG = '/etc/greengrass/config.yaml'


def load_gg_config():
    with open(GG_CONFIG, 'r') as f:
        config = yaml.safe_load(f)
    system = config.get('system', {})
    services = config.get('services', {})
    nucleus = (
        services.get('aws.greengrass.NucleusLite', {}).get('configuration', {})
        or services.get('aws.greengrass.Nucleus', {}).get('configuration', {})
    )
    return {
        'endpoint': nucleus.get('iotDataEndpoint'),
        'cert': system.get('certificateFilePath'),
        'key': system.get('privateKeyPath'),
        'ca': system.get('rootCaPath'),
        'thing_name': system.get('thingName'),
    }


def create_mqtt_client(config):
    # Client id MUST be unique. The bare thing name collides with the Greengrass
    # nucleus's own IoT MQTT connection (which connects as the thing name), causing
    # a DUPLICATE_CLIENT_ID war: the two kick each other off every ~2s, the bridge
    # never holds a connection, and ROS topics (e.g. /arm6_joints) stop reaching IoT
    # — which shows up as the digital twin going "not connected". Suffix the id so the
    # bridge has its OWN client id (same pattern as gst_webrtc_master's "-webrtc-master").
    client = mqtt.Client(client_id=f"{config['thing_name']}-rosbridge")
    client.connected = False

    def on_connect(c, userdata, flags, rc):
        client.connected = True
        print(f"MQTT connected with rc={rc}", flush=True)

    client.on_connect = on_connect
    client.tls_set(
        ca_certs=config['ca'],
        certfile=config['cert'],
        keyfile=config['key'],
        tls_version=ssl.PROTOCOL_TLSv1_2,
    )
    client.connect(config['endpoint'], 8883)
    client.loop_start()
    for _ in range(30):
        if client.connected:
            break
        time.sleep(0.5)
    return client


def publish_temperature(mqtt_client):
    """Publish all READABLE thermal zones every 5 s.

    On the Orin some zones (thermal_zone2-4 on this robot) can't be read at all —
    the read itself raises ("can't concat NoneType to bytes"). Previously a
    single bad zone aborted the whole reading, so temperature was never
    published and the error flooded syslog every 5 s. Read each zone on its
    own, log an unreadable one ONCE and skip it from then on.
    """
    mqtt_topic = f"{MQTT_PREFIX}/temperature"
    print(f"Starting temperature monitor -> {mqtt_topic}", flush=True)
    unreadable = set()
    while True:
        temps = {}
        for path in sorted(glob.glob('/sys/class/thermal/thermal_zone*/temp')):
            zone = path.split('/')[-2]
            if zone in unreadable:
                continue
            try:
                with open(path) as f:
                    value = round(int(f.read().strip()) / 1000.0, 1)
            except Exception as e:  # noqa: BLE001 - driver-level read failure
                unreadable.add(zone)
                print(f"Temperature: {zone} unreadable ({e}); skipping it", flush=True)
                continue
            try:
                with open(path.rsplit('/', 1)[0] + '/type') as f:
                    zone = f"{zone}:{f.read().strip()}"
            except Exception:  # noqa: BLE001
                pass
            temps[zone] = value
        if temps:
            try:
                payload = json.dumps({'topic': 'temperature', 'timestamp': time.time(), 'data': temps})
                mqtt_client.publish(mqtt_topic, payload, qos=1)
            except Exception as e:  # noqa: BLE001
                print(f"Error publishing temperature: {e}", flush=True)
        time.sleep(5.0)


class RosMqttBridge(Node):
    def __init__(self, mqtt_client):
        super().__init__('ros_mqtt_bridge')
        self.mqtt_client = mqtt_client
        self._last_publish = {t: 0.0 for t in TOPICS}
        # Latest message suppressed by the throttle, per topic — flushed when the
        # interval elapses so the LAST value of a burst always reaches IoT
        # (previously a leading-edge throttle silently dropped it).
        self._pending = {}
        self._lock = threading.Lock()
        # Last full arm pose (joint1..joint6, servo degrees) for the digital twin.
        self._arm_state = None
        self._pending_topics = set(TOPICS)
        self._discovery_timer = self.create_timer(5.0, self._discover_topics)
        self._flush_timer = self.create_timer(0.25, self._flush_pending)
        self._arm_heartbeat = self.create_timer(ARM_HEARTBEAT_S, self._publish_arm_heartbeat)

    def _discover_topics(self):
        if not self._pending_topics:
            self._discovery_timer.cancel()
            return
        # Get available topics and their types
        topic_names_and_types = self.get_topic_names_and_types()
        available = {name: types[0] for name, types in topic_names_and_types if name in self._pending_topics}
        for ros_topic, msg_type_str in available.items():
            self._subscribe_topic(ros_topic, msg_type_str)
            self._pending_topics.discard(ros_topic)
            print(f"Subscribed: {ros_topic} [{msg_type_str}]", flush=True)

    def _publish(self, ros_topic, data, now=None):
        now = now or time.time()
        mqtt_topic = f"{MQTT_PREFIX}{ros_topic}"
        payload = json.dumps({'topic': ros_topic, 'timestamp': now, 'data': data}, default=str)
        self.mqtt_client.publish(mqtt_topic, payload, qos=1)
        self._last_publish[ros_topic] = now

    def _flush_pending(self):
        now = time.time()
        with self._lock:
            due = [t for t in self._pending
                   if now - self._last_publish.get(t, 0.0) >= PUBLISH_INTERVALS.get(t, PUBLISH_INTERVAL)]
            items = [(t, self._pending.pop(t)) for t in due]
        for t, data in items:
            try:
                self._publish(t, data, now)
            except Exception as e:  # noqa: BLE001
                self.get_logger().error(f"Publish error on {t}: {e}")

    def _publish_arm(self):
        if self._arm_state is not None:
            self._publish(ARM_TOPIC, dict(self._arm_state))

    def _publish_arm_heartbeat(self):
        try:
            self._publish_arm()
        except Exception as e:  # noqa: BLE001
            self.get_logger().error(f"Arm heartbeat publish error: {e}")

    def _subscribe_topic(self, ros_topic, msg_type_str):
        msg_type = get_message(msg_type_str)

        if ros_topic == '/arm_joint':
            # Single-joint command (e.g. gripper-only id 6). Merge into the last full
            # pose and publish it on arm6_joints so the twin reflects it too.
            def arm_joint_cb(msg):
                try:
                    jid, val = int(getattr(msg, 'id', 0)), getattr(msg, 'joint', None)
                    if not 1 <= jid <= 6 or val is None:
                        return
                    if self._arm_state is None:
                        self._arm_state = {}
                    self._arm_state[f'joint{jid}'] = val
                    self._publish_arm()
                except Exception as e:  # noqa: BLE001
                    self.get_logger().error(f"Publish error on /arm_joint: {e}")
            self.create_subscription(msg_type, ros_topic, arm_joint_cb, 10)
            return

        def callback(msg, _topic=ros_topic):
            now = time.time()
            try:
                data = message_to_ordereddict(msg)
            except Exception as e:  # noqa: BLE001
                self.get_logger().error(f"Convert error on {_topic}: {e}")
                return
            if _topic == ARM_TOPIC:
                self._arm_state = dict(data)
            with self._lock:
                if now - self._last_publish.get(_topic, 0.0) < PUBLISH_INTERVALS.get(_topic, PUBLISH_INTERVAL):
                    self._pending[_topic] = data   # newest wins; flushed by _flush_pending
                    return
                self._pending.pop(_topic, None)
            try:
                self._publish(_topic, data, now)
            except Exception as e:  # noqa: BLE001
                self.get_logger().error(f"Publish error on {_topic}: {e}")

        self.create_subscription(msg_type, ros_topic, callback, 10)


def main():
    config = load_gg_config()
    print(f"Connecting to {config['endpoint']} as {config['thing_name']}", flush=True)
    mqtt_client = create_mqtt_client(config)

    threading.Thread(target=publish_temperature, args=(mqtt_client,), daemon=True).start()

    rclpy.init()
    node = RosMqttBridge(mqtt_client)
    print("ROS-MQTT bridge running", flush=True)
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
