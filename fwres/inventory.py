"""fwres.inventory - the resource catalogue everything else routes through.

Opens a 2GIG GC2/GC2e firmware image, walks the container manifest, and returns a
`Resource` per record with the *full* name, the *correct* payload start, a parsed
header, and a per-record CRC verdict. Pure standard library.

    from fwres.inventory import load, Inventory
    inv = Inventory.open(r"orig\\GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin")
    inv.find("armed")            # -> [Resource, ...]
    inv.group_by_kind()          # -> {'bitmap': [...], 'audio': [...], ...}
    inv.summary()                # -> JSON-able dict (str() gives a one-liner)
    inv.strings[100]             # -> '24-hour Carbon Monoxide'
    inv.words[:3]                # -> ['abort', 'ac', 'access']
    inv.palette[0x11]            # -> 0x8410  (RGB565)
    inv.tables                   # -> all six class-4/5 tables, decoded

Run `python -m fwres.inventory` for the coverage report over all three images.

===============================================================================
WHERE THE FORMAT COMES FROM - the panel's own resource loader
===============================================================================
Most of what follows is no longer inferred from the byte patterns: the UI task
walks the manifest at startup and every field is read by an instruction we can
point at. All addresses are GC2 1.19.4 file offsets (flash VA == file offset in
this image; ALARM's TCB entry 0x264544 lies inside ALARM's own span at 0x25B000,
and CORE's literal pool holds the manifest's absolute address 0x8010).

  UI, resource-loading loop, 0x36C5F8 .. 0x36D60C
    36C600  ldr   r2,[r0] ; ldrh r2,[r2,#0xc]   ; manifest count  @0x800C
    36C618  lsl   r1,r1,#5                      ; index * 0x20
    36C61C  ldrh  r3,[r1,ip]                    ; entry.resource_id
    36C620  add   ip,r1,ip
    36C630  ldr   r4,[ip,#4]                    ; entry.flash_start -> RECORD PTR
    36C638  lsl   r3,r3,#0x10 ; lsr r3,r3,#0x1c ; CLASS = resource_id >> 12
    36C63C  subs/beq chain                      ; 2->0x36C660  3->0x36C8A0
                                                ; 4->0x36CAF4  5->0x36D5B8
  and inside the class-2 (bitmap) branch:
    36C664  ldrh  r2,[r5,#0xa]                  ; hdr_flags
    36C668  tst   r2,#0x8000                    ; bit15 -> zlib
    36C670  ldr   r0,[r5,#0x3c]                 ; uncompressed_size
    36C674  bl    #0x10900                      ; malloc(uncompressed_size)
    36C6C8  str   r2,[sp,#0x14]                 ; destLen  = [record+0x3C]
    36C6D4  str   r2,[sp,#0x18]                 ; srcLen   = [record+0x04]
    36C6D8  add   r2,r4,#0x40                   ; source   = RECORD + 0x40
    36C6DC  bl    #0x10524                      ; uncompress(dst,&dstLen,src,&srcLen)

That single call site proves, without any statistics: the payload begins at
record +0x40, +0x3C is the inflated length, +0x04 is the compressed length, and
+0x0A bit15 is the "payload is a zlib stream" flag. `Resource.payload`,
`Resource.data()` and `header['uncompressed_size']` implement exactly this.

CRC: CORE's manifest check at 0x18038 calls 0x117B4 over (0x8000, size) and
compares the result with 0xFFFF (literal at 0x182A4). A CRC-16/X-25 register
that has consumed a message plus its own CRC ends at 0xFFFF *before* the final
inversion, so "residue 0 after the final XOR" - which is what crc16_x25() here
returns - is precisely the panel's own test.

===============================================================================
DERIVED FORMAT - every claim below was checked against all three sample images
===============================================================================

MANIFEST @0x8000  (unchanged from s2build.container, restated for completeness)
    +0x00 u32 magic 0x3377CC55
    +0x04 u32 size = 0x10 + 0x20*count
    +0x08 u16 crc16          CRC-16/X-25, residue 0 over [0x8000, 0x8000+size)
    +0x0A u16 flags          bit0 = "manifest valid", bit1 = "manifest usable"
    +0x0C u16 count          685 / 690 / 685
    +0x0E u16 reserved       0xFFFF in all three images
  then `count` x 0x20:
    +0x00 u16 resource_id    +0x02 u16 build_version
    +0x04 u32 flash_start    +0x08 u32 size
    +0x0C u16 crc16          mirrors the record header's +0x08 low halfword
    +0x0E u16 flags          bit0 = "record valid"  (see FLAGS below)
    +0x10 char name[16]      TRUNCATED to 15 chars + NUL

RECORD - common 0x40-byte header, identical for every class
    +0x00 u32  magic 0x3377CC55
    +0x04 u32  size          == manifest size, verified for 685/690/685
    +0x08 u16  crc16         == manifest crc16, verified for all
    +0x0A u16  hdr_flags     bit15 = payload is a zlib stream   (see FLAGS)
    +0x0C u16  build_version == manifest build_version, verified for all
    +0x0E u16  resource_id   == manifest resource_id, verified for all
    +0x10 char name[0x2C]    NUL-padded, 44 bytes
    +0x3C u32  uncompressed_size   (only meaningful when hdr_flags bit15 is set)
    +0x40      payload

  Why the name field is exactly 0x2C = 44 bytes, not 16 and not 0x30:
    * longest name in every image is 43 chars - `icon_ui_barrier_close_action_control_Bitmap`
      (GC2 1.19.4 idx 660 @0x5B7000). 43 + NUL = 44 = 0x2C exactly fills 0x10..0x3C.
    * across 661/665/661 non-task records, every byte between the name's NUL
      terminator and +0x3C is zero - so there is no other field hiding in there.
    * +0x3C is *not* padding: for every record with hdr_flags bit15 set it holds
      the exact inflated length (325/325 in GC2 1.19.4, 328/328 in GC2e 1.24).

  BUT the field is not filled the same way by every class. Longest name by kind,
  identical in all three images:
      bitmap 43   font 22   other 16   radio 13   code 12   AUDIO 15
  The audio build path writes the same 15-char truncation the manifest entry
  gets, so for audio the header name adds nothing - and two clips collide:
  0x110B and 0x110C both read `chime_ding_don`, and their real names are simply
  not present anywhere in the image. `_check_duplicate_names` raises an anomaly
  for that, `Inventory.all_by_name()` exists because `by_name()` cannot be
  unambiguous, and no claim is made about what the two clips were really called.

  Why the payload starts at +0x40:
    * bitmaps/fonts   SYS_BTN_Bitmap  @0x5D0C00  +0x3C 74 01 00 00  +0x40 78 9c ...
                      helvetica_14_bo @0x4F3600  +0x3C 00 6e 00 00  +0x40 78 9c ...
      -> zlib magic 78 9c sits at +0x40 in 320/320 bitmaps and 5/5 class-3 fonts
         (323/323 and 5/5 on GC2e), never at 0x30/0x38/0x3C/0x44.
    * audio           abort           @0x7B7200  +0x3C 00 00 00 00  +0x40 80 80 80 ...
      -> 0x80 is the mid-point of unsigned 8-bit PCM, i.e. digital silence; the
         speech waveform starts exactly at +0x40.
    * inflating from +0x40 to the end of the record consumes the record exactly:
      zlib reports 0 unused bytes for all 325/328/325 compressed records.

THREE DOCUMENTED EXCEPTIONS to "header at +0x00, payload at +0x40"
  1. BOOTLOADER (idx 0) and CORE (idx 1) are XIP images that begin with the ARM
     exception-vector table (`18 f0 9f e5` = ldr pc,[pc,#0x18]) and put their
     container header at record +0x200 instead. Nothing precedes the image, so
     payload_offset is 0 and the header lives *inside* the payload.
  2. BUILD_INFO (id 0x6FFF) has no name field at all: its body starts at +0x10
     with `u16 count`. See parse_build_info().
  3. Code tasks (class 0) and radio overlays (class 7) reuse +0x40..+0x70 for the
     task control block, so their executable image starts later - see below.

TASK CONTROL BLOCK, class 0 and class 7 only, at header +0x40
    +0x40 u32 priority     +0x44 u32 entry (absolute flash VA)
    +0x48 u16 stack        +0x4A u16 queue depth
    +0x4C u32 flash_start  +0x50 u32 flash_end     <- both verified equal to the
    +0x54 u32 ram_start    +0x58 u32 ram_end          manifest for 23/24/23 records
    +0x5C u32 data_desc_count
    +0x60 .. {u32 dst, dst_end, src, src_end} x data_desc_count
  so the executable image begins at header + 0x70 + 0x10*data_desc_count.
  data_desc_count is 1 for every real task and 0 for the three data-only records
  (BOOTLOADER, CORE and UI_EXTENSION - the latter has priority 0, entry 0, stack 0
  and ram_start == ram_end == 0, i.e. it is a UI data overlay, not a task).

  The four descriptor words really are {dst, dst_end, src, src_end} - checked,
  not inherited. In GC2 1.19.4, across all 20 descriptors:
    * dst_end - dst == src_end - src exactly, 20/20
    * dst..dst_end lies inside the task's own [ram_start, ram_end), 20/20
    * src..src_end lies inside a record image for all 12 non-empty descriptors;
      the 8 that fail that test are all ZERO length, so their src is just an
      end-of-image marker with nothing to copy
  e.g. DIAG copies 195 bytes 0x00299FC8 -> 0x015C9000 and SENSORS 151 bytes
  0x002DDAF4 -> 0x015DF000. This is an ordinary .data initialiser.

  It also explains UI_EXTENSION. UI's descriptor copies 129020 bytes from
  0x00467070..0x0048686C, and UI_EXTENSION's record starts at 0x00467000 with
  data_desc_count 0, so its image begins at 0x467000 + 0x70 = 0x00467070 - the
  exact source address. UI_EXTENSION is not an overlay of unknown purpose: it is
  UI's initialised-data segment, held in a separate record because it does not
  fit in UI's own.

FLAGS
  manifest entry +0x0E - bit0 = "record valid".  Proven in CORE (GC2 1.19.4):
      0x019254  lsl r1,r0,#5 ; ldr r1,=0x8010 ; add r0,r1 ; ldrh r0,[r0,#0xe]
                and r0,r0,#1 ; return r0 != 0            <- is_record_valid(index)
      0x017B58  ldrh r3,[entry,#0xe] ; bic r3,r3,#1 ; [sp+2]=r3
                r0 = &entry.flags ; r2 = 1 ; bl 0x14FBC  <- flash_write(halfword)
    i.e. Core *invalidates* a record by programming bit0 of its flags to 0 in
    place. NOR flash can only clear bits without an erase, so the erased value
    0xFFFF is simply "never invalidated" - which is why 680/685 records read
    0xFFFF. The five class-7 radio-modem records read 0x0001 because the
    updater rewrites that halfword wholesale when it swaps an overlay; bits 1-15
    are then 0 and only bit0 (valid) is left set. No code was found that tests
    any bit other than bit0, so bits 1-15 are unk_flags.
  manifest header +0x0A - same one-way-clear scheme for the manifest itself.
    There is exactly ONE literal 0x0000800A in the whole 8 MB image (CORE
    @0x182B4), so every access to this halfword is accounted for:
      0x017AEC  ldrh r3,[0x800A] ; and r3,#1  ; if set: bic r3,#1 ; flash_write
                -> invalidate the manifest (clears bit0 only)
      0x017C84  ldrh r3,[0x800A] ; and r3,#3  ; if set: bic r3,#3 ; flash_write
                -> clears bit0 AND bit1 together
      0x017F2C  ldrh r2,[0x800A] ; and r2,#2  ; gate inside the manifest verifier
      0x019230  ldrh r0,[0x800A] ; and r0,#2  ; gate before a search by resource id
    Both bits are only ever CLEARED, never set - which is the only thing NOR
    flash can do without a sector erase. So 0xFFFF is not "flags = all ones", it
    is "nothing has been invalidated yet", and bit1 is best read as "the manifest
    has not been marked unusable". The absence of a setter is now explained
    rather than an open question.
  record header +0x0A bit15 (== bit31 of the +0x08 word) - "payload is zlib".
    NOT "load into RAM". PROVEN by the UI loader (see the loader section above):
    0x36C664 reads this halfword and 0x36C668 tests exactly 0x8000 before taking
    the uncompress() path. Data agrees, GC2 1.19.4:
      bit15 set  : 320 bitmaps + 5 fonts + String_Table  -> 325/325 have a valid
                   zlib stream whose inflated length equals u32 @+0x3C
      bit15 clear: 328 audio + 18 tasks + 5 radio + Vocabulary/Locale/Phrase/
                   Dealer/Color_Table + HelveticaLTStd_Roman + xcvr_firmware +
                   BUILD_INFO -> not one contains a zlib stream anywhere
    The inflater is zlib 1.2.3 (version string at 0x08DB5C, code-length order
    table 16,17,18,0,8,... at 0x0967EC in CORE, and a second copy in BOOTLOADER
    at 0x07CAC); UI reaches it through its own thunk at 0x10524.
  record header +0x0A bit0 - reported as unk_flag_bit0. NOTHING IN THE FIRMWARE
    READS IT. That is now a measured statement, not an absence of effort: every
    LDRH [Rn,#0x0A] in all 18 code tasks and all 5 radio overlays was decoded
    (304 instructions) and the only ones that go on to test bit0 are the two
    manifest-flag routines at 0x017AEC/0x017C84 (which address the manifest, not
    a record) and a one's-complement checksum loop at 0x05B144/0x05B29C whose
    "+0x0A" is an mbuf field, not a container header. A companion scan for
    `ldr Rd,[Rn,#8]` followed by a test of bit16 found nothing at all.
    Set on  : BOOTLOADER, all 328 audio, HelveticaLTStd_Roman, xcvr_firmware
              (+ xcvr2e_firmware on GC2e), BUILD_INFO.
    Clear on: CORE and the other tasks, all 5 radio overlays, Vocabulary_Table,
              Locale, Phrase_Table, Dealer, Color_Table, and every bit15 record.
    Stable across all three images. The split is exactly "records the startup
    loaders never touch" (BOOTLOADER runs from the reset vector, audio is
    streamed on demand by SOUNDER, the outline font and transceiver blobs are
    handed to other engines, BUILD_INFO is read by diagnostics) versus "records
    something parses at boot". That reading fits every record in all three
    images, but it is a hypothesis about the BUILD TOOL's intent - the panel
    itself never looks - so the field keeps its unk_ name. No correlation with
    size, alignment, class or compression was found (checked).

CLASS-4 / CLASS-5 TABLES - all six now decoded, each against its UI loader
  branch. See parse_string_table / parse_vocabulary_table / parse_phrase_table /
  parse_color_table / parse_xml_record for the per-record evidence.
    0x4000 String_Table      1814 / 1956 UTF-16LE UI strings, two zlib streams
    0x4001 Vocabulary_Table  285 speakable words, RECORD-relative offset table
    0x4002 Locale            927-byte UTF-8 XML: language, keyboard, units
    0x4003 Phrase_Table      18 rows x <=4 vocabulary indices
    0x4004 Dealer            118-byte UTF-8 XML: company / phone / url (empty)
    0x5000 Color_Table       91 RGB565 colours, indices 0x10..0x6A
  Locale's own contents corroborate the split - it names <ui-strings>,
  <vocabulary-strings> and <phrases> as three separate resources, which is
  exactly String_Table / Vocabulary_Table / Phrase_Table.

  And the vocabulary is wired to the audio bank: matching all 285 words to audio
  records by name succeeds 285/285 in all three images and lands in two exact
  runs (see link_vocabulary_to_audio) -
      vocabulary word   0..253  ->  audio resource 0x1002 + i
      vocabulary word 254..284  ->  audio resource 0x112B + (i - 254)
  leaving exactly the 43 ids 0x1100..0x112A unreferenced, which are precisely the
  non-speech clips (sirens, DTMF, beeps, chimes, pause_*, canned sentences).
  This is also why audio ids 0x1000 and 0x1001 are unused: the class-1 range
  starts at 0x1002 because 0x1000 + 2 is where the word bank begins, and word
  index 0 has to map to something. That is an observation about the numbering,
  not a proof - no code was found that computes 0x1002 + index.

STRING_TABLE (id 0x4000) - the one record whose bit15 payload is not a bare zlib
  stream. Its payload is a 5-word sub-header followed by TWO concatenated streams:
    +0x00 u32 n_strings        1814 (GC2 1.19.4) / 1956 (GC2e 1.24)
    +0x04 u32 c_size_offsets   compressed size of stream 1
    +0x08 u32 u_size_offsets   inflated size of stream 1 == 4*n_strings
    +0x0C u32 c_size_text      compressed size of stream 2
    +0x10 u32 u_size_text      inflated size of stream 2
    +0x14      stream 1 (u32 byte offsets) then stream 2 (UTF-16LE text)
  Verified on GC2 1.19.4 (record 0x4E9600, size 0x4A46, payload 0x4A06 bytes):
  0x14 + 0xB76 + 0x3E7C == 0x4A06 exactly, and stream 1 inflates to 0x1C58 ==
  4*1814. String 100 is "24-hour Carbon Monoxide", 1813 is
  "end-of-list marker. do not translate". See parse_string_table().
  UI's class-4 sub-id-0 branch reads the same five words in order (0x36CBB4
  `ldr r3,[r5],#4` then `ldm r5!,{r7,r8}` then `ldr r4,[r5],#4` over
  record+0x44..+0x50) and hard-codes the expected string count as 0x716 = 1814
  (0x36CB3C `cmp r7, #1814`), logging an error if the record disagrees.

NOTE FOR THE BITMAP DECODER (not decoded here - handed over as evidence)
  The 0x10 bytes at the front of an inflated class-2 payload are a descriptor,
  not pixels: UI mallocs 0x10 bytes, copies the first four words there, and then
  sets descriptor+0x0C to a pointer AT THE PIXELS (0x36C744 `add r0,r7,#0x10` in
  the compressed path; 0x36C784 `add r0,r2,r4` = record base + the stored word in
  the uncompressed path). The stored word is 0x50 in all 320/323 bitmaps of all
  three images, and 0x50 == 0x40 (container header) + 0x10 (this descriptor) -
  an independent arithmetic confirmation of the 0x40 header. The first three
  halfwords of the descriptor are a format word (0x1081 x275, 0x1001 x28,
  0x1011 x9, 0x1010 x5, 0x1080 x3 in GC2 1.19.4) then width then height; the
  remaining pixel bytes are fewer than width*height*2, so they are encoded, not
  flat RGB565. Decoding them is bitmap.py's job.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# sys.path guard - MUST come before any other import.
# `python fwres/inventory.py` puts C:\2GIGFW\fwres on sys.path[0], where
# fwres/types.py then shadows the stdlib `types` module. The very next stdlib
# import that reaches enum (json -> re -> enum -> `from types import
# MappingProxyType`) explodes with a circular-import ImportError. Rewriting
# sys.path[0] to the PARENT directory fixes it and is a no-op under
# `python -m fwres.inventory`. Only `sys` is touched here, because importing
# anything else first is already too late.
# ---------------------------------------------------------------------------
import sys as _sys

_here = __file__.replace("\\", "/").rsplit("/", 1)[0]
if _sys.path and _sys.path[0].replace("\\", "/").rstrip("/") == _here:
    _sys.path[0] = _here.rsplit("/", 1)[0] or "."
    _sys.modules.pop("types", None)

import hashlib
import json
import os
import struct
import sys
import zlib
from dataclasses import dataclass, field

from fwres.types import (HEADER_SIZE, MAGIC, NAME_OFFSET, NAME_SIZE, USIZE_OFFSET,
                         DecodeError, Resource, class_label, crc16_x25,
                         kind_for_id, refine_kind)

__all__ = [
    "MANIFEST", "MANIFEST_HDR", "ENTRY_SIZE", "BUILD_INFO_ID", "STRING_TABLE_ID",
    "HEADER_OFFSETS", "FLAG_RECORD_VALID", "HDR_FLAG_ZLIB", "HDR_FLAG_UNK0",
    "Inventory", "Stats", "load", "load_firmware", "open_image",
    "find_header_offset", "payload_offset_for", "parse_header",
    "parse_build_info", "parse_string_table", "task_image_offset", "task_image",
    "group_by_kind", "find", "summary", "classification_report",
    "VOCABULARY_TABLE_ID", "LOCALE_ID", "PHRASE_TABLE_ID", "DEALER_ID",
    "COLOR_TABLE_ID", "MAX_DATA_DESCS", "MAX_RECORDS", "TABLE_PARSERS",
    "parse_vocabulary_table", "parse_phrase_table", "parse_color_table",
    "parse_xml_record", "parse_table", "link_vocabulary_to_audio",
]

MANIFEST = 0x8000
MANIFEST_HDR = 0x10
ENTRY_SIZE = 0x20
IMAGE_SIZE = 0x7B8000

BUILD_INFO_ID = 0x6FFF
STRING_TABLE_ID = 0x4000
VOCABULARY_TABLE_ID = 0x4001
LOCALE_ID = 0x4002
PHRASE_TABLE_ID = 0x4003
DEALER_ID = 0x4004
COLOR_TABLE_ID = 0x5000
XCVR_FW_IDS = (0x6FFE, 0x6FFB)

#: Upper bound on the TCB's data_desc_count before we treat it as corrupt.
#: Every real task in all three images has 0 or 1.
MAX_DATA_DESCS = 8

#: Sanity ceiling on the manifest record count. 690 is the largest seen; a value
#: above this means the file is not a GC2 image (or is corrupt) and we stop
#: rather than allocate from a bogus length.
MAX_RECORDS = 4096

#: Offsets, relative to a record's flash_start, at which the container header may
#: sit. 0x200 covers BOOTLOADER and CORE only.
HEADER_OFFSETS = (0x00, 0x200)

#: manifest entry +0x0E
FLAG_RECORD_VALID = 0x0001
#: record header +0x0A
HDR_FLAG_ZLIB = 0x8000
HDR_FLAG_UNK0 = 0x0001

#: BUILD_INFO body layout, relative to record +0x00.
BI_COUNT = 0x10
BI_FORMAT = 0x12
BI_DATE = 0x14
BI_DATE_LEN = 0x12
BI_VERSION = 0x26
BI_VERSION_LEN = 0x20
BI_TABLE = 0x46            # == BI_VERSION + BI_VERSION_LEN

#: Class -> a short human label used in the report. `kind` still comes from
#: fwres.types.kind_for_id so the contract is not bent.
CLASS_NAMES = {
    0x0: "code task",
    0x1: "audio / recorded speech",
    0x2: "bitmap / icon",
    0x3: "bitmap font",
    0x4: "string & vocabulary tables",
    0x5: "colour table",
    0x6: "misc (outline font, xcvr fw, build info)",
    0x7: "radio-modem overlay",
}


# --------------------------------------------------------------------- helpers

def _u16(d: bytes, o: int) -> int:
    return struct.unpack_from("<H", d, o)[0]


def _u32(d: bytes, o: int) -> int:
    return struct.unpack_from("<I", d, o)[0]


def _cstr(d: bytes, o: int, limit: int) -> str:
    end = d.find(b"\x00", o, o + limit)
    if end < 0:
        end = o + limit
    return d[o:end].decode("latin1", "replace")


def find_header_offset(raw: bytes) -> int:
    """Offset of the 0x3377CC55 container header inside a record, or -1.

    Returns 0 for every record except BOOTLOADER and CORE, which return 0x200.
    """
    for off in HEADER_OFFSETS:
        if len(raw) >= off + HEADER_SIZE and _u32(raw, off) == MAGIC:
            return off
    return -1


def payload_offset_for(resource_id: int, header_at: int) -> int:
    """Where the record's own content starts, relative to flash_start.

    The rule, in priority order (see the module docstring for the evidence):
      * header_at != 0  -> 0     BOOTLOADER/CORE: the image *is* the record and
                                 the header is embedded at +0x200 inside it.
      * id == 0x6FFF    -> 0x10  BUILD_INFO carries no name field.
      * otherwise       -> 0x40  the common header is 0x40 bytes.
    Code tasks are still 0x40 here; their executable image starts further in, at
    task_image_offset(), because +0x40..+0x70 is the task control block.
    """
    if header_at != 0:
        return 0
    if resource_id == BUILD_INFO_ID:
        return BI_COUNT
    return HEADER_SIZE


def task_image_offset(header_at: int, data_desc_count: int) -> int:
    """First byte of a task's executable image: header + 0x70 + 0x10*ndesc."""
    return header_at + 0x70 + 0x10 * data_desc_count


