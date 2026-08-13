"""fwres.font - decoder for the GC2/GC2e bitmap font resources (resource_id 0x3xxx).

Pure standard library.  Nothing here is guessed: every field below was read out of
the UI task's own code and then re-validated against the bytes of all three sample
images (see "EVIDENCE" and the `__main__` self-test).

================================================================================
COVERAGE (run `python fwres/font.py` to reproduce every number below)
================================================================================
15 of 15 class-3 records decode, 0 fail: 5 fonts x 3 images, and all five are
byte-identical across GC2 1.19.4, GC2e 1.24 and GC2 1.19.3.1 (SHA-256 over both
the inflated body and over every glyph's metrics + bitmap gives one hash each).

    helvetica_12_Font       0x3000  cell 18  asc 14  desc 4
    helvetica_12_bold_Font  0x3001  cell 18  asc 14  desc 4
    helvetica_14_bold_Font  0x3002  cell 22  asc 18  desc 4
    helvetica_10_bold_Font  0x3003  cell 15  asc 12  desc 3
    helvetica_24_bold_Font  0x3004  cell 37  asc 30  desc 7

Each font is 5 blocks / 450 declared codepoints, of which 230 have a non-zero
width.  Printable ASCII is 95/95 in every font.  The 220 zero-width entries are
holes the font compiler left in ranges it emitted wholesale - e.g. U+2013..U+203A
declares 40 codepoints and fills 15 (the dashes, the six smart quotes, dagger,
double dagger, bullet, ellipsis, per-mille and the two single guillemets).  Note
that "has ink" is not the same as "has a real glyph": U+20B5 and U+20BA carry
.notdef boxes, so U+20AC..U+20BA has 3 inked entries, not just the euro.

The 1 OpenType resource per image (HelveticaLTStd_Roman, 0x6000) is exported, not
decoded - see NOT HANDLED HERE.  `sniff()` over all 685 / 690 / 685 records of the
three images scores 15 at 1.00, 3 at 0.25 (the OpenType ones) and 2042 at 0.00,
with no record scoring >= 0.5 that then fails to decode.

================================================================================
CONTAINER
================================================================================
A font record is an ordinary data record: 0x40-byte container header, `u32
uncompressed_size` at +0x3C, and a zlib stream at +0x40.  Bit 15 of the halfword at
+0x0A is the "payload is compressed" flag - the UI loader tests exactly that:

    0036C8A4  ldrh r2, [r5, #0xa]
    0036C8A8  ands r2, r2, #0x8000        ; compressed?
    0036C8AC  beq  #0x36ca3c              ; no -> store raw
    0036C8B0  ldr  r3, [r5, #0x3c]        ; yes -> uncompressed length
              ... "compressed Font Resource %d detected -- uncomp len %08X"
              ... "failed to puff font resource %d  status %d"   (zlib's `puff`)

All 5 fonts and all 320 bitmaps in GC2 1.19.4 have the bit set and inflate to
exactly the length at +0x3C; all 328 audio records have it clear.

================================================================================
INFLATED LAYOUT - a singly-linked list of "blocks", each covering a codepoint range
================================================================================
    +0x00 u8   version                  always 5
    +0x01 u8   ascent                   baseline distance from top of the line box
    +0x02 u8   descent
    +0x03 u8   rows                     scanlines actually stored in this block
    +0x04 u8   y_offset                 blank rows above the stored strip
    +0x05 u8   unk_05                   blank rows below; rows+y_offset+unk_05 == cell
    +0x06 u8   cell_height              == ascent + descent
    +0x07 u8   pad                      0xCD (MSVC uninitialised-heap fill)
    +0x08 u16  stride                   BYTES per scanline of the strip
    +0x0A u16  first_codepoint
    +0x0C u16  last_codepoint
    +0x0E u16  pad                      0xCDCD
    +0x10 u32  offsets_len              -> becomes a pointer at runtime
    +0x14 u32  next                     non-zero => another block follows
    +0x18 u32  bitmap_len               -> becomes a pointer at runtime
    +0x1C      u16 offsets[n + 1]       n = last - first + 1, padded to 4 bytes
               u8  strip[rows * stride] 4bpp, row-major, padded to 4 bytes

Every glyph of the block lives side by side in ONE strip.  Glyph i occupies pixel
columns [offsets[i], offsets[i+1]); its advance IS that width - the format carries
no separate advance, no left bearing and no kerning.

EVIDENCE - the loader turns the three u32 lengths into pointers in place, which is
what fixes the header size at 0x1C:

    0036C978  ldr  r0, [r3, #0x18]   ; bitmap_len
    0036C97C  ldr  ip, [r3, #0x10]   ; offsets_len
    0036C980  add  r4, r4, #0x1c     ; <-- header is 0x1C bytes
    0036C984  str  r4, [r3, #0x10]   ; @0x10 := &offsets
    0036C988  add  r4, r4, ip
    0036C98C  str  r4, [r3, #0x18]   ; @0x18 := &strip
    0036C990  add  r4, r4, r0
    0036C9A4  ldr  r2, [r3, #0x14]   ; @0x14 != 0 -> keep walking
    0036C9B0  bne  #0x36c974

EVIDENCE - glyph lookup and advance, in font_measure_string_width @ 0x36A834:

    0036A868  ldrh r5, [r1], #2      ; *cp++   (panel strings are UTF-16)
    0036A880  ldrh r6, [r0, #0xa]    ; first_codepoint
    0036A88C  ldrh r4, [r0, #0xc]    ; last_codepoint
    0036A898  ldr  r0, [r0, #0x14]   ; block = block->next
    0036A8A8  ldr  r4, [r0, #0x10]   ; offsets
    0036A8AC  sub  r0, r5, r6        ; idx = cp - first
    0036A8B4  lsr  r0, r0, #0xf      ; idx*2  (u16 entries)
    0036A8BC  ldrh r0, [r4, r0]      ; x0
    0036A8C0  ldrh r5, [r5, #2]      ; x1
    0036A8C4  sub  r0, r5, r0        ; advance = x1 - x0

EVIDENCE - 4bpp and row-major, in the glyph blitter @ 0x378248:

    00378330  ldr  r6, [sl, #0x18]      ; strip base
    00378338  add  r8, r6, r3, lsr #1   ; + (x0 >> 1)   <-- two pixels per byte
    00378340  ldrh r7, [sl, #8]         ; stride, in bytes
    00378348  mla  r3, r7, r6, r8       ; base + stride*row + x0/2  <-- row-major
    00378354  ldrb r7, [sl, #3]         ; rows

EVIDENCE - nibble order AND the *17 expansion, from the blitter's pixel loop.
This pass located the store itself, so neither is inferred any more:

    003783B4  tst   r3, #1              ; r3 = offsets[i] -> r7 = x0 & 1
    003783B8  movne r7, #1
    003783CC  ldrb  r3, [sl], #1        ; next strip byte
    003783FC  ands  r4, r4, #0xf        ; odd  x -> LOW  nibble
    00378408  lsrs  r4, r4, #4          ; even x -> HIGH nibble
    00378410  strh  r0, [r6]            ; r0 = the text colour halfword
    00378414  orr   r4, r4, r4, lsl #4  ; <-- v -> v*16 + v == v*17
    00378418  lsl   r4, r4, #8
    0037841C  strh  r4, [r6, #2]        ; coverage byte, into the surface's alpha

So a level of 15 becomes 0xFF exactly, and the destination surface is 4 bytes per
pixel (RGB565 colour halfword + coverage halfword), addressed through a table of
row pointers:

    0037839C  ldr r3, [r4, #8]          ; index of the first row held by the table
    003783D0  ldr r6, [r8, r4, lsl #2]  ; rowptr[y - first_row]
    003783D8  add r6, r6, r5, lsl #1    ; + x*2
    003783DC  add r6, r6, r5, lsl #1    ; + x*2  again  -> 4 bytes per pixel

EVIDENCE - @0x01 is the ascent and @0x06 the cell height, from the underline
drawer @ 0x36A05C (it puts the rule on the baseline and scales its thickness):

    0036A068  ldrsh r2, [sp, #0x1e]     ; y = top of the line box
    0036A06C  ldrb  r0, [r6, #1]        ; ascent
    0036A070  add   r2, r2, r0          ; y += ascent   -> the baseline
    0036A078  ldrb  r0, [r6, #6]        ; cell_height
    0036A080  lsr   r0, r0, #5          ; thickness = cell_height / 32
    0036A084  add   r0, r0, #1          ;           + 1

EVIDENCE - @0x03 is a per-block quantity that the font-wide height query maxes
over the chain, font_max_rows @ 0x36A7F8:

    0036A80C  ldrbne r0, [r1, #3]
    0036A818  ldrb   r2, [r1, #3] / cmp r2, r0 / movhi r0, r2
    0036A824  ldr    r1, [r1, #0x14]    ; block = block->next

NO SCALING: the blitter's inner loop advances the source by one byte per two
destination pixels and the destination by four bytes per pixel, with no fractional
accumulator anywhere, so the panel blits glyphs 1:1.  The five stored sizes are the
only text sizes it can produce.

================================================================================
THE 0x46A450 "CHARACTER-WIDTH TABLE" HINT - it is a SQRT SEED TABLE
================================================================================
The brief flagged a run of ASCII-looking bytes at GC2 0x46A450.  The real table
starts three bytes earlier, at 0x46A44C, is exactly 256 bytes, rises monotonically
from 0 to 255, and equals round(255 * sqrt(i/255)) == round(sqrt(255*i)) with a
maximum error of 1.  It is NOT a character-width table, and - correcting the first
pass of this module - it is NOT a gamma ramp used when blending text either.

It lives in UI_EXTENSION (the UI task's .data image, flash 0x467070 -> RAM
0x161B000), so its run-time address is 0x161E3DC.  That word appears exactly ONCE
in the whole 0x7B8000-byte image, in the literal pool at 0x36B054, and it is loaded
by exactly one instruction:

    0036A68C  ldr r0, [pc, #0x9c0]      ; -> 0x161E3DC, the table

which is the second instruction of the function at 0x36A680.  That function is a
32-bit integer square root: it range-reduces the argument in 2-bit steps, seeds
from the table, then runs two Newton iterations and one correction -

    0036A694  cmp   r5, #0x10000        ; range reduction, 2 bits at a time
    0036A6B0  ldrbge r0, [r0, r5, asr #24] / lslge r4, r0, #8     ; seed
    0036A6B8  ldrblt r0, [r0, r5, asr #22] / lsllt r4, r0, #7
    0036A6E0  bl    #0x452a28           ; __udivsi3:  n / x
    0036A6E8  add   r0, r4, r0 / add r0, r0, #1 / asr r4, r0, #1  ; x=(x+n/x+1)/2
    0036A6F8  bl    #0x452a28           ; second Newton step
    0036A708  mul   r0, r4, r4 / cmp r0, r5 / subgt r0, r4, #1    ; correction

Its six call sites are 0x3662E8, 0x406D70, 0x406DB0, 0x406F6C, 0x406FFC and
0x40703C - geometry code.  NONE of them is in the glyph/text path (0x378xxx,
0x37Axxx, 0x36A8xx), and the text path expands coverage with the plain
`orr r4, r4, r4, lsl #4` shown above, with no table lookup at all.  The gamma
reading in the first version of this module is therefore withdrawn.

Font metrics are NOT in the code at all: every width comes from the per-block
`offsets` table above.

================================================================================
@0x04 y_offset AND @0x05 unk_05 - what is and is not established
================================================================================
NUMERIC PROOF that @0x04 is the count of blank rows above the stored strip: every
one of the four small blocks holds glyphs that also exist in the big U+0020..U+0192
block in a different guise, and adding y_offset makes them land on exactly the same
scanlines.  Measured over all 5 fonts of all 3 images:

    helvetica_14_bold   U+2013 en dash   strip rows 8..9  + y_off 4  -> 12..13
                        U+002D hyphen    (main block, y_off 0)       -> 12..13
                        U+2019 r-quote   strip rows 0..4  + y_off 4  ->  4..8
                        U+0027 apostrophe                            ->  4..8
    helvetica_24_bold   U+2013 + 6 -> 20..22   vs U+002D -> 20..22
                        U+2019 + 6 ->  6..14   vs U+0027 ->  6..14

Without y_offset the dash would sit 2/4/6 rows too high in every font.  A second,
independent check: for all 75 blocks (5 fonts x 5 blocks x 3 images) the strip is a
TIGHT ink bounding box - strip row 0 and strip row rows-1 both carry ink for some
glyph.  Tight strip + proven top padding forces @0x05 to be the bottom padding, and
indeed rows + y_offset + unk_05 == cell_height in all 75.

WHAT IS STILL NOT PROVEN: no instruction that reads @0x04 or @0x05 was found.  A
census of every LDR/LDRB/LDRH immediate in the UI task shows that the whole glyph
family (0x378000-0x379000 and 0x37A900-0x37C200) reads ONLY @0x03, @0x08, @0x0A,
@0x0C, @0x10, @0x14, @0x18 - never @0x01, @0x02, @0x04, @0x05 or @0x06 - and the
font loader at 0x36C000-0x36D000 reads no byte fields at all.  The blitter is
handed a packed point (y << 16 | x) plus a clip rect and places strip row 0 at
screen row (arg1 >> 16) with no per-block adjustment, so if y_offset is applied it
must be applied by whichever routine chooses that y.  That routine was not
isolated.  @0x05 is in any case fully determined by @0x03, @0x04 and @0x06, so it
carries no information a decoder needs; it is kept as `unk_05` for that reason.

@0x07 and @0x0E..@0x0F are 0xCD / 0xCDCD in all 75 blocks - MSVC uninitialised-heap
fill from the PC-side font compiler.  Treated as reserved, not as proven-unused.
The version byte @0x00 is 5 in all 15 records; nothing else was ever seen, so the
parser rejects other values rather than guessing a header size.

================================================================================
NOT HANDLED HERE
================================================================================
`HelveticaLTStd_Roman` (resource_id 0x6000) is a real OpenType/CFF file stored
uncompressed at +0x40 (`OTTO` magic).  It is an outline font, not a bitmap font,
and rasterising CFF charstrings is out of scope; `extract_opentype()` hands the GUI
the bytes so it can offer "save as .otf".  `sniff()` returns a deliberately low
score for it so a future CFF decoder can outrank this module.

What the panel does with it is still unknown, but the search was done and came back
empty: the literal "HelveticaLTStd" occurs 5 times in the image and every one of
them is data - the manifest entry at 0x00AB60, the record header at 0x005D6610, and
three strings inside the OTF's own `name` table.  No code references it.  Its class
nibble is 6, and the only class-6 test in the image is `is_class6_and_not_0x6FFF`
at 0x0124A8 in CORE, which feeds a resource-ordering comparator, not a font loader.
The UI's font loader at 0x36C8A4 is reached for class 3 only.
"""

