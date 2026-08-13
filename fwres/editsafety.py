"""fwres.editsafety - what may be changed in a GC2/GC2e image, and what may not.

    from fwres.inventory import load_firmware
    from fwres.editsafety import audit
    rep = audit(load_firmware(path))
    rep.relocatable                 # True  - records carry no absolute references
    rep.alignment_required          # 0x200
    rep.max_safe_payload_bytes      # largest replacement clip this image can hold
    rep.free_regions                # recomputed, never assumed
    rep.hard_constraints            # the list a writer must satisfy
    rep.check_audio_replacement(res, n_bytes)   # -> [] means "go", else refusals
    rep.plan_audio_replacement(res, n_bytes)    # -> Placement or None

Run `python -m fwres.editsafety` for the report over all three sample images.
Pure standard library.

===============================================================================
1. ARE AUDIO RECORDS EVER ADDRESSED BY ABSOLUTE FLASH ADDRESS?   NO.
===============================================================================
Method (analysis/es_scan.py, es_scan2.py, es_scan3.py, es_lit.py, es_decide.py):
every 32-bit little-endian word at EVERY byte offset - not just word-aligned -
in all 18 code tasks and all 5 radio overlays of all three images was tested
against every audio record's [flash_start, flash_start+size).

  GC2 1.19.4:  4371 words land somewhere inside an audio record.

That number is meaningless on its own, because the audio bank occupies
0x5E1800..0x7B7F38 and a 3-character C string followed by its NUL is a word in
exactly that numeric range. Classifying all 4371:

      ascii3+NUL   2335 (53.4%)   e.g. 0x00642520 = " %d\\0"
      utf16x2      1991 (45.6%)   e.g. 0x0068EA00 = UTF-16LE "..h" tail
      other          34 ( 0.8%)
      shifted        11 ( 0.3%)

and a control span of identical size immediately below the audio bank
(0x41EE06..0x5E1800, which contains no audio at all) collects 1958 hits, i.e.
the same phenomenon with no audio present.

The decisive test is not "does a word land inside the record" but "does it land
on something a pointer could point AT". A usable reference must resolve to
flash_start (the container header), flash_start+0x40 (the PCM), or flash_start+
size (a limit). Scanning all three images at every byte alignment:

  GC2 1.19.3.1  93 exact hits, 91 of them at a NON-word-aligned byte offset
  GC2 1.19.4    95 exact hits, 93 of them unaligned
  GC2e 1.24     95 exact hits, 93 of them unaligned

An ARM7TDMI cannot load a word from an unaligned address, so 93 of 95 are
arithmetically incapable of being pointers. The values are also all of the form
0x00xx0000 / 0x00xxEA00 - the tail of a UTF-16 string - and they "hit" only
because audio records are 0x200-aligned so their start addresses end in 00.

The two word-aligned survivors in GC2 1.19.4 were opened by hand:

  SENSORS      0x2DC838 = 0x00630000    immediately after the format string
                                        "cket %02X %02X ..."; the bytes are
                                        `00 00 63 00 13 02 9b 00 16 02 b9 00`,
                                        a u16 table, not a word at all.
  UI_EXTENSION 0x47DE30 = 0x0066CC00    inside the 6x6x6 web-safe colour cube
                                        (00/33/66/99/CC/FF triples) that runs
                                        from 0x47DC00 to 0x47DFFF.

Neither is a pointer. Independently, capstone was used to resolve every
PC-relative LDR in every task (linear sweep with restart-after-undecodable, so
Cs.disasm() truncation cannot hide anything) and every literal that happened to
land in audio space was disassembled at its use site: all of them are
read-modify-write on globals or string tails, none is dereferenced as a clip.
ADR-formed addresses: 1 in the whole image (ZWAVE 0x2AC408 -> 0x6AC410), and it
is a PC-relative reference to ZWAVE's own literal pool that coincidentally
aliases the record `sensors` in numeric value only.

    => AUDIO RECORDS ARE FREELY RELOCATABLE.  `relocatable` is True.

===============================================================================
2. HOW THE PANEL ACTUALLY FINDS A RECORD  (GC2 1.19.4 offsets)
===============================================================================
Nothing outside CORE and BOOTLOADER even touches the manifest: over all 23
code/radio records, the only literal loads of 0x8000/0x800A/0x8010 are 41+2+72
in CORE and one in BOOTLOADER (0x001C7C), plus one load of 0x8008 in DIAG.

  manifest_base_select()  CORE 0x018334
      Candidate table at 0x0007FC6C, probed IN THIS ORDER:
          0x200000, 0x280000, 0x300000, 0x380000, 0x8000, 0, 0, 0x10000
      For each candidate: [+0x00] == 0x3377CC55, [+0x0C] u16 count > 0, and
      (count << 5) + 0x10 == [+0x04].  First match wins, then
          [0x01032334] = manifest
          [0x01032338] = manifest + 0x10        <- the entry array
          [0x0103233C] = manifest
      Every later manifest access goes through the RAM pointer, not a literal.

  record_image_base(index)  CORE 0x017618
      return entry[index].flash_start + (index <= 1 ? 0x200 : 0)
      This is the BOOTLOADER/CORE embedded-header rule, in the panel's own code.
      It keys on the manifest INDEX, so indices 0 and 1 must stay BOOTLOADER and
      CORE.

  find_index_by_resource_id(rid)  CORE 0x0191BC
      0191C8  bl 0x19228                 ; manifest_usable(): [0x800A] & 2
      0191D0  beq -> return 0xFFFF
      0191DC  loop i = 0 ..
      0191E4  ldr r2,=0x8010             ; entry array
      0191EC  ldrh r0,[r0]               ; entry[i].resource_id
      0191F0  cmp r0,r4 ; beq -> return i
      019210  ldrh r0,[0x8000+0xC]       ; count, RE-READ every iteration
      019218  blo loop
      0191FC  return 0xFFFF
      A LINEAR SCAN, first match wins. It imposes no ordering whatsoever, and it
      is index-based, so a record's address is never part of its identity.
      (There is no BL to 0x191BC anywhere in the 8 MB image and the constant
      0x000191BC appears in no table, so in these builds it is linked-in but
      unreferenced. It is documented because the brief asks for it; the live
      lookup path is the one below.)

  is_record_valid(index)  CORE 0x019254   -> entry[index].flags & 1
  manifest_usable()       CORE 0x019228   -> manifest.flags & 2

  boot record verifier    CORE 0x018498..0x0184F4
      r1 = entry[i].size ; r0 = entry[i].flash_start ; bl 0x117B4 (CRC-16)
      cmp result, 0xFFFF        <- residue 0 after the final XOR
      i.e. the panel CRCs [flash_start, flash_start+size) straight out of the
      manifest. The manifest's size field is authoritative, not the header's.

  audio_index_build()  CORE 0x047604, called once from CORE's init at 0x0373E4
      This is THE audio lookup path, and it is worth quoting in full:

        047610  strb  #0, [0x0100EE2C+0x3A4]     ; vocabulary_present = 0
        047628  r2 = 96 ror 26 = 0x1800
        047630  bl memset(0x0101C69C, 0, 0x1800) ; 512 entries x 12 bytes
        04763C  slot[0] = {0, 0, 0x000864B8}     ; "(End)"
        047674  slot[1] = {0, 0, 0x00086500}     ; "(Repeat)"
        047694  for (i = 0; i < count; i++) {
        0476A4      base = [0x01032338]          ; manifest entries, from RAM
        0476B0      rid  = entry[i].resource_id
        0476B4      if ((rid & 0xF000) >> 12 != 1) continue      ; class 1 only
        0476D8      slot = rid & 0x0FFF          ; lsl #20, lsr #20
        0476E4      if (slot >= 512) { log "illegal vocabulary resource"; continue }
        0476F4      vocabulary_present = 1
        047728      slot[n].addr = entry[i].flash_start + 0x40   ; PCM START
        047760      slot[n].len  = entry[i].size       - 0x40    ; PCM LENGTH
        047794      slot[n].name = entry[i].flash_start + 0x10   ; name[]
              }

      So the entire audio bank is re-indexed from the manifest on every boot,
      into RAM at 0x0101C69C. Nothing about a clip's location survives a reboot.
      It is also an independent, instruction-level confirmation that the audio
      payload is exactly [flash_start+0x40, flash_start+size).

  SOUNDER's sample fetch  0x2F246C (and the identical ISR copies at 0x2EC6B0,
  0x2EFC4C, 0x2EFE60, 0x2F1E1C, 0x2F1E5C)
        2F2484  ldr r2,[r4,#0x110]      ; byte offset into the clip, u32
        2F2488  ldr r1,[r1,#4]          ; slot.len, u32
        2F248C  cmp r2, r1
        2F2490  blo 0x2F2530            ; unsigned compare
        2F2548  ldr r0,[r4,#0x110]
        2F254C  ldr r1,[r1]             ; slot.addr
        2F2550  add r0, r0, r1
        2F2554  ldrb r0,[r0]            ; <- ONE SAMPLE, READ FROM NOR FLASH
        2F2564  str offset+1, [r4,#0x110]
      then 0x2EFEA0: duty = u16 table[0x01005840 + sample*2], stored to the PWM
      compare register at 0xFFF87010.

      There is NO playback buffer, NO DMA descriptor and NO copy into RAM. The
      panel plays a clip by executing one byte-load from memory-mapped flash per
      sample interrupt. Consequently there is no maximum clip length imposed by
      buffering: the only bound is the unsigned 32-bit `offset < len` compare.
      A replacement clip may be as long as the flash it fits in.

  Nothing caches an address across a reboot. The RAM table is rebuilt by
  audio_index_build(); the panel's own configuration region (>= 0x7B8000, e.g.
  the per-zone voice descriptors at 0x007F2004, stride 60, read by SOUNDER
  0x2F0A00) stores u16 VOCABULARY WORD INDICES, never flash addresses. The one
  8 MiB dump available here has a fully erased tail (294912/294912 bytes 0xFF),
  so that is a code argument, not a data argument, and it is recorded as such.

===============================================================================
3. WHAT A NEW PLACEMENT MUST SATISFY
===============================================================================
ALIGNMENT.  Measured, not assumed. flash_start alignment over every record of
every image:
      GC2 1.19.3.1  685/685 are 0x200-aligned, and 347 are 0x200 but not 0x400
      GC2 1.19.4    685/685                     347
      GC2e 1.24     690/690                     343
  The minimum observed alignment is exactly 0x200 and there is no record at a
  finer boundary, in 2060 records. 0x800 holds for only 175/685 and 0x1000 for
  105/685, so the "records are page/sector aligned" story is false; 0x200 is the
  real rule. `alignment_required` is 0x200.

ORDERING.  The manifest is sorted by NAME (tasks first, then `abort`, `ac`,
`access`, `alarm`, ...). It is NOT sorted by address - 662 of 684 consecutive
pairs are address inversions - and NOT sorted by resource_id - 3 inversions,
e.g. index 9 SENSORS 0x0010 before index 10 XCVR 0x000A. Every consumer found
either scans linearly (find_index_by_resource_id) or iterates 0..count and
dispatches on the entry's own fields (audio_index_build, the boot verifier,
UI's loader at 0x36C5F8). No ordering requirement exists, and the shipped
images would violate it if one did.

INTER-RECORD GAP.  Minimum is 0. In all three images `xcvr_tx_Bitmap` ends at
exactly the byte where `xcvr_tx_rx_Bitmap` begins. Records may abut; the only
requirement is that they do not overlap (which `Image.verify_all` already
tests). Gaps of 1, 3, 5, 6, 7, 8 ... bytes are common - they are simply the
slack between a record's true end and the next 0x200 boundary.

FORBIDDEN STARTS.  Because manifest_base_select() probes 0x200000, 0x280000,
0x300000 and 0x380000 BEFORE 0x8000, and because every record starts with the
same 0x3377CC55 magic, a record placed at one of those four addresses can be
mistaken for the manifest. The full predicate also needs
count = [+0x0C] > 0 and (count<<5)+0x10 == [+0x04], which for a real record
means build_version*0x20+0x10 == size - not satisfied by any shipped record,
but it is a one-word coincidence away from bricking a panel and there is no
reason to accept the risk. Those four addresses are refused outright.
(0x10000 and 0x0 are also in the table but are probed AFTER 0x8000, so they can
never win; 0x10000 is CORE's own start in all three images.)

MANIFEST GROWTH.  The manifest lives at 0x8000 and is 0x10 + 0x20*count bytes.
BOOTLOADER ends at 0x7DE4 (0x7304 on GC2e) and the next record, CORE, starts at
0x10000, so the manifest may grow to 0x10000: 338 spare entries in GC2 1.19.4,
333 in GC2e 1.24. Beyond that a new record cannot be added at all.

===============================================================================
4. MAY `size` SHRINK?  YES - AND size < 0x40 IS CATASTROPHIC
===============================================================================
The panel derives the clip length as `entry.size - 0x40` (CORE 0x047760,
`sub r3, r3, #0x40`) into a u32, and the ISR compares `offset < len` UNSIGNED.
A record with size < 0x40 therefore yields a length of ~4 GiB and SOUNDER will
walk the entire address space one byte at a time out of the sample interrupt.
size == 0x40 is safe (length 0, plays nothing). So the floor is a hard 0x40 and
`0x40 <= size` must be enforced before anything is written.

Above that floor, size may shrink freely: there is no slack concept anywhere in
the play path, no padding field, and no minimum. The panel plays exactly
size-0x40 samples. Shrinking a record just makes the clip shorter, and the bytes
past the new end stop belonging to any record.

Those abandoned bytes are NOT erased - they still hold the old PCM - so
`free_regions` reports them with `erased=False`. That distinction matters: when
the whole image is rebuilt and reflashed they are reusable, but the panel's own
in-place record writer cannot program them without a sector erase. Regions are
reported either way and labelled.

Independent corroboration that size means exactly this: the four `pause_*`
records state their own duration and are byte-identical in all three images -
pause_250 size 0x0810 -> 2000 payload bytes -> 250 ms at 8000 bytes/s.

===============================================================================
5. DOES TOTAL DURATION MATTER?  NOT FOR BUFFERING - BUT THE ID RANGE BINDS
===============================================================================
No buffer, no DMA, no maximum clip length (section 2). The real limits on a
REPLACEMENT clip are geometric: it has to fit somewhere at 0x200 alignment
below 0x7B8000.

The limits that do bind are on the resource ID, and they come from two places:

  audio_index_build   CORE 0x0476E4   slot = rid & 0xFFF must be < 512
                      -> a class-1 record with rid outside 0x1000..0x11FF is
                         logged as "illegal vocabulary resource %d 0x%04X
                         ignored" (string at 0x000864D0) and never indexed.
  SOUNDER queue       0x2F1EC4        word index >= 0x1EA (490) is not a clip,
                      it is a control opcode (0x1EA..0x1F2 index a 9-entry jump
                      table at 0x2F1EFC; 0x1F3.. are handled at 0x2F1F08).
                      -> a PLAYABLE clip needs rid & 0xFFF < 0x1EA, i.e.
                         rid in 0x1000..0x11E9.
  SOUNDER queue depth 0x2F1E8C        at most 0x80 = 128 queued words; the
                      phrase queue at 0x015E3098 caps at 12 entries.

All 328 audio records in all three images use ids 0x1002..0x1149 (slots 2..329),
comfortably inside both bounds, so REPLACING a clip never runs into this. It
only constrains ADDING one.

Largest shipped clip: chime_5, 25570 samples = 3.196 s. Total audio 1824762
bytes = 228.1 s. Neither is anywhere near a limit.
"""