def task_image(res: Resource) -> bytes:
    """Executable bytes of a code task or radio overlay, header/TCB stripped.

    For BOOTLOADER and CORE the header is embedded at +0x200 inside an image that
    starts at +0x00 with the ARM vector table, so the whole record is returned.
    Raises ValueError for anything that is not class 0 or class 7.
    """
    t = res.header.get("task")
    if t is None:
        raise ValueError(f"{res.name}: not a code task or radio overlay")
    if res.header.get("header_embedded"):
        return res.raw
    off = t.get("image_offset")
    if off is None:
        raise ValueError(
            f"{res.name}: data_desc_count {t['data_desc_count']} is implausible")
    if not (0 <= off < len(res.raw)):
        raise ValueError(
            f"{res.name}: image starts at +0x{off:X} but the record is only "
            f"0x{len(res.raw):X} bytes")
    return res.raw[off:]


# ---------------------------------------------------------------- header parse

def _blank_header(flash_start: int, at: int, size: int) -> dict:
    """A header dict with every documented key present but nothing decoded.

    parse_header() must return the SAME key set whether or not the record is
    intact, otherwise every consumer (`_check_record`, `summary`, the GUI detail
    pane) has to guard each lookup and one truncated record takes the whole
    catalogue down with a KeyError.
    """
    return {
        "header_at": at, "magic": 0, "magic_ok": False, "size": 0, "word08": 0,
        "crc16": 0, "word08_hi": 0, "hdr_flags": 0, "flag_bit31": False,
        "compressed": False, "compression": "none", "unk_flag_bit0": False,
        "unk_flags": 0, "build_version": 0, "resource_id": 0, "resource_class": 0,
        "name": "", "name_len": 0, "name_capacity": NAME_SIZE,
        "uncompressed_size": 0, "uncompressed_size_raw": 0,
        "header_size": 0, "payload_offset": 0, "class_label": "unknown class",
        "flash_start": flash_start, "truncated": True, "record_bytes": size,
    }