from __future__ import annotations

import os
import struct
import sys
import zlib

if __name__ == "__main__" and __package__ is None:      # allow `python fwres/font.py`
    # This directory holds types.py, which shadows the stdlib `types` module and
    # breaks dataclasses -> re -> enum. Remove the entry, don't just prepend.
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _root = os.path.dirname(_pkg_dir)
    sys.path[:] = [p for p in sys.path
                   if os.path.abspath(p or ".") != _pkg_dir]
    sys.path.insert(0, _root)
    sys.modules.pop("types", None)
    __package__ = "fwres"

# NOTE: `dataclasses` must be imported AFTER the sys.path repair above - it pulls in
# re -> enum -> `from types import ...`, which would otherwise find our types.py.
from dataclasses import dataclass, field

from .types import (
    HEADER_SIZE,
    MAGIC,
    DecodeError,
    DecodedImage,
    Resource,
    to_png,
)

__all__ = [
    "Glyph", "FontBlock", "DecodedFont",
    "sniff", "decode", "render_text", "specimen", "to_png",
    "extract_opentype", "is_opentype", "opentype_info",
    "BLOCK_HEADER_SIZE", "FONT_VERSION",
    "MAX_INFLATED", "MAX_BLOCKS", "MAX_CODEPOINTS", "MAX_STRIP_PIXELS",
    "MAX_RENDER_PIXELS",
]