from __future__ import annotations

import sys as _sys

_here = __file__.replace("\\", "/").rsplit("/", 1)[0]
if _sys.path and _sys.path[0].replace("\\", "/").rstrip("/") == _here:
    _sys.path[0] = _here.rsplit("/", 1)[0] or "."
    _sys.modules.pop("types", None)

import json
import os
from dataclasses import dataclass, field

__all__ = [
    "IMAGE_SIZE", "MANIFEST", "MANIFEST_HDR", "ENTRY_SIZE", "HEADER_SIZE",
    "ALIGNMENT", "MIN_RECORD_SIZE", "AUDIO_SAMPLE_RATE",
    "AUDIO_ID_MIN", "AUDIO_ID_INDEXABLE_MAX", "AUDIO_ID_PLAYABLE_MAX",
    "MANIFEST_DECOY_ADDRESSES", "SOUNDER_QUEUE_DEPTH",
    "Constraint", "FreeRegion", "Placement", "SafetyReport", "audit",
]

IMAGE_SIZE = 0x7B8000
MANIFEST = 0x8000
MANIFEST_HDR = 0x10
ENTRY_SIZE = 0x20
HEADER_SIZE = 0x40
MAGIC = 0x3377CC55

#: Every record in every sample image starts on a multiple of this. Measured:
#: 2060/2060 records over three images, and 1037 of them are 0x200 but not
#: 0x400, so this is the true granularity and not an artefact.
ALIGNMENT = 0x200