def parse_header(raw: bytes, flash_start: int, at: int = 0) -> dict:
    """Decode the container header at `raw[at:]` into a JSON-able dict.

    Superset of fwres._fallback.parse_header: every key that module produces is
    produced here with the same meaning, plus hdr_flags/compression/payload_offset
    and the full task control block.

    NEVER raises. A record that is too short to hold a header comes back as a
    fully-populated dict with `truncated` True and zeroed fields, so the GUI can
    still list and describe it.
    """
    if at < 0 or len(raw) < at + HEADER_SIZE:
        return _blank_header(flash_start, max(at, 0), len(raw))

    magic, size, word08 = struct.unpack_from("<III", raw, at)
    hdr_flags = (word08 >> 16) & 0xFFFF
    build_version, resource_id = struct.unpack_from("<HH", raw, at + 0x0C)
    (usize_raw,) = struct.unpack_from("<I", raw, at + USIZE_OFFSET)

    if resource_id == BUILD_INFO_ID:
        # No name field: +0x10 is the record count, so there is nothing to read.
        # _load() substitutes the manifest name; "BUILD_INFO" is only the default
        # for callers that hand us a bare record with no manifest context.
        name = "BUILD_INFO"
        name_len = 0
    else:
        name = _cstr(raw, at + NAME_OFFSET, NAME_SIZE)
        name_len = len(name)

    compressed = bool(hdr_flags & HDR_FLAG_ZLIB)
    # `uncompressed_size` is only meaningful when the zlib bit is set. Reading it
    # unconditionally would give BUILD_INFO a bogus value (its +0x3C lands inside
    # the "..._PRODUCTION_EN_US" string) and would make Resource.compressed lie.
    usize = usize_raw if compressed else 0

    poff = payload_offset_for(resource_id, at)
    payload_head = raw[poff:poff + 2]
    if not compressed:
        compression = "none"
    elif payload_head == b"\x78\x9c":
        compression = "zlib"
    elif usize_raw == 0 and len(raw) >= poff + 0x16 and raw[poff + 0x14:poff + 0x16] == b"\x78\x9c":
        compression = "zlib-2stream"     # String_Table; see parse_string_table()
        usize = 0
    else:
        compression = "zlib?"            # bit15 set but no recognisable stream

    hdr = {
        "header_at": at,
        "magic": magic,
        "magic_ok": magic == MAGIC,
        "size": size,
        "word08": word08,
        "crc16": word08 & 0xFFFF,
        "word08_hi": hdr_flags,
        "hdr_flags": hdr_flags,
        "flag_bit31": compressed,            # legacy name kept for _fallback parity
        "compressed": compressed,
        "compression": compression,
        "unk_flag_bit0": bool(hdr_flags & HDR_FLAG_UNK0),
        "unk_flags": hdr_flags & ~(HDR_FLAG_ZLIB | HDR_FLAG_UNK0),
        "build_version": build_version,
        "resource_id": resource_id,
        "resource_class": (resource_id >> 12) & 0xF if resource_id >= 0x1000 else 0,
        "name": name,
        "name_len": name_len,
        "name_capacity": NAME_SIZE,
        "uncompressed_size": usize,
        "uncompressed_size_raw": usize_raw,
        "header_size": HEADER_SIZE,
        "payload_offset": poff,
        "class_label": class_label(resource_id),
        "flash_start": flash_start,
        "truncated": False,
        "record_bytes": len(raw),
    }

    # Task control block: class 0 (code) and class 7 (radio overlays) only.
    cls = (resource_id >> 12) & 0xF
    if (resource_id < 0x1000 or cls == 0x7) and len(raw) >= at + 0x60:
        prio, entry = struct.unpack_from("<II", raw, at + 0x40)
        stack, queue = struct.unpack_from("<HH", raw, at + 0x48)
        fs, fe, rs, re_ = struct.unpack_from("<IIII", raw, at + 0x4C)
        (ndesc,) = struct.unpack_from("<I", raw, at + 0x5C)
        descs = []
        # ndesc comes straight out of the file; a corrupt record can make it
        # 0xFFFFFFFF, so it is range-checked before it is used to size a slice.
        if 0 <= ndesc <= MAX_DATA_DESCS and len(raw) >= at + 0x60 + 0x10 * ndesc:
            for k in range(ndesc):
                descs.append(list(struct.unpack_from("<IIII", raw,
                                                     at + 0x60 + 0x10 * k)))
            image_off = task_image_offset(at, ndesc)
        else:
            image_off = None
        # Descriptor field roles, verified rather than assumed (see the module
        # docstring): dst_end-dst == src_end-src for 20/20 descriptors in
        # GC2 1.19.4, every dst lies inside [ram_start, ram_end), and every
        # non-empty src lies inside a record's image.
        desc_info = [{"dst": d[0], "dst_end": d[1], "src": d[2], "src_end": d[3],
                      "length": d[1] - d[0],
                      "length_ok": (d[1] - d[0]) == (d[3] - d[2]),
                      "dst_in_ram": rs <= d[0] and d[1] <= re_ if re_ else None}
                     for d in descs]
        hdr["task"] = {
            "priority": prio, "entry": entry, "stack": stack, "queue": queue,
            "flash_start": fs, "flash_end": fe, "ram_start": rs, "ram_end": re_,
            "data_desc_count": ndesc, "data_descs": descs,
            "data_desc_info": desc_info,
            "data_bytes": sum(d["length"] for d in desc_info),
            "image_offset": image_off if (image_off is None or image_off < len(raw))
                            else None,
            # A "task" with no descriptors, no stack and no entry is a data
            # overlay reusing the task header (UI_EXTENSION, BOOTLOADER, CORE).
            "is_runnable": bool(entry and stack),
        }
    return hdr


# ------------------------------------------------------------------ BUILD_INFO

