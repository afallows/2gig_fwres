"""fwres.bitmap - decoder for the GC2/GC2e class-0x2 bitmap resources.

Everything below was derived from the three sample images AND from the code that
consumes the data at runtime (the UI task's four blitters, and the LCD task's
controller programming).  Offsets and instruction addresses are cited so every
claim can be re-checked with a disassembler.

All instruction addresses are GC2 1.19.4 flash offsets.  UI is record id 0x000E
at 0x337000..0x45B820 and executes in place, so flash offset == run address.

================================================================================
1.  RECORD LAYOUT
================================================================================
A bitmap record is the standard 0x40-byte container header (fwres.types) followed
by a **zlib stream**.  The record header's +0x3C u32 is the inflated length.

    idx 349 SYS_BTN_Bitmap  @0x5D0C00 size 0x161
        +0x3C  74 01 00 00          <- inflates to 0x174 bytes
        +0x40  78 9c 3d 90 bf 4b    <- zlib, CMF=0x78 FLG=0x9C

All 320 bitmaps in GC2 1.19.4, 323 in GC2e 1.24 and 320 in GC2 1.19.3.1 have
`78 9c` at exactly +0x40 and inflate to exactly the length at +0x3C.  This is the
only compression in the whole container - the RLE below is a second, inner layer.

================================================================================
2.  THE BITMAP OBJECT (first 16 bytes of the inflated blob)
================================================================================
    +0x00 u8   flags          bit0 RLE, bit2 RGB555, bit4 colour-key, bit7 alpha
    +0x01 u8   pixel_depth    BITS PER PIXEL of the stored colour:
                              0x10 = 16-bit direct colour (every record here)
                              0x08 = 8-bit palette index  (see section 6)
    +0x02 u16  width          pixels; also the source row stride
    +0x04 u16  height         pixels
    +0x06 u16  unk_06         0 in all 963 records; never read by any blitter -
                              almost certainly C struct alignment padding, see 7
    +0x08 u32  colour_key     for the bit4 path: a 16-bit colour when
                              pixel_depth==0x10, a palette index when ==0x08
    +0x0C u32  data_ptr       0x50 in every record = 0x40 (record hdr) + 0x10
                              (this object); relocated when the record is loaded
    +0x10 ...  pixel data

Evidence, GC2 1.19.4 inflated blobs:

    WIN_ICON_Bitmap   81 10 1e 00 1e 00 00 00 00 00 00 00 50 00 00 00   30x30 fl 0x81
    CLOSE_BTN_Bitmap  10 10 08 00 07 00 00 00 01 00 00 00 50 00 00 00   8x7   fl 0x10
    RADIO_ON_Bitmap   80 10 0c 00 0c 00 00 00 00 00 00 00 50 00 00 00   12x12 fl 0x80

There are FOUR blitters, selected by flags bit0 and by +0x01.  The dispatcher is
at **0x37A3F8** and it reads the object out of r2 (kept in r0):

    0x37A420  ldrb r3,[r0]        ; flags
    0x37A424  tst  r3,#1          ; RLE?
    0x37A44C  bx   ip             ;   yes -> virtual call, slot holds 0x37ADB4
    0x37A454  ldrb r1,[r0,#1]     ; no  -> pixel depth
    0x37A458  cmp  r1,#8
    0x37A470  bl   0x37A84C       ;   8 -> uncompressed paletted blitter
    0x37A478  ldr  r7,[r0,#0xc]   ;  16 -> inline uncompressed 16/32bpp blitter
    0x37A480  tst  r3,#0x10       ;        colour key?
    0x37A538  tst  r3,#0x80       ;        alpha?
    0x37A558  tst  r3,#4          ;        RGB555 instead of RGB565?

    0x37ADB4  RLE blitter.  0x37ADD4 ldrb ip,[r3,#1] / cmp ip,#8
              0x37ADE0 bl 0x37B6BC   -> RLE paletted blitter
              0x37ADE8 ldr  r5,[r3,#0xc]   +0x0C is the pixel-data pointer
              0x37ADEC ldrb r0,[r3]        +0x00 is the flag byte
              0x37ADF0 ldr  sl,[r3,#8]     +0x08 is the colour key
              0x37ADF8 ands r0,r0,#0x80 / 0x37AE00 mov r6,#1 / movne r6,#2
                                           halfwords per pixel = 2 if bit7
              0x37AE30 ldrh r4,[r0,#2]     +0x02 is the width (row length)

================================================================================
3.  THE RLE (flags bit0) - 16-bit control words
================================================================================
Straight from the row-skip loop at 0x37AE40..0x37AE6C, which is the clearest
statement of the format in the whole binary:

    0x37AE20  mov r7,#0x7f00 / add r7,r7,#0xff    ; r7 = 0x7FFF
    0x37AE40  ldrh ip,[r5],#2                     ; ctl word, little-endian
    0x37AE44  tst  ip,#0x8000
    0x37AE48  andne ip,ip,r7                      ; literal: n = (ctl & 0x7FFF)
    0x37AE4C  addne ip,ip,#1                      ;              + 1
    0x37AE50  addne r3,r3,ip                      ; x += n
    0x37AE54  mulne ip,r6,ip                      ; n * halfwords_per_pixel
    0x37AE58  addne r5,r5,ip,lsl #1               ; skip n pixels of data
    0x37AE5C  addeq ip,r3,ip                      ; run: n = ctl + 1
    0x37AE60  addeq r3,ip,#1                      ; x += n
    0x37AE64  addeq r5,r5,lr                      ; skip ONE pixel of data
    0x37AE68  cmp  r3,r4 / blt                    ; until x reaches the width

So:

    ctl = u16le
    n   = (ctl & 0x7FFF) + 1
    ctl & 0x8000 -> LITERAL: n pixels follow
    ctl & 0x8000 == 0 -> RUN: one pixel follows, repeated n times

Runs do **not** stop at row boundaries; the stream is one flat raster.  Decoding
every RLE record in all three images consumes the byte stream exactly and yields
exactly width*height pixels, with zero slack - see the coverage report.

================================================================================
4.  PIXEL FORMATS  (and the one genuinely inconsistent thing in this format)
================================================================================
flags bit7 clear -> 1 pixel = u16 colour.
flags bit7 set   -> 1 pixel = u16 colour + 16 bits carrying an 8-bit alpha.

The alpha byte sits in a DIFFERENT PLACE depending on bit0, and this is not a
guess - the two code paths read it differently:

  * RLE (bit0 set), blitter 0x37ADB4:
        0x37B19C  ldrh   ip,[r5],#2    ; colour
        0x37B1A0  cmp    r0,#0         ; r0 = flags & 0x80
        0x37B1A4  ldrbne r7,[r5],#2    ; alpha = byte at +2, then skip 2
    -> pixel = { u16 colour; u8 alpha; u8 pad }.
    The pad byte is a sign extension of the alpha: it is 0xFF when alpha >= 0x80
    and 0x00 otherwise, for all 2,067,525 pixels of the 275 such records in GC2
    1.19.4.  The exporter clearly stored a signed char.

  * uncompressed (bit0 clear), blitter around 0x37A59C:
        0x37A59C  ldrh sl,[r7],#2      ; colour
        0x37A5A0  ldrh r3,[r7],#2      ; second halfword
        0x37A5A8  lsrs r3,r3,#8        ; alpha = HIGH byte of it, i.e. byte +3
        0x37A5AC  bne  ...             ; alpha 0 -> skip the pixel entirely
        0x37A5C4  cmp  r3,#0xff        ; alpha 255 -> straight store
    -> pixel = { u16 colour; u16 alpha_word }, alpha = alpha_word >> 8.
    Byte +2 is 0 for all 5,532 pixels of the 3 such records.

Colour is RGB565 unless flags bit2 is set.  From the blend code at 0x37B1DC
(RLE path) and the identical sequence at 0x37B558 / 0x37A558 (other paths):

    andne r4,ip,#0x7C00 ; asrne r4,r4,#7      <- bit2 set:   red   = (v>>10 & 31)<<3
    andeq r4,ip,#0xF800 ; asreq r4,r4,#8      <- bit2 clear: red   = (v>>11 & 31)<<3
    andne sl,ip,#0x03E0 ; asrne sl,sl,#2      <- bit2 set:   green = (v>>5  & 31)<<3
    andeq sl,ip,#0x07E0 ; asreq sl,sl,#3      <- bit2 clear: green = (v>>5  & 63)<<2
              and ip,ip,#0x1f ; lsl ip,ip,#3  <- both:       blue  = (v     & 31)<<3

NOTE: bit2 is 5/5/5 with **bit 15 completely unread** - no instruction anywhere
in 0x378000-0x37C000 masks 0x8000 out of a pixel.  Calling it "ARGB1555" is a
misnomer; it is RGB555 and the top bit is ignored.  FLAG_ARGB1555 is kept as an
alias of FLAG_RGB555 so existing callers keep working.  No record in any of the
three images sets bit2, so this path is implemented from code only and has never
been exercised against real data.

Alpha compositing performed by the panel, from 0x37B1FC..0x37B214:

    rsb r3,r7,#0x100      ; #64,#30 == 0x100, so r3 = 256 - alpha
    mul r4,r3,dst_r
    mla r4,r7,src_r,r4
    lsr r4,r4,#8          ; out = (dst*(256-a) + src*a) >> 8

so alpha is a straight 0..255 coverage value, un-premultiplied.  DecodedImage
carries it in the A channel untouched.  The RLE blitter has NO alpha==0xFF fast
path (only the uncompressed one does, at 0x37A5C4), so on the panel a stored
alpha of 255 composites as 255/256 and leaves 1/256 of the destination showing -
at most a 1/255 error on an 8-bit channel, and invisible after the result is
re-packed to RGB565 at 0x37B268.  Export uses the stored alpha directly.

flags bit4 ("colour key") selects an entirely separate blit loop (0x37AE88
`tst r0,#0x10`) that does no blending at all and instead skips pixels equal to
the key at +0x08:

    0x37AF28  cmp  ip,sl                ; sl = colour_key
    0x37AF2C  strhne ip,[r6]            ; store only if different

Every bit4 record in all three images has colour_key == 1, so colour 0x0001 (a
near-black that is visually identical to 0x0000) is the transparency stencil.

**bit4 and bit7 are mutually exclusive.**  This is a property of the firmware,
not just of the data: the RLE row-skip loop at 0x37AE40 advances the source by
`halfwords_per_pixel` derived from bit7, but the colour-key draw loop at
0x37AEF0/0x37AF1C reads a flat `ldrh ip,[r5],#2` per pixel with no alpha skip.
Setting both bits would desynchronise the two loops.  No record sets both.

flags bit7 clear and bit4 clear (value 0x01) is a plain opaque copy - 0x37B660
`strh ip,[r6],#2` with no test at all.  Those are the full-screen `texture_*`
backgrounds and the `button_*` skins, which have nothing to see through.

================================================================================
5.  PANEL GEOMETRY AND FRAMEBUFFER FORMAT
================================================================================
**480 x 272, 16 bits per pixel, RGB565, top-down, no row padding.**

The LCD task (record id 0x0006, GC2 0x2A2000-0x2A3910) calls its geometry setup
routine 0x2A215C with the numbers as literal immediates - there is nothing to
infer here:

    0x2A261C  ldr r3,[pc,#0x86c]   ; = 0x017B7000   framebuffer base (SDRAM)
    0x2A2620  mov r2,#120,#30      ; = 480          stride, pixels
    0x2A2624  mov r1,#68,#30       ; = 272          height
    0x2A2628  mov r0,#120,#30      ; = 480          width
    0x2A262C  bl  #0x2a215c

Inside 0x2A215C (r4=width, r6=height, sl=stride, r7=framebuffer):

    0x2A2194  lsl r2,r6,#0x10 / orr r2,r4,r2 / str -> 0xFFF08098   (272<<16)|480
    0x2A21D4  ldr r2,=0x01E00110  / str      -> 0xFFF080B4         (480, 272)
    0x2A229C  str r7                         -> 0xFFF08030         DMA base addr
    0x2A22A0  lsr r2,r4,#1 ; lsl #16 ; orr r6 -> 0xFFF08038        frame config
    0x2A22B4  lsr r2,r4,#1                   -> 0xFFF08048
    0x2A227C  sub r2,sl,r4 ; lsr r2,r2,#1 ; lsl #16 ; orr #8 ; orr #2 -> 0xFFF08028

The two `lsr rX,r4,#1` are the proof of the pixel size: the DMA controller is
programmed with **width / 2 32-bit words per scanline**, i.e. 480 px -> 240
words -> 960 bytes -> **exactly 2 bytes per pixel**.  Likewise the stride
correction at 0x2A227C is `(stride_px - width_px) / 2` words.  A 24- or 32-bit
framebuffer would need width and width*2 words respectively.

The 0xFFF080B0/B8/BC/C0 registers are the panel timing block, fed from the LCD
task's .data at 0x015D4000.. as packed `(a<<20)|(b<<10)|c` triples; the task's
own format strings at 0x2A3770..0x2A37B4 label those variables
"V PW / V FP / V BP / H PW / H FP / H BP", and 0x2A34F0 "LCD select bits %d -->
hardware %d" plus 0x2A354C "Haier extra LCD_SLEEP toggle" show several panel
vendors share this code.  The identity of the LCD controller itself (a peripheral
block at 0xFFF08000) is NOT established - see section 7.

Corroboration from the data: the full-screen `texture_*` bitmaps are exactly
480x272, and 480x272 is the maximum width and the maximum height over all 963
bitmaps in the three images.

Rows are top-down and tightly packed: the uncompressed 32bpp blitter advances the
source by `width*4` bytes per row (0x37A548 `mul ip,r2,ip` / `add r7,r7,ip,lsl
#2`) and the paletted one by `width*1` (0x37A868 `mla r5,r6,ip,r5`, no shift).

================================================================================
6.  THE 8-BIT PALETTED VARIANT (+0x01 == 0x08)
================================================================================
No record in any of the three images uses it, but the format is fully readable
from the two blitters that implement it, and both are implemented here.

Uncompressed, 0x37A84C:

    0x37A85C  ldr  r5,[r3,#0xc]        ; pixel data
    0x37A860  ldrh r6,[r3,#2]          ; width
    0x37A868  mla  r5,r6,ip,r5         ; src += width * dy    <- NO shift: 1 B/px
    0x37A87C  add  r5,r5,r1            ; src += dx            <- NO shift
    0x37A874  ldrb r6,[r3]             ; flags
    0x37A884  tst  r6,#0x10            ; colour key?
    0x37A8BC  ldrb r4,[r5],#1          ; index
    0x37A8C0  cmp  r4,r7               ; r7 = [r3,#8]  -> the key is an INDEX
    0x37A8C4  addne r4,r0,r4,lsl #1
    0x37A8C8  ldrhne r4,[r4,#0x3c]     ; colour = palette[index]
    0x37A8CC  strhne r4,[r6]

RLE, 0x37B6BC, reached from 0x37ADE0.  Its row-skip loop states the control-word
format outright:

    0x37B6F8  ldrb  ip,[r4],#1         ; u8 control byte
    0x37B6FC  tst   ip,#0x80
    0x37B700  andne ip,ip,#0x7f
    0x37B704  addne ip,ip,#1           ; literal: n = (ctl & 0x7F) + 1
    0x37B708  addne r4,r4,ip           ;          n BYTES follow  -> 1 B/px
    0x37B70C  addeq r4,r4,#1           ; run:     one byte, repeated ctl+1 times
    0x37B738  ldrb  ip,[r3]            ; flags
    0x37B73C  tst   ip,#0x10           ; colour key?
    0x37B7D8  ldr   r1,[r3,#8]         ; the key
    0x37B7E0  addne ip,r0,ip,lsl #1
    0x37B7E4  ldrhne ip,[ip,#0x3c]     ; colour = palette[index]

So `+0x01` is not a "control-word width" at all: it is the **bits per pixel of
the stored colour**.  0x10 means the pixel IS the RGB565/RGB555 value; 0x08 means
the pixel is an index into a 256-entry RGB565 palette.

**The palette is not in the record.**  r0 is the drawing context (the same
pointer the 16-bit blitters use for the scanline table via `ldr ip,[r0]` /
`ldmib ip,{r4,ip}`), and the palette is inline in it at **+0x3C**, 256 u16
entries.  `decode()` therefore takes an optional `palette=` argument, and refuses
with an explicit message when an 8bpp record turns up without one rather than
inventing colours.  Resource 0x5000 `Color_Table` is NOT this palette: it is 92
`{u16 colour, u16 id}` pairs (0xFFFF/0x10 white, 0x8410/0x11 grey), a named-colour
table, not a 256-entry index space.

================================================================================
7.  WHAT THIS MODULE STILL DOES NOT KNOW
================================================================================
  * unk_06 (+0x06) is 0 in all 963 records and is read by NONE of the four
    blitters (see the per-offset scan in `analysis/bmp_objfields.py`: the object
    is touched only at +0x00, +0x01, +0x02, +0x08 and +0x0C).  The natural C
    struct `{u8 flags; u8 depth; u16 w; u16 h; u32 key; void *data;}` needs
    exactly two bytes of padding at +0x06 to 4-byte-align `key`, and the whole
    object is exactly 16 bytes.  Padding is the strong hypothesis, but it is
    inference, so the field keeps its unk_ name.
  * +0x04 (height) is likewise never read by a blitter - the loops are bounded by
    the caller-supplied clip rectangle instead.  That the field is the height is
    established from the data (RLE output length, uncompressed body length) and
    from 60 resource names in GC2 1.19.4 that encode their own size; see the
    coverage report's "name-encoded dimensions" section.
  * flags bit1 (0x02), bit3 (0x08), bit5 (0x20) and bit6 (0x40) are never set in
    any sample image, AND no instruction inside the four blitters tests the flag
    byte against them.  Disassembling every tst/ands with an immediate over
    0x37A3F8-0x37A84C, 0x37A84C-0x37A988, 0x37ADB4-0x37B6BC and
    0x37B6BC-0x37BEA4 yields only #1, #4, #0x10 and #0x80 against the flag byte;
    the remaining immediates there are #7 (an unroll-remainder mask), #0x8000
    (the u16 RLE literal bit) and #0x80 on the *control byte* of the 8-bit RLE.
    So those four bits are not merely unused in the data, they are unread by the
    consumer.  They stay named unk_flag_02/08/20/40 and are surfaced in
    meta['unknown_flags'] if one ever appears.
  * The RGB555 path (bit2) is implemented from the blend code but no record sets
    the bit, so it has never been tested against real data.
  * The 8bpp paletted paths (section 6) are implemented from the blitters but no
    record uses them; they are covered only by the synthetic self-test.
  * data_ptr (+0x0C) is 0x50 in every record, which is 0x40 (record header) +
    0x10 (this object).  The blitters dereference it directly, and 0x50 is inside
    the ARM exception vector table, so it cannot be a valid absolute address -
    it must be relocated when the record is loaded.  I did not find the loader
    code that rewrites it (scans for `ldr rX,[rY,#0xC] / add / str rX,[rY,#0xC]`
    over CORE, UI and UI_EXTENSION found nothing that fits), so "relocated at
    load" remains a deduction from the arithmetic, not a traced fact.
  * The LCD controller at 0xFFF08000 is not identified.  Its register block is
    mapped here as far as the LCD task uses it (+0x00 control, +0x20 enable,
    +0x28 DMA stride/config, +0x30 DMA base, +0x38 frame size in words/lines,
    +0x48 words per line, +0x94/+0x98 geometry, +0xB0/B4/B8/BC/C0 timing), but
    which silicon that is has not been pinned down.
  * Whether the framebuffer is double buffered was not investigated; only one
    base address (0x017B7000) is programmed here.
"""