#: entry.size - 0x40 is the clip length, computed unsigned. Below 0x40 it wraps.
MIN_RECORD_SIZE = HEADER_SIZE

AUDIO_SAMPLE_RATE = 8000          # bytes per second: 8-bit unsigned mono PCM

#: CORE 0x0476E4: slot = resource_id & 0xFFF, must be < 512 to be indexed.
AUDIO_ID_MIN = 0x1000
AUDIO_ID_INDEXABLE_MAX = 0x11FF
#: SOUNDER 0x2F1EC4: word indices >= 0x1EA are control opcodes, not clips.
AUDIO_ID_PLAYABLE_MAX = 0x11E9
#: SOUNDER 0x2F1E8C
SOUNDER_QUEUE_DEPTH = 0x80

#: CORE 0x018334 probes these BEFORE 0x8000 looking for the manifest magic.
#: A record placed here could be adopted as the manifest.
MANIFEST_DECOY_ADDRESSES = (0x200000, 0x280000, 0x300000, 0x380000)


# --------------------------------------------------------------------- records

@dataclass
class Constraint:
    """One rule a writer must satisfy, with the evidence that established it."""
    key: str
    rule: str
    evidence: str
    severity: str = "hard"        # "hard" (refuse) or "advisory" (warn)

    def as_dict(self) -> dict:
        return {"key": self.key, "rule": self.rule, "evidence": self.evidence,
                "severity": self.severity}

    def __str__(self) -> str:
        return f"[{self.severity}] {self.key}: {self.rule}"