def parse_build_info(raw: bytes) -> dict:
    """Fully decode the BUILD_INFO record (id 0x6FFF). Takes the WHOLE record.

    Layout, proven against all three images (GC2 1.19.4 idx 679 @0x4E5A00):
        +0x10 u16 count            0x02AD = 685        (== manifest count)
        +0x12 u16 format           1                   (1 in all three images)
        +0x14 char date[0x12]      "12/08/21 13:47:43"
        +0x26 char version[0x20]   "V1.19.4_PRODUCTION_EN_US"
        +0x46 {u16 resource_id, u16 build_version} x count, in MANIFEST INDEX
              ORDER, then zero padding out to a fixed record size of 0x1890.

    First three table entries of GC2 1.19.4, raw:
        6c 48 01 00   ->  the u16 pair straddling +0x46 is (0x0000, 0x486C)
                          i.e. id 0x0000 BOOTLOADER, version 18540
        8d 48 03 00   ->  (0x0001, 0x488D)  CORE      18573
        81 3f 04 00   ->  (0x0003, 0x3F81)  ALARM     16257
    all of which match the manifest exactly. 684 of 685 entries are identical to
    the manifest; the single difference is the LAST one, BUILD_INFO's own slot,
    which is (0x0000, 0) because the record cannot contain its own version.
    Bytes from +0xAFA to the end of the 0x1890-byte record are all zero.
    """
    info: dict = {
        "count": 0, "format": 0, "date": "", "version": "",
        "entries": [], "versions": {}, "table_offset": BI_TABLE,
        "table_end": BI_TABLE, "trailing_nonzero": 0, "problems": [],
    }
    if len(raw) < BI_TABLE:
        info["problems"].append(f"record is only {len(raw)} bytes")
        return info

    info["count"] = _u16(raw, BI_COUNT)
    info["format"] = _u16(raw, BI_FORMAT)
    info["date"] = _cstr(raw, BI_DATE, BI_DATE_LEN)
    info["version"] = _cstr(raw, BI_VERSION, BI_VERSION_LEN)

    n = info["count"]
    end = BI_TABLE + 4 * n
    if end > len(raw):
        info["problems"].append(
            f"count {n} needs 0x{end:X} bytes but the record is 0x{len(raw):X}")
        n = max(0, (len(raw) - BI_TABLE) // 4)
        end = BI_TABLE + 4 * n
    for k in range(n):
        rid, ver = struct.unpack_from("<HH", raw, BI_TABLE + 4 * k)
        info["entries"].append({"index": k, "resource_id": rid,
                                "build_version": ver})
        if rid or ver:
            info["versions"][rid] = ver
    info["table_end"] = end
    info["trailing_nonzero"] = sum(1 for b in raw[end:] if b)
    if info["trailing_nonzero"]:
        info["problems"].append(
            f"{info['trailing_nonzero']} non-zero bytes after the table")
    return info


# ----------------------------------------------------------------- String_Table

def parse_string_table(res: Resource) -> dict:
    """Decode String_Table (id 0x4000) into a list of UTF-16LE strings.

    Returns {'count', 'strings', 'offsets', 'meta'}. Raises DecodeError on any
    inconsistency. See the module docstring for the sub-header layout.
    """
    p = res.payload
    if len(p) < 0x14:
        raise DecodeError(f"{res.name}: payload is only {len(p)} bytes")
    n, c1, u1, c2, u2 = struct.unpack_from("<IIIII", p, 0)
    if c1 + c2 + 0x14 != len(p):
        raise DecodeError(
            f"{res.name}: sub-header says 0x14+0x{c1:X}+0x{c2:X}=0x{0x14 + c1 + c2:X} "
            f"bytes but the payload is 0x{len(p):X}")
    if u1 != 4 * n:
        raise DecodeError(
            f"{res.name}: offset stream inflates to 0x{u1:X}, expected 4*{n}=0x{4 * n:X}")
    try:
        offs_blob = zlib.decompress(p[0x14:0x14 + c1])
        text_blob = zlib.decompress(p[0x14 + c1:])
    except zlib.error as exc:
        raise DecodeError(f"{res.name}: zlib stream is corrupt ({exc})") from exc
    if len(offs_blob) != u1 or len(text_blob) != u2:
        raise DecodeError(
            f"{res.name}: inflated {len(offs_blob)}/{len(text_blob)} bytes, "
            f"header says {u1}/{u2}")

    offsets = list(struct.unpack(f"<{n}I", offs_blob))
    strings = []
    for i, o in enumerate(offsets):
        e = offsets[i + 1] if i + 1 < n else len(text_blob)
        if not (0 <= o <= e <= len(text_blob)):
            raise DecodeError(f"{res.name}: string {i} offset 0x{o:X} out of range")
        strings.append(text_blob[o:e].decode("utf-16-le", "replace").rstrip("\x00"))
    return {
        "count": n, "offsets": offsets, "strings": strings,
        "meta": {"compressed_offsets": c1, "compressed_text": c2,
                 "uncompressed_offsets": u1, "uncompressed_text": u2,
                 "encoding": "utf-16-le"},
    }


# ------------------------------------------------- Vocabulary_Table (id 0x4001)

def parse_vocabulary_table(res: Resource) -> dict:
    """Decode Vocabulary_Table (id 0x4001) into the panel's speakable word list.

        payload +0x00 u32 count                    285 in all three images
        payload +0x04 u32 offset[count]            RECORD-relative byte offsets
        payload +0x04+4*count  UTF-16LE, NUL-terminated words, in that order

    The offsets are relative to the START OF THE RECORD, not to the payload, so
    `payload_index = offset - 0x40`. That is not a guess - UI does the arithmetic
    explicitly (GC2 1.19.4, UI task, class-4 sub-id-1 branch at 0x36D268):

        36D268  add   r0, r4, #0x44      ; r4 = record base -> &offset[0]
        36D270  ldr   sl, [r4, #0x40]    ; count
        36D2F0  ldr   r2, [r0, r7]       ; offset[i]
        36D300  add   r2, r4, r2         ; ptr[i] = RECORD_BASE + offset[i]
        36D304  str   r2, [r3, r7]

    and the numbers agree exactly: offset[0] is 0x4B8, and 0x4B8 - 0x40 == 0x478
    == 4 + 4*285, i.e. the word blob begins immediately after the offset array.
    That is also an independent, arithmetic proof that the container header is
    exactly 0x40 bytes long.

    Returns {'count', 'offsets', 'words', 'meta'}; raises DecodeError on any
    inconsistency.
    """
    p = res.payload
    base = HEADER_SIZE if not res.header.get("header_embedded") else 0
    if len(p) < 4:
        raise DecodeError(f"{res.name}: payload is only {len(p)} bytes")
    (n,) = struct.unpack_from("<I", p, 0)
    if not (0 < n <= 0xFFFF) or 4 + 4 * n > len(p):
        raise DecodeError(
            f"{res.name}: count {n} needs 0x{4 + 4 * n:X} bytes but the payload "
            f"is 0x{len(p):X}")
    raw_offs = list(struct.unpack_from(f"<{n}I", p, 4))
    offs = [o - base for o in raw_offs]
    if offs[0] != 4 + 4 * n:
        raise DecodeError(
            f"{res.name}: first word offset 0x{offs[0]:X} != end of the offset "
            f"array 0x{4 + 4 * n:X} (record-relative 0x{raw_offs[0]:X})")
    words = []
    for i, o in enumerate(offs):
        e = offs[i + 1] if i + 1 < n else len(p)
        if not (0 <= o <= e <= len(p)):
            raise DecodeError(f"{res.name}: word {i} offset 0x{o:X} out of range")
        words.append(p[o:e].decode("utf-16-le", "replace").split("\x00")[0])
    return {
        "count": n, "offsets": offs, "words": words,
        "meta": {"offset_base": "record start (payload - 0x%X)" % base,
                 "blob_offset": 4 + 4 * n, "encoding": "utf-16-le"},
    }


# ----------------------------------------------------- Phrase_Table (id 0x4003)

def parse_phrase_table(res: Resource, words: list | None = None) -> dict:
    """Decode Phrase_Table (id 0x4003): fixed-width rows of vocabulary indices.

        payload +0x00 u32 count             0x12 = 18 in all three images
        payload +0x04 u32 words_per_phrase  4    in all three images
        payload +0x08 u16 word[words_per_phrase] x count, 0 = end of phrase

    UI's class-4 sub-id-3 branch (GC2 1.19.4 @0x36D468) reads exactly these three
    things and hard-codes the expected count:

        36D468  add r7, r4, #0x48    ; rows  = record + 0x48 (payload + 8)
        36D46C  ldr r5, [r4, #0x40]  ; count = payload + 0
        36D470  ldr r4, [r4, #0x44]  ; words_per_phrase = payload + 4
        36D474  cmp r5, #0x12        ; ... and complains if it is not 18
        36D4CC  stm r0, {r4, r7}     ; publishes {words_per_phrase, rows}

    and 8 + 18 * (4*2) == 152 == the payload length exactly.

    `words` (from parse_vocabulary_table) is optional; when supplied each row
    also comes back rendered as text. The 18 rows are byte-identical in all three
    images and read as word salad ("water arm", "pantry ten"), so the STRUCTURE
    is proven but the CONTENT looks like build-tool scratch data - it is reported
    as-is and not interpreted.
    """
    p = res.payload
    if len(p) < 8:
        raise DecodeError(f"{res.name}: payload is only {len(p)} bytes")
    count, per = struct.unpack_from("<II", p, 0)
    if not (0 < per <= 64) or count > 0xFFFF:
        raise DecodeError(
            f"{res.name}: implausible header count={count} words_per_phrase={per}")
    stride = 2 * per
    need = 8 + stride * count
    if need > len(p):
        raise DecodeError(
            f"{res.name}: {count} rows x {stride} bytes needs 0x{need:X} but the "
            f"payload is 0x{len(p):X}")
    rows, texts = [], []
    for i in range(count):
        row = list(struct.unpack_from(f"<{per}H", p, 8 + stride * i))
        while row and row[-1] == 0:
            row.pop()
        rows.append(row)
        if words is not None:
            texts.append(" ".join(words[w] if 0 <= w < len(words) else f"<{w}>"
                                  for w in row))
    return {
        "count": count, "words_per_phrase": per, "rows": rows, "texts": texts,
        "trailing_bytes": len(p) - need,
        "meta": {"stride": stride, "terminator": 0,
                 "index_space": "Vocabulary_Table (0x4001), 0-based"},
    }


# ------------------------------------------------------ Color_Table (id 0x5000)

def parse_color_table(res: Resource) -> dict:
    """Decode Color_Table (id 0x5000): the panel's named RGB565 palette.

        payload: {u16 rgb565, u16 pad, u32 color_index} x n, 8-byte stride,
                 terminated by an entry whose color_index word is 0.

    UI's class-5 branch (GC2 1.19.4 @0x36D5B8) is the whole specification:

        36D5B8  ldr   r0, [r4, #0x44]   ; r0 = colour INDEX  (payload + 4)
        36D5BC  add   r4, r4, #0x40     ; r4 = payload
        36D5C0  cmp   r0, #0            ; index 0 terminates
        36D5C8  ldrh  r1, [r4], #8      ; r1 = RGB565 halfword, stride 8
        36D5CC  bl    #0x36BEF4         ; set_colour(index=r0, rgb565=r1)
        36D5D0  ldr   r0, [r4, #4]      ; next index
        36D5D8  bne   loop

    so the first argument is the index and only the LOW halfword of the first
    word is the colour. GC2 1.19.4: 91 entries, indices 0x10..0x6A, then an
    all-zero terminator; 0x0000..0x000F are never present, so the first sixteen
    colour slots must be hard-coded in UI. Entry 0 is 0xFFFF (white) and entry 1
    is 0x8410, which is exactly RGB565 mid-grey - the values really are RGB565.
    """
    p = res.payload
    entries, o = [], 0
    while o + 8 <= len(p):
        rgb565, pad, index = struct.unpack_from("<HHI", p, o)
        if index == 0:
            break
        entries.append({"index": index, "rgb565": rgb565, "pad": pad,
                        "rgb": ((rgb565 >> 11 & 0x1F) << 3 | (rgb565 >> 11 & 0x1F) >> 2,
                                (rgb565 >> 5 & 0x3F) << 2 | (rgb565 >> 5 & 0x3F) >> 4,
                                (rgb565 & 0x1F) << 3 | (rgb565 & 0x1F) >> 2)})
        o += 8
    if not entries:
        raise DecodeError(f"{res.name}: no colour entries before the terminator")
    nonzero_pad = sum(1 for e in entries if e["pad"])
    return {
        "count": len(entries), "entries": entries,
        "terminator_offset": o, "trailing_bytes": len(p) - o - 8,
        "meta": {"stride": 8, "format": "rgb565", "pad_nonzero": nonzero_pad,
                 "index_min": min(e["index"] for e in entries),
                 "index_max": max(e["index"] for e in entries)},
    }


# ------------------------------------------- Locale (0x4002) / Dealer (0x4004)

def parse_xml_record(res: Resource) -> dict:
    """Decode Locale (0x4002) and Dealer (0x4004): plain UTF-8 XML documents.

    UI's class-4 sub-id-2 branch starts `add r0, r4, #0x40` (GC2 1.19.4
    @0x36D37C), i.e. it hands the parser the payload directly. Both records begin
    with a UTF-8 BOM (`EF BB BF`) and are NUL-terminated.
    """
    p = res.payload
    body = p.split(b"\x00", 1)[0]
    bom = body[:3] == b"\xef\xbb\xbf"
    text = body[3:] if bom else body
    try:
        s = text.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DecodeError(f"{res.name}: payload is not valid UTF-8 ({exc})") from exc
    if "<" not in s:
        raise DecodeError(f"{res.name}: no XML markup in the payload")
    return {
        "text": s, "bom": bom, "bytes": len(body),
        "trailing_bytes": len(p) - len(body),
        "meta": {"encoding": "utf-8", "root": s.split("<")[-1].split(">")[0]
                 if s.count("<") else ""},
    }


#: resource_id -> the parser that understands it. `parse_table()` dispatches
#: through this, so the GUI never has to switch on names.
TABLE_PARSERS = {
    STRING_TABLE_ID: parse_string_table,
    VOCABULARY_TABLE_ID: parse_vocabulary_table,
    LOCALE_ID: parse_xml_record,
    PHRASE_TABLE_ID: parse_phrase_table,
    DEALER_ID: parse_xml_record,
    COLOR_TABLE_ID: parse_color_table,
}


def parse_table(res: Resource, **kw) -> dict:
    """Decode any class-4 / class-5 table record. Raises DecodeError otherwise."""
    fn = TABLE_PARSERS.get(res.resource_id)
    if fn is None:
        raise DecodeError(
            f"{res.name}: resource 0x{res.resource_id:04X} is not a known table "
            f"(known: {', '.join('0x%04X' % k for k in sorted(TABLE_PARSERS))})")
    return fn(res, **kw) if kw else fn(res)


# ------------------------------------------------------------------- the catalogue

class Stats(dict):
    """A plain JSON-able dict whose str() is a one-line human summary.

    Lets `summary()` satisfy both the "returns JSON-able stats" contract and any
    caller that just prints it.
    """

    def __str__(self) -> str:
        return self.get("_line", json.dumps(self, indent=None)[:200])


@dataclass
class Inventory:
    """The full catalogue for one firmware image."""

    path: str = ""
    data: bytes = b""
    sha256: str = ""
    resources: list = field(default_factory=list)
    build_info: dict = field(default_factory=dict)
    manifest: dict = field(default_factory=dict)
    tables: dict = field(default_factory=dict)
    problems: list = field(default_factory=list)
    anomalies: list = field(default_factory=list)
    source: str = "fwres.inventory"

    # -- construction --------------------------------------------------------
    @classmethod
    def open(cls, path: str, *, verify: bool = True) -> "Inventory":
        return _load(path, verify=verify)

    # -- container protocol --------------------------------------------------
    def __len__(self) -> int:
        return len(self.resources)

    def __iter__(self):
        return iter(self.resources)

    def __getitem__(self, i):
        return self.resources[i]

    @property
    def count(self) -> int:
        return len(self.resources)

    @property
    def short_sha(self) -> str:
        return self.sha256[:12]

    # -- lookup --------------------------------------------------------------
    def by_index(self, index: int):
        for r in self.resources:
            if r.index == index:
                return r
        return None

    def by_id(self, resource_id: int):
        for r in self.resources:
            if r.resource_id == resource_id:
                return r
        return None

    def by_name(self, name: str):
        """First record with this exact name.

        Names are NOT unique: the audio build path truncates its names to the
        same 15 chars as the manifest entry, and 0x110B / 0x110C both come out as
        'chime_ding_don' in all three images. Use all_by_name() when that
        matters; `_check_duplicate_names` raises an anomaly for every collision.
        """
        for r in self.resources:
            if r.name == name:
                return r
        return None

    def all_by_name(self, name: str) -> list:
        """Every record with this exact name, in manifest order."""
        return [r for r in self.resources if r.name == name]

    def find(self, name_substring: str) -> list:
        return find(self.resources, name_substring)

    # -- decoded tables ------------------------------------------------------
    @property
    def strings(self) -> list:
        """The 1814/1956 UI strings, or [] when String_Table failed to decode."""
        return self.tables.get("String_Table", {}).get("strings", [])

    @property
    def words(self) -> list:
        """The 285 speakable vocabulary words, or []."""
        return self.tables.get("Vocabulary_Table", {}).get("words", [])

    @property
    def palette(self) -> dict:
        """{colour_index: rgb565} from Color_Table, or {}."""
        return {e["index"]: e["rgb565"]
                for e in self.tables.get("Color_Table", {}).get("entries", [])}

    def audio_for_word(self, index: int):
        """The audio Resource that speaks vocabulary word `index`, or None."""
        ids = self.tables.get("Vocabulary_Table", {}).get("audio_ids") or []
        if not (0 <= index < len(ids)) or ids[index] is None:
            return None
        return self.by_id(ids[index])

    def phrase_audio(self, phrase_index: int) -> list:
        """The audio Resources for one Phrase_Table row, in speaking order."""
        rows = self.tables.get("Phrase_Table", {}).get("rows") or []
        if not (0 <= phrase_index < len(rows)):
            return []
        return [r for r in (self.audio_for_word(i) for i in rows[phrase_index])
                if r is not None]

    def group_by_kind(self) -> dict:
        return group_by_kind(self.resources)

    def summary(self) -> Stats:
        s = summary(self.resources)
        bad = s["crc_failures"]
        s["path"] = self.path
        s["sha256"] = self.sha256
        s["build_date"] = self.build_info.get("date", "")
        s["build_version"] = self.build_info.get("version", "")
        s["manifest"] = dict(self.manifest)
        s["problems"] = list(self.problems)
        s["anomalies"] = list(self.anomalies)
        s["tables"] = {
            name: {k: v for k, v in t.items()
                   if k in ("count", "words_per_phrase", "bytes", "bom",
                            "trailing_bytes", "error")}
            for name, t in self.tables.items()
        }
        s["_line"] = (
            f"{self.count} records | "
            f"{'all CRC ok' if not bad else str(bad) + ' CRC FAIL'} | "
            f"{self.build_info.get('version') or '?'} | "
            f"built {self.build_info.get('date') or '?'} | "
            f"sha256 {self.short_sha}")
        return s

    def crc_failures(self) -> list:
        return [r for r in self.resources if not r.header.get("crc_ok", False)]

    def __repr__(self) -> str:
        return (f"Inventory({os.path.basename(self.path)!r}, {self.count} records, "
                f"{len(self.crc_failures())} CRC failures)")


# ------------------------------------------------------------------ module API

def load(path: str, *, verify: bool = True) -> list:
    """Return the full `list[Resource]` catalogue for a firmware image.

    This is the contract entry point. Use `Inventory.open()` when you also want
    the manifest, build info, CRC roll-up and anomaly list.
    """
    return _load(path, verify=verify).resources


def load_firmware(path: str, *, verify: bool = True) -> Inventory:
    """Alias matching fwres._fallback.load_firmware, so app.py can swap either in."""
    return _load(path, verify=verify)


open_image = Inventory.open


def _read_manifest(data: bytes) -> tuple[dict, list]:
    if len(data) < MANIFEST + MANIFEST_HDR:
        raise ValueError(f"only {len(data)} bytes; too small to hold a manifest")
    if _u32(data, MANIFEST) != MAGIC:
        raise ValueError(
            f"no container manifest at 0x{MANIFEST:X} (found "
            f"0x{_u32(data, MANIFEST):08X}, expected 0x{MAGIC:08X}) - "
            f"is this a GC2/GC2e firmware image?")
    size = _u32(data, MANIFEST + 0x04)
    count = _u16(data, MANIFEST + 0x0C)
    # `size` is reported verbatim, but a corrupt value must not make us CRC a
    # slice that runs past the end of the file (Python would silently shorten it
    # and the verdict would be meaningless), so the CRC uses a clamped span and
    # says so via `size_in_file`.
    span = min(size, max(0, len(data) - MANIFEST))
    head = {
        "offset": MANIFEST,
        "magic": _u32(data, MANIFEST),
        "size": size,
        "crc16": _u16(data, MANIFEST + 0x08),
        "flags": _u16(data, MANIFEST + 0x0A),
        "valid": bool(_u16(data, MANIFEST + 0x0A) & FLAG_RECORD_VALID),
        "usable": bool(_u16(data, MANIFEST + 0x0A) & 0x0002),
        "count": count,
        "reserved": _u16(data, MANIFEST + 0x0E),
        "size_ok": size == MANIFEST_HDR + ENTRY_SIZE * count,
        "size_in_file": span == size,
        "crc_ok": span == size and crc16_x25(data[MANIFEST:MANIFEST + span]) == 0,
    }
    entries = []
    for i in range(min(count, MAX_RECORDS)):
        o = MANIFEST + MANIFEST_HDR + i * ENTRY_SIZE
        if o + ENTRY_SIZE > len(data):
            break
        rid, bver = struct.unpack_from("<HH", data, o)
        start, sz = struct.unpack_from("<II", data, o + 4)
        crc, flags = struct.unpack_from("<HH", data, o + 0x0C)
        entries.append({
            "index": i, "offset": o, "resource_id": rid, "build_version": bver,
            "flash_start": start, "size": sz, "crc16": crc, "flags": flags,
            "valid": bool(flags & FLAG_RECORD_VALID),
            "unk_flags": flags & ~FLAG_RECORD_VALID,
            "name": _cstr(data, o + 0x10, 16),
        })
    return head, entries


def _load(path: str, *, verify: bool = True) -> Inventory:
    with open(path, "rb") as fh:
        data = fh.read()

    head, entries = _read_manifest(data)
    inv = Inventory(path=path, data=data, sha256=hashlib.sha256(data).hexdigest(),
                    manifest=head)
    if len(data) != IMAGE_SIZE:
        inv.problems.append(
            f"image is 0x{len(data):X} bytes, expected 0x{IMAGE_SIZE:X}")
    if not head["size_ok"]:
        inv.problems.append(
            f"manifest size 0x{head['size']:X} != 0x10 + 0x20*{head['count']}")
    if not head["crc_ok"]:
        inv.problems.append("manifest CRC-16/X-25 residue is not 0")
    if not head["valid"]:
        inv.problems.append("manifest flags bit0 clear - Core treats it as invalid")
    if len(entries) != head["count"]:
        inv.problems.append(
            f"manifest declares {head['count']} records but only {len(entries)} "
            f"entries fit inside the file")

    for e in entries:
        i, rid, start, size = e["index"], e["resource_id"], e["flash_start"], e["size"]
        # Clamp instead of skipping. A record whose manifest entry points past
        # the end of the image is exactly the kind of thing the GUI must be able
        # to show and label, and dropping it silently renumbers nothing but does
        # hide the corruption. `clipped` records keep whatever bytes exist.
        clipped = 0
        if not (0 <= start < len(data)):
            inv.problems.append(
                f"record {i} {e['name']}: flash_start 0x{start:X} is outside the "
                f"0x{len(data):X}-byte image; catalogued with an empty payload")
            raw = b""
            clipped = size
        elif start + size > len(data):
            raw = data[start:]
            clipped = size - len(raw)
            inv.problems.append(
                f"record {i} {e['name']}: ends at 0x{start + size:X}, past the "
                f"0x{len(data):X}-byte image; truncated by {clipped} bytes")
        else:
            raw = data[start:start + size]
        at = find_header_offset(raw)
        hdr = parse_header(raw, start, max(at, 0))
        hdr["manifest"] = e
        hdr["header_embedded"] = at > 0
        hdr["clipped_bytes"] = clipped
        hdr["crc_ok"] = (not clipped and crc16_x25(raw) == 0) if verify else None
        hdr["crc_verified"] = bool(verify)

        # The header name is authoritative - the manifest truncates to 15 chars
        # (icon_ui_securit -> icon_ui_security_Bitmap). BUILD_INFO has no header
        # name at all, so it falls through to the manifest's.
        #
        # It is only trusted when it is plain printable ASCII AND it starts with
        # the manifest's copy, because the two are the same string and the
        # manifest one is length-bounded by construction. Anything else means the
        # name field is damaged, and the manifest's 15 chars are the best we have.
        hdr_name = hdr.get("name") or ""
        man_name = e["name"] or ""

        def _sane(s: str) -> bool:
            return bool(s) and s.isascii() and s.isprintable()

        if _sane(hdr_name) and hdr_name.startswith(man_name):
            name, source = hdr_name, "header"
        elif _sane(man_name):
            name, source = man_name, "manifest"
        else:
            name, source = f"record_{i}_0x{rid:04X}", "synthesised"
        hdr["name"] = name
        hdr["name_from"] = source
        hdr["name_header_raw"] = hdr_name
        poff = hdr["payload_offset"]
        payload = raw[poff:]
        kind = refine_kind(kind_for_id(rid), name, payload)
        res = Resource(index=i, resource_id=rid, kind=kind, name=name,
                       flash_start=start, size=size, payload=payload,
                       header=hdr, raw=raw)
        inv.resources.append(res)
        _check_record(inv, res, e, at)

    for r in inv.resources:
        if r.resource_id == BUILD_INFO_ID:
            try:
                inv.build_info = parse_build_info(r.raw)
            except Exception as exc:                      # never fatal
                inv.problems.append(f"BUILD_INFO: {type(exc).__name__}: {exc}")
                break
            r.header["build_info"] = {k: v for k, v in inv.build_info.items()
                                      if k not in ("entries", "versions")}
            break
    _check_overlaps(inv)
    _check_duplicate_names(inv)
    _cross_check_undocumented_classes(inv)
    _cross_check_build_info(inv)
    _decode_tables(inv)
    return inv


def _check_duplicate_names(inv: "Inventory") -> None:
    """Record names are not unique - say so instead of letting lookups be lucky.

    The record header's name field is 0x2C bytes and bitmaps use up to 43 of
    them, but the AUDIO build path writes the same 15-char truncation the
    manifest gets (max audio name length is 15 in all three images, vs 43 for
    bitmaps). Two clips therefore collide: 0x110B and 0x110C both read
    'chime_ding_don', and their real names are simply not present anywhere in
    the image.
    """
    seen: dict = {}
    for r in inv.resources:
        seen.setdefault(r.name, []).append(r)
    for name, rs in seen.items():
        if len(rs) > 1:
            inv.anomalies.append(
                f"duplicate record name {name!r}: "
                + ", ".join(f"[{r.index}] 0x{r.resource_id:04X} ({r.kind})"
                            for r in rs)
                + " - the header name field is truncated for this class, so the "
                  "full names are not recoverable from the image")


def _normalise_word(s: str) -> str:
    """Fold a vocabulary word and an audio record name onto a common spelling.

    Vocabulary_Table spells words for a human ("fire detector", "son's"); the
    audio records are file names ("fire_detector", "sons"). Nothing else differs.
    """
    return s.replace("_", " ").replace("'", "").strip().lower()


def link_vocabulary_to_audio(inv: "Inventory") -> dict:
    """Resolve every vocabulary word to the audio record that speaks it.

    Not a guess and not hard-coded: each of the 285 words is matched to an audio
    record by normalised name, and in all three images every single word finds
    exactly one, landing in two contiguous runs of resource ids -

        vocabulary index   0..253  ->  audio id 0x1002 + i
        vocabulary index 254..284  ->  audio id 0x112B + (i - 254)

    The 43 ids in between, 0x1100..0x112A, are the only audio records no word
    points at, and they are exactly the non-speech ones: sirens, DTMF digits,
    beeps, chimes, the four `pause_*` clips and the canned whole sentences
    ("system_armed_a...", "ready_to_arm"). So Phrase_Table's word indices are
    directly playable, which is what makes the phrase machinery work.

    Returns {'audio_ids': [id|None] x n_words, 'runs': [...], 'unmatched': [...],
    'sound_effect_ids': [...]}.
    """
    words = inv.tables.get("Vocabulary_Table", {}).get("words") or []
    by_norm: dict = {}
    for r in inv.resources:
        if r.kind == "audio":
            by_norm.setdefault(_normalise_word(r.name), r.resource_id)
    ids, unmatched = [], []
    for i, w in enumerate(words):
        rid = by_norm.get(_normalise_word(w))
        ids.append(rid)
        if rid is None:
            unmatched.append({"index": i, "word": w})
    runs: list = []
    for i, rid in enumerate(ids):
        if rid is None:
            continue
        if runs and runs[-1]["id_end"] + 1 == rid and runs[-1]["word_end"] + 1 == i:
            runs[-1]["id_end"] = rid
            runs[-1]["word_end"] = i
        else:
            runs.append({"id_start": rid, "id_end": rid,
                         "word_start": i, "word_end": i})
    used = {r for r in ids if r is not None}
    fx = sorted(r.resource_id for r in inv.resources
                if r.kind == "audio" and r.resource_id not in used)
    return {"audio_ids": ids, "runs": runs, "unmatched": unmatched,
            "sound_effect_ids": fx, "count": len(words)}


def _decode_tables(inv: "Inventory") -> None:
    """Run every class-4 / class-5 table parser and stash the results.

    Failures are recorded in `inv.tables[name]['error']` rather than raised: one
    bad table must not stop the catalogue from loading.
    """
    words = None
    for rid in (VOCABULARY_TABLE_ID, STRING_TABLE_ID, LOCALE_ID,
                PHRASE_TABLE_ID, DEALER_ID, COLOR_TABLE_ID):
        r = inv.by_id(rid)
        if r is None:
            continue
        try:
            if rid == PHRASE_TABLE_ID:
                out = parse_phrase_table(r, words)
            else:
                out = parse_table(r)
            if rid == VOCABULARY_TABLE_ID:
                words = out.get("words")
        except Exception as exc:
            out = {"error": f"{type(exc).__name__}: {exc}"}
            inv.anomalies.append(f"[{r.index}] {r.name}: table decode failed - {exc}")
        inv.tables[r.name] = out
        r.header["table"] = {k: v for k, v in out.items()
                             if k in ("count", "words_per_phrase", "error",
                                      "trailing_bytes", "meta", "bom", "bytes")}
    if words:
        link = link_vocabulary_to_audio(inv)
        inv.tables["Vocabulary_Table"]["audio_ids"] = link["audio_ids"]
        inv.tables["Vocabulary_Table"]["audio_runs"] = link["runs"]
        inv.tables["Vocabulary_Table"]["unmatched"] = link["unmatched"]
        inv.tables["Vocabulary_Table"]["sound_effect_ids"] = link["sound_effect_ids"]
        if link["unmatched"]:
            inv.anomalies.append(
                f"Vocabulary_Table: {len(link['unmatched'])} of {link['count']} "
                f"words have no audio record: "
                + ", ".join(u["word"] for u in link["unmatched"][:6]))


def _cross_check_undocumented_classes(inv: Inventory) -> None:
    """One line per resource class outside the 0x0/0x1/0x2/0x3/0x7 scheme.

    Classes 0x4 (String/Vocabulary/Locale/Phrase/Dealer), 0x5 (Color_Table) and
    0x6 (HelveticaLTStd_Roman, xcvr firmware, BUILD_INFO) are real and present in
    all three images but were not part of the documented id scheme, so they are
    reported here rather than 15 times over.

    Classes 4 and 5 are no longer mysterious: UI's startup loop dispatches on the
    id's class nibble and has a dedicated branch for each of them (GC2 1.19.4, UI
    task, 0x36C63C onwards - class 2 -> 0x36C660, class 3 -> 0x36C8A0,
    class 4 -> 0x36CAF4, class 5 -> 0x36D5B8), and class 4 sub-dispatches on the
    low 12 bits (0 String_Table, 1 Vocabulary_Table, 2 Locale, 3 Phrase_Table,
    4 Dealer). All six are decoded by _decode_tables().
    """
    seen: dict = {}
    for r in inv.resources:
        cls = (r.resource_id >> 12) & 0xF if r.resource_id >= 0x1000 else 0
        if cls in (0x4, 0x5, 0x6):
            seen.setdefault(cls, []).append(r)
    for cls, rs in sorted(seen.items()):
        note = ("decoded, UI has a loader branch for it" if cls in (0x4, 0x5)
                else "no UI loader branch; consumed on demand")
        inv.anomalies.append(
            f"class 0x{cls:X} ({CLASS_NAMES[cls]}) is outside the documented "
            f"0x1/0x2/0x3/0x7 resource scheme [{note}]: {len(rs)} records -> "
            + ", ".join(f"{r.name}(0x{r.resource_id:04X}->{r.kind})" for r in rs))


def _check_record(inv: Inventory, res: Resource, ent: dict, at: int) -> None:
    """Flag anything that does not fit the documented scheme."""
    h, i, n = res.header, res.index, res.name
    if at < 0:
        inv.anomalies.append(f"[{i}] {n}: no 0x{MAGIC:08X} magic at +0x00 or +0x200")
        return
    if at:
        inv.anomalies.append(
            f"[{i}] {n}: container header embedded at record +0x{at:X} "
            f"(ARM vector table occupies +0x0..+0x{at:X}); payload_offset = 0")
    if h["size"] != ent["size"]:
        inv.anomalies.append(
            f"[{i}] {n}: header size 0x{h['size']:X} != manifest 0x{ent['size']:X}")
    if h["crc16"] != ent["crc16"]:
        inv.anomalies.append(
            f"[{i}] {n}: header crc 0x{h['crc16']:04X} != manifest 0x{ent['crc16']:04X}")
    if h["resource_id"] != ent["resource_id"]:
        inv.anomalies.append(
            f"[{i}] {n}: header id 0x{h['resource_id']:04X} != manifest "
            f"0x{ent['resource_id']:04X}")
    if h["build_version"] != ent["build_version"]:
        inv.anomalies.append(
            f"[{i}] {n}: header version {h['build_version']} != manifest "
            f"{ent['build_version']}")
    if h.get("crc_ok") is False:
        inv.anomalies.append(f"[{i}] {n}: CRC-16/X-25 residue is not 0")
    if not ent["valid"]:
        inv.anomalies.append(
            f"[{i}] {n}: manifest flags 0x{ent['flags']:04X} has bit0 clear - "
            f"Core marks this record invalid")
    if ent["flags"] not in (0xFFFF, 0x0001):
        inv.anomalies.append(
            f"[{i}] {n}: unusual manifest flags 0x{ent['flags']:04X} "
            f"(expected 0xFFFF, or 0x0001 on radio overlays)")
    if h["compression"] == "zlib?":
        inv.anomalies.append(
            f"[{i}] {n}: hdr_flags bit15 set but no zlib stream at "
            f"+0x{h['payload_offset']:X}")
    if res.resource_id == BUILD_INFO_ID:
        inv.anomalies.append(
            f"[{i}] {n}: no name field - body starts at +0x{BI_COUNT:X}")
    if h["compression"] == "zlib-2stream":
        inv.anomalies.append(
            f"[{i}] {n}: two concatenated zlib streams behind a 5-word sub-header "
            f"(use parse_string_table)")
    mn = ent["name"]
    if mn and not n.startswith(mn):
        inv.anomalies.append(
            f"[{i}] {n!r}: header name does not start with the manifest name {mn!r}")
    t = h.get("task")
    if t:
        if t["flash_start"] != res.flash_start:
            inv.anomalies.append(
                f"[{i}] {n}: task flash_start 0x{t['flash_start']:X} != "
                f"0x{res.flash_start:X}")
        if t["flash_end"] != res.flash_start + res.size:
            inv.anomalies.append(
                f"[{i}] {n}: task flash_end 0x{t['flash_end']:X} != "
                f"0x{res.flash_start + res.size:X}")
        if not t["is_runnable"] and at == 0:
            inv.anomalies.append(
                f"[{i}] {n}: task header with entry=0 stack=0 ndesc="
                f"{t['data_desc_count']} - a data overlay, not a runnable task")
        for k, d in enumerate(t.get("data_desc_info", [])):
            if not d["length_ok"]:
                inv.anomalies.append(
                    f"[{i}] {n}: data descriptor {k} copies "
                    f"0x{d['dst_end'] - d['dst']:X} bytes to RAM but reads "
                    f"0x{d['src_end'] - d['src']:X} from flash")
            if d["dst_in_ram"] is False:
                inv.anomalies.append(
                    f"[{i}] {n}: data descriptor {k} destination "
                    f"0x{d['dst']:X}..0x{d['dst_end']:X} is outside the task's "
                    f"RAM span 0x{t['ram_start']:X}..0x{t['ram_end']:X}")


def _check_overlaps(inv: Inventory) -> None:
    spans = sorted((r.flash_start, r.flash_start + r.size, r.index, r.name)
                   for r in inv.resources)
    for (s1, e1, i1, n1), (s2, _e2, i2, n2) in zip(spans, spans[1:]):
        if e1 > s2:
            inv.problems.append(
                f"overlap: [{i1}] {n1} [0x{s1:X},0x{e1:X}) vs [{i2}] {n2} at 0x{s2:X}")


def _cross_check_build_info(inv: Inventory) -> None:
    bi = inv.build_info
    if not bi:
        inv.problems.append("no BUILD_INFO record (id 0x6FFF) found")
        return
    if bi["count"] != inv.count:
        inv.anomalies.append(
            f"BUILD_INFO count {bi['count']} != manifest count {inv.count}")
    diff = 0
    for e, r in zip(bi["entries"], inv.resources):
        if e["resource_id"] != r.resource_id or e["build_version"] != \
                r.header["manifest"]["build_version"]:
            diff += 1
            if e["resource_id"] or e["build_version"]:
                inv.anomalies.append(
                    f"BUILD_INFO[{e['index']}] (0x{e['resource_id']:04X},"
                    f"{e['build_version']}) != manifest (0x{r.resource_id:04X},"
                    f"{r.header['manifest']['build_version']}) {r.name}")
    bi["mismatches"] = diff
    bi["matches"] = len(bi["entries"]) - diff


# ------------------------------------------------------------------ statistics

def group_by_kind(resources: list) -> dict:
    """{kind: [Resource, ...]} in the fixed KINDS order, empty groups omitted.

    A kind outside the contract's six (which should never happen) is appended at
    the end rather than silently dropped.
    """
    order = ("code", "audio", "bitmap", "font", "radio", "other")
    out: dict = {}
    for r in resources:
        out.setdefault(r.kind, []).append(r)
    return {k: out[k] for k in order if k in out} | \
           {k: v for k, v in out.items() if k not in order}


def find(resources: list, name_substring: str) -> list:
    """Case-insensitive substring match over the full name and the manifest name.

    An empty string returns everything, so the GUI can bind it straight to a
    search box. A `0x`-prefixed hex string or a bare integer also matches on
    resource_id, because that is what people paste out of the reports.
    """
    q = (name_substring or "").strip().lower()
    if not q:
        return list(resources)
    rid = None
    try:
        rid = int(q, 16) if q.startswith("0x") else (int(q) if q.isdigit() else None)
    except ValueError:
        rid = None
    out = []
    for r in resources:
        mname = (r.header.get("manifest") or {}).get("name", "")
        if q in r.name.lower() or q in mname.lower() or \
                (rid is not None and r.resource_id == rid):
            out.append(r)
    return out


def _histogram(sizes: list) -> dict:
    """Power-of-two size buckets, JSON-able and ordered."""
    buckets: dict = {}
    for s in sizes:
        lo = 1 << max(0, (s.bit_length() - 1)) if s else 0
        key = f"{lo}-{2 * lo - 1}" if s else "0"
        buckets[key] = buckets.get(key, 0) + 1
    return dict(sorted(buckets.items(),
                       key=lambda kv: int(kv[0].split("-")[0])))


def _id_ranges(ids: list) -> list:
    """Collapse a sorted id list into ['0x1002-0x1149', ...] runs."""
    out, ids = [], sorted(set(ids))
    if not ids:
        return out
    lo = prev = ids[0]
    for v in ids[1:]:
        if v == prev + 1:
            prev = v
            continue
        out.append(f"0x{lo:04X}" if lo == prev else f"0x{lo:04X}-0x{prev:04X}")
        lo = prev = v
    out.append(f"0x{lo:04X}" if lo == prev else f"0x{lo:04X}-0x{prev:04X}")
    return out


def summary(resources: list) -> Stats:
    """JSON-able statistics over a resource list."""
    s = Stats()
    s["records"] = len(resources)
    s["total_bytes"] = sum(r.size for r in resources)
    s["crc_failures"] = sum(1 for r in resources
                            if r.header.get("crc_ok") is False)
    s["crc_unverified"] = sum(1 for r in resources
                              if r.header.get("crc_ok") is None)
    s["invalid_flag"] = sum(1 for r in resources
                            if not (r.header.get("manifest") or {}).get("valid", True))
    s["compressed"] = sum(1 for r in resources if r.header.get("compressed"))

    by_kind: dict = {}
    for r in resources:
        b = by_kind.setdefault(r.kind, {"count": 0, "bytes": 0, "sizes": [],
                                        "compressed": 0, "ids": []})
        b["count"] += 1
        b["bytes"] += r.size
        b["sizes"].append(r.size)
        b["ids"].append(r.resource_id)
        b["compressed"] += 1 if r.header.get("compressed") else 0
    for k, b in by_kind.items():
        sizes = sorted(b.pop("sizes"))
        b["min_size"] = sizes[0]
        b["max_size"] = sizes[-1]
        b["median_size"] = sizes[len(sizes) // 2]
        b["histogram"] = _histogram(sizes)
        b["id_ranges"] = _id_ranges(b.pop("ids"))
    s["by_kind"] = dict(sorted(by_kind.items(),
                               key=lambda kv: -kv[1]["count"]))

    by_class: dict = {}
    for r in resources:
        cls = (r.resource_id >> 12) & 0xF if r.resource_id >= 0x1000 else 0
        c = by_class.setdefault(f"0x{cls:X}", {"label": CLASS_NAMES.get(cls, "?"),
                                               "count": 0, "bytes": 0, "ids": []})
        c["count"] += 1
        c["bytes"] += r.size
        c["ids"].append(r.resource_id)
    for c in by_class.values():
        c["id_ranges"] = _id_ranges(c.pop("ids"))
    s["by_class"] = dict(sorted(by_class.items()))

    s["hdr_flags"] = {}
    for r in resources:
        key = f"0x{r.header.get('hdr_flags', 0):04X}"
        s["hdr_flags"][key] = s["hdr_flags"].get(key, 0) + 1
    s["manifest_flags"] = {}
    for r in resources:
        key = f"0x{(r.header.get('manifest') or {}).get('flags', 0):04X}"
        s["manifest_flags"][key] = s["manifest_flags"].get(key, 0) + 1
    s["compression"] = {}
    for r in resources:
        key = r.header.get("compression", "?")
        s["compression"][key] = s["compression"].get(key, 0) + 1
    s["_line"] = (f"{s['records']} records, {s['total_bytes']:,} bytes, "
                  f"{s['crc_failures']} CRC failures")
    return s


# ---------------------------------------------------------------------- report

def classification_report(inv: Inventory) -> str:
    """The human-readable classification table for one image."""
    s = inv.summary()
    L = []
    add = L.append
    add("=" * 96)
    add(f"{os.path.basename(inv.path)}")
    add(f"  sha256 {inv.sha256}")
    add(f"  BUILD_INFO: {inv.build_info.get('version', '?')}  "
        f"built {inv.build_info.get('date', '?')}  "
        f"format {inv.build_info.get('format', '?')}  "
        f"table {inv.build_info.get('matches', 0)}/"
        f"{len(inv.build_info.get('entries', []))} entries match the manifest")
    m = inv.manifest
    add(f"  manifest @0x{m['offset']:X}: count {m['count']}, size 0x{m['size']:X}, "
        f"flags 0x{m['flags']:04X} (valid={m['valid']}, usable={m['usable']}), "
        f"crc_ok={m['crc_ok']}")
    add(f"  {s['records']} records, {s['total_bytes']:,} bytes, "
        f"{s['crc_failures']} CRC failures, {s['compressed']} zlib-compressed")
    add("")
    add(f"  {'kind':<8s} {'n':>4s} {'bytes':>11s} {'min':>8s} {'median':>8s} "
        f"{'max':>8s} {'zlib':>5s}  id ranges")
    add(f"  {'-' * 8} {'-' * 4} {'-' * 11} {'-' * 8} {'-' * 8} {'-' * 8} "
        f"{'-' * 5}  {'-' * 30}")
    for k, b in s["by_kind"].items():
        add(f"  {k:<8s} {b['count']:>4d} {b['bytes']:>11,d} "
            f"{b['min_size']:>8d} {b['median_size']:>8d} {b['max_size']:>8d} "
            f"{b['compressed']:>5d}  {', '.join(b['id_ranges'])[:60]}")
    add("")
    add("  resource classes actually present (high nibble of resource_id):")
    for cls, c in s["by_class"].items():
        add(f"    {cls}  {c['count']:>4d} rec  {c['bytes']:>10,d} B  "
            f"{c['label']:<40s} {', '.join(c['id_ranges'])[:44]}")
    add("")
    add(f"  record header +0x0A hdr_flags: {s['hdr_flags']}")
    add(f"  manifest entry +0x0E flags   : {s['manifest_flags']}")
    add(f"  payload encoding             : {s['compression']}")
    add("")
    add("  class-4 / class-5 tables (all six decoded by _decode_tables):")
    for name, t in inv.tables.items():
        if "error" in t:
            add(f"    {name:<18s} DECODE FAILED: {t['error']}")
        elif "words" in t:
            add(f"    {name:<18s} {t['count']} words, e.g. "
                f"{', '.join(t['words'][:5])} ... {t['words'][-1]}")
            for run in t.get("audio_runs", []):
                add(f"    {'':<18s}   words {run['word_start']}..{run['word_end']}"
                    f" -> audio 0x{run['id_start']:04X}..0x{run['id_end']:04X}")
            add(f"    {'':<18s}   {len(t.get('sound_effect_ids', []))} audio "
                f"records are non-speech (no vocabulary word points at them)")
        elif "strings" in t:
            add(f"    {name:<18s} {t['count']} UTF-16LE strings, "
                f"[100]={t['strings'][100]!r}")
        elif "rows" in t:
            add(f"    {name:<18s} {t['count']} phrases x <= "
                f"{t['words_per_phrase']} vocabulary indices; "
                f"[0]={t['texts'][0]!r}" if t.get("texts") else
                f"    {name:<18s} {t['count']} phrases")
        elif "entries" in t:
            add(f"    {name:<18s} {t['count']} RGB565 colours, index "
                f"0x{t['meta']['index_min']:X}..0x{t['meta']['index_max']:X}, "
                f"first two 0x{t['entries'][0]['rgb565']:04X} "
                f"0x{t['entries'][1]['rgb565']:04X}")
        elif "text" in t:
            add(f"    {name:<18s} {t['bytes']} bytes of UTF-8 XML "
                f"(BOM={t['bom']}), <{t['text'].split('<')[2].split('>')[0]}>")
    add("")
    add("  size histogram (power-of-two buckets, bytes):")
    for k, b in s["by_kind"].items():
        add(f"    {k:<8s} " + "  ".join(f"{kk}:{vv}" for kk, vv in
                                        b["histogram"].items()))
    if inv.problems:
        add("")
        add(f"  PROBLEMS ({len(inv.problems)}):")
        for p in inv.problems:
            add(f"    ! {p}")
    add("")
    add(f"  records that do not fit the plain scheme ({len(inv.anomalies)}):")
    for a in inv.anomalies:
        add(f"    * {a}")
    return "\n".join(L)


# ------------------------------------------------------------------- self test

_IMAGES = [
    ("GC2 1.19.4",   "orig/GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin",  685),
    ("GC2e 1.24",    "orig/GC2e_cp1_arm7_PRODUCTION_18620_V1.24_en-US.bin",   690),
    ("GC2 1.19.3.1", "orig/cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin",    685),
]


def _repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.dirname(here), here, os.getcwd()):
        if os.path.isdir(os.path.join(cand, "orig")):
            return cand
    return os.path.dirname(here)


class _Checks:
    """Tiny check recorder so the coverage report is counted, not asserted away."""

    def __init__(self) -> None:
        self.passed = 0
        self.failed: list = []

    def __call__(self, ok: bool, label: str, detail: str = "") -> bool:
        if ok:
            self.passed += 1
        else:
            self.failed.append(f"{label}{(' - ' + detail) if detail else ''}")
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}"
              f"{('  ' + detail) if detail else ''}")
        return ok