BLOCK_HEADER_SIZE = 0x1C
FONT_VERSION = 5

# --------------------------------------------------------------------------------
# SAFETY LIMITS.  The GUI hands us whatever the user opened, which may be a
# truncated download, a hand-edited image or a deliberate bomb.  Nothing below is a
# format constraint - the real fonts are 1-2 orders of magnitude under every one of
# these - they exist so a malformed record raises DecodeError instead of hanging
# the Tk main loop or exhausting memory.  Largest real values, all three images:
#   inflated body 0x6E00 (28160) B, 5 blocks, 450 codepoints, strip 3948x37.
# --------------------------------------------------------------------------------
MAX_INFLATED = 16 << 20        # 16 MiB of inflated font body        (real: 28 KiB)
MAX_BLOCKS = 256               # blocks in the linked list           (real: 5)
MAX_CODEPOINTS = 1 << 17       # declared codepoints, all blocks     (real: 450)
MAX_STRIP_PIXELS = 64 << 20    # stride*2 * rows, per block          (real: 146 k)
MAX_RENDER_PIXELS = 64 << 20   # pixels in a render_text/specimen result

#: 0..15 coverage -> 8-bit grey.  *17 maps 15 to exactly 255, which is what the
#: blitter's `orr r4, r4, r4, lsl #4` at 0x378414 does in hardware.
_LEVEL = bytes(v * 17 for v in range(16))

#: byte -> 8-bit grey of its HIGH nibble (even x) / LOW nibble (odd x).  Used with
#: bytes.translate so a whole scanline is expanded in C rather than per pixel: a
#: 4bpp strip of any size costs two translate calls plus two slice assignments.
_HI_TABLE = bytes(_LEVEL[v >> 4] for v in range(256))
_LO_TABLE = bytes(_LEVEL[v & 0x0F] for v in range(256))


def _pad4(n: int) -> int:
    return (n + 3) & ~3


def _expand_strip(strip: bytes, stride: int, rows: int) -> bytes:
    """4bpp packed strip -> 8-bit grey, `stride * 2` pixels per row.

    `strip` is padded with zeroes first, so a short/truncated strip degrades to
    blank pixels instead of raising IndexError halfway through a glyph.
    """
    want = stride * rows
    if len(strip) < want:
        strip = strip + bytes(want - len(strip))
    elif len(strip) > want:
        strip = strip[:want]
    out = bytearray(want * 2)
    out[0::2] = strip.translate(_HI_TABLE)
    out[1::2] = strip.translate(_LO_TABLE)
    return bytes(out)


# --------------------------------------------------------------------------- data

@dataclass
class Glyph:
    """One glyph.  `bitmap` is 8-bit grey coverage, `width * height` bytes.

    `advance` equals `width`: the panel computes the advance as
    `offsets[i+1] - offsets[i]`, which is exactly the stored width, so there is no
    side bearing anywhere in this format and `bearing_x` is always 0.

    `bearing_y` uses the FreeType sense - rows from the baseline UP to the top of
    `bitmap`.  For top-down blitting use `y_offset`, the row within the line box
    (of height `cell_height`) where `bitmap` starts.
    """

    codepoint: int
    width: int
    height: int
    advance: int
    bearing_x: int
    bearing_y: int
    bitmap: bytes = b""
    block_index: int = 0
    ascent: int = 0

    @property
    def y_offset(self) -> int:
        """Row within the line box at which `bitmap` starts (top-down blitting)."""
        return self.ascent - self.bearing_y

    @property
    def blank(self) -> bool:
        return not any(self.bitmap)

    def __repr__(self) -> str:
        return (f"Glyph(U+{self.codepoint:04X} {self.width}x{self.height} "
                f"adv={self.advance} bx={self.bearing_x} by={self.bearing_y})")


@dataclass
class FontBlock:
    """One codepoint range.  A font is a linked list of these."""

    index: int
    version: int
    ascent: int
    descent: int
    rows: int
    y_offset: int
    unk_05: int              # blank rows below the strip; rows+y_offset+unk_05 == cell
    cell_height: int
    stride: int              # bytes per scanline
    first: int
    last: int
    offsets: tuple           # n+1 pixel x positions into the strip
    strip: bytes             # rows * stride bytes, 4bpp row-major
    at: int = 0

    #: lazily built 8-bit grey expansion of `strip`, stride*2 pixels per row
    _grey: bytes = field(default=b"", repr=False, compare=False)

    def grey(self) -> bytes:
        if not self._grey and self.rows and self.stride:
            self._grey = _expand_strip(self.strip, self.stride, self.rows)
        return self._grey

    @property
    def count(self) -> int:
        return self.last - self.first + 1

    @property
    def pixel_width(self) -> int:
        return self.offsets[-1] if self.offsets else 0

    def __repr__(self) -> str:
        return (f"FontBlock(U+{self.first:04X}..U+{self.last:04X}, {self.count} cp, "
                f"strip {self.pixel_width}x{self.rows}, stride {self.stride})")


@dataclass
class DecodedFont:
    """The contract object: `glyphs` maps codepoint -> Glyph."""

    name: str
    glyphs: dict            # dict[int, Glyph]
    cell_height: int
    ascent: int
    descent: int
    blocks: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    # -- convenience ---------------------------------------------------------
    @property
    def line_height(self) -> int:
        return self.cell_height

    def has(self, ch: str) -> bool:
        return ord(ch) in self.glyphs

    def text_width(self, text: str) -> int:
        """Advance width of `text`, exactly as font_measure_string_width computes it."""
        return sum(self.glyphs[ord(c)].advance for c in text if ord(c) in self.glyphs)

    def coverage(self, lo: int = 0x20, hi: int = 0x7E) -> tuple:
        present = [c for c in range(lo, hi + 1) if c in self.glyphs]
        return len(present), hi - lo + 1

    def __repr__(self) -> str:
        return (f"DecodedFont({self.name!r}, {len(self.glyphs)} glyphs, "
                f"cell={self.cell_height}, asc={self.ascent}, desc={self.descent})")


# ------------------------------------------------------------------------ helpers