from __future__ import annotations

import array
import os
import struct
import sys
import zlib

if __name__ == "__main__" and __package__ is None:      # allow `python fwres/bitmap.py`
    # `python fwres/bitmap.py` puts THIS directory on sys.path[0], where types.py
    # shadows the stdlib `types` module and breaks dataclasses -> re -> enum.
    # Replacing the entry (not just prepending the parent) is the only fix that
    # actually removes the shadow.
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _root = os.path.dirname(_pkg_dir)
    sys.path[:] = [p for p in sys.path
                   if os.path.abspath(p or ".") != _pkg_dir]
    sys.path.insert(0, _root)
    sys.modules.pop("types", None)
    __package__ = "fwres"

from .types import (
    HEADER_SIZE,
    MAGIC,
    DecodeError,
    DecodedImage,
    Resource,
    checkerboard,
    to_png,
)

__all__ = [
    "OBJ_HEADER_SIZE", "SCREEN_WIDTH", "SCREEN_HEIGHT", "SCREEN_BPP",
    "FLAG_RLE", "FLAG_RGB555", "FLAG_ARGB1555", "FLAG_COLOUR_KEY", "FLAG_ALPHA",
    "DEPTH_16BPP", "DEPTH_8BPP", "CTL_16BIT", "CTL_8BIT",
    "MAX_DIMENSION", "MAX_PIXELS",
    "sniff", "decode", "to_png", "parse_object_header",
    "unpack_rle", "unpack_rle8", "normalise_palette",
    "describe", "BitmapHeader",
]

