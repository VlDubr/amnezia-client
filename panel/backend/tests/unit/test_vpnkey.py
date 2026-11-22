import base64
import json
import struct
import zlib

import pytest

from app.render.qr import qr_svg
from app.render.vpnkey import decode_vpn_key, encode_vpn_key


def test_roundtrip():
    obj = {"hostName": "203.0.113.10", "containers": [{"container": "amnezia-awg2"}], "dns1": "1.1.1.1"}
    key = encode_vpn_key(obj)
    assert key.startswith("vpn://") and "=" not in key and "+" not in key and "/" not in key[6:]
    assert decode_vpn_key(key) == obj


def test_payload_is_qcompress_format():
    obj = {"a": "б" * 50}
    raw = base64.urlsafe_b64decode(encode_vpn_key(obj)[6:] + "==")
    (length,) = struct.unpack(">I", raw[:4])
    payload = zlib.decompress(raw[4:])
    assert length == len(payload)
    assert json.loads(payload) == obj


def test_decode_accepts_qt_style_key():
    # qCompress(json): 4-byte big-endian length + zlib stream, base64url without padding, as ExportController emits
    data = json.dumps({"hostName": "h"}, indent=4).encode()
    qt = struct.pack(">I", len(data)) + zlib.compress(data, 8)
    key = "vpn://" + base64.urlsafe_b64encode(qt).decode().rstrip("=")
    assert decode_vpn_key(key) == {"hostName": "h"}


def test_decode_rejects_garbage():
    with pytest.raises(ValueError):
        decode_vpn_key("vpn://@@@")


def test_qr_svg():
    svg = qr_svg("vpn://abc")
    assert svg.lstrip().startswith("<?xml") or svg.lstrip().startswith("<svg")


def test_qr_svg_scales_and_has_a_light_background():
    svg = qr_svg("vpn://" + "A" * 900)
    assert "viewBox" in svg and 'width="' not in svg.split(">", 1)[0]
    assert "#fff" in svg


def test_qr_series_short_payload_is_one_plain_qr():
    from app.render.qr import qr_series

    frames = qr_series("tg://proxy?server=h&port=1&secret=ee00")
    assert frames == [qr_svg("tg://proxy?server=h&port=1&secret=ee00")]


def test_qr_series_chunks_long_keys_like_the_qt_client():
    from app.render.qr import qr_series

    key = "vpn://" + "A" * 2500
    frames = qr_series(key)
    assert len(frames) == 3  # ceil(2506 / 850)
    assert all(svg.lstrip().startswith("<svg") for svg in frames)


def test_qr_series_frame_format():
    import base64
    import struct

    from app.render.qr import CHUNK_BYTES, MAGIC, qr_series, qr_svg

    key = "vpn://" + "B" * (CHUNK_BYTES * 2 + 10)
    frames = qr_series(key)
    assert len(frames) == 3
    # the SVG is a pure function of the payload text, so re-render the expected Qt chunk frames and compare;
    # QDataStream << QByteArray prefixes the bytes with a 4-byte big-endian length (s >> chunk reads it back)
    raw = key.encode()
    for i in range(3):
        chunk = raw[i * CHUNK_BYTES:(i + 1) * CHUNK_BYTES]
        frame = struct.pack(">hBBI", MAGIC, 3, i, len(chunk)) + chunk
        expected = base64.urlsafe_b64encode(frame).decode().rstrip("=")
        assert frames[i] == qr_svg(expected)
        # parse the frame the way ImportController::parseQrCodeChunk does
        decoded = base64.urlsafe_b64decode(expected + "=" * (-len(expected) % 4))
        magic, count, index = struct.unpack(">hBB", decoded[:4])
        (length,) = struct.unpack(">I", decoded[4:8])
        assert (magic, count, index) == (MAGIC, 3, i)
        assert decoded[8:8 + length] == chunk and 8 + length == len(decoded)