def _check_image(inv: Inventory, tag: str, expect: int, ck: _Checks) -> None:
    """Every claim this module makes about `inv`, re-derived from the bytes."""
    ck(inv.count == expect, f"{tag}: record count == {expect}", f"got {inv.count}")
    bad = inv.crc_failures()
    ck(not bad, f"{tag}: CRC-16/X-25 residue 0 for all records",
       f"{inv.count - len(bad)}/{inv.count}")
    ck(inv.manifest["crc_ok"] and inv.manifest["size_ok"],
       f"{tag}: manifest CRC + size",
       f"count {inv.manifest['count']}, size 0x{inv.manifest['size']:X}")
    ck(not inv.problems, f"{tag}: no structural problems",
       "; ".join(inv.problems)[:120] or "none")
    try:
        json.dumps(inv.summary())
        ck(True, f"{tag}: summary() is JSON-able")
    except (TypeError, ValueError) as exc:
        ck(False, f"{tag}: summary() is JSON-able", str(exc))

    # -- payload placement: every bit15 record inflates to its +0x3C size
    nz = ok = 0
    for r in inv:
        if r.header["compression"] == "zlib":
            nz += 1
            try:
                ok += len(r.data()) == r.header["uncompressed_size"]
            except DecodeError:
                pass
    ck(nz and ok == nz, f"{tag}: bit15 payloads inflate to u32 @+0x3C",
       f"{ok}/{nz}")
    ck(all((r.header["hdr_flags"] & HDR_FLAG_ZLIB) != 0
           for r in inv if r.payload[:2] == b"\x78\x9c"),
       f"{tag}: no zlib stream at +0x40 without hdr_flags bit15")

    # -- names
    longest = max(inv, key=lambda r: len(r.name))
    ck(len(longest.name) < NAME_SIZE, f"{tag}: longest name fits the 0x2C field",
       f"{len(longest.name)} chars {longest.name!r}")
    ck(all(r.name.startswith((r.header["manifest"] or {}).get("name", ""))
           for r in inv if r.resource_id != BUILD_INFO_ID),
       f"{tag}: header name extends the manifest's 15-char name")

    # -- BUILD_INFO
    bi = inv.build_info
    ck(bi.get("count") == inv.count and bi.get("matches", 0) >= inv.count - 1,
       f"{tag}: BUILD_INFO table matches the manifest",
       f"{bi.get('matches')}/{len(bi.get('entries', []))}, "
       f"{bi.get('trailing_nonzero')} trailing non-zero, {bi.get('version')}")

    # -- tables. Content checks, not just "it parsed".
    t = inv.tables
    st = t.get("String_Table", {})
    ck(st.get("count", 0) > 1000 and
       st.get("strings", [""] * 200)[100] == "24-hour Carbon Monoxide",
       f"{tag}: String_Table content", f"{st.get('count')} strings")
    vt = t.get("Vocabulary_Table", {})
    w = vt.get("words", [])
    ck(len(w) == 285 and w[0] == "abort" and w[3] == "alarm" and
       all(x and x.isprintable() for x in w),
       f"{tag}: Vocabulary_Table content",
       f"{len(w)} words, sorted={w == sorted(w, key=str.lower)}")
    link = vt.get("audio_runs", [])
    ck(vt.get("unmatched") == [] and len(link) == 2 and
       link[0]["id_start"] == 0x1002,
       f"{tag}: every vocabulary word resolves to an audio record",
       "; ".join(f"words {r['word_start']}..{r['word_end']} -> "
                 f"0x{r['id_start']:04X}..0x{r['id_end']:04X}" for r in link)
       + f"; {len(vt.get('sound_effect_ids', []))} non-speech clips")
    pt = t.get("Phrase_Table", {})
    ck(pt.get("count") == 18 and pt.get("words_per_phrase") == 4 and
       pt.get("trailing_bytes") == 0 and
       all(0 <= i < len(w) for row in pt.get("rows", []) for i in row),
       f"{tag}: Phrase_Table content",
       f"{pt.get('count')} rows, all indices < {len(w)}")
    ct = t.get("Color_Table", {})
    ck(ct.get("count", 0) > 50 and ct.get("trailing_bytes") == 0 and
       ct.get("entries", [{}])[0].get("rgb565") == 0xFFFF,
       f"{tag}: Color_Table content",
       f"{ct.get('count')} colours, pads "
       f"{'all zero' if not ct.get('meta', {}).get('pad_nonzero') else 'NON-ZERO'}")
    for nm in ("Locale", "Dealer"):
        x = t.get(nm, {})
        ck(x.get("bom") is True and x.get("text", "").startswith("<?xml"),
           f"{tag}: {nm} is UTF-8-BOM XML", f"{x.get('bytes')} bytes")

    # -- lookup helpers
    g = inv.group_by_kind()
    ck(sum(len(v) for v in g.values()) == inv.count,
       f"{tag}: group_by_kind partitions the catalogue",
       ", ".join(f"{k}={len(v)}" for k, v in g.items()))
    ck(len(inv.find("")) == inv.count and inv.find("armed") and
       inv.find("0x2001") and inv.by_id(0x2001) is not None,
       f"{tag}: find()/by_id()", f"find('armed') -> {len(inv.find('armed'))}")

    # -- code/radio images
    n = ok = 0
    for r in inv:
        if r.kind in ("code", "radio"):
            n += 1
            try:
                img = task_image(r)
                ok += 0 < len(img) <= r.size
            except ValueError:
                pass
    ck(n and ok == n, f"{tag}: task_image() for every code/radio record", f"{ok}/{n}")
    descs = [d for r in inv for d in
             (r.header.get("task") or {}).get("data_desc_info", [])]
    ck(descs and all(d["length_ok"] and d["dst_in_ram"] is not False for d in descs),
       f"{tag}: TCB data descriptors are {{dst,dst_end,src,src_end}}",
       f"{len(descs)} descriptors, equal lengths + dst inside [ram_start,ram_end), "
       f"{sum(d['length'] for d in descs):,} bytes copied at boot")


