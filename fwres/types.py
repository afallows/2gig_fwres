"""fwres.types - shared dataclasses and the decoder contract for the GC2 explorer.

EVERY module in `fwres` imports from here. Pure standard library, no exceptions.

--------------------------------------------------------------------------------
THE DECODER CONTRACT
--------------------------------------------------------------------------------
A decoder module (bitmap.py, audio.py, font.py, ...) exposes exactly two names:

    def sniff(res: Resource) -> float      # 0.0-1.0 confidence it handles `res`
    def decode(res: Resource) -> Decoded*  # raises ValueError on failure

`sniff` must be cheap and must never raise: return 0.0 if unsure. `decode` may be
expensive and MUST raise ValueError (DecodeError below is a ValueError subclass)
with a human-readable message rather than returning something half-built.

Optional, used by the GUI when present:

    to_png(img: DecodedImage) -> bytes
    to_wav(a: DecodedAudio) -> bytes

Canonical implementations of both live in this module, so a decoder only needs its
own version if it wants to do something special (e.g. write a palette PNG).

font.py additionally may expose - the GUI probes for these in order:

    specimen(decoded) -> DecodedImage             # printable-ASCII sheet
    render_text(decoded, text: str) -> DecodedImage

screens.py may expose:

    list_screens(resources: list[Resource]) -> list[dict]

with each dict carrying at least {'name': str, 'confidence': float} and optionally
'widgets'/'layout' (JSON-able) and 'bitmaps' (list of resource names or ids).

--------------------------------------------------------------------------------
RECORD LAYOUT (confirmed against all three sample images)
--------------------------------------------------------------------------------
Every record starts with a 0x40-byte container header:

    +0x00 u32  magic 0x3377CC55
    +0x04 u32  size (whole record, including this header)
    +0x08 u32  word08: low half is CRC-16/X-25, bit31 is a load flag
    +0x0C u16  build_version
    +0x0E u16  resource_id
    +0x10 char name[0x2C]   NUL-padded; the manifest copy is truncated to 15 chars
    +0x3C u32  uncompressed_size  (0 => payload is stored raw)
    +0x40      payload

Evidence for the 0x40 boundary, GC2 1.19.4:

    SYS_BTN_Bitmap  @0x5D0C00  +0x3C 74 01 00 00   +0x40 78 9c 3d 90 ...
    icon_ui_securit @0x5C3C00  +0x3C 86 08 00 00   +0x40 78 9c 75 56 ...
    helvetica_14_bo @0x4F3600  +0x3C 00 6e 00 00   +0x40 78 9c ed 5d ...
    abort           @0x7B7200  +0x3C 00 00 00 00   +0x40 80 80 80 80 ...

All 320 bitmaps and all 5 class-3 fonts in GC2 1.19.4 (and 323 + 5 in GC2e 1.24)
have a zlib stream at +0x40 and a non-zero size at +0x3C; all 328 audio records
have neither.  `Resource.payload` is the bytes from +0x40 onwards, still
compressed; use `Resource.data()` to get the decompressed bytes.

Code tasks (resource_id < 0x1000) reuse +0x00..+0x1F but then carry the task
descriptor at +0x40 (priority/entry/stack/...), so `uncompressed_size` is not
meaningful for them and `payload` is simply "everything after the fixed header".
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# sys.path guard. This file is REQUIRED by the brief to be called `types.py`,
# which shadows the stdlib `types` module whenever the directory it lives in
# ends up on sys.path - as it does for `python fwres/types.py`. Python then
# fails deep inside the stdlib (dataclasses -> re -> enum -> `from types import
# MappingProxyType`). Rewriting sys.path[0] to the PARENT directory fixes both
# `python fwres/types.py` and `python fwres/app.py`, and is a no-op under
# `python -m fwres.types`. Only the built-in `sys` module is touched, because
# importing anything else here would already be too late.
# ---------------------------------------------------------------------------
import sys as _sys

_here = __file__.replace("\\", "/").rsplit("/", 1)[0]
if _sys.path and _sys.path[0].replace("\\", "/").rstrip("/") == _here:
    _sys.path[0] = _here.rsplit("/", 1)[0] or "."
    _sys.modules.pop("types", None)          # drop a partial self-import, if any

import struct
import zlib
from dataclasses import dataclass, field

__all__ = [
    "MAGIC", "HEADER_SIZE", "NAME_OFFSET", "NAME_SIZE", "USIZE_OFFSET",
    "KINDS", "DecodeError", "Resource", "DecodedImage", "DecodedAudio",
    "kind_for_id", "refine_kind", "class_label", "crc16_x25", "to_png",
    "to_wav", "rgba_from_rgb565", "checkerboard",
]

MAGIC = 0x3377CC55
HEADER_SIZE = 0x40
NAME_OFFSET = 0x10
NAME_SIZE = 0x2C
USIZE_OFFSET = 0x3C

#: The only values `Resource.kind` may take. Decoders switch on these, so the set
#: is closed; finer detail goes in `header['class_label']`.
KINDS = ("code", "audio", "bitmap", "font", "radio", "other")

_NIBBLE_KIND = {0x1: "audio", 0x2: "bitmap", 0x3: "font", 0x7: "radio"}

_CLASS_LABEL = {
    0x0: "code task",
    0x1: "recorded speech",
    0x2: "bitmap",
    0x3: "bitmap font",
    0x4: "string/vocabulary table",
    0x5: "colour table",
    0x6: "misc (outline font / xcvr fw / build info)",
    0x7: "radio-modem overlay",
}


class DecodeError(ValueError):
    """Raised by `decode()`. A ValueError subclass so `except ValueError` works."""


# --------------------------------------------------------------------------- CRC

_CRC_TABLE: list[int] = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0x8408 if _c & 1 else _c >> 1
    _CRC_TABLE.append(_c)
del _i, _c


def crc16_x25(data: bytes) -> int:
    """CRC-16/X-25, table driven. Residue over a whole valid record is 0.

    Same polynomial/result as s2build.container.crc16_x25 but ~50x faster, which
    matters when the GUI verifies all 685 records at load time (0.44s vs ~25s).
    """
    crc = 0xFFFF
    table = _CRC_TABLE
    for b in data:
        crc = (crc >> 8) ^ table[(crc ^ b) & 0xFF]
    return crc ^ 0xFFFF


# ---------------------------------------------------------------- classification

def kind_for_id(resource_id: int) -> str:
    """Map a resource_id to one of KINDS using only the high nibble.

    Core itself does `and r2,r2,#0xF000; lsr #12`, so this is the panel's own rule.
    Anything below 0x1000 is a code task regardless of nibble.
    """
    if resource_id < 0x1000:
        return "code"
    return _NIBBLE_KIND.get((resource_id >> 12) & 0xF, "other")


def refine_kind(kind: str, name: str, payload: bytes) -> str:
    """Second pass that can only ever promote an 'other' record.

    Justification: `HelveticaLTStd_Roman` has resource_id 0x6000, so the nibble rule
    calls it 'other', but its payload begins with `OTTO` - it is a real OpenType/CFF
    outline font and belongs in the Fonts group. Nothing else is reclassified.
    """
    if kind != "other":
        return kind
    if payload[:4] in (b"OTTO", b"true", b"ttcf", b"\x00\x01\x00\x00"):
        return "font"
    return kind


def class_label(resource_id: int) -> str:
    """Human-readable description of the resource class, for the detail pane."""
    if resource_id == 0x6FFF:
        return "build info"
    if resource_id == 0x6FFE:
        return "transceiver firmware"
    if resource_id < 0x1000:
        return "code task"
    return _CLASS_LABEL.get((resource_id >> 12) & 0xF, "unknown class")


# ---------------------------------------------------------------------- payloads

@dataclass
class Resource:
    """One record from the firmware container.

    The first eight fields are the agreed cross-module contract and are positional
    in that order. `raw` is an optional extra (full record bytes, header included)
    that decoders may use when they need to look back into the header.
    """

    index: int
    resource_id: int
    kind: str                 # one of KINDS
    name: str
    flash_start: int
    size: int
    payload: bytes            # record bytes AFTER the 0x40 container header
    header: dict              # parsed container header fields
    raw: bytes = b""          # whole record including header ('' if not supplied)

    # -- convenience ---------------------------------------------------------
    @property
    def end(self) -> int:
        return self.flash_start + self.size

    @property
    def compressed(self) -> bool:
        """True when the payload is a zlib stream (uncompressed_size non-zero)."""
        return bool(self.header.get("uncompressed_size")) and self.payload[:1] == b"\x78"

    def data(self) -> bytes:
        """Payload with the zlib layer removed if there is one.

        Raises DecodeError if the stream is present but corrupt, so callers get a
        clear message instead of a bare zlib.error.
        """
        if not self.compressed:
            return self.payload
        try:
            out = zlib.decompress(self.payload)
        except zlib.error as exc:
            raise DecodeError(f"{self.name}: zlib stream is corrupt ({exc})") from exc
        want = self.header.get("uncompressed_size", 0)
        if want and len(out) != want:
            raise DecodeError(
                f"{self.name}: inflated to {len(out)} bytes but header +0x3C "
                f"says {want}"
            )
        return out

    def crc_ok(self) -> bool:
        """CRC-16/X-25 residue over the whole record must be 0. Needs `raw`."""
        return bool(self.raw) and crc16_x25(self.raw) == 0

    def __repr__(self) -> str:  # keep the big payloads out of tracebacks
        return (f"Resource(index={self.index}, resource_id=0x{self.resource_id:04X}, "
                f"kind={self.kind!r}, name={self.name!r}, "
                f"flash_start=0x{self.flash_start:X}, size={self.size}, "
                f"payload={len(self.payload)}B)")


@dataclass
class DecodedImage:
    width: int
    height: int
    rgba: bytes                       # width*height*4, straight (un-premultiplied)
    meta: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        want = self.width * self.height * 4
        if self.width <= 0 or self.height <= 0:
            raise DecodeError(f"bad image size {self.width}x{self.height}")
        if len(self.rgba) != want:
            raise DecodeError(
                f"rgba is {len(self.rgba)} bytes, expected {want} "
                f"for {self.width}x{self.height}"
            )

    def __repr__(self) -> str:
        return f"DecodedImage({self.width}x{self.height}, meta={self.meta})"


@dataclass
class DecodedAudio:
    sample_rate: int
    channels: int
    sample_width: int                 # BYTES per sample: 1 or 2
    pcm: bytes                        # signed little-endian PCM
    meta: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.sample_width not in (1, 2):
            raise DecodeError(f"sample_width must be 1 or 2, got {self.sample_width}")
        if self.channels < 1:
            raise DecodeError(f"channels must be >= 1, got {self.channels}")
        if self.sample_rate <= 0:
            raise DecodeError(f"sample_rate must be > 0, got {self.sample_rate}")

    @property
    def frames(self) -> int:
        return len(self.pcm) // (self.sample_width * self.channels)

    @property
    def duration(self) -> float:
        return self.frames / float(self.sample_rate)

    def __repr__(self) -> str:
        return (f"DecodedAudio({self.sample_rate}Hz, {self.channels}ch, "
                f"{self.sample_width * 8}-bit, {self.duration:.3f}s)")


# ------------------------------------------------------------------- converters

def to_png(img: DecodedImage) -> bytes:
    """Encode a DecodedImage as an RGBA8888 PNG. zlib + struct only."""
    stride = img.width * 4
    raw = bytearray()
    for y in range(img.height):
        raw.append(0)                                     # filter type 0 (None)
        raw += img.rgba[y * stride:(y + 1) * stride]

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", img.width, img.height,
                                         8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


def to_wav(a: DecodedAudio) -> bytes:
    """Wrap DecodedAudio in a RIFF/WAVE container.

    `pcm` is signed by contract, but RIFF requires 8-bit samples to be UNSIGNED,
    so 8-bit data is biased by 128 on the way out. 16-bit passes through.
    """
    pcm = a.pcm
    if a.sample_width == 1:
        pcm = bytes((b + 128) & 0xFF for b in pcm)
    block = a.channels * a.sample_width
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, a.channels, a.sample_rate,
                      a.sample_rate * block, block, a.sample_width * 8)
    if len(pcm) & 1:                                      # RIFF chunks are padded
        data = struct.pack("<4sI", b"data", len(pcm)) + pcm + b"\x00"
    else:
        data = struct.pack("<4sI", b"data", len(pcm)) + pcm
    body = b"WAVE" + fmt + data
    return struct.pack("<4sI", b"RIFF", len(body)) + body


# ----------------------------------------------------------------- pixel helpers

def rgba_from_rgb565(data: bytes, count: int, *, big_endian: bool = False,
                     alpha: int = 255) -> bytes:
    """Expand `count` RGB565 pixels to RGBA8888 with 8-bit-correct replication.

    The panel's Color_Table (resource 0x5000) stores entries like 0xFFFF (white) and
    0x8410 (mid grey), which is RGB565, so this is the expected pixel format.
    """
    out = bytearray(count * 4)
    order = ">H" if big_endian else "<H"
    for i in range(count):
        (v,) = struct.unpack_from(order, data, i * 2)
        r = (v >> 11) & 0x1F
        g = (v >> 5) & 0x3F
        b = v & 0x1F
        o = i * 4
        out[o] = (r << 3) | (r >> 2)
        out[o + 1] = (g << 2) | (g >> 4)
        out[o + 2] = (b << 3) | (b >> 2)
        out[o + 3] = alpha
    return bytes(out)


def checkerboard(rgba: bytes, width: int, height: int, cell: int = 8,
                 light: int = 0x99, dark: int = 0x66) -> bytes:
    """Composite straight RGBA over a checkerboard, returning opaque RGBA.

    Done in Python rather than relying on Tk photo alpha so the alpha channel is
    displayed identically everywhere and exports match what is on screen.
    """
    out = bytearray(rgba)
    for y in range(height):
        row = y * width * 4
        ydark = (y // cell) & 1
        for x in range(width):
            o = row + x * 4
            a = out[o + 3]
            if a == 255:
                continue
            bg = dark if (((x // cell) & 1) ^ ydark) else light
            if a == 0:
                out[o] = out[o + 1] = out[o + 2] = bg
            else:
                ia = 255 - a
                out[o] = (out[o] * a + bg * ia) // 255
                out[o + 1] = (out[o + 1] * a + bg * ia) // 255
                out[o + 2] = (out[o + 2] * a + bg * ia) // 255
            out[o + 3] = 255
    return bytes(out)


if __name__ == "__main__":
    # Self-test: exercise every public helper without needing a firmware image.
    img = DecodedImage(2, 2, bytes([255, 0, 0, 255, 0, 255, 0, 128,
                                    0, 0, 255, 0, 255, 255, 255, 255]))
    png = to_png(img)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and b"IEND" in png
    flat = checkerboard(img.rgba, 2, 2, cell=1)
    assert len(flat) == 16 and all(flat[i] == 255 for i in (3, 7, 11, 15))

    aud = DecodedAudio(8000, 1, 1, bytes([0, 10, -10 & 0xFF, 0]))
    wav = to_wav(aud)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    assert abs(aud.duration - 4 / 8000) < 1e-9

    assert crc16_x25(b"123456789") == 0x906E, hex(crc16_x25(b"123456789"))
    assert kind_for_id(0x0001) == "code" and kind_for_id(0x1002) == "audio"
    assert kind_for_id(0x2001) == "bitmap" and kind_for_id(0x3002) == "font"
    assert kind_for_id(0x7000) == "radio" and kind_for_id(0x6000) == "other"
    assert refine_kind("other", "HelveticaLTStd_Roman", b"OTTO\x00") == "font"
    assert rgba_from_rgb565(struct.pack("<H", 0xFFFF), 1) == b"\xff\xff\xff\xff"

    print("fwres.types: all self-tests pass")
    print(f"  KINDS          {KINDS}")
    print(f"  HEADER_SIZE    0x{HEADER_SIZE:02X}")
    print(f"  CRC-16/X-25    check value over '123456789' = 0x906E (correct)")
