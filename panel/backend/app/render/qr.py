"""QR codes for the AmneziaVPN app scanner (ImportController::parseQrCodeChunk).

The app accepts either one plain QR with the data itself, or a series of chunked QR codes: each chunk is
base64url(QDataStream: qint16 magic 1984, quint8 count, quint8 index, QByteArray chunk), exactly what the Qt
client's qrCodeUtils::generateQrCodeImageSeries emits. QDataStream serializes a QByteArray with a 4-byte
big-endian length prefix, so the frame is magic/count/index + len(chunk) + chunk bytes. A whole vpn:// key is
too dense to scan reliably, so keys ship as the chunk series; short payloads (service links) stay a single QR.
"""

import base64
import io
import math
import struct

import segno

MAGIC = 1984
# The Qt client splits at 850 bytes per chunk; keep the same size so the app's progress UI matches.
CHUNK_BYTES = 850
# Above this many bytes a single QR gets too dense for phone cameras; switch to the chunk series.
SINGLE_QR_MAX_BYTES = 850


def _svg(text: str) -> str:
    buf = io.BytesIO()
    # omitsize: a viewBox instead of a fixed width, so the page can scale it; light: scanners need a white
    # background even in a dark UI.
    segno.make(text, error="l", micro=False).save(buf, kind="svg", scale=4, border=2, xmldecl=False,
                                                  omitsize=True, light="#fff")
    return buf.getvalue().decode()


def qr_svg(text: str) -> str:
    """A single QR of the text itself (short links)."""
    return _svg(text)


def qr_series(text: str) -> list[str]:
    """QR codes the AmneziaVPN app can import: one plain QR for short payloads, otherwise the Qt chunk series."""
    data = text.encode()
    if len(data) <= SINGLE_QR_MAX_BYTES:
        return [_svg(text)]
    count = math.ceil(len(data) / CHUNK_BYTES)
    if count > 255:
        raise ValueError("payload too large for the app's QR chunk series")
    out = []
    for i in range(count):
        chunk = data[i * CHUNK_BYTES:(i + 1) * CHUNK_BYTES]
        # QDataStream << QByteArray writes a quint32 length before the bytes; the app's s >> chunk reads it.
        frame = struct.pack(">hBBI", MAGIC, count, i, len(chunk)) + chunk
        out.append(_svg(base64.urlsafe_b64encode(frame).decode().rstrip("=")))
    return out