def _inflated(res: Resource) -> bytes:
    """Return the decompressed font body, tolerating several `payload` conventions.

    The contract says `payload` is the bytes after the 0x40 header, but be forgiving:
    a caller may hand over the whole record, or something already inflated.
    """
    data = res.payload
    if not data:
        raise DecodeError(f"{res.name}: empty payload")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise DecodeError(
            f"{res.name}: payload is {type(data).__name__}, expected bytes")
    data = bytes(data)

    # whole record handed in?
    if len(data) >= HEADER_SIZE + 2 and struct.unpack_from("<I", data, 0)[0] == MAGIC:
        data = data[HEADER_SIZE:]
        if not data:
            raise DecodeError(f"{res.name}: record has a header but no payload")

    if data[:1] == b"\x78":
        # Bounded inflate. zlib.decompress() would happily turn a crafted 1 KB
        # stream into gigabytes; decompressobj with max_length caps it and lets us
        # tell "too big" apart from "corrupt".
        try:
            d = zlib.decompressobj()
            out = d.decompress(data, MAX_INFLATED)
            if d.unconsumed_tail:
                raise DecodeError(
                    f"{res.name}: font body inflates past the {MAX_INFLATED} byte "
                    f"limit - refusing (decompression bomb or wrong decoder)")
            out += d.flush()
        except zlib.error as exc:
            raise DecodeError(f"{res.name}: zlib stream is corrupt ({exc})") from exc
        if len(out) > MAX_INFLATED:
            raise DecodeError(
                f"{res.name}: font body is {len(out)} bytes, limit {MAX_INFLATED}")
        want = 0
        if isinstance(res.header, dict):
            try:
                want = int(res.header.get("uncompressed_size") or 0)
            except (TypeError, ValueError):
                want = 0
        if want and len(out) != want:
            raise DecodeError(
                f"{res.name}: inflated to {len(out)} bytes, header +0x3C says {want}")
        if not out:
            raise DecodeError(f"{res.name}: zlib stream inflated to nothing")
        return out

    if data[:1] == bytes([FONT_VERSION]):        # already inflated
        if len(data) > MAX_INFLATED:
            raise DecodeError(
                f"{res.name}: font body is {len(data)} bytes, limit {MAX_INFLATED}")
        return data

    raise DecodeError(
        f"{res.name}: payload is neither a zlib stream nor a version-{FONT_VERSION} "
        f"font block (first bytes {data[:8].hex()})")


def _parse_blocks(raw: bytes, name: str) -> list:
    """Walk the linked list.  A correct parse lands exactly on the end of `raw`."""
    blocks = []
    off = 0
    declared = 0
    while True:
        if len(blocks) >= MAX_BLOCKS:
            raise DecodeError(
                f"{name}: more than {MAX_BLOCKS} blocks - the chain is not "
                f"terminating, refusing to keep walking")
        if off + BLOCK_HEADER_SIZE > len(raw):
            raise DecodeError(
                f"{name}: block {len(blocks)} header runs past the end "
                f"(offset 0x{off:X} of 0x{len(raw):X})")
        h = raw[off:off + BLOCK_HEADER_SIZE]
        ver, ascent, descent, rows, y_off, unk05, cell, _pad = h[:8]
        stride, first, last = struct.unpack_from("<HHH", h, 0x08)
        off_len, nxt, bmp_len = struct.unpack_from("<III", h, 0x10)

        if ver != FONT_VERSION:
            raise DecodeError(
                f"{name}: block {len(blocks)} at 0x{off:X} has version {ver}, "
                f"expected {FONT_VERSION}")
        if last < first:
            raise DecodeError(
                f"{name}: block {len(blocks)} range U+{first:04X}..U+{last:04X} "
                f"is inverted")
        n = last - first + 1
        declared += n
        if declared > MAX_CODEPOINTS:
            raise DecodeError(
                f"{name}: blocks declare more than {MAX_CODEPOINTS} codepoints "
                f"in total - refusing (the real fonts declare 450)")
        if rows and stride * rows * 2 > MAX_STRIP_PIXELS:
            raise DecodeError(
                f"{name}: block {len(blocks)} strip is {stride * 2}x{rows} "
                f"pixels, over the {MAX_STRIP_PIXELS} pixel limit")
        if cell == 0:
            raise DecodeError(f"{name}: block {len(blocks)} has cell_height 0")
        if ascent + descent != cell:
            raise DecodeError(
                f"{name}: block {len(blocks)} ascent {ascent} + descent {descent} "
                f"!= cell_height {cell}")
        if rows and stride == 0:
            raise DecodeError(
                f"{name}: block {len(blocks)} has {rows} rows but stride 0")
        if off_len != _pad4(2 * (n + 1)):
            raise DecodeError(
                f"{name}: block {len(blocks)} offsets_len {off_len} != "
                f"{_pad4(2 * (n + 1))} for {n} codepoints")
        if bmp_len != _pad4(stride * rows):
            raise DecodeError(
                f"{name}: block {len(blocks)} bitmap_len {bmp_len} != "
                f"{_pad4(stride * rows)} for {rows} rows of stride {stride}")
        if rows + y_off + unk05 != cell:
            raise DecodeError(
                f"{name}: block {len(blocks)} rows {rows} + y_offset {y_off} + "
                f"unk_05 {unk05} != cell_height {cell}")
        end = off + BLOCK_HEADER_SIZE + off_len + bmp_len
        if end > len(raw):
            raise DecodeError(
                f"{name}: block {len(blocks)} runs past the end "
                f"(0x{end:X} > 0x{len(raw):X})")

        offsets = struct.unpack_from(f"<{n + 1}H", raw, off + BLOCK_HEADER_SIZE)
        if any(offsets[i] > offsets[i + 1] for i in range(n)):
            raise DecodeError(f"{name}: block {len(blocks)} offset table not monotonic")
        if offsets[-1] > stride * 2:
            raise DecodeError(
                f"{name}: block {len(blocks)} last offset {offsets[-1]} exceeds "
                f"stride*2 ({stride * 2})")

        strip_at = off + BLOCK_HEADER_SIZE + off_len
        strip = raw[strip_at:strip_at + stride * rows]
        if len(strip) != stride * rows:
            # Cannot happen for a well-formed record (bitmap_len was already checked
            # against the end of `raw`), but a hand-edited image could get here.
            raise DecodeError(
                f"{name}: block {len(blocks)} strip is {len(strip)} bytes, "
                f"expected {stride * rows}")
        blocks.append(FontBlock(
            index=len(blocks), version=ver, ascent=ascent, descent=descent,
            rows=rows, y_offset=y_off, unk_05=unk05, cell_height=cell,
            stride=stride, first=first, last=last, offsets=offsets,
            strip=strip, at=off))

        if end <= off:                     # belt and braces: `end` always advances
            raise DecodeError(f"{name}: block {len(blocks) - 1} has zero length")
        off = end
        if nxt == 0:
            break

    if off != len(raw):
        raise DecodeError(
            f"{name}: block chain ended at 0x{off:X} but the resource is "
            f"0x{len(raw):X} bytes")
    return blocks


def _cut_glyph(blk: FontBlock, index: int) -> bytes:
    """Extract glyph `index` from the block's 4bpp strip as 8-bit grey.

    Works off the block's once-per-block expanded strip, so this is `rows` slice
    copies rather than `rows * width` Python-level nibble extractions.  Columns that
    fall outside the strip (only reachable from a corrupt offsets table) come back
    as blank rather than raising.
    """
    x0, x1 = blk.offsets[index], blk.offsets[index + 1]
    w = x1 - x0
    if w <= 0 or blk.rows <= 0:
        return b""
    grey = blk.grey()
    pitch = blk.stride * 2
    if x0 + w <= pitch and len(grey) >= pitch * blk.rows:
        return b"".join(grey[y * pitch + x0: y * pitch + x1]
                        for y in range(blk.rows))
    out = bytearray(w * blk.rows)                      # defensive slow path
    for y in range(blk.rows):
        base = y * pitch
        avail = max(0, min(w, pitch - x0, len(grey) - base - x0))
        if avail > 0:
            out[y * w: y * w + avail] = grey[base + x0: base + x0 + avail]
    return bytes(out)


