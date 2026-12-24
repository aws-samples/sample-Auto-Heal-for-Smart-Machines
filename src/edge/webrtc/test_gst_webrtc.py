import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstWebRTC', '1.0')
from gi.repository import Gst, GstWebRTC, GLib
import threading, time

Gst.init(None)
threading.Thread(target=GLib.MainLoop().run, daemon=True).start()

pipe = Gst.Pipeline.new('test')
src = Gst.ElementFactory.make('videotestsrc', 'src')
src.set_property('pattern', 'ball')
convert = Gst.ElementFactory.make('videoconvert')
enc = Gst.ElementFactory.make('vp8enc')
enc.set_property('deadline', 1)
pay = Gst.ElementFactory.make('rtpvp8pay')
pay.set_property('pt', 96)
webrtc = Gst.ElementFactory.make('webrtcbin', 'sendrecv')

for e in [src, convert, enc, pay, webrtc]:
    pipe.add(e)

print(f'src->convert: {src.link(convert)}')
print(f'convert->enc: {convert.link(enc)}')
print(f'enc->pay: {enc.link(pay)}')

# Try linking pay directly to webrtcbin
ret = pay.link(webrtc)
print(f'pay->webrtc direct link: {ret}')

if not ret:
    # Try pad-based linking
    pay_src = pay.get_static_pad('src')
    # Check what pads webrtcbin has
    print(f'webrtc pads: {[p.get_name() for p in webrtc.pads]}')
    print(f'webrtc pad templates: {[(t.name_template, t.direction) for t in webrtc.get_pad_template_list()]}')
    
    # Try get_compatible_pad
    compat = webrtc.get_compatible_pad(pay_src, None)
    print(f'compatible pad: {compat}')
    
    if compat:
        print(f'pad link: {pay_src.link(compat)}')

pipe.set_state(Gst.State.PLAYING)
time.sleep(2)

state = pipe.get_state(0)
print(f'Pipeline state: {state}')

if state[0] != Gst.StateChangeReturn.FAILURE:
    promise = Gst.Promise.new()
    webrtc.emit('create-offer', None, promise)
    promise.wait()
    reply = promise.get_reply()
    if reply:
        offer = reply.get_value('offer')
        if offer:
            print(f'SUCCESS! OFFER CREATED! SDP length: {len(offer.sdp.as_text())}')
        else:
            print(f'No offer: {reply.to_string()}')
else:
    # Check bus for errors
    bus = pipe.get_bus()
    msg = bus.pop_filtered(Gst.MessageType.ERROR)
    if msg:
        err, debug = msg.parse_error()
        print(f'Pipeline error: {err.message}')
        print(f'Debug: {debug}')
    else:
        print('Pipeline failed but no error message on bus')

pipe.set_state(Gst.State.NULL)