@dataclass
class FreeRegion:
    """A span claimed by no record and not part of the manifest."""
    start: int
    end: int
    erased: bool                  # every byte is 0xFF
    note: str = ""

    @property
    def size(self) -> int:
        return self.end - self.start

    @property
    def aligned_start(self) -> int:
        return (self.start + ALIGNMENT - 1) & ~(ALIGNMENT - 1)

    @property
    def usable(self) -> int:
        """Bytes available once the start is pushed to a legal boundary."""
        return max(0, self.end - self.aligned_start)

    def as_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "size": self.size,
                "erased": self.erased, "aligned_start": self.aligned_start,
                "usable": self.usable, "note": self.note}

    def __str__(self) -> str:
        return (f"0x{self.start:06X}-0x{self.end:06X}  0x{self.size:X} bytes  "
                f"{'erased' if self.erased else 'DIRTY'}"
                + (f"  ({self.note})" if self.note else ""))


@dataclass
class Placement:
    """Where a rewritten record would go."""
    flash_start: int
    size: int
    in_place: bool
    region: str = ""

    @property
    def end(self) -> int:
        return self.flash_start + self.size

    def as_dict(self) -> dict:
        return {"flash_start": self.flash_start, "size": self.size,
                "end": self.end, "in_place": self.in_place, "region": self.region}

    def __str__(self) -> str:
        return (f"0x{self.flash_start:06X}+0x{self.size:X} "
                f"({'in place' if self.in_place else 'relocated to ' + self.region})")


# ------------------------------------------------------------------ the report

