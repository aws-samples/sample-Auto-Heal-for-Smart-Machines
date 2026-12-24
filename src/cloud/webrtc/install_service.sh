#!/bin/bash
# Install WebRTC Viewer as a systemd service on the Cosmos 3 instance
set -e

INSTALL_DIR=/home/ubuntu/webrtc

echo "=== Installing WebRTC Viewer Service ==="

# Create install directory
mkdir -p "$INSTALL_DIR"

# Copy source
cp gst_webrtc_viewer.py "$INSTALL_DIR/"
cp requirements.txt "$INSTALL_DIR/"

# Create venv and install deps
if [ ! -d "$INSTALL_DIR/.venv" ]; then
    echo "Creating virtualenv..."
    python3 -m venv "$INSTALL_DIR/.venv"
fi

echo "Installing dependencies..."
# Exact pins for pip and the service dependencies (requirements.txt).
"$INSTALL_DIR/.venv/bin/pip" install --quiet pip==26.3
"$INSTALL_DIR/.venv/bin/pip" install --quiet -r "$INSTALL_DIR/requirements.txt"

# Install systemd service
echo "Installing systemd service..."
sudo cp webrtc-viewer.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable webrtc-viewer.service
sudo systemctl restart webrtc-viewer.service

echo ""
echo "=== Done ==="
echo "Status: sudo systemctl status webrtc-viewer"
echo "Logs:   sudo journalctl -u webrtc-viewer -f"
echo "Health: curl http://localhost:8001/health"
