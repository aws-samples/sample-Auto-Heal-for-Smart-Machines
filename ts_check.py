import rclpy
from sensor_msgs.msg import Image

rclpy.init()
node = rclpy.create_node('ts_check')
color_ts = [None]
depth_ts = [None]
count = [0]

def color_cb(msg):
    color_ts[0] = msg.header.stamp.sec + msg.header.stamp.nanosec / 1e9
    if depth_ts[0]:
        diff = abs(color_ts[0] - depth_ts[0])
        count[0] += 1
        print(f'[{count[0]:3d}] Color: {color_ts[0]:.3f}  Depth: {depth_ts[0]:.3f}  Diff: {diff:.3f}s {"<< OUT OF SYNC" if diff > 0.5 else "OK"}')

def depth_cb(msg):
    depth_ts[0] = msg.header.stamp.sec + msg.header.stamp.nanosec / 1e9

node.create_subscription(Image, '/camera/color/image_raw', color_cb, 1)
node.create_subscription(Image, '/camera/depth/image_raw', depth_cb, 1)

print("Checking color/depth timestamp sync... (Ctrl+C to stop)")
print(f"{'':->70}")

try:
    rclpy.spin(node)
except KeyboardInterrupt:
    pass
finally:
    node.destroy_node()
    rclpy.shutdown()
