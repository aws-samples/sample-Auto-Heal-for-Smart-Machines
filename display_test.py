import cv2
import rclpy
from sensor_msgs.msg import Image
from cv_bridge import CvBridge
import numpy as np

rclpy.init()
node = rclpy.create_node('display_test')
bridge = CvBridge()
frame = [None]

def color_cb(msg):
    frame[0] = bridge.imgmsg_to_cv2(msg, 'bgr8')

node.create_subscription(Image, '/camera/color/image_raw', color_cb, 1)

print("Display test - should show camera feed. Press 'q' to quit.")

try:
    while rclpy.ok():
        rclpy.spin_once(node, timeout_sec=0.01)
        if frame[0] is not None:
            cv2.imshow('display_test', frame[0])
        key = cv2.waitKey(30) & 0xFF
        if key == ord('q'):
            break
except KeyboardInterrupt:
    pass
finally:
    cv2.destroyAllWindows()
    node.destroy_node()
    rclpy.shutdown()