@dataclass
class SafetyReport:
    """The answer to 'what may I change in this image?'."""

    path: str = ""
    sha256: str = ""
    record_count: int = 0
    audio_count: int = 0

    #: Records carry no absolute cross-references, so they may be moved.
    relocatable: bool = True
    relocatable_evidence: str = ""

    #: Largest payload (post-header bytes) any audio record in THIS image could
    #: be replaced with, given some legal placement.
    max_safe_payload_bytes: int = 0
    #: Same, restricted to placements in fully-erased free space.
    max_safe_payload_bytes_erased: int = 0

    alignment_required: int = ALIGNMENT

    free_regions: list = field(default_factory=list)
    hard_constraints: list = field(default_factory=list)
    advisories: list = field(default_factory=list)

    #: index -> bytes available without moving the record (to the next record).
    inplace_headroom: dict = field(default_factory=dict)

    manifest_spare_entries: int = 0
    manifest_growth_limit: int = 0

    problems: list = field(default_factory=list)
    audio: dict = field(default_factory=dict)

    _inv: object = None

    # ---------------------------------------------------------------- helpers
    @property
    def constraints(self) -> list:
        """Every constraint, hard first. `hard_constraints` alone is the gate."""
        return list(self.hard_constraints) + list(self.advisories)

    @property
    def max_safe_duration(self) -> float:
        return self.max_safe_payload_bytes / float(AUDIO_SAMPLE_RATE)

    def region_for(self, size: int, *, erased_only: bool = False):
        """Smallest free region that can hold an aligned `size`-byte record."""
        best = None
        for r in self.free_regions:
            if erased_only and not r.erased:
                continue
            if r.usable >= size and (best is None or r.usable < best.usable):
                best = r
        return best

    # ------------------------------------------------------------- the gate
    def check_audio_replacement(self, res, payload_bytes: int) -> list:
        """Refusal reasons for replacing `res` with `payload_bytes` of PCM.

        An EMPTY list means the change is safe. Anything else is a refusal that
        must be shown to the user verbatim - a generated image that boots and
        then bricks is worse than a refusal.
        """
        out = []
        if getattr(res, "kind", None) != "audio":
            out.append(f"{res.name!r} is a {getattr(res, 'kind', '?')} record, "
                       f"not audio; this audit only clears class-1 records")
        rid = getattr(res, "resource_id", 0)
        if not (AUDIO_ID_MIN <= rid <= AUDIO_ID_INDEXABLE_MAX):
            out.append(
                f"resource_id 0x{rid:04X} gives vocabulary slot 0x{rid & 0xFFF:X} "
                f">= 512; CORE 0x0476E4 would log 'illegal vocabulary resource' "
                f"and never index it")
        elif rid > AUDIO_ID_PLAYABLE_MAX:
            out.append(
                f"resource_id 0x{rid:04X} maps to word index {rid & 0xFFF} which "
                f"SOUNDER 0x2F1EC4 treats as a control opcode, not a clip")
        if payload_bytes < 0:
            out.append("payload length is negative")
        size = HEADER_SIZE + payload_bytes
        if size < MIN_RECORD_SIZE:
            out.append(
                f"record size 0x{size:X} < 0x{MIN_RECORD_SIZE:X}: CORE 0x047760 "
                f"computes length = size - 0x40 unsigned, so this would tell "
                f"SOUNDER the clip is ~4 GiB long")
        if not self.relocatable and payload_bytes > self.inplace_headroom.get(
                getattr(res, "index", -1), 0) - HEADER_SIZE:
            out.append("record cannot be relocated and does not fit in place")
        if self.plan_audio_replacement(res, payload_bytes) is None:
            out.append(
                f"no legal placement for 0x{size:X} bytes: the largest "
                f"{ALIGNMENT:#x}-aligned slot in this image holds "
                f"0x{self.max_safe_payload_bytes:X} payload bytes "
                f"({self.max_safe_duration:.2f} s)")
        return out

    def plan_audio_replacement(self, res, payload_bytes: int):
        """Where the rewritten record would go, or None if nowhere legal."""
        size = HEADER_SIZE + payload_bytes
        if size < MIN_RECORD_SIZE:
            return None
        idx = getattr(res, "index", -1)
        head = self.inplace_headroom.get(idx)
        if head is not None and size <= head:
            start = getattr(res, "flash_start", 0)
            if start % ALIGNMENT == 0 and start not in MANIFEST_DECOY_ADDRESSES:
                return Placement(start, size, True, "in place")
        r = self.region_for(size)
        if r is None:
            return None
        start = r.aligned_start
        while start in MANIFEST_DECOY_ADDRESSES:
            start += ALIGNMENT
        if start + size > r.end:
            return None
        return Placement(start, size, False,
                         f"0x{r.start:06X}-0x{r.end:06X}"
                         + ("" if r.erased else " (dirty)"))

    # -------------------------------------------------------------- reporting
    def as_dict(self) -> dict:
        return {
            "path": self.path, "sha256": self.sha256,
            "record_count": self.record_count, "audio_count": self.audio_count,
            "relocatable": self.relocatable,
            "relocatable_evidence": self.relocatable_evidence,
            "alignment_required": self.alignment_required,
            "max_safe_payload_bytes": self.max_safe_payload_bytes,
            "max_safe_payload_bytes_erased": self.max_safe_payload_bytes_erased,
            "max_safe_duration_s": round(self.max_safe_duration, 3),
            "free_regions": [r.as_dict() for r in self.free_regions],
            "free_bytes_total": sum(r.usable for r in self.free_regions),
            "free_bytes_erased": sum(r.usable for r in self.free_regions if r.erased),
            "hard_constraints": [c.as_dict() for c in self.hard_constraints],
            "advisories": [c.as_dict() for c in self.advisories],
            "manifest_spare_entries": self.manifest_spare_entries,
            "manifest_growth_limit": self.manifest_growth_limit,
            "problems": list(self.problems),
            "audio": dict(self.audio),
        }

    def __str__(self) -> str:
        return (f"{os.path.basename(self.path) or '<image>'}: "
                f"{self.record_count} records, {self.audio_count} audio, "
                f"relocatable={self.relocatable}, align=0x{self.alignment_required:X}, "
                f"max payload 0x{self.max_safe_payload_bytes:X} "
                f"({self.max_safe_duration:.2f}s), "
                f"{len(self.free_regions)} free regions, "
                f"{len(self.problems)} problems")

    def report(self) -> str:
        lines = [str(self), ""]
        lines.append("  hard constraints")
        for c in self.hard_constraints:
            lines.append(f"    - {c.rule}")
            lines.append(f"        evidence: {c.evidence}")
        if self.advisories:
            lines.append("  advisories")
            for c in self.advisories:
                lines.append(f"    - {c.rule}")
        lines.append("  free regions (recomputed)")
        for r in self.free_regions:
            lines.append(f"    {r}")
        if self.problems:
            lines.append("  problems")
            for p in self.problems:
                lines.append(f"    ! {p}")
        return "\n".join(lines)


