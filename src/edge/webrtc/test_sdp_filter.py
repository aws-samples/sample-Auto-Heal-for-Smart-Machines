"""Offline tests for webrtc_master.filter_sdp_candidates: python3 src/edge/webrtc/test_sdp_filter.py"""
import os
import sys
from unittest import mock

for m in ("boto3", "numpy", "cv2", "aiortc", "aiortc.contrib", "aiortc.contrib.media", "av",
          "aiohttp", "websockets", "yaml", "requests"):
    sys.modules.setdefault(m, mock.MagicMock())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from webrtc_master import filter_sdp_candidates  # noqa: E402

SDP = "\r\n".join([
    "v=0",
    "a=candidate:1 1 udp 2130706431 192.168.1.20 50000 typ host",
    "a=candidate:2 1 udp 2130706431 172.17.0.1 50001 typ host",
    "a=candidate:3 1 udp 1694498815 203.0.113.10 50002 typ srflx raddr 192.168.1.20 rport 50000",
    "a=candidate:4 1 udp 1694498815 198.51.100.7 50003 typ srflx raddr 172.17.0.1 rport 50001",
    "a=candidate:5 1 udp 2122260223 2001:db8::20 50004 typ host",
    "a=end-of-candidates",
])


def candidates(sdp):
    return [l.split()[0] for l in sdp.split("\r\n") if l.startswith("a=candidate:")]


def main():
    n = 0
    out = filter_sdp_candidates(SDP, [])
    assert candidates(out) == ["a=candidate:1", "a=candidate:3"], out
    n += 1
    print("  PASS  no allowlist: drops Docker bridge and IPv6 candidates")

    out = filter_sdp_candidates(SDP, ["203.0.113.10", "2001:db8::"])
    assert candidates(out) == ["a=candidate:3"], out
    n += 1
    print("  PASS  allowlist keeps only matching IPv4 candidates")

    assert out.startswith("v=0\r\n") and out.endswith("a=end-of-candidates")
    n += 1
    print("  PASS  non-candidate lines are kept in order")
    print(f"\npassed: {n}")


if __name__ == "__main__":
    main()