#: Size of the bitmap object header that precedes the pixel data.
OBJ_HEADER_SIZE = 0x10

#: Panel geometry, from the LCD task's literal arguments (section 5).
SCREEN_WIDTH = 480
SCREEN_HEIGHT = 272
SCREEN_BPP = 16

# ---- flag byte at +0x00 ----------------------------------------------------
FLAG_RLE = 0x01          #: pixel data is run-length encoded
FLAG_UNK_02 = 0x02       #: never set, and never tested by any code
FLAG_RGB555 = 0x04       #: colour is 5/5/5 (bit15 ignored) rather than RGB565
FLAG_ARGB1555 = FLAG_RGB555     #: deprecated alias - bit15 is NOT an alpha bit
FLAG_UNK_08 = 0x08       #: never set, and never tested by any code
FLAG_COLOUR_KEY = 0x10   #: no alpha blending; skip pixels equal to colour_key
FLAG_UNK_20 = 0x20       #: never set, and never tested by any code
FLAG_UNK_40 = 0x40       #: never set, and never tested by any code
FLAG_ALPHA = 0x80        #: 4 bytes per pixel: colour + 8-bit alpha

_FLAG_NAMES = [
    (FLAG_RLE, "rle"),
    (FLAG_UNK_02, "unk_flag_02"),
    (FLAG_RGB555, "rgb555"),
    (FLAG_UNK_08, "unk_flag_08"),
    (FLAG_COLOUR_KEY, "colour_key"),
    (FLAG_UNK_20, "unk_flag_20"),
    (FLAG_UNK_40, "unk_flag_40"),
    (FLAG_ALPHA, "alpha"),
]

# ---- stored colour depth at +0x01 ------------------------------------------
DEPTH_16BPP = 0x10       #: pixel is a direct 16-bit colour (all records here)
DEPTH_8BPP = 0x08        #: pixel is an index into a 256-entry RGB565 palette
CTL_16BIT = DEPTH_16BPP  #: deprecated alias (this field is a depth, not a width)
CTL_8BIT = DEPTH_8BPP    #: deprecated alias

#: Sanity ceiling for a declared width/height.  The panel is 480x272; nothing
#: legitimately exceeds it, and this stops a mis-sniffed record from trying to
#: allocate gigabytes.
MAX_DIMENSION = 4096

#: Hard ceiling on width*height.  4096*4096 = 16.7 Mpx -> 67 MB of RGBA, which is
#: already absurd for this device but still survivable; anything larger is
#: refused before a single byte is allocated.
MAX_PIXELS = 4096 * 4096

#: Ceiling on the inflated size of a record, so a corrupt or hostile zlib stream
#: cannot be used as a decompression bomb against the GUI.
MAX_INFLATE = 64 << 20


class BitmapHeader:
    """The 16-byte object header at the front of an inflated bitmap record."""

    __slots__ = ("flags", "pixel_depth", "width", "height", "unk_06",
                 "colour_key", "data_ptr")

    def __init__(self, flags, pixel_depth, width, height, unk_06, colour_key,
                 data_ptr):
        self.flags = flags
        self.pixel_depth = pixel_depth
        self.width = width
        self.height = height
        self.unk_06 = unk_06
        self.colour_key = colour_key
        self.data_ptr = data_ptr

    # -- compatibility ------------------------------------------------------
    @property
    def ctl_width(self) -> int:
        """Deprecated name for `pixel_depth` (+0x01)."""
        return self.pixel_depth

    # -- derived -------------------------------------------------------------
    @property
    def rle(self) -> bool:
        return bool(self.flags & FLAG_RLE)

    @property
    def paletted(self) -> bool:
        return self.pixel_depth == DEPTH_8BPP

    @property
    def bytes_per_pixel(self) -> int:
        """Bytes per STORED pixel.

        8bpp paletted -> 1 (0x37A868 `mla r5,r6,ip,r5`, no shift).
        16bpp         -> 2, or 4 when flags bit7 adds the alpha halfword
                         (`mov r6,#1 / movne r6,#2` at 0x37ADFC-0x37AE04).
        """
        if self.pixel_depth == DEPTH_8BPP:
            return 1
        return 4 if self.flags & FLAG_ALPHA else 2

    @property
    def pixel_count(self) -> int:
        return self.width * self.height

    @property
    def colour_format(self) -> str:
        if self.pixel_depth == DEPTH_8BPP:
            return "pal8"
        return "rgb555" if self.flags & FLAG_RGB555 else "rgb565"

    @property
    def flag_names(self) -> list[str]:
        return [n for bit, n in _FLAG_NAMES if self.flags & bit]

    def as_dict(self) -> dict:
        return {
            "flags": self.flags,
            "flag_names": self.flag_names,
            "pixel_depth": self.pixel_depth,
            "ctl_width": self.pixel_depth,          # deprecated alias
            "width": self.width,
            "height": self.height,
            "unk_06": self.unk_06,
            "colour_key": self.colour_key,
            "data_ptr": self.data_ptr,
            "bytes_per_pixel": self.bytes_per_pixel,
            "colour_format": self.colour_format,
            "compression": "rle16" if self.rle else "none",
        }

    def __repr__(self) -> str:
        return (f"BitmapHeader({self.width}x{self.height}, flags=0x{self.flags:02X}"
                f" [{'|'.join(self.flag_names) or 'none'}], "
                f"{self.bytes_per_pixel * 8}bpp {self.colour_format})")


