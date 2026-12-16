"""What a photo carries besides its picture, read and cleaned with the standard library (2026-12-15, step 4).

- `taken_ms(data)`: when a camera says it took the photo (EXIF DateTimeOriginal, with OffsetTimeOriginal when the
  camera wrote one; without it, this computer's time zone), in ms since 1970, or None.
- `orientation(data)`: the EXIF orientation (1 to 8), or None.
- `size(data)`: a JPEG's or a PNG's width and height.
- `clean_jpeg(data)`: the same picture without its hidden details (EXIF with a place and a camera's serial number,
  XMP, IPTC, comments): only the orientation is kept, so the picture still shows the right way up. Colours (ICC) stay.

Only the picture leaves this computer, with the name and the time a bridge gives it (devices/PROTOCOL.md, section 4).
"""

import calendar
import struct
import time

_SOI = b"\xff\xd8"
# Segments that only carry details about a photo, never the picture: APP1 (EXIF, XMP), APP13 (IPTC), COM.
_DROP = {0xE1, 0xED, 0xFE}


def _segments(data):
    """(marker, start, end) of each JPEG segment before the picture's data starts (SOS), or None when not a JPEG."""
    if not data.startswith(_SOI):
        return None
    out = []
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker == 0xDA or 0xD0 <= marker <= 0xD9:  # the picture starts (or a marker without a length)
            out.append((marker, i, None))
            return out
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if length < 2 or i + 2 + length > len(data):
            return None
        out.append((marker, i, i + 2 + length))
        i += 2 + length
    return None


def _exif_tiff(data):
    """The TIFF block inside the first EXIF segment, or None."""
    for marker, start, end in _segments(data) or []:
        if marker == 0xE1 and end and data[start + 4:start + 10] == b"Exif\x00\x00":
            return data[start + 10:end]
    return None


def _ifd(tiff, offset, order):
    """{tag: (type, count, value bytes or offset bytes)} of one IFD."""
    entries = {}
    if offset + 2 > len(tiff):
        return entries
    count = struct.unpack(order + "H", tiff[offset:offset + 2])[0]
    for n in range(min(count, 200)):
        at = offset + 2 + n * 12
        if at + 12 > len(tiff):
            break
        tag, kind, items = struct.unpack(order + "HHI", tiff[at:at + 8])
        entries[tag] = (kind, items, tiff[at + 8:at + 12])
    return entries


def _ascii(tiff, entry, order):
    kind, items, raw = entry
    if kind != 2 or items < 1 or items > 64:
        return None
    if items <= 4:
        value = raw[:items]
    else:
        offset = struct.unpack(order + "I", raw)[0]
        value = tiff[offset:offset + items]
    return value.split(b"\x00", 1)[0].decode("ascii", "replace").strip()


def _read(data):
    """(DateTimeOriginal, OffsetTimeOriginal, Orientation) as the camera wrote them, each or None."""
    tiff = _exif_tiff(data)
    if not tiff or len(tiff) < 8 or tiff[:2] not in (b"II", b"MM"):
        return None, None, None
    order = "<" if tiff[:2] == b"II" else ">"
    ifd0 = _ifd(tiff, struct.unpack(order + "I", tiff[4:8])[0], order)
    orientation = None
    if 0x0112 in ifd0 and ifd0[0x0112][0] == 3:
        orientation = struct.unpack(order + "H", ifd0[0x0112][2][:2])[0]
    taken, offset = None, None
    if 0x8769 in ifd0:
        exif = _ifd(tiff, struct.unpack(order + "I", ifd0[0x8769][2])[0], order)
        if 0x9003 in exif:
            taken = _ascii(tiff, exif[0x9003], order)
        if 0x9011 in exif:
            offset = _ascii(tiff, exif[0x9011], order)
    if not taken and 0x0132 in ifd0:  # the file's own date, when the camera wrote no "taken"
        taken = _ascii(tiff, ifd0[0x0132], order)
    return taken, offset, orientation if orientation in range(1, 9) else None


def taken_ms(data):
    """When the camera took it, in ms since 1970, or None (no EXIF date, or one that doesn't read)."""
    try:
        taken, offset, _ = _read(bytes(data))
        if not taken or len(taken) < 19:
            return None
        parts = time.strptime(taken[:19], "%Y:%m:%d %H:%M:%S")
        if offset and len(offset) == 6 and offset[0] in "+-" and offset[3] == ":":
            seconds = (int(offset[1:3]) * 60 + int(offset[4:6])) * 60 * (1 if offset[0] == "+" else -1)
            # timegm reads the wall time as UTC; the camera's offset says how far its clock was from UTC.
            return int((calendar.timegm(parts) - seconds) * 1000)
        return int(time.mktime(parts) * 1000)
    except (ValueError, OverflowError, struct.error):
        return None


def orientation(data):
    try:
        return _read(bytes(data))[2]
    except struct.error:
        return None


_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def size(data):
    """(width, height) of a JPEG or a PNG from its header (no Pillow needed), else None."""
    data = bytes(data)
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    for marker, start, end in _segments(data) or []:
        if marker in _SOF and end and end - start >= 9:
            height, width = struct.unpack(">HH", data[start + 5:start + 9])
            return (width, height) if width and height else None
    return None


def _orientation_segment(value):
    """A minimal EXIF segment that says only the orientation."""
    tiff = b"MM\x00\x2a" + struct.pack(">I", 8) + struct.pack(">H", 1)
    tiff += struct.pack(">HHI", 0x0112, 3, 1) + struct.pack(">HH", value, 0) + struct.pack(">I", 0)
    body = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def clean_jpeg(data):
    """The picture without its hidden details (only the orientation is kept); other bytes come back as they were."""
    data = bytes(data)
    segments = _segments(data)
    if not segments:
        return data
    keep_orientation = orientation(data)
    out = [_SOI]
    rest = segments
    if segments[0][0] == 0xE0 and segments[0][2]:  # JFIF stays first
        out.append(data[segments[0][1]:segments[0][2]])
        rest = segments[1:]
    if keep_orientation not in (None, 1):
        out.append(_orientation_segment(keep_orientation))
    for marker, start, end in rest:
        if end is None:  # the picture's data, to the end
            out.append(data[start:])
            break
        if marker not in _DROP:
            out.append(data[start:end])
    return b"".join(out)
