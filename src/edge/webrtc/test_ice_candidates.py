import os
import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstWebRTC', '1.0')
gi.require_version('GstSdp', '1.0')
from gi.repository import Gst, GstWebRTC, GstSdp, GLib
import threading, time
from urllib.parse import urlsplit

Gst.init(None)
threading.Thread(target=GLib.MainLoop().run, daemon=True).start()

TURN_URL = os.environ["TURN_URL"]  # turn://<user>:<pass>@<coturn-ip>:3478 (creds: Secrets Manager auto-heal/turn-credentials)
STUN_URL = os.environ["STUN_URL"]  # stun://<coturn-ip>:3478


def server_only(url):
    """scheme://host:port with any embedded credentials dropped (never print the TURN password)."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}:{parts.port}"


print(f"TURN server: {server_only(TURN_URL)}")
print(f"STUN server: {server_only(STUN_URL)}")
print()

pipe = Gst.Pipeline.new('test')
src = Gst.ElementFactory.make('videotestsrc', 'src')
src.set_property('pattern', 'ball')
convert = Gst.ElementFactory.make('videoconvert')
enc = Gst.ElementFactory.make('vp8enc')
enc.set_property('deadline', 1)
pay = Gst.ElementFactory.make('rtpvp8pay')
pay.set_property('pt', 96)
webrtc = Gst.ElementFactory.make('webrtcbin', 'sendrecv')

# Set both STUN and TURN
webrtc.set_property('stun-server', STUN_URL)
webrtc.set_property('turn-server', TURN_URL)

for e in [src, convert, enc, pay, webrtc]:
    pipe.add(e)
src.link(convert)
convert.link(enc)
enc.link(pay)
pay.link(webrtc)

candidates = []
def on_ice(element, mlineindex, candidate):
    candidates.append(candidate)
    ctype = 'RELAY' if 'relay' in candidate else 'srflx' if 'srflx' in candidate else 'host' if 'host' in candidate else 'other'
    print(f"  ICE [{ctype}]: {candidate[:100]}", flush=True)

webrtc.connect('on-ice-candidate', on_ice)

def on_ice_state(element, pspec):
    state = element.get_property('ice-gathering-state')
    print(f"  ICE gathering state: {state}", flush=True)
webrtc.connect('notify::ice-gathering-state', on_ice_state)

pipe.set_state(Gst.State.PLAYING)
time.sleep(2)

# Create offer
print("Creating offer...", flush=True)
promise = Gst.Promise.new()
webrtc.emit('create-offer', None, promise)
promise.wait()
reply = promise.get_reply()
offer = reply.get_value('offer')

if not offer:
    print("ERROR: Failed to create offer")
    pipe.set_state(Gst.State.NULL)
    exit(1)

# SET LOCAL DESCRIPTION - this triggers ICE gathering in libnice 0.1.18
print("Setting local description (triggers ICE gathering)...", flush=True)
webrtc.emit('set-local-description', offer, None)

sdp = offer.sdp.as_text()
print("\nOffer SDP ICE lines:")
for line in sdp.split('\r\n'):
    if 'candidate' in line or 'ice' in line.lower():
        print(f"  {line}")

print("\nWaiting 10s for trickled ICE candidates...", flush=True)
time.sleep(10)

relay = [c for c in candidates if 'relay' in c]
srflx = [c for c in candidates if 'srflx' in c]
host = [c for c in candidates if 'host' in c]
print(f"\n{'='*50}")
print(f"Results: host={len(host)}, srflx={len(srflx)}, relay={len(relay)}, total={len(candidates)}")
if relay:
    print(f"SUCCESS - Relay candidates found!")
    for r in relay:
        print(f"  {r}")
elif srflx:
    print(f"PARTIAL - STUN works (srflx found) but TURN relay failed")
elif host:
    print(f"PARTIAL - Only host candidates. STUN/TURN server unreachable from libnice")
else:
    print(f"FAILED - No candidates at all. libnice ICE agent not gathering.")

pipe.set_state(Gst.State.NULL)