# -------------------------------------------------------------------- OpenType side

_SFNT_MAGIC = (b"OTTO", b"true", b"ttcf", b"\x00\x01\x00\x00")


def is_opentype(res: Resource) -> bool:
    """True for the embedded HelveticaLTStd_Roman OpenType/CFF resource.

    Never raises: a Resource with a missing or non-bytes payload is simply not an
    OpenType resource.
    """
    try:
        return bytes(res.payload[:4]) in _SFNT_MAGIC
    except Exception:
        return False


def extract_opentype(res: Resource) -> bytes:
    """Return the raw .otf bytes of an OpenType resource (stored uncompressed).

    Checks the sfnt table directory so the GUI never offers "save as .otf" on
    something that would not open: 12-byte header, `numTables` 16-byte records, and
    every record's offset+length inside the blob.
    """
    if not is_opentype(res):
        raise DecodeError(f"{res.name}: not an OpenType resource")
    blob = bytes(res.payload)
    if len(blob) < 12:
        raise DecodeError(f"{res.name}: sfnt header truncated ({len(blob)} bytes)")
    num = struct.unpack_from(">H", blob, 4)[0]
    if 12 + num * 16 > len(blob):
        raise DecodeError(
            f"{res.name}: sfnt claims {num} tables but the blob is only "
            f"{len(blob)} bytes")
    end = 0
    for i in range(num):
        _tag, _csum, offset, length = struct.unpack_from(">4sIII", blob, 12 + i * 16)
        if offset + length > len(blob):
            raise DecodeError(
                f"{res.name}: sfnt table {_tag!r} runs to {offset + length}, "
                f"past the {len(blob)}-byte blob")
        end = max(end, offset + length)
    if end < len(blob) - 3:                 # sfnt tables are 4-byte aligned
        raise DecodeError(
            f"{res.name}: {len(blob) - end} trailing bytes after the last sfnt "
            f"table - the blob is not a clean font file")
    return blob


def opentype_info(res: Resource) -> dict:
    """Table directory of an OpenType resource, for the GUI's detail pane."""
    blob = extract_opentype(res)
    num = struct.unpack_from(">H", blob, 4)[0]
    tables = []
    for i in range(num):
        tag, _csum, offset, length = struct.unpack_from(">4sIII", blob, 12 + i * 16)
        tables.append({"tag": tag.decode("latin1"), "offset": offset,
                       "length": length})
    return {"sfnt_version": blob[:4].decode("latin1"), "tables": tables,
            "num_tables": num, "size": len(blob),
            "outlines": "CFF" if blob[:4] == b"OTTO" else "glyf",
            "rasterised": False}


# ------------------------------------------------------------------------ contract

def sniff(res: Resource) -> float:
    """Confidence that this module can decode `res`.  Cheap; never raises."""
    try:
        if is_opentype(res):
            return 0.25            # ours only in the sense that we can export it
        if (res.resource_id >> 12) != 0x3 or res.resource_id < 0x1000:
            return 0.0
        data = bytes(res.payload)
        if not data:
            return 0.0
        if len(data) >= HEADER_SIZE + 2 and \
                struct.unpack_from("<I", data, 0)[0] == MAGIC:
            data = data[HEADER_SIZE:]
        if data[:1] == b"\x78":
            # cheap: inflate just the first block header
            d = zlib.decompressobj()
            head = d.decompress(data[:512], BLOCK_HEADER_SIZE)
            if len(head) >= 8 and head[0] == FONT_VERSION and head[7] == 0xCD:
                return 1.0
            return 0.6
        if data[:1] == bytes([FONT_VERSION]):
            return 0.9
        return 0.5                 # right class, unexpected body
    except Exception:
        return 0.0


def decode(res: Resource) -> DecodedFont:
    """Decode a 0x3xxx bitmap font.  Raises DecodeError (a ValueError) on failure."""
    if is_opentype(res):
        raise DecodeError(
            f"{res.name} is an OpenType/CFF outline font, not a bitmap font; "
            f"use extract_opentype() to save it as .otf")

    raw = _inflated(res)
    blocks = _parse_blocks(raw, res.name)

    glyphs: dict = {}
    empty: list = []
    collisions = 0
    for blk in blocks:
        for i in range(blk.count):
            cp = blk.first + i
            w = blk.offsets[i + 1] - blk.offsets[i]
            if w <= 0:
                empty.append(cp)
                continue
            if cp in glyphs:                     # panel walks the list in order
                collisions += 1
                continue
            glyphs[cp] = Glyph(
                codepoint=cp, width=w, height=blk.rows, advance=w,
                bearing_x=0, bearing_y=blk.ascent - blk.y_offset,
                bitmap=_cut_glyph(blk, i), block_index=blk.index,
                ascent=blk.ascent)

    b0 = blocks[0]
    ascents = {b.ascent for b in blocks}
    cells = {b.cell_height for b in blocks}
    tight = sum(1 for b in blocks if _strip_is_tight(b))
    return DecodedFont(
        name=res.name,
        glyphs=glyphs,
        cell_height=b0.cell_height,
        ascent=b0.ascent,
        descent=b0.descent,
        blocks=blocks,
        meta={
            "format": "GC2 bitmap font v5",
            "bpp": 4,
            "grey_levels": 16,
            "row_order": "row-major, high nibble = even x",
            "block_header_size": BLOCK_HEADER_SIZE,
            "blocks": len(blocks),
            "inflated_size": len(raw),
            "codepoint_ranges": [(b.first, b.last) for b in blocks],
            "declared_codepoints": sum(b.count for b in blocks),
            "glyphs_with_ink": len(glyphs),
            "empty_codepoints": len(empty),
            "duplicate_codepoints": collisions,
            "ascent_consistent": len(ascents) == 1,
            "cell_consistent": len(cells) == 1,
            "encoding": "UTF-16 code units (panel does ldrh [r1],#2)",
            "advance_equals_width": True,
            "scalable": False,      # blitter is 1:1, no fractional accumulator
            "tight_strips": f"{tight}/{len(blocks)}",
            "unk_05": "blank rows below strip; rows+y_offset+unk_05 == cell_height "
                      "(redundant - no instruction reads it)",
        },
    )


def _strip_is_tight(blk: FontBlock) -> bool:
    """True when strip row 0 and strip row rows-1 both carry ink.

    All 75 real blocks are tight, which is what forces the reading of @0x04 as
    "blank rows above" and @0x05 as "blank rows below".
    """
    if blk.rows <= 0 or blk.stride <= 0:
        return False
    top = blk.strip[:blk.stride]
    bot = blk.strip[(blk.rows - 1) * blk.stride: blk.rows * blk.stride]
    return any(top) and any(bot)


# ------------------------------------------------------------------------ rendering