# --------------------------------------------------------------------- parsing

def parse_object_header(blob: bytes) -> BitmapHeader:
    """Parse the 16-byte bitmap object header from an INFLATED record payload.

    Raises DecodeError (a ValueError) on anything that cannot be a bitmap: short
    blobs, zero or absurd dimensions, an unknown colour depth.  Callers can rely
    on a returned header being safe to allocate from.
    """
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise DecodeError(f"expected bytes, got {type(blob).__name__}")
    if len(blob) < OBJ_HEADER_SIZE:
        raise DecodeError(f"only {len(blob)} bytes; need at least {OBJ_HEADER_SIZE}")
    flags, depth, width, height, unk_06 = struct.unpack_from("<BBHHH", blob, 0)
    colour_key, data_ptr = struct.unpack_from("<II", blob, 8)
    hdr = BitmapHeader(flags, depth, width, height, unk_06, colour_key, data_ptr)
    if width == 0 or height == 0:
        raise DecodeError(f"zero-sized bitmap {width}x{height}")
    if width > MAX_DIMENSION or height > MAX_DIMENSION:
        raise DecodeError(
            f"implausible dimensions {width}x{height} (ceiling {MAX_DIMENSION}; "
            f"the panel is {SCREEN_WIDTH}x{SCREEN_HEIGHT})"
        )
    if width * height > MAX_PIXELS:
        raise DecodeError(f"{width}x{height} exceeds the {MAX_PIXELS} pixel ceiling")
    if depth not in (DEPTH_8BPP, DEPTH_16BPP):
        raise DecodeError(
            f"unknown colour depth 0x{depth:02X} at +0x01 "
            f"(expected 0x10 = direct 16-bit or 0x08 = 8-bit paletted)"
        )
    return hdr