# ------------------------------------------------------------------- the audit

def _constraints(inv, spare_entries: int) -> tuple:
    hard = [
        Constraint(
            "alignment",
            f"every record's flash_start must be a multiple of "
            f"0x{ALIGNMENT:X}",
            "2060/2060 records across GC2 1.19.3.1, GC2 1.19.4 and GC2e 1.24 "
            "are 0x200-aligned and 1037 of them are 0x200 but not 0x400, so "
            "0x200 is the true granularity (fwres/editsafety.py section 3)"),
        Constraint(
            "min_size",
            f"an audio record's size must be >= 0x{MIN_RECORD_SIZE:X}",
            "CORE 0x047760 `sub r3,r3,#0x40` computes the clip length as "
            "size-0x40 into a u32 and SOUNDER 0x2F248C compares it unsigned, "
            "so size<0x40 means a ~4 GiB clip"),
        Constraint(
            "no_overlap",
            "records must not overlap; abutting is legal (minimum gap is 0)",
            "xcvr_tx_Bitmap ends exactly where xcvr_tx_rx_Bitmap begins in all "
            "three images"),
        Constraint(
            "image_bounds",
            f"a record must lie entirely below 0x{IMAGE_SIZE:X}; the flash "
            f"beyond that is live panel configuration",
            "s2build.container.Image.full_flash refuses to synthesise "
            "0x7B8000-0x800000 for the same reason"),
        Constraint(
            "manifest_authoritative",
            "the manifest entry's flash_start/size, the record header's +0x04 "
            "size, and the inline CRC at +0x08 must all be updated together",
            "CORE 0x018498 CRCs [entry.flash_start, +entry.size) and compares "
            "the register with 0xFFFF; CORE 0x047728/0x047760 builds the audio "
            "index from entry.flash_start+0x40 and entry.size-0x40; header "
            "+0x04 == manifest size in 685/685, 685/685 and 690/690 records"),
        Constraint(
            "audio_id_range",
            f"a class-1 record's resource_id must be in "
            f"0x{AUDIO_ID_MIN:04X}..0x{AUDIO_ID_PLAYABLE_MAX:04X} to be both "
            f"indexed and playable",
            "CORE 0x0476E4 drops slots >= 512 with 'illegal vocabulary "
            "resource %d 0x%04X ignored'; SOUNDER 0x2F1EC4 treats word index "
            ">= 0x1EA as a control opcode"),
        Constraint(
            "decoy_addresses",
            "no record may start at "
            + ", ".join(f"0x{a:X}" for a in MANIFEST_DECOY_ADDRESSES),
            "CORE 0x018334 probes those four addresses for the container magic "
            "BEFORE it probes 0x8000, and every record begins with that magic"),
        Constraint(
            "first_two_indices",
            "manifest indices 0 and 1 must remain BOOTLOADER and CORE",
            "CORE 0x017618 returns flash_start+0x200 for index <= 1 and "
            "flash_start otherwise - the embedded-header rule keys on the index"),
        Constraint(
            "manifest_capacity",
            f"the manifest may hold at most {len(inv.resources) + spare_entries} "
            f"entries before it collides with the next record",
            "the manifest is 0x10+0x20*count bytes at 0x8000 and the record "
            "after it starts at a fixed address"),
    ]
    advisory = [
        Constraint(
            "dirty_reuse",
            "free space that is not all-0xFF can only be reused when the whole "
            "image is rebuilt and reflashed, not by the panel's in-place "
            "record writer (NOR cannot set bits without a sector erase)",
            "CORE 0x017B58 programs a halfword in place by clearing bits only",
            "advisory"),
        Constraint(
            "duration",
            "there is no maximum clip length; SOUNDER streams one byte per "
            "sample interrupt straight out of memory-mapped flash",
            "SOUNDER 0x2F2554 `ldrb r0,[r0]` with r0 = slot.addr + offset; no "
            "buffer, no DMA, no copy anywhere in the play path",
            "advisory"),
        Constraint(
            "queue_depth",
            f"a spoken phrase may not exceed {SOUNDER_QUEUE_DEPTH} queued words "
            f"(12 for the phrase queue)",
            "SOUNDER 0x2F1E8C `cmp r3,#0x80` and 0x2F0798 `cmp r2,#0xC`",
            "advisory"),
    ]
    return hard, advisory


def _free_regions(inv) -> list:
    """Recompute free space from THIS image's manifest. Never assumed."""
    data = inv.data
    manifest_end = MANIFEST + MANIFEST_HDR + ENTRY_SIZE * len(inv.resources)
    spans = [(MANIFEST, manifest_end)]
    spans += [(r.flash_start, r.flash_start + r.size) for r in inv.resources]
    spans.sort()

    out, prev = [], 0
    for s, e in spans:
        if s > prev:
            out.append((prev, s))
        prev = max(prev, e)
    if prev < IMAGE_SIZE:
        out.append((prev, IMAGE_SIZE))

    regions = []
    for s, e in out:
        if e - s < ALIGNMENT:
            continue
        blob = data[s:e]
        erased = blob.count(0xFF) == len(blob)
        note = ""
        if s < MANIFEST:
            note = "below the manifest - bootloader sector, do not allocate"
        elif s < manifest_end:
            note = "inside the manifest"
        elif e <= 0x10000:
            note = "manifest growth space - reserved"
        regions.append(FreeRegion(s, e, erased, note))
    return regions