def _blit(dst: bytearray, dw: int, dh: int, g: Glyph, x: int, y: int) -> None:
    """Max-composite a glyph's coverage into an 8-bit grey buffer, with clipping.

    Everything outside the destination is dropped silently.  Callers size the
    buffer from the font's own metrics, so a clip only happens when those metrics
    are inconsistent - which is exactly the case that must not raise in the GUI.
    """
    if g.width <= 0 or g.height <= 0 or not g.bitmap:
        return
    for gy in range(g.height):
        dy = y + gy
        if dy < 0 or dy >= dh:
            continue
        src = gy * g.width
        if src + g.width > len(g.bitmap):
            break
        row = dy * dw
        lo = max(0, -x)
        hi = min(g.width, dw - x)
        for gx in range(lo, hi):
            v = g.bitmap[src + gx]
            if v:
                o = row + x + gx
                if v > dst[o]:
                    dst[o] = v


def _grey_to_image(cov: bytes, w: int, h: int, fg, bg, meta: dict) -> DecodedImage:
    """Composite an 8-bit coverage mask as `fg` over `bg`."""
    fr, fg_, fb = fg
    br, bgc, bb, ba = bg
    out = bytearray(w * h * 4)
    for i in range(w * h):
        a = cov[i]
        o = i * 4
        if a == 0:
            out[o] = br; out[o + 1] = bgc; out[o + 2] = bb; out[o + 3] = ba
        elif a == 255 and ba == 255:
            out[o] = fr; out[o + 1] = fg_; out[o + 2] = fb; out[o + 3] = 255
        else:
            ia = 255 - a
            # source-over of opaque fg (alpha=a) onto bg (alpha=ba)
            oa = a + ba * ia // 255
            if oa == 0:
                out[o + 3] = 0
                continue
            out[o] = (fr * a + br * ba * ia // 255) // oa
            out[o + 1] = (fg_ * a + bgc * ba * ia // 255) // oa
            out[o + 2] = (fb * a + bb * ba * ia // 255) // oa
            out[o + 3] = oa
    m = dict(meta)
    m["coverage"] = bytes(cov)
    return DecodedImage(w, h, bytes(out), m)


def render_text(a, b, fg=(0, 0, 0), bg=(255, 255, 255, 255),
                padding: int = 2) -> DecodedImage:
    """Render `text` with `font`.

    Accepts either argument order - the brief specifies `render_text(text, font)`
    while fwres.types documents `render_text(decoded, text)`, so both work.

    `fg` is an RGB triple, `bg` an RGBA quad.  The raw coverage mask is always in
    `meta['coverage']` (width*height bytes) so the GUI can recolour without
    re-rendering.
    """
    if isinstance(a, DecodedFont):
        font, text = a, b
    elif isinstance(b, DecodedFont):
        font, text = b, a
    else:
        raise DecodeError("render_text needs a DecodedFont and a str")
    if not isinstance(text, str):
        raise DecodeError(f"render_text: text must be str, got {type(text).__name__}")

    padding = max(0, int(padding))
    missing = sorted({c for c in text if ord(c) not in font.glyphs})
    run = [font.glyphs[ord(c)] for c in text if ord(c) in font.glyphs]
    width = max(sum(g.advance for g in run), 1) + 2 * padding
    height = max(font.cell_height, 1) + 2 * padding
    if width * height > MAX_RENDER_PIXELS:
        raise DecodeError(
            f"{font.name}: rendering {text[:32]!r}... would need "
            f"{width}x{height} = {width * height} pixels, over the "
            f"{MAX_RENDER_PIXELS} limit")

    cov = bytearray(width * height)
    pen = padding
    for g in run:
        _blit(cov, width, height, g, pen, padding + g.y_offset)
        pen += g.advance

    return _grey_to_image(bytes(cov), width, height, fg, bg, {
        "font": font.name, "text": text, "advance": pen - padding,
        "cell_height": font.cell_height, "baseline": padding + font.ascent,
        "missing": "".join(missing),
    })


def specimen(font: DecodedFont, fg=(0, 0, 0), bg=(255, 255, 255, 255),
             columns: int = 32, lo: int = 0x20, hi: int = 0x7E) -> DecodedImage:
    """A grid of every codepoint in [lo, hi] that the font actually has ink for."""
    if not isinstance(font, DecodedFont):
        raise DecodeError("specimen needs a DecodedFont")
    columns = max(1, int(columns))
    lo, hi = min(lo, hi), max(lo, hi)
    cps = [c for c in range(lo, hi + 1) if c in font.glyphs]
    if not cps:
        raise DecodeError(f"{font.name}: no glyphs in U+{lo:04X}..U+{hi:04X}")

    cw = max(max(font.glyphs[c].advance for c in cps), 1) + 2
    ch = max(font.cell_height, 1) + 2
    rows = (len(cps) + columns - 1) // columns
    width, height = columns * cw, rows * ch
    if width * height > MAX_RENDER_PIXELS:
        raise DecodeError(
            f"{font.name}: specimen would need {width}x{height} pixels, over the "
            f"{MAX_RENDER_PIXELS} limit")
    cov = bytearray(width * height)
    for i, cp in enumerate(cps):
        g = font.glyphs[cp]
        gx = (i % columns) * cw + 1 + (cw - 2 - g.advance) // 2
        gy = (i // columns) * ch + 1
        _blit(cov, width, height, g, gx, gy + g.y_offset)

    return _grey_to_image(bytes(cov), width, height, fg, bg, {
        "font": font.name, "glyphs": len(cps), "columns": columns,
        "range": f"U+{lo:04X}..U+{hi:04X}", "cell": (cw, ch),
    })


def render_ascii(font: DecodedFont, text: str) -> str:
    """Debug helper: the same layout as render_text, as terminal art."""
    ramp = " .:-=+*#%@"
    rows = [""] * font.cell_height
    for c in text:
        g = font.glyphs.get(ord(c))
        if g is None:
            continue
        for y in range(font.cell_height):
            if g.y_offset <= y < g.y_offset + g.height:
                s = (y - g.y_offset) * g.width
                rows[y] += "".join(ramp[g.bitmap[s + x] * 9 // 255]
                                   for x in range(g.width))
            else:
                rows[y] += " " * g.width
    return "\n".join(rows)


# ----------------------------------------------------------------------- self-test

def _load_resources(path: str) -> list:
    """Use fwres.inventory when it is available, else build Resources directly."""
    try:
        from .inventory import load
        return load(path, verify=False)
    except Exception:
        pass
    data = open(path, "rb").read()
    out = []
    magic, _sz, _crc, _fl, count, _r = struct.unpack_from("<IIHHHH", data, 0x8000)
    if magic != MAGIC:
        raise SystemExit(f"{path}: bad manifest magic")
    for i in range(count):
        o = 0x8000 + 0x10 + i * 0x20
        rid, ver, start, size = struct.unpack_from("<HHII", data, o)
        rec = data[start:start + size]
        name = rec[0x10:0x10 + 0x2C].split(b"\0")[0].decode("latin1")
        out.append(Resource(
            index=i, resource_id=rid,
            kind="font" if (rid >> 12) == 3 else "other",
            name=name, flash_start=start, size=size,
            payload=rec[HEADER_SIZE:],
            header={"build_version": ver,
                    "uncompressed_size": struct.unpack_from("<I", rec, 0x3C)[0],
                    "flags": struct.unpack_from("<H", rec, 0x0A)[0]},
            raw=rec))
    return out


def _fake(payload: bytes, name: str = "fuzz", rid: int = 0x3000,
          usize: int = 0) -> Resource:
    """A Resource carrying an arbitrary payload, for the robustness tests."""
    return Resource(index=-1, resource_id=rid, kind="font", name=name,
                    flash_start=0, size=len(payload) + HEADER_SIZE,
                    payload=payload, header={"uncompressed_size": usize})


def _robustness(good: bytes, usize: int) -> tuple:
    """Feed the decoder deliberately broken records.

    `good` is a real font's compressed payload.  EVERY case here must come back as
    a DecodeError (a ValueError) with a message - never a bare struct.error,
    zlib.error, IndexError, MemoryError or a hang, because the GUI catches
    ValueError and shows the message in the detail pane.
    """
    body = zlib.decompress(good)
    cases = []

    # -- container level -----------------------------------------------------
    cases.append(("empty payload", b"", 0))
    cases.append(("one byte", b"\x78", 0))
    cases.append(("zlib header only", good[:2], usize))
    cases.append(("zlib truncated 50%", good[:len(good) // 2], usize))
    cases.append(("zlib truncated to 8", good[:8], usize))
    cases.append(("zlib byte flipped", good[:20] + bytes([good[20] ^ 0xFF])
                  + good[21:], usize))
    cases.append(("uncompressed_size lies", good, usize + 1))
    cases.append(("not a font at all", b"\x00" * 64, 0))
    cases.append(("ASCII text", b"hello world" * 8, 0))
    cases.append(("all 0xFF", b"\xff" * 256, 0))
    # a genuine zlib bomb: 32 MiB of zeroes packs into a few KB and must be
    # refused by MAX_INFLATED rather than inflated first and rejected later
    bomb = zlib.compress(b"\x00" * (MAX_INFLATED * 2), 9)
    cases.append((f"zlib bomb ({len(bomb)}B -> 32 MiB)", bomb, 0))

    # -- block level (uncompressed bodies, which _inflated also accepts) ------
    def blk(**kw):
        b = bytearray(body[:BLOCK_HEADER_SIZE])
        for off, (fmt, val) in kw.items():
            struct.pack_into(fmt, b, int(off[1:], 16), val)
        return bytes(b) + body[BLOCK_HEADER_SIZE:]

    cases.append(("version 4", blk(x00=("<B", 4)), 0))
    cases.append(("version 0xFF", blk(x00=("<B", 0xFF)), 0))
    cases.append(("cell_height 0", blk(x06=("<B", 0)), 0))
    cases.append(("ascent+descent != cell", blk(x01=("<B", 99)), 0))
    cases.append(("rows 255", blk(x03=("<B", 255)), 0))
    cases.append(("stride 0 with rows", blk(x08=("<H", 0)), 0))
    cases.append(("stride 0xFFFF", blk(x08=("<H", 0xFFFF)), 0))
    cases.append(("first > last", blk(x0a=("<H", 0xFFFF)), 0))
    cases.append(("last = 0xFFFF", blk(x0c=("<H", 0xFFFF)), 0))
    cases.append(("offsets_len huge", blk(x10=("<I", 0x7FFFFFFF)), 0))
    cases.append(("bitmap_len huge", blk(x18=("<I", 0x7FFFFFFF)), 0))
    cases.append(("offsets_len 0", blk(x10=("<I", 0)), 0))
    cases.append(("chain cut short (next=0)", blk(x14=("<I", 0)), 0))
    cases.append(("header only", body[:BLOCK_HEADER_SIZE], 0))
    cases.append(("header truncated", body[:BLOCK_HEADER_SIZE - 1], 0))
    cases.append(("body truncated 90%", body[:len(body) * 9 // 10], 0))
    cases.append(("body + 1 junk byte", body + b"\x00", 0))

    # Mutations of block 0's own offsets table.  Block 0 covers U+2122 alone, so
    # its table is just {offsets[0], offsets[1]}.
    o0, o1 = struct.unpack_from("<HH", body, BLOCK_HEADER_SIZE)
    nm = bytearray(body)
    struct.pack_into("<H", nm, BLOCK_HEADER_SIZE, o1 + 1)      # offsets[0] > [1]
    cases.append((f"offsets non-monotonic ({o1 + 1}>{o1})", bytes(nm), 0))
    ov = bytearray(body)
    struct.pack_into("<H", ov, BLOCK_HEADER_SIZE + 2, 0xFFFF)  # offsets[1] past strip
    cases.append(("offsets past strip", bytes(ov), 0))
    zw = bytearray(body)
    struct.pack_into("<H", zw, BLOCK_HEADER_SIZE + 2, o0)      # zero-width glyph
    cases.append(("glyph width 0", bytes(zw), 0))

    ok = bad = 0
    for label, payload, usz in cases:
        try:
            f = decode(_fake(payload, label, usize=usz))
        except DecodeError as exc:
            ok += 1
            print(f"    ok    {label:28s} -> DecodeError: {str(exc)[:64]}")
            continue
        except Exception as exc:                       # noqa: BLE001 - that is the point
            bad += 1
            print(f"    LEAK  {label:28s} -> {type(exc).__name__}: {exc}")
            continue
        # Decoding is allowed to succeed (some mutations stay self-consistent), but
        # then everything downstream must survive it too.
        try:
            if f.glyphs:
                render_text(f, "AB")
                specimen(f)
            ok += 1
            print(f"    ok    {label:28s} -> decoded {len(f.glyphs)} glyphs, "
                  f"renders clean")
        except DecodeError as exc:
            ok += 1
            print(f"    ok    {label:28s} -> decoded, render DecodeError: "
                  f"{str(exc)[:40]}")
        except Exception as exc:                       # noqa: BLE001
            bad += 1
            print(f"    LEAK  {label:28s} -> render {type(exc).__name__}: {exc}")

    # render/specimen argument abuse
    for label, fn in (
            ("render_text(None)",   lambda f: render_text(f, None)),
            ("render_text(bytes)",  lambda f: render_text(f, b"x")),
            ("render_text of 2 str", lambda f: render_text("a", "b")),
            ("specimen(not a font)", lambda f: specimen("nope")),
            ("specimen empty range", lambda f: specimen(f, lo=0xE000, hi=0xE001)),
            ("specimen columns 0",  lambda f: specimen(f, columns=0)),
            ("render_text huge",    lambda f: render_text(f, "W" * 4_000_000)),
    ):
        try:
            fn(decode(_fake(good, "real", usize=usize)))
            ok += 1
            print(f"    ok    {label:28s} -> returned")
        except DecodeError as exc:
            ok += 1
            print(f"    ok    {label:28s} -> DecodeError: {str(exc)[:50]}")
        except Exception as exc:                       # noqa: BLE001
            bad += 1
            print(f"    LEAK  {label:28s} -> {type(exc).__name__}: {exc}")

    # sniff must never raise, on anything
    for junk in (b"", b"\x78", b"\xff" * 9, good, body, b"OTTO" + b"\x00" * 8):
        for rid in (0x0000, 0x1234, 0x3000, 0x6000, 0xFFFF):
            try:
                s = sniff(_fake(junk, "s", rid=rid))
                assert 0.0 <= s <= 1.0
            except Exception as exc:                   # noqa: BLE001
                bad += 1
                print(f"    LEAK  sniff(rid=0x{rid:04X}) -> "
                      f"{type(exc).__name__}: {exc}")
    return ok, bad


def _main() -> int:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    images = [
        ("GC2 1.19.4",   "GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin"),
        ("GC2e 1.24",    "GC2e_cp1_arm7_PRODUCTION_18620_V1.24_en-US.bin"),
        ("GC2 1.19.3.1", "cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin"),
    ]
    outdir = os.path.join(here, "analysis", "fonts")
    os.makedirs(outdir, exist_ok=True)

    total = ok = failed = 0
    specimen_text = "ARMED STAY 12:34"
    first_image = True
    tight_ok = tight_all = pad_ok = 0
    align_ok = align_all = 0
    sniff_hi = sniff_mid = sniff_lo = 0
    false_positive = []
    a_font = None

    for label, fn in images:
        path = os.path.join(here, "orig", fn)
        if not os.path.exists(path):
            print(f"\n=== {label}: MISSING {path}")
            continue
        print(f"\n{'=' * 78}\n{label}  ({fn})\n{'=' * 78}")
        resources = _load_resources(path)
        fonts = [r for r in resources if (r.resource_id >> 12) == 0x3]
        otf = [r for r in resources if is_opentype(r)]

        # sniff() over EVERY record, so false positives cannot hide
        for res in resources:
            s = sniff(res)
            if s >= 0.5:
                sniff_hi += 1
                try:
                    decode(res)
                except ValueError:
                    if not is_opentype(res):
                        false_positive.append((res.name, s))
            elif s > 0.0:
                sniff_mid += 1
            else:
                sniff_lo += 1

        for res in fonts:
            total += 1
            conf = sniff(res)
            try:
                f = decode(res)
            except ValueError as exc:
                failed += 1
                print(f"  FAIL {res.name:16s} sniff={conf:.2f}  {exc}")
                continue
            ok += 1
            have, want = f.coverage()
            print(f"  {res.name:16s} sniff={conf:.2f} id=0x{res.resource_id:04X} "
                  f"blocks={len(f.blocks)} glyphs={len(f.glyphs)} "
                  f"cell={f.cell_height} asc={f.ascent} desc={f.descent} "
                  f"ASCII {have}/{want}")
            for b in f.blocks:
                print(f"       U+{b.first:04X}..U+{b.last:04X} "
                      f"n={b.count:3d} strip {b.pixel_width:4d}x{b.rows:<2d} "
                      f"stride={b.stride:4d} y_off={b.y_offset} unk_05={b.unk_05}")
            for ch in "AWil 1":
                g = f.glyphs.get(ord(ch))
                if g:
                    print(f"       {ch!r}: {g.width}x{g.height} adv={g.advance} "
                          f"by={g.bearing_y} y_off={g.y_offset} "
                          f"ink={sum(1 for v in g.bitmap if v)}")
            assert f.text_width(specimen_text) == \
                sum(f.glyphs[ord(c)].advance for c in specimen_text
                    if ord(c) in f.glyphs)
            a_font = a_font or res

            # -- EVIDENCE 1: every strip is a tight ink bounding box ----------
            raw = _inflated(res)
            for b in f.blocks:
                tight_all += 1
                tight_ok += 1 if _strip_is_tight(b) else 0
                pad_ok += 1 if (raw[b.at + 7] == 0xCD
                                and raw[b.at + 0x0E:b.at + 0x10] == b"\xcd\xcd") else 0

            # -- EVIDENCE 2: y_offset makes small-block glyphs land on exactly
            #    the same scanlines as their main-block twins -----------------
            def ink_rows(g):
                r = [y for y in range(g.height)
                     if any(g.bitmap[y * g.width:(y + 1) * g.width])]
                return (r[0] + g.y_offset, r[-1] + g.y_offset) if r else None

            for small, main, lbl in ((0x2013, 0x002D, "en dash / hyphen"),
                                     (0x2019, 0x0027, "r-quote / apostrophe")):
                gs, gm = f.glyphs.get(small), f.glyphs.get(main)
                if not (gs and gm):
                    continue
                rs, rm = ink_rows(gs), ink_rows(gm)
                if not (rs and rm):
                    continue
                align_all += 1
                # Compare the TOP ink row: that is the alignment-bearing quantity.
                # The two glyphs are different designs, so their heights may differ
                # by a pixel (helvetica_10_bold draws a 1px en dash and a 2px
                # hyphen) without that saying anything about y_offset.
                same = rs[0] == rm[0]
                align_ok += 1 if same else 0
                naive = rs[0] - gs.y_offset
                print(f"       y_off proof {lbl:20s} U+{small:04X} rows {rs[0]}..{rs[1]}"
                      f"  U+{main:04X} rows {rm[0]}..{rm[1]}  top "
                      f"{'MATCH' if same else 'MISMATCH'}  "
                      f"(without y_offset it would start at {naive})")

            if first_image:
                img = render_text(f, specimen_text)
                open(os.path.join(outdir, f"{res.name}_text.png"), "wb").write(to_png(img))
                sp = specimen(f)
                open(os.path.join(outdir, f"{res.name}_ascii.png"), "wb").write(to_png(sp))
                print(f"       wrote {res.name}_text.png ({img.width}x{img.height}) "
                      f"and {res.name}_ascii.png ({sp.width}x{sp.height})")

        for res in otf:
            blob = extract_opentype(res)
            info = opentype_info(res)
            print(f"  {res.name:16s} {info['sfnt_version']} {info['outlines']} "
                  f"outlines, {info['num_tables']} tables, {len(blob)} bytes "
                  f"(sniff={sniff(res):.2f}, exported not rasterised)")
            if first_image:
                open(os.path.join(outdir, f"{res.name}.otf"), "wb").write(blob)

        if first_image:
            f = next(decode(r) for r in fonts if r.name.startswith("helvetica_14"))
            print("\n  --- helvetica_14_bold, 'ARMED STAY' ---")
            print(render_ascii(f, "ARMED STAY"))
            # non-ASCII sheets, so the four small blocks get LOOKED at too
            for r in fonts:
                fx = decode(r)
                for lo, hi, tag in ((0x00A0, 0x0192, "latin1"),
                                    (0x2013, 0x203A, "punct"),
                                    (0x20AC, 0x2122, "symbols"),
                                    (0x02C6, 0x02DC, "modifiers")):
                    try:
                        sp = specimen(fx, lo=lo, hi=hi, columns=24)
                    except DecodeError:
                        continue
                    open(os.path.join(outdir, f"{r.name}_{tag}.png"),
                         "wb").write(to_png(sp))
            mixed = render_text(f, "“ARMED” – 24°C €5 ™")
            open(os.path.join(outdir, "mixed_blocks.png"), "wb").write(to_png(mixed))
            print(f"       wrote per-block specimen sheets and mixed_blocks.png "
                  f"({mixed.width}x{mixed.height})")
        first_image = False

    print(f"\n{'=' * 78}\nROBUSTNESS (malformed input must raise DecodeError, "
          f"never crash)\n{'=' * 78}")
    rob_ok = rob_bad = 0
    if a_font is not None:
        rob_ok, rob_bad = _robustness(bytes(a_font.payload),
                                      a_font.header.get("uncompressed_size", 0))

    print(f"\n{'=' * 78}")
    print(f"COVERAGE:   {ok} of {total} font records decoded, {failed} failed")
    print(f"SNIFF:      {sniff_hi} records >=0.5, {sniff_mid} in (0,0.5), "
          f"{sniff_lo} at 0.0 across all three images; "
          f"false positives: {false_positive or 'none'}")
    print(f"EVIDENCE:   tight ink bbox {tight_ok}/{tight_all} blocks; "
          f"0xCD/0xCDCD padding {pad_ok}/{tight_all} blocks; "
          f"y_offset alignment {align_ok}/{align_all} glyph pairs")
    print(f"ROBUSTNESS: {rob_ok} cases handled, {rob_bad} leaked a "
          f"non-DecodeError exception")
    print(f"PNGs in {outdir}")
    bad = (failed or not ok or rob_bad or false_positive
           or tight_ok != tight_all or pad_ok != tight_all
           or align_ok != align_all)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(_main())