def unpack_rle(body: bytes, bytes_per_pixel: int, want_pixels: int, *,
               strict: bool = True) -> bytes:
    """Expand the 16-bit-control-word RLE.  Returns want_pixels*bpp bytes.

    Mirrors the loop at 0x37AE40: u16le control word, bit15 = literal, and the
    count is always (ctl & 0x7FFF) + 1.

    strict=True (the default) raises DecodeError on truncation, overrun or
    leftover bytes, because any of those means the format assumption is wrong and
    silently returning a short buffer would hide that.  strict=False clamps
    instead and the caller is expected to report the damage.
    """
    if bytes_per_pixel <= 0 or want_pixels < 0:
        raise DecodeError("bad RLE parameters")
    psz = bytes_per_pixel
    limit = want_pixels * psz
    out = bytearray(limit)
    body = bytes(body)
    n = len(body)
    pos = 0          # read cursor in body
    dst = 0          # write cursor in out
    while pos + 2 <= n and dst < limit:
        ctl = body[pos] | (body[pos + 1] << 8)
        pos += 2
        count = (ctl & 0x7FFF) + 1
        span = count * psz
        if dst + span > limit:
            if strict:
                raise DecodeError(
                    f"RLE overruns: run of {count} px at output pixel "
                    f"{dst // psz} exceeds the declared {want_pixels}"
                )
            span = limit - dst
            count = span // psz
        if ctl & 0x8000:                       # literal: `count` pixels follow
            if pos + span > n:
                if strict:
                    raise DecodeError(
                        f"RLE literal of {count} px is truncated "
                        f"({n - pos} of {span} bytes left)"
                    )
                span = max(0, (n - pos) // psz) * psz
            out[dst:dst + span] = body[pos:pos + span]
            pos += span
        else:                                  # run: one pixel, repeated
            if pos + psz > n:
                if strict:
                    raise DecodeError("RLE run value is truncated")
                break
            out[dst:dst + span] = body[pos:pos + psz] * (span // psz)
            pos += psz
        dst += span
    if strict:
        if dst != limit:
            raise DecodeError(
                f"RLE produced {dst // psz} pixels, header declares {want_pixels}"
            )
        if pos != n:
            raise DecodeError(
                f"RLE left {n - pos} of {n} bytes unconsumed; the stream is not "
                f"a plain 16-bit-control-word RLE"
            )
    return bytes(out)


def unpack_rle8(body: bytes, want_pixels: int, *, strict: bool = True) -> bytes:
    """Expand the 8-bit-control-word RLE used by the paletted blitter 0x37B6BC.

        ctl = u8
        n   = (ctl & 0x7F) + 1
        ctl & 0x80 -> LITERAL: n index bytes follow   (0x37B708 add r4,r4,ip)
        ctl & 0x80 == 0 -> RUN: one index byte, repeated n times (0x37B70C)

    Pixels are single palette-index bytes, so there is no bytes_per_pixel here.
    Never exercised by the three sample images; see the synthetic self-test.
    """
    if want_pixels < 0:
        raise DecodeError("bad RLE parameters")
    out = bytearray(want_pixels)
    body = bytes(body)
    n = len(body)
    pos = dst = 0
    while pos < n and dst < want_pixels:
        ctl = body[pos]
        pos += 1
        count = (ctl & 0x7F) + 1
        if dst + count > want_pixels:
            if strict:
                raise DecodeError(
                    f"8-bit RLE overruns: run of {count} px at output pixel "
                    f"{dst} exceeds the declared {want_pixels}"
                )
            count = want_pixels - dst
        if ctl & 0x80:                         # literal
            if pos + count > n:
                if strict:
                    raise DecodeError(
                        f"8-bit RLE literal of {count} px is truncated "
                        f"({n - pos} of {count} bytes left)"
                    )
                count = n - pos
            out[dst:dst + count] = body[pos:pos + count]
            pos += count
        else:                                  # run
            if pos >= n:
                if strict:
                    raise DecodeError("8-bit RLE run value is truncated")
                break
            out[dst:dst + count] = body[pos:pos + 1] * count
            pos += 1
        dst += count
    if strict:
        if dst != want_pixels:
            raise DecodeError(
                f"8-bit RLE produced {dst} pixels, header declares {want_pixels}"
            )
        if pos != n:
            raise DecodeError(
                f"8-bit RLE left {n - pos} of {n} bytes unconsumed"
            )
    return bytes(out)


# ------------------------------------------------------------- pixel conversion
#
# 5/6-bit channels are widened by bit replication ((v<<3)|(v>>2)), which maps
# 0x1F -> 0xFF exactly.  The panel's own blend path uses a plain <<3 / <<2
# (0x37B1E8 `asreq r4,r4,#8` on a 0xF800 mask), leaving the low bits zero; that
# is right for a 565 framebuffer but would darken a PNG by up to 3%, so standard
# replication is used for export.  Pass hardware_shift=True to decode() to
# reproduce the panel's arithmetic exactly.

_RGB_TABLES: dict[tuple[str, bool], list[bytes]] = {}


def _rgb_table(fmt: str, hardware_shift: bool) -> list[bytes]:
    """65536-entry table: colour value -> 3 packed RGB bytes.  Cached."""
    key = (fmt, bool(hardware_shift))
    tab = _RGB_TABLES.get(key)
    if tab is not None:
        return tab
    out = []
    if fmt == "rgb555":
        for v in range(65536):
            r = (v >> 10) & 0x1F
            g = (v >> 5) & 0x1F
            b = v & 0x1F
            if hardware_shift:
                out.append(bytes((r << 3, g << 3, b << 3)))
            else:
                out.append(bytes(((r << 3) | (r >> 2), (g << 3) | (g >> 2),
                                  (b << 3) | (b >> 2))))
    else:                                       # rgb565
        for v in range(65536):
            r = (v >> 11) & 0x1F
            g = (v >> 5) & 0x3F
            b = v & 0x1F
            if hardware_shift:
                out.append(bytes((r << 3, g << 2, b << 3)))
            else:
                out.append(bytes(((r << 3) | (r >> 2), (g << 2) | (g >> 4),
                                  (b << 3) | (b >> 2))))
    _RGB_TABLES[key] = out
    return out


def _u16_array(data: bytes) -> array.array:
    """Little-endian u16 view of `data`, byte-swapped on big-endian hosts."""
    arr = array.array("H")
    arr.frombytes(bytes(data))
    if sys.byteorder == "big":
        arr.byteswap()
    return arr


def normalise_palette(palette) -> list[bytes]:
    """Accept several palette spellings, return 256 x 3 packed RGB bytes.

    Accepted:
      * bytes/bytearray of 512 -> 256 little-endian u16 RGB565 entries
      * a sequence of <=256 ints  -> RGB565 values
      * a sequence of <=256 (r, g, b) or (r, g, b, a) tuples -> 8-bit channels
    Short palettes are padded with black.  This is only used by the 8bpp
    paletted paths (section 6); the panel keeps this table in the drawing
    context at +0x3C, not in the record.
    """
    tab = _rgb_table("rgb565", False)
    out: list[bytes] = []
    if isinstance(palette, (bytes, bytearray, memoryview)):
        raw = bytes(palette)
        if len(raw) % 2:
            raise DecodeError(f"palette of {len(raw)} bytes is not a whole "
                              f"number of 16-bit entries")
        out = [tab[v] for v in _u16_array(raw)]
    else:
        try:
            items = list(palette)
        except TypeError as exc:
            raise DecodeError(f"palette is not iterable ({exc})") from exc
        for it in items:
            if isinstance(it, int):
                out.append(tab[it & 0xFFFF])
            else:
                try:
                    r, g, b = (int(x) & 0xFF for x in tuple(it)[:3])
                except Exception as exc:
                    raise DecodeError(f"bad palette entry {it!r} ({exc})") from exc
                out.append(bytes((r, g, b)))
    if len(out) > 256:
        raise DecodeError(f"palette has {len(out)} entries; the index is a byte")
    out.extend([b"\x00\x00\x00"] * (256 - len(out)))
    return out


def _to_rgba(pixels: bytes, hdr: BitmapHeader, hardware_shift: bool,
             palette: list[bytes] | None) -> bytes:
    """Convert unpacked pixel units to straight (un-premultiplied) RGBA8888.

    Everything here is slice assignment and table lookups so that a full-screen
    480x272 bitmap converts in a few milliseconds rather than a Python loop over
    130,560 pixels.
    """
    count = hdr.pixel_count
    out = bytearray(count * 4)

    if hdr.paletted:
        tab = palette or []
        rgb = b"".join(map(tab.__getitem__, pixels[:count]))
        if hdr.flags & FLAG_COLOUR_KEY:
            key = hdr.colour_key & 0xFF
            atab = bytearray(b"\xff" * 256)
            atab[key] = 0
            alpha = bytes(map(atab.__getitem__, pixels[:count]))
        else:
            alpha = b"\xff" * count
    else:
        tab = _rgb_table(hdr.colour_format, hardware_shift)
        if hdr.bytes_per_pixel == 4:
            # De-interleave {u16 colour, alpha, pad} without a Python loop.
            # Alpha byte position depends on the compression flag - module docs
            # section 4.  RLE: `ldrb r7,[r5],#2` (0x37B1A4) => +2.
            # Raw: `ldrh r3,[r7],#2; lsrs r3,r3,#8` (0x37A5A0) => +3.
            a_off = 2 if hdr.rle else 3
            cb = bytearray(count * 2)
            cb[0::2] = pixels[0:count * 4:4]
            cb[1::2] = pixels[1:count * 4:4]
            rgb = b"".join(map(tab.__getitem__, _u16_array(cb)))
            alpha = pixels[a_off:count * 4:4]
        else:
            colours = _u16_array(pixels[:count * 2])
            rgb = b"".join(map(tab.__getitem__, colours))
            if hdr.flags & FLAG_COLOUR_KEY:
                key = hdr.colour_key & 0xFFFF
                atab = bytearray(b"\xff" * 65536)
                atab[key] = 0
                alpha = bytes(map(atab.__getitem__, colours))
            else:
                alpha = b"\xff" * count

    out[0::4] = rgb[0::3]
    out[1::4] = rgb[1::3]
    out[2::4] = rgb[2::3]
    out[3::4] = alpha
    return bytes(out)


# ---------------------------------------------------------------- payload access

def _inflate_bounded(data: bytes) -> bytes:
    """zlib.decompress with a hard output ceiling, so a bomb cannot OOM the GUI."""
    obj = zlib.decompressobj()
    blob = obj.decompress(data, MAX_INFLATE)
    if not obj.eof and obj.unconsumed_tail:
        raise zlib.error(f"stream inflates past the {MAX_INFLATE}-byte ceiling")
    if not obj.eof:
        # ran out of input before the stream ended
        raise zlib.error("truncated zlib stream")
    return blob


def _inflated(res: Resource) -> bytes:
    """Inflated record payload, tolerating a caller that hands us a whole record.

    The contract says `payload` starts after the 0x40 container header, but a GUI
    that slices differently should still work, so the zlib stream is located
    rather than assumed.
    """
    payload = getattr(res, "payload", None) or b""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise DecodeError(f"{_name(res)}: payload is {type(payload).__name__}, "
                          f"not bytes")
    payload = bytes(payload)
    if not payload:
        raise DecodeError(f"{_name(res)}: empty payload")

    candidates = []
    if payload[:2] == b"\x78\x9c":
        candidates.append(0)
    if payload[:4] == struct.pack("<I", MAGIC):     # caller passed the whole record
        candidates.append(HEADER_SIZE)
    idx = payload.find(b"\x78\x9c")
    if 0 <= idx <= 0x80 and idx not in candidates:
        candidates.append(idx)

    declared = _declared_size(res)
    last_err = None
    for off in candidates:
        try:
            blob = _inflate_bounded(payload[off:])
        except zlib.error as exc:
            last_err = exc
            continue
        if off >= 4:                               # cross-check the length field
            want = struct.unpack_from("<I", payload, off - 4)[0]
            if want and want != len(blob):
                last_err = f"inflated {len(blob)} bytes, +0x3C says {want}"
                continue
        elif declared and declared != len(blob):
            last_err = f"inflated {len(blob)} bytes, header says {declared}"
            continue
        return blob

    # Not compressed after all - maybe the caller already inflated it.
    if len(payload) >= OBJ_HEADER_SIZE and payload[1] in (DEPTH_16BPP, DEPTH_8BPP):
        return payload
    raise DecodeError(
        f"{_name(res)}: no usable zlib stream at the start of the payload "
        f"(first bytes {payload[:8].hex(' ')}"
        + (f"; {last_err}" if last_err else "") + ")"
    )


def _name(res) -> str:
    try:
        return str(getattr(res, "name", "?")) or "?"
    except Exception:
        return "?"


def _declared_size(res) -> int:
    hdr = getattr(res, "header", None)
    if isinstance(hdr, dict):
        try:
            return int(hdr.get("uncompressed_size") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


# ------------------------------------------------------------------- public API

def sniff(res: Resource) -> float:
    """Confidence that this module can decode `res`.  Cheap; never raises."""
    try:
        klass = (int(res.resource_id) >> 12) & 0xF
        payload = getattr(res, "payload", None) or b""
        if not payload:
            return 0.0
        looks_zlib = bytes(payload[:2]) == b"\x78\x9c"
        if klass != 0x2:
            # Not a bitmap resource id.  Only claim it if it is unmistakably a
            # bitmap object, and then weakly so a dedicated decoder wins.
            if not looks_zlib or not _declared_size(res):
                return 0.0
            return 0.15 if getattr(res, "kind", "") == "bitmap" else 0.05
        if not looks_zlib:
            return 0.25                    # right class, unexpected payload shape
        if not _declared_size(res):
            return 0.30
        return 0.95
    except Exception:
        return 0.0


def decode(res: Resource, *, hardware_shift: bool = False, palette=None,
           strict: bool = True) -> DecodedImage:
    """Decode a class-0x2 bitmap record to straight (un-premultiplied) RGBA8888.

    hardware_shift=True reproduces the panel's own 5/6 -> 8 bit widening (a plain
    left shift, low bits zero) instead of the standard bit replication.

    palette= supplies the 256-entry RGB565 table needed by the 8-bit paletted
    variant (+0x01 == 0x08).  That table lives in the drawing context at +0x3C on
    the real device, not in the record, so it cannot be recovered from the file;
    without it an 8bpp record is refused rather than guessed at.  See
    `normalise_palette` for the accepted spellings.

    strict=False lets a damaged RLE stream through, clamped to the declared size,
    with the damage reported in `meta['warnings']`.  The default is strict=True.

    Raises DecodeError (a ValueError) - and nothing else - on any failure.
    """
    try:
        return _decode(res, hardware_shift, palette, strict)
    except DecodeError:
        raise
    except (ValueError, struct.error) as exc:      # ValueError covers zlib.error
        raise DecodeError(f"{_name(res)}: {exc}") from exc
    except MemoryError as exc:
        raise DecodeError(f"{_name(res)}: out of memory decoding this record") from exc
    except Exception as exc:                       # never let the GUI see a crash
        raise DecodeError(
            f"{_name(res)}: unexpected {type(exc).__name__} while decoding ({exc})"
        ) from exc


def _decode(res, hardware_shift, palette, strict) -> DecodedImage:
    blob = _inflated(res)
    hdr = parse_object_header(blob)
    warnings: list[str] = []

    pal = None
    if hdr.paletted:
        if palette is None:
            raise DecodeError(
                f"{_name(res)}: +0x01 is 0x08, the 8-bit palette-indexed variant "
                f"(blitters UI 0x37A84C and 0x37B6BC). Its 256-entry RGB565 "
                f"palette lives in the drawing context at +0x3C, not in the "
                f"record, so it cannot be recovered from the firmware file - "
                f"pass palette=... to decode() to render it."
            )
        pal = normalise_palette(palette)

    body = blob[OBJ_HEADER_SIZE:]
    psz = hdr.bytes_per_pixel
    want = hdr.pixel_count * psz
    if hdr.rle:
        unpack = ((lambda st: unpack_rle8(body, hdr.pixel_count, strict=st))
                  if hdr.paletted
                  else (lambda st: unpack_rle(body, psz, hdr.pixel_count, strict=st)))
        try:
            pixels = unpack(True)
        except DecodeError as exc:
            if strict:
                raise
            # Salvage what the stream does contain so the GUI can still show
            # something, but say exactly what was wrong with it.
            warnings.append(f"RLE stream is damaged: {exc}")
            pixels = unpack(False)
        ratio = len(body) / float(want) if want else 0.0
    else:
        if len(body) != want:
            if strict:
                raise DecodeError(
                    f"{_name(res)}: uncompressed body is {len(body)} bytes but "
                    f"{hdr.width}x{hdr.height} at {psz} B/px needs {want}"
                )
            warnings.append(f"uncompressed body is {len(body)} bytes, need {want}")
            pixels = body[:want].ljust(want, b"\x00")
        else:
            pixels = body
        ratio = 1.0

    rgba = _to_rgba(pixels, hdr, hardware_shift, pal)

    meta = hdr.as_dict()
    meta.update({
        "decoder": "fwres.bitmap",
        "object_header_size": OBJ_HEADER_SIZE,
        "packed_bytes": len(body),
        "unpacked_bytes": want,
        "rle_ratio": round(ratio, 4),
        "row_order": "top-down",
        "row_padding": 0,
        "alpha_byte_offset": (2 if hdr.rle else 3) if psz == 4 else None,
        "alpha_source": (
            "per-pixel 8-bit" if psz == 4
            else ("colour key 0x%04X" % (hdr.colour_key & 0xFFFF)
                  if hdr.flags & FLAG_COLOUR_KEY else "opaque")
        ),
        "channel_widening": "hardware shift" if hardware_shift else "bit replication",
        "panel": f"{SCREEN_WIDTH}x{SCREEN_HEIGHT} RGB565",
        "fullscreen": hdr.width == SCREEN_WIDTH and hdr.height == SCREEN_HEIGHT,
    })
    unknown = [n for n in hdr.flag_names if n.startswith("unk_")]
    if unknown:
        meta["unknown_flags"] = unknown
    if hdr.unk_06:
        meta["unk_06_nonzero"] = hdr.unk_06
    if hdr.data_ptr != HEADER_SIZE + OBJ_HEADER_SIZE:
        meta["data_ptr_unexpected"] = hdr.data_ptr
    if (hdr.flags & FLAG_COLOUR_KEY) and (hdr.flags & FLAG_ALPHA):
        # See section 4: the firmware's own two loops disagree about the pixel
        # size in this combination, so it is not a supported encoding.
        warnings.append(
            "flags set both bit4 (colour key) and bit7 (alpha); the firmware's "
            "row-skip loop 0x37AE40 and colour-key draw loop 0x37AEF0 disagree "
            "about the pixel size in that case, so this record cannot be right"
        )
    if warnings:
        meta["warnings"] = warnings

    return DecodedImage(hdr.width, hdr.height, rgba, meta)


def describe(res: Resource) -> str:
    """One-line human summary, or the reason decoding fails."""
    try:
        img = decode(res)
    except ValueError as exc:
        return f"{_name(res)}: UNDECODED - {exc}"
    m = img.meta
    return (f"{_name(res)}: {img.width}x{img.height} "
            f"{m['bytes_per_pixel'] * 8}bpp {m['colour_format']} "
            f"{m['compression']} [{'|'.join(m['flag_names']) or 'none'}] "
            f"{m['packed_bytes']}->{m['unpacked_bytes']}B "
            f"alpha={m['alpha_source']}")


# ============================================================== self-test / main

def _iter_bitmaps(path: str):
    """Yield every class-0x2 Resource in a firmware image."""
    from ._fallback import load_firmware
    fw = load_firmware(path)
    for res in fw.resources:
        if (res.resource_id >> 12) & 0xF == 0x2:
            yield res


def _contact_sheet(items, cols=12, cell=64, pad=4):
    """Lay decoded images out on a checkerboard grid -> a single DecodedImage."""
    rows = (len(items) + cols - 1) // cols
    W = cols * (cell + pad) + pad
    H = rows * (cell + pad) + pad
    buf = bytearray(W * H * 4)
    for i in range(0, len(buf), 4):
        x = (i // 4) % W
        y = (i // 4) // W
        v = 0x50 if (((x // 8) & 1) ^ ((y // 8) & 1)) else 0x38
        buf[i] = buf[i + 1] = buf[i + 2] = v
        buf[i + 3] = 255
    for n, img in enumerate(items):
        # nearest-neighbour downscale to fit the cell, preserving aspect
        scale = max(1, (max(img.width, img.height) + cell - 1) // cell)
        w, h = max(1, img.width // scale), max(1, img.height // scale)
        ox = pad + (n % cols) * (cell + pad) + (cell - w) // 2
        oy = pad + (n // cols) * (cell + pad) + (cell - h) // 2
        for y in range(h):
            sy = y * scale
            for x in range(w):
                s = (sy * img.width + x * scale) * 4
                a = img.rgba[s + 3]
                if not a:
                    continue
                d = ((oy + y) * W + ox + x) * 4
                if a == 255:
                    buf[d:d + 3] = img.rgba[s:s + 3]
                else:
                    ia = 255 - a
                    for c in range(3):
                        buf[d + c] = (img.rgba[s + c] * a + buf[d + c] * ia) // 255
    return DecodedImage(W, H, bytes(buf), {"contact_sheet": len(items)})


def _safe(name: str) -> str:
    return "".join(c if (c.isalnum() or c in "._-") else "_" for c in name)[:60]


# ------------------------------------------------------------------ robustness

def _fake(payload: bytes, name="synthetic", rid=0x2FFF, usize=0) -> Resource:
    """A Resource carrying an arbitrary RAW payload (already-compressed bytes)."""
    return Resource(index=-1, resource_id=rid, kind="bitmap", name=name,
                    flash_start=0, size=len(payload) + HEADER_SIZE,
                    payload=payload, header={"uncompressed_size": usize})


def _rec(blob: bytes, name="synthetic", rid=0x2FFF, usize=None) -> Resource:
    """A Resource whose payload is `blob` zlib-compressed, exactly as on flash."""
    return _fake(zlib.compress(blob, 6), name, rid,
                 len(blob) if usize is None else usize)


def _obj(flags, depth, w, h, key=0, unk06=0, ptr=0x50) -> bytes:
    return struct.pack("<BBHHHII", flags, depth, w, h, unk06, key, ptr)


def _robustness() -> list[str]:
    """Feed the decoder deliberately broken records; nothing may escape as a
    non-ValueError, and nothing may hang or allocate wildly."""
    lines = []
    cases = []

    cases.append(("empty payload", _fake(b"")))
    cases.append(("payload is not bytes",
                  Resource(-1, 0x2FFF, "bitmap", "notbytes", 0, 0, None, {})))
    cases.append(("garbage, no zlib", _fake(b"\x00" * 64)))
    cases.append(("truncated zlib stream",
                  _fake(zlib.compress(b"\x81\x10" + b"\x00" * 62, 6)[:6], usize=64)))
    cases.append(("object header too short", _rec(b"\x81\x10\x04\x00")))
    cases.append(("zero width", _rec(_obj(0x00, 0x10, 0, 8) + b"\x00" * 16)))
    cases.append(("zero height", _rec(_obj(0x00, 0x10, 8, 0) + b"\x00" * 16)))
    cases.append(("absurd dimensions",
                  _rec(_obj(0x00, 0x10, 0xFFFF, 0xFFFF) + b"\x00" * 16)))
    cases.append(("unknown colour depth",
                  _rec(_obj(0x00, 0x20, 8, 8) + b"\x00" * 128)))
    cases.append(("uncompressed body too short",
                  _rec(_obj(0x00, 0x10, 8, 8) + b"\x00" * 16)))
    cases.append(("uncompressed body too long",
                  _rec(_obj(0x00, 0x10, 8, 8) + b"\x00" * 999)))
    cases.append(("RLE truncated mid-literal",
                  _rec(_obj(0x01, 0x10, 8, 8) + struct.pack("<H", 0x8000 | 63))))
    cases.append(("RLE overruns the image",
                  _rec(_obj(0x01, 0x10, 2, 2) + struct.pack("<HH", 999, 0x1234))))
    cases.append(("RLE leaves bytes over",
                  _rec(_obj(0x01, 0x10, 2, 2)
                       + struct.pack("<HH", 3, 0x1234) + b"\xAA\xBB")))
    cases.append(("8bpp without a palette",
                  _rec(_obj(0x00, 0x08, 4, 4) + b"\x00" * 16)))
    cases.append(("declared size disagrees",
                  _rec(_obj(0x00, 0x10, 2, 2) + b"\x00" * 8, usize=9999)))
    # a few KB of zlib that inflates to 80 MB, over the MAX_INFLATE ceiling
    cases.append(("decompression bomb", _rec(b"\x00" * (80 << 20))))

    for label, res in cases:
        try:
            decode(res)
        except DecodeError as exc:
            lines.append(f"    OK   {label:<32} -> {str(exc)[:110]}")
        except ValueError as exc:
            lines.append(f"    OK   {label:<32} -> ValueError {str(exc)[:60]}")
        except Exception as exc:                  # noqa: BLE001 - that is the test
            lines.append(f"    FAIL {label:<32} -> escaped "
                         f"{type(exc).__name__}: {exc}")
        else:
            lines.append(f"    FAIL {label:<32} -> decoded, expected a refusal")

    # sniff() must never raise, whatever it is handed
    for bad in (None, 0, "x", _fake(b""), object()):
        try:
            sniff(bad)
        except Exception as exc:                  # noqa: BLE001
            lines.append(f"    FAIL sniff({type(bad).__name__}) raised {exc!r}")
    lines.append("    OK   sniff() never raises")

    # non-strict recovery: a damaged RLE must still produce a viewable image
    broken = _rec(_obj(0x01, 0x10, 4, 4)
                  + struct.pack("<H", 0x8000 | 3) + b"\x11\x22")
    try:
        img = decode(broken, strict=False)
        ok = img.width == 4 and img.height == 4 and len(img.rgba) == 64
        lines.append(f"    {'OK  ' if ok else 'FAIL'} strict=False salvage      "
                     f"       -> {img.width}x{img.height}, "
                     f"warnings={img.meta.get('warnings')}")
    except Exception as exc:                      # noqa: BLE001
        lines.append(f"    FAIL strict=False salvage raised {type(exc).__name__}: {exc}")
    return lines


def _synthetic_paths() -> list[str]:
    """Exercise the three decoder paths that no sample record uses.

    These are round-trip tests against hand-built streams that follow the
    disassembly in sections 4 and 6, so they prove the implementation matches the
    documented format - they do NOT prove the firmware ever emits such records.
    """
    lines = []

    # ---- RGB555 (flags bit2) ------------------------------------------------
    # 0x7C00 = pure red, 0x03E0 = pure green, 0x001F = pure blue, bit15 ignored.
    px = struct.pack("<4H", 0x7C00, 0x03E0, 0x001F, 0xFFFF)
    res = _rec(_obj(0x04, 0x10, 4, 1) + px, name="rgb555")
    img = decode(res)
    got = [tuple(img.rgba[i * 4:i * 4 + 3]) for i in range(4)]
    want = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)]
    lines.append(f"    {'OK  ' if got == want else 'FAIL'} rgb555 channels        "
                 f"     {got}")
    # and bit15 really must not matter
    px2 = struct.pack("<4H", 0xFC00, 0x83E0, 0x801F, 0x7FFF)
    img2 = decode(_rec(_obj(0x04, 0x10, 4, 1) + px2))
    same = img2.rgba == img.rgba
    lines.append(f"    {'OK  ' if same else 'FAIL'} rgb555 ignores bit15")

    # ---- 8bpp paletted, uncompressed (0x37A84C) -----------------------------
    pal = [0x0000, 0xF800, 0x07E0, 0x001F] + [0] * 252
    res = _rec(_obj(0x00, 0x08, 4, 1) + bytes([0, 1, 2, 3]))
    img = decode(res, palette=pal)
    got = [tuple(img.rgba[i * 4:i * 4 + 4]) for i in range(4)]
    want = [(0, 0, 0, 255), (255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255)]
    lines.append(f"    {'OK  ' if got == want else 'FAIL'} pal8 uncompressed      "
                 f"     {got}")
    # colour key on an INDEX (0x37A8C0 cmp r4,r7 with r7 = object+8)
    img = decode(_rec(_obj(0x10, 0x08, 4, 1, key=1) + bytes([0, 1, 2, 3])),
                 palette=pal)
    alphas = list(img.rgba[3::4])
    lines.append(f"    {'OK  ' if alphas == [255, 0, 255, 255] else 'FAIL'} "
                 f"pal8 colour key is an index  {alphas}")

    # ---- 8bpp paletted, RLE (0x37B6BC) --------------------------------------
    #   run  : ctl=0x03            -> index byte repeated 4 times
    #   lit  : ctl=0x80|0x03       -> 4 index bytes follow
    stream = bytes([0x03, 0x01]) + bytes([0x83, 0x00, 0x01, 0x02, 0x03])
    img = decode(_rec(_obj(0x01, 0x08, 8, 1) + stream), palette=pal)
    got = [tuple(img.rgba[i * 4:i * 4 + 3]) for i in range(8)]
    want = [(255, 0, 0)] * 4 + [(0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255)]
    lines.append(f"    {'OK  ' if got == want else 'FAIL'} pal8 8-bit-ctl RLE")

    # ---- hardware_shift -----------------------------------------------------
    white = _obj(0x00, 0x10, 1, 1) + struct.pack("<H", 0xFFFF)
    hw = tuple(decode(_rec(white), hardware_shift=True).rgba[:3])
    rep = tuple(decode(_rec(white)).rgba[:3])
    hw_ok = hw == (248, 252, 248) and rep == (255, 255, 255)
    lines.append(f"    {'OK  ' if hw_ok else 'FAIL'} "
                 f"hardware_shift vs replication  {hw} / {rep}")

    # ---- the RLE alpha byte really is at +2 when compressed, +3 when not -----
    #  one literal pixel, colour 0xF800, alpha 0x40, pad = sign-extension 0x00
    rle = struct.pack("<HHBB", 0x8000, 0xF800, 0x40, 0x00)
    a_rle = decode(_rec(_obj(0x81, 0x10, 1, 1) + rle)).rgba[3]
    raw = struct.pack("<HH", 0xF800, 0x4000)
    a_raw = decode(_rec(_obj(0x80, 0x10, 1, 1) + raw)).rgba[3]
    lines.append(f"    {'OK  ' if a_rle == 0x40 and a_raw == 0x40 else 'FAIL'} "
                 f"alpha at +2 (rle) / +3 (raw)  {a_rle:#04x} / {a_raw:#04x}")
    return lines


def _invariants(path: str) -> list[str]:
    """Re-check every claim the module documentation makes, against real data.

    Returns a list of lines for the report.  Anything that comes back as a
    violation means the format notes above are wrong and must be revised.
    """
    import re
    dim_re = re.compile(r"(?<![0-9])(\d{1,4})x(\d{1,4})(?![0-9])")

    z_at_40 = usize_match = ptr_50 = unk6_zero = depth16 = 0
    sext_ok = sext_bad = 0
    raw32_pad_zero = raw32_pad_bad = 0
    key4_and_alpha = 0
    name_total = name_exact = name_swap = 0
    name_delta: dict[tuple[int, int], int] = {}
    key_by_flag: dict[int, set] = {}
    total = 0
    for res in _iter_bitmaps(path):
        total += 1
        if res.payload[:2] == b"\x78\x9c":
            z_at_40 += 1
        blob = _inflated(res)
        if res.header.get("uncompressed_size") == len(blob):
            usize_match += 1
        hdr = parse_object_header(blob)
        ptr_50 += hdr.data_ptr == HEADER_SIZE + OBJ_HEADER_SIZE
        unk6_zero += hdr.unk_06 == 0
        depth16 += hdr.pixel_depth == DEPTH_16BPP
        key4_and_alpha += bool(hdr.flags & FLAG_COLOUR_KEY
                               and hdr.flags & FLAG_ALPHA)
        key_by_flag.setdefault(hdr.flags, set()).add(hdr.colour_key)
        m = dim_re.search(res.name)
        if m:
            name_total += 1
            w, h = int(m.group(1)), int(m.group(2))
            if (w, h) == (hdr.width, hdr.height):
                name_exact += 1
            else:
                if (h, w) == (hdr.width, hdr.height):
                    name_swap += 1
                d = (hdr.width - w, hdr.height - h)
                name_delta[d] = name_delta.get(d, 0) + 1
        if hdr.bytes_per_pixel == 4:
            body = blob[OBJ_HEADER_SIZE:]
            px = (unpack_rle(body, 4, hdr.pixel_count) if hdr.rle else body)
            b2 = px[2::4]
            b3 = px[3::4]
            for v2, v3 in zip(b2, b3):
                if hdr.rle:                       # b3 must be sign-ext of alpha b2
                    if v3 == (0xFF if v2 >= 0x80 else 0x00):
                        sext_ok += 1
                    else:
                        sext_bad += 1
                else:                             # b2 must be padding
                    if v2 == 0:
                        raw32_pad_zero += 1
                    else:
                        raw32_pad_bad += 1
    out = [
        f"  zlib '78 9c' at payload+0                   {z_at_40}/{total}",
        f"  inflated length == header +0x3C             {usize_match}/{total}",
        f"  object +0x0C == 0x50 (= 0x40 + 0x10)        {ptr_50}/{total}",
        f"  object +0x06 (unk_06) == 0                  {unk6_zero}/{total}",
        f"  object +0x01 == 0x10 (direct 16-bit colour) {depth16}/{total}",
        f"  flags bit4 AND bit7 together (must be 0)    {key4_and_alpha}/{total}",
        f"  RLE 32bpp: byte+3 == sign-ext(byte+2)       {sext_ok} ok, {sext_bad} violations",
        f"  raw 32bpp: byte+2 == 0 (pad, alpha is +3)   {raw32_pad_zero} ok, "
        f"{raw32_pad_bad} violations",
        f"  names encoding their own WxH                {name_total}",
        f"    ... width/height match exactly            {name_exact}",
        f"    ... would match if w/h were SWAPPED       {name_swap}  "
        f"(0 = the field order is right)",
    ]
    for d in sorted(name_delta, key=lambda k: -name_delta[k])[:6]:
        tag = f"dw={d[0]:+d} dh={d[1]:+d}"
        out.append(f"    ... residual {tag:<28} x{name_delta[d]}")
    for flags in sorted(key_by_flag):
        keys = sorted(key_by_flag[flags])
        out.append(f"  colour_key values for flags 0x{flags:02X}          "
                   f"{[hex(k) for k in keys]}")
    return out


def _main() -> int:
    import time
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    images = [
        ("GC2 1.19.4",   "orig/GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin"),
        ("GC2e 1.24",    "orig/GC2e_cp1_arm7_PRODUCTION_18620_V1.24_en-US.bin"),
        ("GC2 1.19.3.1", "orig/cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin"),
    ]
    outdir = os.path.join(here, "analysis", "bitmaps")
    os.makedirs(outdir, exist_ok=True)

    t0 = time.time()
    print(f"{'=' * 100}\n### robustness: malformed input must always raise "
          f"ValueError, never crash\n{'=' * 100}")
    hard = _robustness()
    for line in hard:
        print(line)
    print(f"\n{'=' * 100}\n### synthetic coverage of the paths no sample record "
          f"uses (rgb555, 8bpp paletted)\n{'=' * 100}")
    synth = _synthetic_paths()
    for line in synth:
        print(line)
    n_fail_extra = sum(1 for line in hard + synth if line.strip().startswith("FAIL"))

    grand_ok = grand_fail = 0
    inventories = {}
    for label, rel in images:
        path = os.path.join(here, rel)
        if not os.path.exists(path):
            print(f"\n### {label}: MISSING {rel}")
            continue
        tag = _safe(label)
        sub = os.path.join(outdir, tag)
        os.makedirs(sub, exist_ok=True)

        print(f"\n{'=' * 100}\n### {label}  ({os.path.basename(path)})\n{'=' * 100}")
        print(f"{'idx':>4} {'id':>6} {'name':<24} {'WxH':>10} {'fmt':>5} "
              f"{'flags':<22} {'packed':>8} {'raw':>8} {'ratio':>6}")
        print("-" * 100)

        ok, fail, decoded = 0, [], []
        flag_hist, fmt_hist, depth_hist = {}, {}, {}
        inv = {}
        for res in _iter_bitmaps(path):
            try:
                img = decode(res)
            except ValueError as exc:
                fail.append((res, str(exc)))
                continue
            ok += 1
            m = img.meta
            decoded.append((res, img))
            inv[res.name] = (img.width, img.height, m["flags"])
            flag_hist[m["flags"]] = flag_hist.get(m["flags"], 0) + 1
            fmt_hist[m["colour_format"]] = fmt_hist.get(m["colour_format"], 0) + 1
            depth_hist[m["pixel_depth"]] = depth_hist.get(m["pixel_depth"], 0) + 1
            if ok <= 24 or m["fullscreen"]:
                print(f"{res.index:4d} 0x{res.resource_id:04X} {res.name[:24]:<24} "
                      f"{img.width:>4}x{img.height:<5} "
                      f"{m['bytes_per_pixel'] * 8:>4}b "
                      f"{'|'.join(m['flag_names'])[:22]:<22} "
                      f"{m['packed_bytes']:>8} {m['unpacked_bytes']:>8} "
                      f"{m['rle_ratio']:>6.3f}")
            with open(os.path.join(sub, f"{res.index:03d}_{_safe(res.name)}.png"),
                      "wb") as fh:
                fh.write(to_png(img))
        inventories[label] = inv

        if ok > 24:
            print(f"     ... {ok - 24} more (all written to analysis/bitmaps/{tag}/)")
        print("-" * 100)
        print(f"  decoded {ok}, failed {len(fail)}")
        print(f"  flag byte histogram: "
              + ", ".join(f"0x{k:02X}x{v}" for k, v in sorted(flag_hist.items())))
        print(f"  colour formats: {fmt_hist}   depths: "
              + ", ".join(f"0x{k:02X}x{v}" for k, v in sorted(depth_hist.items())))
        dims = [(i.width, i.height) for _, i in decoded]
        print(f"  max dimensions: {max(w for w, _ in dims)}x{max(h for _, h in dims)}"
              f"   (panel {SCREEN_WIDTH}x{SCREEN_HEIGHT})")
        # alpha population - a real antialiased icon set uses the whole range
        na = ntrans = nopaque = npartial = 0
        for _, img in decoded:
            if img.meta["bytes_per_pixel"] != 4:
                continue
            a = img.rgba[3::4]
            na += len(a)
            ntrans += a.count(0)
            nopaque += a.count(255)
        npartial = na - ntrans - nopaque
        if na:
            print(f"  alpha over {na} 32bpp pixels: {100.0 * ntrans / na:.1f}% clear, "
                  f"{100.0 * nopaque / na:.1f}% opaque, "
                  f"{100.0 * npartial / na:.1f}% partial")
        for res, why in fail:
            print(f"  FAIL {res.index:4d} 0x{res.resource_id:04X} {res.name}: {why}")
        print("  format invariants:")
        for line in _invariants(path):
            print(line)

        # composited previews + contact sheets
        for res, img in decoded:
            if img.meta["bytes_per_pixel"] == 4 or img.meta.get("alpha_source",
                                                                "").startswith("colour"):
                flat = DecodedImage(img.width, img.height,
                                    checkerboard(img.rgba, img.width, img.height),
                                    {})
                with open(os.path.join(sub, f"{res.index:03d}_"
                                            f"{_safe(res.name)}_onchecker.png"),
                          "wb") as fh:
                    fh.write(to_png(flat))
        icons = [i for _, i in decoded if max(i.width, i.height) <= 128]
        for n in range(0, len(icons), 96):
            sheet = _contact_sheet(icons[n:n + 96])
            with open(os.path.join(outdir, f"sheet_{tag}_{n // 96}.png"), "wb") as fh:
                fh.write(to_png(sheet))
        grand_ok += ok
        grand_fail += len(fail)

    # cross-image inventory diff
    if len(inventories) > 1:
        print(f"\n{'=' * 100}\n### per-name inventory diff\n{'=' * 100}")
        base_label = "GC2 1.19.4"
        base = inventories.get(base_label, {})
        for label, inv in inventories.items():
            if label == base_label or not base:
                continue
            add = sorted(set(inv) - set(base))
            rem = sorted(set(base) - set(inv))
            chg = [k for k in sorted(set(base) & set(inv)) if base[k] != inv[k]]
            print(f"  {label} vs {base_label}: +{len(add)} -{len(rem)} ~{len(chg)}")
            for k in add:
                print(f"    ONLY IN {label:<14} {k:<44} "
                      f"{inv[k][0]}x{inv[k][1]} flags 0x{inv[k][2]:02X}")
            for k in rem:
                print(f"    MISSING FROM {label:<9} {k:<44} "
                      f"{base[k][0]}x{base[k][1]} flags 0x{base[k][2]:02X}")
            for k in chg:
                print(f"    CHANGED {'':<14} {k:<44} {base[k]} -> {inv[k]}")

    print(f"\n{'=' * 100}")
    print(f"TOTAL: {grand_ok} decoded, {grand_fail} failed "
          f"({100.0 * grand_ok / max(1, grand_ok + grand_fail):.1f}% coverage)")
    print(f"robustness/synthetic checks failing: {n_fail_extra}")
    print(f"elapsed {time.time() - t0:.1f}s")
    print(f"PNGs + contact sheets in {outdir}")
    return 0 if (grand_fail == 0 and n_fail_extra == 0) else 1


if __name__ == "__main__":
    raise SystemExit(_main())