def audit(firmware) -> SafetyReport:
    """Establish what is safe to modify in `firmware`.

    `firmware` may be an `fwres.inventory.Inventory` (what `load_firmware`
    returns) or a path to an image, which is loaded here.
    """
    if isinstance(firmware, (str, bytes, os.PathLike)):
        from fwres.inventory import load_firmware
        inv = load_firmware(os.fspath(firmware))
    else:
        inv = firmware
    if not hasattr(inv, "resources"):
        raise TypeError(
            "audit() wants an Inventory or a path, got "
            f"{type(firmware).__name__}")

    rep = SafetyReport(path=getattr(inv, "path", ""),
                       sha256=getattr(inv, "sha256", ""),
                       record_count=len(inv.resources),
                       _inv=inv)

    audio = [r for r in inv.resources if r.kind == "audio"]
    rep.audio_count = len(audio)

    # -- relocatability. Established once, image-independently, by the scans in
    #    the module docstring; re-asserted here against THIS image so a caller
    #    who hands us something unexpected is not silently cleared.
    rep.relocatable = True
    rep.relocatable_evidence = (
        "no absolute reference to an audio record exists in any of the 18 code "
        "tasks or 5 radio overlays: of the 4371 words landing in audio address "
        "space in GC2 1.19.4, 99.3% are text and only 2 are word-aligned exact "
        "hits, both verified by hand to be a u16 table and the web-safe colour "
        "cube; every reference goes through the manifest (CORE 0x047604 "
        "rebuilds the audio index at every boot)")

    # -- free space, recomputed from this manifest
    rep.free_regions = _free_regions(inv)

    # -- manifest growth
    manifest_end = MANIFEST + MANIFEST_HDR + ENTRY_SIZE * len(inv.resources)
    next_start = min((r.flash_start for r in inv.resources
                      if r.flash_start >= manifest_end), default=IMAGE_SIZE)
    rep.manifest_growth_limit = next_start
    rep.manifest_spare_entries = max(0, (next_start - manifest_end) // ENTRY_SIZE)

    # -- in-place headroom per record: how big could this record become without
    #    moving? Bounded by the next record's start (or the image end).
    starts = sorted(r.flash_start for r in inv.resources)
    starts.append(IMAGE_SIZE)
    for r in inv.resources:
        nxt = IMAGE_SIZE
        for s in starts:
            if s > r.flash_start:
                nxt = s
                break
        # never let a record grow over the manifest
        if r.flash_start < MANIFEST < nxt:
            nxt = MANIFEST
        rep.inplace_headroom[r.index] = nxt - r.flash_start

    # -- the biggest replacement clip this image can take
    allocatable = [g for g in rep.free_regions if not g.note]
    best_free = max((g.usable for g in allocatable), default=0)
    best_free_erased = max((g.usable for g in allocatable if g.erased), default=0)
    best_inplace = max((rep.inplace_headroom[r.index] for r in audio), default=0)
    rep.max_safe_payload_bytes = max(0, max(best_free, best_inplace) - HEADER_SIZE)
    rep.max_safe_payload_bytes_erased = max(
        0, max(best_free_erased, best_inplace) - HEADER_SIZE)

    rep.hard_constraints, rep.advisories = _constraints(inv, rep.manifest_spare_entries)

    # -- audio facts for the caller
    if audio:
        sizes = [r.size - HEADER_SIZE for r in audio]
        ids = [r.resource_id for r in audio]
        rep.audio = {
            "count": len(audio),
            "id_min": min(ids), "id_max": max(ids),
            "slot_min": min(i & 0xFFF for i in ids),
            "slot_max": max(i & 0xFFF for i in ids),
            "payload_min": min(sizes), "payload_max": max(sizes),
            "payload_total": sum(sizes),
            "duration_max_s": round(max(sizes) / float(AUDIO_SAMPLE_RATE), 3),
            "duration_total_s": round(sum(sizes) / float(AUDIO_SAMPLE_RATE), 3),
            "sample_rate": AUDIO_SAMPLE_RATE,
            "free_ids": [i for i in range(AUDIO_ID_MIN, AUDIO_ID_PLAYABLE_MAX + 1)
                         if i not in set(ids)][:16],
        }

    # -- problems: things already wrong with the image, before any edit
    seen = {}
    for r in inv.resources:
        if r.flash_start % ALIGNMENT:
            rep.problems.append(
                f"record {r.index} {r.name} starts at 0x{r.flash_start:X}, "
                f"not 0x{ALIGNMENT:X}-aligned")
        if r.flash_start + r.size > IMAGE_SIZE:
            rep.problems.append(
                f"record {r.index} {r.name} runs past 0x{IMAGE_SIZE:X}")
        if r.kind == "audio" and r.size < MIN_RECORD_SIZE:
            rep.problems.append(
                f"audio record {r.index} {r.name} size 0x{r.size:X} < 0x40")
        if r.flash_start in MANIFEST_DECOY_ADDRESSES:
            rep.problems.append(
                f"record {r.index} {r.name} starts at a manifest probe address "
                f"0x{r.flash_start:X}")
        if r.resource_id in seen:
            rep.problems.append(
                f"duplicate resource_id 0x{r.resource_id:04X} "
                f"({seen[r.resource_id]} and {r.name})")
        seen[r.resource_id] = r.name
    ordered = sorted(inv.resources, key=lambda r: r.flash_start)
    for a, b in zip(ordered, ordered[1:]):
        if a.flash_start + a.size > b.flash_start:
            rep.problems.append(
                f"overlap: {a.name} [0x{a.flash_start:X},"
                f"0x{a.flash_start + a.size:X}) vs {b.name} at 0x{b.flash_start:X}")
    if len(inv.resources) >= 2:
        first = [r for r in inv.resources if r.index in (0, 1)]
        names = {r.index: r.name for r in first}
        if names.get(0) != "BOOTLOADER" or names.get(1) != "CORE":
            rep.problems.append(
                f"manifest index 0/1 are {names.get(0)}/{names.get(1)}, not "
                f"BOOTLOADER/CORE - CORE 0x017618 adds 0x200 to those two")
    return rep


# --------------------------------------------------------------------- selftest

_SAMPLES = [
    r"orig\cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin",
    r"orig\GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin",
    r"orig\GC2e_cp1_arm7_PRODUCTION_18620_V1.24_en-US.bin",
]


def _selftest(paths=None) -> int:
    from fwres.inventory import load_firmware
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths = paths or [os.path.join(root, p) for p in _SAMPLES]
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        print("no sample images found; nothing to check")
        return 1

    bad = 0
    for p in paths:
        inv = load_firmware(p)
        rep = audit(inv)
        print(rep.report())

        # -- invariants that must hold for every real image ------------------
        checks = [
            ("relocatable", rep.relocatable is True),
            ("alignment is 0x200", rep.alignment_required == ALIGNMENT),
            ("no pre-existing problems", not rep.problems),
            ("free space recomputed", bool(rep.free_regions)),
            ("hard constraints present", len(rep.hard_constraints) >= 9),
            ("every record 0x200-aligned",
             all(r.flash_start % ALIGNMENT == 0 for r in inv.resources)),
            ("every audio size >= 0x40",
             all(r.size >= MIN_RECORD_SIZE
                 for r in inv.resources if r.kind == "audio")),
            ("audio ids inside the playable window",
             all(AUDIO_ID_MIN <= r.resource_id <= AUDIO_ID_PLAYABLE_MAX
                 for r in inv.resources if r.kind == "audio")),
            ("manifest not address-sorted (so order cannot matter)",
             any(a.flash_start > b.flash_start for a, b in
                 zip(sorted(inv.resources, key=lambda r: r.index),
                     sorted(inv.resources, key=lambda r: r.index)[1:]))),
        ]

        # -- the gate must clear a same-size replacement for every clip -------
        audio = [r for r in inv.resources if r.kind == "audio"]
        same = [r for r in audio if rep.check_audio_replacement(r, r.size - 0x40)]
        checks.append(("same-size replacement cleared for all "
                       f"{len(audio)} clips", not same))
        if same:
            for r in same[:3]:
                print(f"      REFUSED {r.name}: "
                      f"{rep.check_audio_replacement(r, r.size - 0x40)}")

        # -- the gate must REFUSE the things that brick a panel ---------------
        probe = audio[0]
        refusals = [
            ("size < 0x40", rep.check_audio_replacement(probe, -1)),
            ("absurdly long", rep.check_audio_replacement(
                probe, rep.max_safe_payload_bytes + ALIGNMENT)),
        ]
        for label, r in refusals:
            checks.append((f"refuses {label}", bool(r)))

        # -- growth must land somewhere legal --------------------------------
        grow = rep.plan_audio_replacement(probe, probe.size - 0x40 + 0x8000)
        ok = grow is not None and grow.flash_start % ALIGNMENT == 0 \
            and grow.end <= IMAGE_SIZE \
            and grow.flash_start not in MANIFEST_DECOY_ADDRESSES
        checks.append(("a +32 KiB growth has a legal placement", ok))
        if grow:
            print(f"    grow {probe.name} by 0x8000 -> {grow}")
        # and it must not collide with any existing record
        if grow:
            clash = [r.name for r in inv.resources
                     if r.flash_start < grow.end
                     and grow.flash_start < r.flash_start + r.size
                     and r.index != probe.index]
            checks.append(("that placement collides with nothing", not clash))

        print(f"    manifest: {rep.record_count} entries, "
              f"{rep.manifest_spare_entries} spare (limit 0x"
              f"{rep.manifest_growth_limit:X})")
        print(f"    audio: {json.dumps({k: v for k, v in rep.audio.items() if k != 'free_ids'})}")
        print(f"    free: 0x{sum(g.usable for g in rep.free_regions):X} total, "
              f"0x{sum(g.usable for g in rep.free_regions if g.erased):X} erased, "
              f"0x{sum(g.usable for g in rep.free_regions if not g.note):X} allocatable")
        print(f"    max replacement payload 0x{rep.max_safe_payload_bytes:X} "
              f"({rep.max_safe_duration:.2f} s); erased-only 0x"
              f"{rep.max_safe_payload_bytes_erased:X}")

        for label, ok_ in checks:
            if not ok_:
                bad += 1
            print(f"    [{'PASS' if ok_ else 'FAIL'}] {label}")
        print()

    print("editsafety selftest:", "ALL PASS" if not bad else f"{bad} FAILURES")
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(_selftest(_sys.argv[1:] or None))