def _mutate(data: bytes, edits: dict) -> bytes:
    b = bytearray(data)
    for off, blob in edits.items():
        b[off:off + len(blob)] = blob
    return bytes(b)


def _robustness(root: str, ck: _Checks) -> None:
    """The GUI must never see a traceback. Feed the loader deliberate garbage."""
    import tempfile

    good = os.path.join(root, _IMAGES[0][1].replace("/", os.sep))
    if not os.path.exists(good):
        ck(False, "robustness: base image present", good)
        return
    data = open(good, "rb").read()
    e0 = MANIFEST + MANIFEST_HDR                        # first manifest entry

    cases = [
        ("empty file", b""),
        ("4 bytes", b"\x55\xcc\x77\x33"),
        ("no magic at 0x8000", _mutate(data, {MANIFEST: b"\x00\x00\x00\x00"})),
        ("truncated to 0x9000", data[:0x9000]),
        ("truncated mid-record", data[:0x300000]),
        ("count = 0xFFFF", _mutate(data, {MANIFEST + 0x0C: b"\xff\xff"})),
        ("count = 0 (empty catalogue)",
         _mutate(data, {MANIFEST + 0x0C: b"\x00\x00"})),
        ("record header name never NUL-terminated",
         _mutate(data, {0x5D0C00 + 0x10: b"\xff" * 0x2C})),
        ("record header magic wrong",
         _mutate(data, {0x5D0C00: b"\x00\x00\x00\x00"})),
        ("BUILD_INFO record size = 0x10 (body cut off)",
         _mutate(data, {MANIFEST + MANIFEST_HDR + 679 * ENTRY_SIZE + 8:
                        b"\x10\x00\x00\x00"})),
        ("manifest size = 0xFFFFFFFF",
         _mutate(data, {MANIFEST + 0x04: b"\xff\xff\xff\xff"})),
        ("record size = 0", _mutate(data, {e0 + 0x08: b"\x00\x00\x00\x00"})),
        ("record size = 0xFFFFFFFF",
         _mutate(data, {e0 + 0x08: b"\xff\xff\xff\xff"})),
        ("record start past EOF",
         _mutate(data, {e0 + 0x04: b"\x00\x00\x00\x40"})),
        ("record size = 3 (shorter than the header)",
         _mutate(data, {e0 + 0x08: b"\x03\x00\x00\x00"})),
        ("all-zero manifest entries",
         _mutate(data, {e0: bytes(0x20 * 8)})),
        ("bitmap zlib stream corrupted",
         _mutate(data, {0x5D0C40: b"\xde\xad\xbe\xef" * 8})),
        ("String_Table sub-header garbage",
         _mutate(data, {0x4E9640: b"\xff" * 0x14})),
        ("Vocabulary_Table count = 0xFFFFFFFF", None),   # filled in below
        ("task data_desc_count = 0xFFFFFFFF",
         _mutate(data, {0x25B000 + 0x5C: b"\xff\xff\xff\xff"})),
        ("BUILD_INFO count = 0xFFFF",
         _mutate(data, {0x4E5A00 + 0x10: b"\xff\xff"})),
        ("random bytes where the manifest is",
         _mutate(data, {MANIFEST: bytes(range(256)) * 4})),
    ]
    vt = None
    for r in Inventory.open(good):
        if r.resource_id == VOCABULARY_TABLE_ID:
            vt = r.flash_start
    cases = [(n, (_mutate(data, {vt + 0x40: b"\xff\xff\xff\xff"}) if vt else data)
              if b is None else b) for n, b in cases]

    tmpdir = tempfile.mkdtemp(prefix="fwres_fuzz_")
    survived = 0
    for name, blob in cases:
        p = os.path.join(tmpdir, "fuzz.bin")
        with open(p, "wb") as fh:
            fh.write(blob)
        try:
            inv = Inventory.open(p)
            # Everything the GUI touches must also survive.
            classification_report(inv)
            json.dumps(inv.summary())
            for r in inv:
                r.crc_ok()
                try:
                    r.data()
                except (DecodeError, ValueError):
                    pass
                if r.kind in ("code", "radio"):
                    try:
                        task_image(r)
                    except ValueError:
                        pass
            survived += 1
            print(f"  [OK  ] fuzz {name!r}: loaded {inv.count} records, "
                  f"{len(inv.problems)} problems")
        except ValueError as exc:
            # A clear ValueError is the contract for "this is not a firmware
            # image"; anything else is a crash.
            survived += 1
            print(f"  [OK  ] fuzz {name!r}: rejected with ValueError: "
                  f"{str(exc)[:70]}")
        except Exception as exc:                                    # noqa: BLE001
            print(f"  [FAIL] fuzz {name!r}: {type(exc).__name__}: {exc}")
    for f in os.listdir(tmpdir):
        os.remove(os.path.join(tmpdir, f))
    os.rmdir(tmpdir)
    ck(survived == len(cases), "robustness: malformed input never crashes",
       f"{survived}/{len(cases)} cases handled")


