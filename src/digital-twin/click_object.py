#!/usr/bin/env python3
"""
Click on the object in the first frame to get [X, Y] coordinates for SAM 2.
Displays the frame in a window - click the target object, then press 'q' to quit.
Coordinates are printed and saved to a file.
"""
import cv2
import sys

frame_path = sys.argv[1] if len(sys.argv) > 1 else "/home/ubuntu/object_swap_output/frames/00000.jpg"
clicks = []

def on_click(event, x, y, flags, param):
    if event == cv2.EVENT_LBUTTONDOWN:
        clicks.append((x, y))
        print(f"Clicked: [{x}, {y}]")
        # Draw marker
        cv2.circle(param, (x, y), 8, (0, 255, 0), 2)
        cv2.putText(param, f"({x},{y})", (x+10, y-10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0,255,0), 1)
        cv2.imshow("Click the object - press 'q' to finish", param)

frame = cv2.imread(frame_path)
h, w = frame.shape[:2]
print(f"Frame size: {w}x{h}")
print(f"Click on the object you want to swap. Press 'q' when done.\n")

cv2.imshow("Click the object - press 'q' to finish", frame)
cv2.setMouseCallback("Click the object - press 'q' to finish", on_click, frame)

while True:
    if cv2.waitKey(1) & 0xFF == ord('q'):
        break

cv2.destroyAllWindows()

if clicks:
    print(f"\n=== Use these coordinates in the pipeline ===")
    print(f"Point: [{clicks[-1][0]}, {clicks[-1][1]}]")
    # Save to file
    with open("/home/ubuntu/object_swap_output/click_point.txt", "w") as f:
        f.write(f"{clicks[-1][0]},{clicks[-1][1]}")
    print(f"Saved to ~/object_swap_output/click_point.txt")
    print(f"\nRe-run pipeline with:")
    print(f"  python3 ~/object_swap_pipeline.py --video ... --prompt ... --output ~/object_swap_output/ --point {clicks[-1][0]},{clicks[-1][1]}")