def _self_test() -> int:
    root = _repo_root()
    ck = _Checks()
    invs = {}
    for tag, rel, expect in _IMAGES:
        path = os.path.join(root, rel.replace("/", os.sep))
        if not os.path.exists(path):
            ck(False, f"{tag}: image present", path)
            continue
        inv = Inventory.open(path)
        invs[tag] = inv
        print(classification_report(inv))
        print()
        _check_image(inv, tag, expect, ck)
        print()

    # -- cross-image invariants ------------------------------------------------
    if len(invs) == len(_IMAGES):
        print("  cross-image invariants")
        vs = [tuple(i.words) for i in invs.values()]
        ck(len(set(vs)) == 1, "all three images share one 285-word vocabulary")
        ps = [tuple(map(tuple, i.tables["Phrase_Table"]["rows"])) for i in invs.values()]
        ck(len(set(ps)) == 1, "all three images share one 18-row Phrase_Table")
        cs = [tuple(sorted(i.palette.items())) for i in invs.values()]
        ck(len(set(cs)) == 1, "all three images share one Color_Table",
           f"{len(invs['GC2 1.19.4'].palette)} colours")
        ck(all(all(r.header["header_size"] in (0, HEADER_SIZE) for r in i)
               for i in invs.values()),
           "record header size is 0x40 everywhere")
        print()

    print("=" * 96)
    print(f"CHECKS: {ck.passed} passed, {len(ck.failed)} failed")
    for f in ck.failed:
        print(f"   FAIL {f}")
    print()
    print("  robustness (malformed input must never raise anything but ValueError)")
    _robustness(root, ck)
    print()
    print("=" * 96)
    print("RESULT:", "ALL CHECKS PASS" if not ck.failed
          else f"{len(ck.failed)} CHECK(S) FAILED")
    return 1 if ck.failed else 0


def _main(argv: list) -> int:
    """`python -m fwres.inventory [--json] [image.bin ...]`."""
    as_json = "--json" in argv
    paths = [a for a in argv if not a.startswith("-")]
    if not paths:
        return _self_test()
    for p in paths:
        inv = Inventory.open(p)
        if as_json:
            print(json.dumps(inv.summary(), indent=2))
        else:
            print(classification_report(inv))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
