"""fwres.rebuild - pending-modification model and firmware image regenerator.

The explorer READS a GC2/GC2e image. This module is the WRITE half: the user
queues modifications (`PatchSet`), presses Generate Binary, and gets back a new
0x7B8000-byte image with every pending change applied and every integrity field
re-solved -- or a refusal that says exactly why nothing was produced.

Correctness beats features here. A generated image that boots and then bricks
is far worse than a refusal, so `rebuild()` verifies its own output and raises
`RebuildRefused` rather than hand back anything it cannot prove is consistent.

--------------------------------------------------------------------------------
FORMAT FACTS THIS MODULE RELIES ON  (all re-confirmed against
orig/GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin, 685 records)
--------------------------------------------------------------------------------
Manifest @0x8000: u32 magic 0x3377CC55, u32 size (0x10 + 0x20*count), u16 crc16,
u16 flags, u16 count, u16 rsvd; then `count` 0x20-byte entries
{u16 resource_id, u16 build_version, u32 flash_start, u32 size, u16 crc16,
 u16 flags, char name[16]}.

Record header (0x40 bytes, at +0x00 for every record except BOOTLOADER/CORE
where it sits at +0x200 inside the image):
    +0x00 u32 magic 0x3377CC55
    +0x04 u32 size            total record size, header included
    +0x08 u16 crc16           solved so CRC-16/X-25 over the whole record is 0
    +0x0A u16 flags           bit15 = payload is zlib; bit0 = "valid"
    +0x0C u16 build_version
    +0x0E u16 resource_id
    +0x10 char name[0x2C]
    +0x3C u32 uncompressed_size   (0 when the payload is stored raw)
    +0x40 payload

Verified invariants used as the rebuild contract (analysis/rb_probe2.py):
  * manifest entry crc16 == record header (+0x08 & 0xFFFF) for all 685/685.
  * manifest entry size  == record header +0x04 for all 685/685, including the
    two records whose header is embedded at +0x200.
  * class 0x1 (audio): header flags 0x0001 for all 328/328, +0x3C == 0 for all
    328/328 -- audio is never compressed, so a raw replacement keeps bit15 clear.
  * class 0x2/0x3 (bitmap/font): flags 0x8000, +0x3C non-zero (zlib).
  * every manifest entry has flags bit0 set (680 are 0xFFFF, 5 are 0x0001).
  * every record starts on at least a 0x200 boundary (347 land on exactly 0x200,
    the rest on coarser powers of two), and all 683 interior gaps between
    records are entirely 0xFF -- erased flash, never padding bytes.

--------------------------------------------------------------------------------
THE TAIL DECISION  (requirement 2, second bullet)
--------------------------------------------------------------------------------
When a replacement is SHORTER than the record it replaces, the bytes between the
new end and the old end are stale. This module ERASES them to 0xFF
(`tail_policy="erase"`, the default). The panel provably ignores them:

  * the manifest entry `size` and the header `+0x04` both shrink, and the record
    CRC is computed over exactly `size` bytes (residue 0 over
    [flash_start, flash_start+size) -- confirmed for all 685 records);
  * the UI task's loader (GC2 1.19.4 @0x36C6D8) passes `[record+0x04]` as srcLen
    and `[record+0x3C]` as destLen, so nothing downstream can see past `size`;
  * the audio path streams the payload from +0x40 for `size-0x40` bytes.

and 0xFF is the format's own filler: every one of the 683 interior gaps in the
stock image is all-0xFF, because that is what a NOR erase leaves. Leaving stale
speech there would create the only non-erased slack in the whole image, would
make `Image.free_gaps()` stop reporting that span as free, and would not survive
a real flash cycle anyway (the panel's updater erases a sector before
programming it). `tail_policy="keep"` is offered for anyone who wants the
minimal-diff behaviour instead; it is recorded in the report either way.

The same reasoning applies to the space a RELOCATED record vacates: it is erased
to 0xFF so no orphaned 0x3377CC55 header is left behind for a scanner to find.

--------------------------------------------------------------------------------
WHAT IS REFUSED, AND WHY
--------------------------------------------------------------------------------
  * class 0x0 (code tasks) and class 0x7 (radio-modem overlays). These are
    executable images full of absolute B/BL targets and literal-pool addresses;
    resizing or relocating one silently breaks every absolute branch. Their
    headers also carry a task control block with flash_start/flash_end fields
    that would have to be rewritten in lockstep.
  * 0x6FFE (transceiver firmware) - executable on the Z-Wave chip.
  * 0x6FFF (BUILD_INFO) - its payload starts at +0x10, not +0x40, and it is the
    cross-check table that describes every other record.
  * BOOTLOADER and CORE (header embedded at +0x200) - same as class 0x0.
  * an empty replacement (`fwres.audio.decode` rejects a zero-sample clip and
    the sounder has no defined behaviour for one).
  * anything that does not fit in place and cannot be relocated into an erased
    gap; the refusal names the largest gap that was available.
  * two pending patches on the same record.

--------------------------------------------------------------------------------
GUI CONTRACT
--------------------------------------------------------------------------------
    ps = PatchSet()
    ps.add(ReplacePayload(res.index, wav_pcm_bytes, "user clip: doorbell.wav"))
    for line in ps.describe():
        ...                                   # show the pending list
    data, report = rebuild(inv, ps)           # raises RebuildRefused on failure
    print(report.text())
    open(out, "wb").write(data)

`plan(inv, ps)` does exactly the same work but returns the report instead of
raising, so the button can be greyed out with the reason attached.
"""

from __future__ import annotations

# --------------------------------------------------------------------------
# sys.path guard, mirroring fwres/types.py: `python fwres/rebuild.py` puts
# fwres/ itself on sys.path, where types.py shadows the stdlib `types` module.
# --------------------------------------------------------------------------
import sys as _sys

_here = __file__.replace("\\", "/").rsplit("/", 1)[0]
if _sys.path and _sys.path[0].replace("\\", "/").rstrip("/") == _here:
    _sys.path[0] = _here.rsplit("/", 1)[0] or "."
    _sys.modules.pop("types", None)

import os
import struct
import zlib
from dataclasses import dataclass, field

from fwres.types import (MAGIC, HEADER_SIZE, crc16_x25, kind_for_id, class_label)

__all__ = [
    "IMAGE_SIZE", "MANIFEST", "MANIFEST_HDR", "ENTRY_SIZE",
    "RELOC_ALIGN", "MIN_RELOC_START",
    "Patch", "ReplacePayload", "PatchSet", "PatchConflict",
    "RebuildRefused", "Change", "RebuildReport",
    "rebuild", "plan", "preview_placement", "verify_image", "free_gaps_of",
]

# ------------------------------------------------------------------ constants

IMAGE_SIZE = 0x7B8000
MANIFEST = 0x8000
MANIFEST_HDR = 0x10
ENTRY_SIZE = 0x20
NAME_FIELD = 0x10
USIZE_OFFSET = 0x3C
FLAG_VALID = 0x0001
FLAG_ZLIB = 0x8000
BUILD_INFO_ID = 0x6FFF
XCVR_FW_ID = 0x6FFE

#: Every record in the stock image starts on at least a 0x200 boundary, so a
#: relocated one does too. Erased-flash programming granularity on this part is
#: also comfortably under this, so an aligned record never shares a page with a
#: neighbour's tail.
RELOC_ALIGN = 0x200

#: Nothing is ever relocated below this. 0x0-0x7DE4 is BOOTLOADER, 0x8000-0xD5B0
#: is the manifest, and 0xD5B0-0x10000 is the slack the manifest would grow into
#: if a record were ever added. CORE starts at 0x10000.
MIN_RELOC_START = 0x10000

#: Resource classes that must never be resized or moved.
REFUSED_CLASSES = {0x0: "code task", 0x7: "radio-modem overlay"}
REFUSED_IDS = {
    XCVR_FW_ID: "transceiver firmware (executes on the Z-Wave chip)",
    BUILD_INFO_ID: "BUILD_INFO (payload starts at +0x10, and it describes every "
                   "other record)",
}

#: Largest stock audio clip is 25570 samples / 3.20 s. Anything far past that is
#: worth a warning even though it may still be legal.
AUDIO_WARN_BYTES = 8 * 8000


# --------------------------------------------------------------- small helpers

def _u16(d, o: int) -> int:
    return struct.unpack_from("<H", d, o)[0]


def _u32(d, o: int) -> int:
    return struct.unpack_from("<I", d, o)[0]


def _cstr(d, o: int, limit: int) -> str:
    end = bytes(d).find(b"\x00", o, o + limit)
    if end < 0:
        end = o + limit
    return bytes(d[o:end]).decode("latin1", "replace")


def _solve_crc16(blob: bytearray, field_offset: int, crc=crc16_x25) -> int:
    """Pick the u16 at `field_offset` so `crc(blob)` == 0. Returns the value.

    Same GF(2) elimination as `s2build.container.solve_crc_field` -- and proven
    to return the identical value for real records by `_selftest()` below. The
    only difference is that this one takes the CRC function, so it can use the
    table-driven `fwres.types.crc16_x25` instead of the bit-at-a-time version.
    That is not cosmetic: a rebuild solves one CRC per touched record plus the
    manifest and then verifies all 685 records, which is ~8 MB of CRC. With the
    bit-at-a-time routine that is well over a minute; table-driven it is under a
    second. `s2build.container.crc16_x25` and `fwres.types.crc16_x25` are the
    same CRC-16/X-25 (check value 0x906E over "123456789"), asserted in
    `_selftest()`.
    """
    blob[field_offset:field_offset + 2] = b"\0\0"
    base = crc(bytes(blob))

    effects = []
    for bit in range(16):
        probe = bytearray(blob)
        probe[field_offset:field_offset + 2] = (1 << bit).to_bytes(2, "little")
        effects.append(crc(bytes(probe)) ^ base)

    basis_val = [0] * 16
    basis_mask = [0] * 16
    for column, effect in enumerate(effects):
        val, mask = effect, 1 << column
        for pivot in range(15, -1, -1):
            if not (val >> pivot) & 1:
                continue
            if basis_val[pivot]:
                val ^= basis_val[pivot]
                mask ^= basis_mask[pivot]
            else:
                basis_val[pivot] = val
                basis_mask[pivot] = mask
                break

    target, solution = base, 0
    for pivot in range(15, -1, -1):
        if not (target >> pivot) & 1:
            continue
        if not basis_val[pivot]:
            raise ValueError("CRC field has no solution")
        target ^= basis_val[pivot]
        solution ^= basis_mask[pivot]
    if target:
        raise ValueError("CRC solver failed to reduce")

    blob[field_offset:field_offset + 2] = solution.to_bytes(2, "little")
    if crc(bytes(blob)) != 0:
        raise ValueError("CRC solver produced non-zero residue")
    return solution


def _header_offset(raw) -> int:
    """0 for a normal record, 0x200 for BOOTLOADER/CORE, -1 if there is no header."""
    for off in (0x00, 0x200):
        if len(raw) >= off + HEADER_SIZE and _u32(raw, off) == MAGIC:
            return off
    return -1


# --------------------------------------------------------------- the patch model

class PatchConflict(ValueError):
    """Raised by PatchSet.add when a record already has a pending change."""


class Patch:
    """Base class for one pending modification.

    Deliberately NOT a dataclass: subclasses are, and if the shared fields lived
    here they would be forced to the front of every subclass's signature, which
    would make the documented `ReplacePayload(index, payload, note)` order
    impossible. Subclasses therefore declare `resource_index` and `note`
    themselves; this class supplies the behaviour and the isinstance() anchor.

    Subclasses exist so bitmap/font/table replacement can arrive later without
    touching `PatchSet` or `rebuild()`. The whole contract a subclass must meet
    is `encode()`: given the record it is replacing, return the bytes that go at
    +0x40 and say how the header should describe them.

    `resource_index` is the MANIFEST INDEX, never the name -- record names are
    not unique (0x110B and 0x110C are both 'chime_ding_don').
    """

    resource_index: int
    note: str = ""

    @property
    def kind(self) -> str:
        return type(self).__name__

    def encode(self, ctx: "RecordContext") -> tuple[bytes, int, bool]:
        """Return (stored_payload, uncompressed_size, zlib_flag).

        `uncompressed_size` goes to header +0x3C and must be 0 when `zlib_flag`
        is False. Raise ValueError to refuse.
        """
        raise NotImplementedError

    def summary(self) -> str:
        return f"{self.kind} on record {self.resource_index}"


@dataclass(frozen=True)
class ReplacePayload(Patch):
    """Replace a record's payload (everything from +0x40 to the end).

    `encoding`:
      "raw"  - store `new_payload` verbatim, header +0x3C = 0, bit15 cleared.
               This is what audio needs: class 0x1 records are uncompressed
               8-bit unsigned linear PCM at 8000 Hz, and all 328 of them have
               +0x3C == 0 and bit15 clear.
      "zlib" - `new_payload` is the DECOMPRESSED content; it is deflated on the
               way in, +0x3C gets its original length and bit15 is set. This is
               the path bitmaps (class 0x2) and bitmap fonts (class 0x3) will
               use; it is implemented and tested now so adding a
               `ReplaceBitmap(Patch)` later is purely an encode() detail.

    `level` is the deflate level, and 6 is deliberate rather than incidental.
    zlib writes the compression level into the FLG byte of the two-byte header,
    so level 6 emits `78 9c` while levels 7-9 emit `78 da`. EVERY stock bitmap
    and font record in all three sample images begins `78 9c`, and
    `fwres.bitmap` keys off that, so a level-9 stream -- though perfectly valid
    zlib that inflates to the right bytes -- is rejected by our own decoder with
    "no usable zlib stream at the start of the payload". Shipping level 9 built
    images whose 187 recoloured bitmaps every one failed to decode. Keep this at
    6 unless you have also taught every reader to accept an arbitrary FLG.
    """

    resource_index: int
    new_payload: bytes
    note: str = ""
    encoding: str = "raw"
    level: int = 6

    def __post_init__(self) -> None:
        if not isinstance(self.new_payload, (bytes, bytearray, memoryview)):
            raise TypeError("new_payload must be bytes-like, got "
                            f"{type(self.new_payload).__name__}")
        if self.encoding not in ("raw", "zlib"):
            raise ValueError(f"encoding must be 'raw' or 'zlib', got {self.encoding!r}")
        object.__setattr__(self, "new_payload", bytes(self.new_payload))

    def encode(self, ctx: "RecordContext") -> tuple[bytes, int, bool]:
        if not self.new_payload:
            raise ValueError(
                "empty replacement: a record with no payload would be 0x40 bytes "
                "of bare header. fwres.audio.decode() rejects a zero-sample clip "
                "and the sounder has no defined behaviour for one, so this is "
                "refused rather than shipped")
        if self.encoding == "raw":
            return self.new_payload, 0, False
        packed = zlib.compress(self.new_payload, self.level)
        return packed, len(self.new_payload), True

    def summary(self) -> str:
        enc = "" if self.encoding == "raw" else f", {self.encoding}"
        n = f" - {self.note}" if self.note else ""
        return (f"replace payload of record {self.resource_index} with "
                f"{len(self.new_payload)} bytes{enc}{n}")


class PatchSet:
    """An ordered set of pending modifications, with full undo.

    At most one patch per record: queueing a second one for the same record is a
    `PatchConflict` unless `replace=True` is passed, which supersedes the first
    (and is itself undoable). `rebuild()` re-checks this, so a PatchSet built by
    hand cannot smuggle two patches for one record past it.
    """

    def __init__(self) -> None:
        self._patches: dict[int, Patch] = {}
        self._undo: list[tuple[str, object]] = []
        self._redo: list[tuple[str, object]] = []

    # -- queries -------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._patches)

    def __iter__(self):
        return iter(self.list())

    def __bool__(self) -> bool:
        return bool(self._patches)

    def __contains__(self, resource_index) -> bool:
        return resource_index in self._patches

    def list(self) -> list[Patch]:
        """Every pending patch, ordered by resource index (deterministic)."""
        return [self._patches[k] for k in sorted(self._patches)]

    def get(self, resource_index: int):
        return self._patches.get(resource_index)

    @property
    def indices(self) -> list[int]:
        return sorted(self._patches)

    # -- mutation ------------------------------------------------------------
    def add(self, patch: Patch, *, replace: bool = False) -> Patch:
        if not isinstance(patch, Patch):
            raise TypeError(f"expected a Patch, got {type(patch).__name__}")
        if not isinstance(patch.resource_index, int) or patch.resource_index < 0:
            raise ValueError(f"resource_index must be >= 0, got "
                             f"{patch.resource_index!r}")
        prior = self._patches.get(patch.resource_index)
        if prior is not None and not replace:
            raise PatchConflict(
                f"record {patch.resource_index} already has a pending change "
                f"({prior.summary()}); remove it first, or add(..., replace=True) "
                f"to supersede it")
        self._patches[patch.resource_index] = patch
        self._undo.append(("add", (patch.resource_index, prior)))
        self._redo.clear()
        return patch

    def remove(self, resource_index) -> Patch:
        """Remove by resource index (or pass the Patch itself)."""
        if isinstance(resource_index, Patch):
            resource_index = resource_index.resource_index
        if resource_index not in self._patches:
            raise KeyError(f"no pending change for record {resource_index}")
        gone = self._patches.pop(resource_index)
        self._undo.append(("remove", (resource_index, gone)))
        self._redo.clear()
        return gone

    def clear(self) -> int:
        n = len(self._patches)
        if n:
            self._undo.append(("clear", dict(self._patches)))
            self._patches.clear()
            self._redo.clear()
        return n

    # -- undo ----------------------------------------------------------------
    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def undo(self) -> bool:
        """Reverse the last add/remove/clear. False when there is nothing to undo."""
        if not self._undo:
            return False
        op, payload = self._undo.pop()
        if op == "add":
            idx, prior = payload
            self._redo.append(("add", (idx, self._patches.get(idx))))
            if prior is None:
                self._patches.pop(idx, None)
            else:
                self._patches[idx] = prior
        elif op == "remove":
            idx, gone = payload
            self._redo.append(("remove", (idx, gone)))
            self._patches[idx] = gone
        else:                                                    # clear
            self._redo.append(("clear", dict(self._patches)))
            self._patches.update(payload)
        return True

    def redo(self) -> bool:
        if not self._redo:
            return False
        op, payload = self._redo.pop()
        if op == "add":
            idx, newer = payload
            self._undo.append(("add", (idx, self._patches.get(idx))))
            if newer is None:
                self._patches.pop(idx, None)
            else:
                self._patches[idx] = newer
        elif op == "remove":
            idx, _gone = payload
            self._undo.append(("remove", (idx, self._patches[idx])))
            self._patches.pop(idx, None)
        else:
            self._undo.append(("clear", dict(self._patches)))
            self._patches.clear()
        return True

    # -- presentation --------------------------------------------------------
    def describe(self, firmware=None) -> list[str]:
        """One human line per pending change, for the GUI's pending list.

        Pass the Inventory (or image bytes) and each line also names the record
        it targets, so the user sees 'doorbell' rather than 'record 137'.
        """
        names = {}
        if firmware is not None:
            try:
                for e in _entries(_image_bytes(firmware)):
                    names[e["index"]] = e["name"]
            except Exception:                                     # noqa: BLE001
                names = {}
        out = []
        for p in self.list():
            who = names.get(p.resource_index)
            label = f"[{p.resource_index}] {who}" if who else f"record {p.resource_index}"
            if isinstance(p, ReplacePayload):
                enc = "" if p.encoding == "raw" else f" ({p.encoding})"
                line = f"{label}: replace payload -> {len(p.new_payload)} bytes{enc}"
            else:
                line = f"{label}: {p.summary()}"
            if p.note:
                line += f"  -- {p.note}"
            out.append(line)
        return out

    def __repr__(self) -> str:
        return f"PatchSet({len(self._patches)} pending, undo={len(self._undo)})"


# ------------------------------------------------------------------- reporting

@dataclass
class Change:
    """What happened to one record."""
    index: int
    resource_id: int
    name: str
    kind: str
    action: str                  # in-place | grown-in-place | relocated
    old_start: int
    new_start: int
    old_size: int
    new_size: int
    old_payload: int
    new_payload: int
    crc16: int
    tail_erased: int = 0
    vacated: int = 0
    note: str = ""

    @property
    def moved(self) -> bool:
        return self.new_start != self.old_start

    def line(self) -> str:
        move = (f"0x{self.old_start:06X} -> 0x{self.new_start:06X}"
                if self.moved else f"0x{self.old_start:06X}")
        extra = ""
        if self.tail_erased:
            extra += f", tail 0x{self.tail_erased:X} erased"
        if self.vacated:
            extra += f", 0x{self.vacated:X} vacated"
        return (f"[{self.index}] {self.name} (id 0x{self.resource_id:04X}, "
                f"{self.kind}) {self.action}: {move}  size 0x{self.old_size:X} -> "
                f"0x{self.new_size:X}  payload {self.old_payload} -> "
                f"{self.new_payload} bytes  crc16 0x{self.crc16:04X}{extra}")


@dataclass
class RebuildReport:
    ok: bool = False
    changes: list = field(default_factory=list)
    checks: list = field(default_factory=list)      # (name, passed, detail)
    refusals: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    ledger: dict = field(default_factory=dict)
    unaccounted: list = field(default_factory=list)
    tail_policy: str = "erase"
    bytes_written: int = 0
    records_touched: int = 0
    records_moved: int = 0
    image_size: int = 0
    sha256: str = ""

    @property
    def failed_checks(self) -> list:
        return [c for c in self.checks if not c[1]]

    def text(self) -> str:
        L = []
        L.append("REBUILD " + ("OK" if self.ok else "REFUSED"))
        if self.refusals:
            L.append("")
            L.append("Refused:")
            L += [f"  - {r}" for r in self.refusals]
        if self.changes:
            L.append("")
            L.append(f"Changes ({self.records_touched} record(s), "
                     f"{self.records_moved} relocated, tail policy "
                     f"{self.tail_policy!r}):")
            L += [f"  {c.line()}" for c in self.changes]
        if self.warnings:
            L.append("")
            L.append("Warnings:")
            L += [f"  ! {w}" for w in self.warnings]
        if self.checks:
            L.append("")
            L.append("Verification:")
            for name, passed, detail in self.checks:
                mark = "PASS" if passed else "FAIL"
                L.append(f"  [{mark}] {name}" + (f"  {detail}" if detail else ""))
        if self.ledger:
            L.append("")
            L.append(f"Ledger: {self.ledger.get('patches', 0)} entries, "
                     f"{self.ledger.get('bytes_written', 0)} bytes written, "
                     f"unaccounted regions: {len(self.unaccounted)}")
        if self.ok:
            L.append("")
            L.append(f"Image: 0x{self.image_size:X} bytes  sha256 {self.sha256[:16]}")
        return "\n".join(L)

    def __str__(self) -> str:
        return self.text()


class RebuildRefused(RuntimeError):
    """rebuild() produced nothing. `.report` explains, `.reasons` is the short list."""

    def __init__(self, report: RebuildReport):
        self.report = report
        self.reasons = list(report.refusals) or [
            f"{n}: {d}" for n, ok, d in report.checks if not ok]
        super().__init__("; ".join(self.reasons) or "rebuild refused")


# ----------------------------------------------------------- image accessors

def _image_bytes(firmware) -> bytes:
    """Accept an Inventory, an s2build Image, raw bytes, or a path."""
    if isinstance(firmware, (bytes, bytearray, memoryview)):
        return bytes(firmware)
    data = getattr(firmware, "data", None)
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(firmware, str) and os.path.exists(firmware):
        with open(firmware, "rb") as fh:
            return fh.read()
    raise TypeError(
        "expected an Inventory, an Image, image bytes or a path to a .bin, got "
        f"{type(firmware).__name__}")


def _entries(data) -> list[dict]:
    """Manifest entries as plain dicts. Independent of fwres.inventory."""
    if len(data) < MANIFEST + MANIFEST_HDR:
        raise ValueError(f"only {len(data)} bytes; too small to hold a manifest")
    if _u32(data, MANIFEST) != MAGIC:
        raise ValueError(f"no container manifest at 0x{MANIFEST:X} "
                         f"(found 0x{_u32(data, MANIFEST):08X})")
    count = _u16(data, MANIFEST + 0x0C)
    out = []
    for i in range(count):
        o = MANIFEST + MANIFEST_HDR + i * ENTRY_SIZE
        if o + ENTRY_SIZE > len(data):
            break
        rid, bver = struct.unpack_from("<HH", data, o)
        start, size = struct.unpack_from("<II", data, o + 4)
        crc, flags = struct.unpack_from("<HH", data, o + 0x0C)
        out.append({"index": i, "offset": o, "resource_id": rid,
                    "build_version": bver, "flash_start": start, "size": size,
                    "crc16": crc, "flags": flags,
                    "name": _cstr(data, o + NAME_FIELD, 16)})
    return out


def free_gaps_of(data, min_size: int = 1, *,
                 extra_occupied=()) -> list[tuple[int, int, bool]]:
    """(start, end, all_0xFF) for every span no record or the manifest claims.

    Recomputed from the manifest every time, never from a hardcoded table: the
    S2 backport project consumes 0x1DB301-0x25B000 and 0x97000-0x99800, so the
    stock free list is wrong for any image but the stock one.
    """
    spans = [(MANIFEST, MANIFEST + _u32(data, MANIFEST + 4))]
    spans += [(e["flash_start"], e["flash_start"] + e["size"]) for e in _entries(data)]
    spans += list(extra_occupied)
    spans = [(s, e) for s, e in spans if e > s]
    spans.sort()
    gaps, prev = [], 0
    for s, e in spans:
        if s > prev:
            gaps.append((prev, s, data[prev:s].count(0xFF) == s - prev))
        prev = max(prev, e)
    if prev < len(data):
        gaps.append((prev, len(data),
                     data[prev:len(data)].count(0xFF) == len(data) - prev))
    return [g for g in gaps if g[1] - g[0] >= min_size]


# -------------------------------------------------------------- record context

@dataclass
class RecordContext:
    """Everything a Patch's encode() may need about the record it is replacing."""
    index: int
    resource_id: int
    build_version: int
    name: str
    kind: str
    class_label: str
    flash_start: int
    size: int
    header: bytes                 # the original 0x40 header bytes
    payload: bytes                # the original stored payload (+0x40 onwards)
    compressed: bool
    uncompressed_size: int
    entry: dict

    @property
    def resource_class(self) -> int:
        return (self.resource_id >> 12) & 0xF if self.resource_id >= 0x1000 else 0


def _context(data, entry: dict) -> RecordContext:
    start, size = entry["flash_start"], entry["size"]
    raw = bytes(data[start:start + size])
    at = _header_offset(raw)
    hdr = raw[:HEADER_SIZE] if at == 0 else b""
    flags = _u16(raw, 0x0A) if at == 0 else 0
    usize = _u32(raw, USIZE_OFFSET) if at == 0 else 0
    return RecordContext(
        index=entry["index"], resource_id=entry["resource_id"],
        build_version=entry["build_version"], name=entry["name"],
        kind=kind_for_id(entry["resource_id"]),
        class_label=class_label(entry["resource_id"]),
        flash_start=start, size=size, header=hdr,
        payload=raw[HEADER_SIZE:] if at == 0 else raw,
        compressed=bool(flags & FLAG_ZLIB),
        uncompressed_size=usize if flags & FLAG_ZLIB else 0,
        entry=entry)


# ------------------------------------------------------------------- safety

def _optional_editsafety():
    """fwres.editsafety if it exists and imports cleanly, else None.

    It is consulted as an ADDITIONAL gate only: anything it refuses is refused,
    but it can never loosen the rules below, and a half-written or broken
    editsafety can never take a rebuild down (every call is guarded). The
    contract this module probes for, in order:

        refuse_reasons(ctx) -> list[str] | str | None
        check_replacement(ctx, new_payload) -> list[str] | str | None
        is_replaceable(ctx) -> bool | (bool, str)
        relocation_allowed(ctx) -> bool | (bool, str)
        RELOC_ALIGN / MIN_RELOC_START  -> int   (only ever made stricter)

    `importlib.import_module`, not `from fwres import editsafety`: the latter
    resolves the attribute already bound on the `fwres` package, so a module
    substituted into `sys.modules['fwres.editsafety']` (which is how the
    self-test proves this gate can only make us stricter, and how a site policy
    could swap in its own) would be silently ignored once the real module had
    been imported once.
    """
    import importlib                                              # noqa: PLC0415
    try:
        return importlib.import_module("fwres.editsafety")
    except Exception:                                             # noqa: BLE001
        return None


def _as_reasons(value) -> list[str]:
    if value is None or value is True:
        return []
    if value is False:
        return ["refused by fwres.editsafety"]
    if isinstance(value, str):
        return [value]
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], bool):
        return [] if value[0] else [str(value[1])]
    try:
        return [str(v) for v in value]
    except TypeError:
        return [str(value)]


def _safety_refusals(ctx: RecordContext, patch: Patch, es) -> list[str]:
    """The built-in rules first, then whatever editsafety adds."""
    bad = []
    cls = ctx.resource_class
    if ctx.resource_id in REFUSED_IDS:
        bad.append(f"[{ctx.index}] {ctx.name}: refusing to modify "
                   f"{REFUSED_IDS[ctx.resource_id]}")
    if cls in REFUSED_CLASSES and ctx.resource_id not in REFUSED_IDS:
        bad.append(
            f"[{ctx.index}] {ctx.name} (id 0x{ctx.resource_id:04X}) is a "
            f"{REFUSED_CLASSES[cls]}: executable records carry absolute B/BL "
            f"targets and literal-pool addresses, plus a task control block with "
            f"its own flash_start/flash_end, so resizing or relocating one would "
            f"break every absolute branch. Refused.")
    if not ctx.header:
        bad.append(
            f"[{ctx.index}] {ctx.name}: container header is embedded at +0x200 "
            f"(BOOTLOADER/CORE layout) or missing entirely; this module only "
            f"rebuilds records whose 0x40-byte header is at +0x00")
    if ctx.size < HEADER_SIZE:
        bad.append(f"[{ctx.index}] {ctx.name}: record is only 0x{ctx.size:X} "
                   f"bytes, smaller than the 0x40 header")

    if es is not None:
        for fname, args in (("refuse_reasons", (ctx,)),
                            ("check_replacement",
                             (ctx, getattr(patch, "new_payload", b""))),
                            ("is_replaceable", (ctx,))):
            fn = getattr(es, fname, None)
            if not callable(fn):
                continue
            try:
                bad += [f"fwres.editsafety.{fname}: {r}"
                        for r in _as_reasons(fn(*args))]
            except Exception as exc:                              # noqa: BLE001
                bad.append(f"fwres.editsafety.{fname} raised "
                           f"{type(exc).__name__}: {exc}")
    return bad


# ------------------------------------------------------------- the allocator

class _Placer:
    """Decides where each rebuilt record goes, and never hands out a byte twice."""

    def __init__(self, data: bytes, align: int, min_start: int):
        self.data = data
        self.align = max(1, align)
        self.min_start = min_start
        # Every record at its CURRENT position stays occupied for the whole
        # rebuild, including one that is being moved. Reusing a record's own
        # vacated space inside the same pass would make the placement order
        # significant and the result harder to audit, for no real gain.
        self.occupied = sorted(
            [(MANIFEST, MANIFEST + _u32(data, MANIFEST + 4))]
            + [(e["flash_start"], e["flash_start"] + e["size"])
               for e in _entries(data) if e["size"] > 0])

    def slack_after(self, start: int, size: int) -> int:
        """Erased bytes between this record's end and the next occupied byte."""
        end = start + size
        limit = len(self.data)
        for s, e in self.occupied:
            if s >= end:
                limit = min(limit, s)
            elif e > end:                  # overlapping span: no slack at all
                return 0
        room = limit - end
        if room <= 0:
            return 0
        blob = self.data[end:end + room]
        ff = 0
        while ff < room and blob[ff] == 0xFF:
            ff += 1
        return ff

    def gaps(self) -> list[tuple[int, int]]:
        """Erased, unclaimed spans at or above `min_start`, as (start, end)."""
        out, prev = [], 0
        for s, e in self.occupied:
            if s > prev:
                out.append((prev, s))
            prev = max(prev, e)
        if prev < len(self.data):
            out.append((prev, len(self.data)))
        usable = []
        for s, e in out:
            s = max(s, self.min_start)
            s = (s + self.align - 1) // self.align * self.align
            if e <= s:
                continue
            span = self.data[s:e]
            if span.count(0xFF) != e - s:
                # Trim to the leading run of erased bytes; anything else in a
                # "free" gap is somebody's data that the manifest forgot about,
                # and we do not write over it.
                ff = 0
                while ff < len(span) and span[ff] == 0xFF:
                    ff += 1
                e = s + ff
                if e <= s:
                    continue
            usable.append((s, e))
        return usable

    def largest_gap(self) -> tuple[int, int]:
        g = self.gaps()
        return max(g, key=lambda x: x[1] - x[0]) if g else (0, 0)

    def allocate(self, size: int) -> int:
        """Best-fit an erased, aligned span of `size` bytes. -1 when none fits."""
        best, best_len = -1, None
        for s, e in self.gaps():
            room = e - s
            if room < size:
                continue
            if best_len is None or room < best_len or (room == best_len and s < best):
                best, best_len = s, room
        if best < 0:
            return -1
        self.claim(best, size)
        return best

    def claim(self, start: int, size: int) -> None:
        if size <= 0:
            return
        self.occupied.append((start, start + size))
        self.occupied.sort()


# --------------------------------------------------------------- verification

def verify_image(data, *, original=None, touched=None) -> list[str]:
    """Every structural problem with `data`, as human-readable strings.

    Empty list == the image is self-consistent. Standalone: usable on any .bin,
    including ones this module did not produce.

    `original` + `touched` are optional. When both are given, every record whose
    manifest index is NOT in `touched` must be byte-identical (payload AND
    manifest entry) to `original`, and any that is not is reported.
    """
    problems: list[str] = []
    data = bytes(data) if not isinstance(data, bytes) else data

    if len(data) != IMAGE_SIZE:
        problems.append(f"image is 0x{len(data):X} bytes, expected 0x{IMAGE_SIZE:X}")
        if len(data) < MANIFEST + MANIFEST_HDR:
            return problems

    if _u32(data, MANIFEST) != MAGIC:
        problems.append(f"manifest magic is 0x{_u32(data, MANIFEST):08X}, "
                        f"expected 0x{MAGIC:08X}")
        return problems

    msize = _u32(data, MANIFEST + 4)
    count = _u16(data, MANIFEST + 0x0C)
    mflags = _u16(data, MANIFEST + 0x0A)
    if msize != MANIFEST_HDR + ENTRY_SIZE * count:
        problems.append(f"manifest size 0x{msize:X} != 0x10 + 0x20*{count}")
    if MANIFEST + msize > len(data):
        problems.append(f"manifest [0x{MANIFEST:X},0x{MANIFEST + msize:X}) runs "
                        f"past the end of the 0x{len(data):X}-byte image")
        return problems
    if crc16_x25(data[MANIFEST:MANIFEST + msize]) != 0:
        problems.append("manifest CRC-16/X-25 residue is not 0")
    if not mflags & FLAG_VALID:
        problems.append("manifest flags bit0 clear - Core treats it as invalid")

    try:
        entries = _entries(data)
    except ValueError as exc:
        problems.append(str(exc))
        return problems
    if len(entries) != count:
        problems.append(f"manifest declares {count} records but only "
                        f"{len(entries)} entries fit inside the image")

    spans = []
    for e in entries:
        i, name = e["index"], e["name"]
        start, size = e["flash_start"], e["size"]
        tag = f"record {i} {name}"
        if not e["flags"] & FLAG_VALID:
            problems.append(f"{tag}: manifest flags bit0 clear")
        if size == 0:
            problems.append(f"{tag}: manifest size is 0")
            continue
        if start >= len(data) or start + size > len(data):
            problems.append(f"{tag}: [0x{start:X},0x{start + size:X}) is outside "
                            f"the 0x{len(data):X}-byte image")
            continue
        raw = data[start:start + size]
        if crc16_x25(raw) != 0:
            problems.append(f"{tag}: CRC-16/X-25 residue is not 0")
        at = _header_offset(raw)
        if at < 0:
            problems.append(f"{tag}: no 0x{MAGIC:08X} header at +0x00 or +0x200")
        else:
            hsize = _u32(raw, at + 4)
            hcrc = _u16(raw, at + 8)
            hbver, hrid = struct.unpack_from("<HH", raw, at + 0x0C)
            if hsize != size:
                problems.append(f"{tag}: header size 0x{hsize:X} != manifest size "
                                f"0x{size:X}")
            if hcrc != e["crc16"]:
                problems.append(f"{tag}: header crc16 0x{hcrc:04X} != manifest "
                                f"crc16 0x{e['crc16']:04X}")
            if hrid != e["resource_id"]:
                problems.append(f"{tag}: header resource_id 0x{hrid:04X} != "
                                f"manifest 0x{e['resource_id']:04X}")
            if hbver != e["build_version"]:
                problems.append(f"{tag}: header build_version {hbver} != manifest "
                                f"{e['build_version']}")
            if at == 0 and e["resource_id"] != BUILD_INFO_ID:
                hname = _cstr(raw, NAME_FIELD, 0x2C)
                if hname and not hname.startswith(name):
                    problems.append(f"{tag}: header name {hname!r} does not start "
                                    f"with manifest name {name!r}")
                flags = _u16(raw, 0x0A)
                usize = _u32(raw, USIZE_OFFSET)
                if flags & FLAG_ZLIB:
                    if usize == 0 and raw[HEADER_SIZE:HEADER_SIZE + 1] == b"\x78":
                        pass                       # String_Table's 2-stream form
                elif usize != 0:
                    problems.append(f"{tag}: +0x3C is {usize} but the zlib bit "
                                    f"is clear")
        spans.append((start, start + size, i, name))

    # BUILD_INFO (id 0x6FFF) mirrors the manifest as {u16 resource_id,
    # u16 build_version} pairs from +0x46, in manifest index order, with a count
    # at +0x10. It carries NO offsets, sizes or CRCs -- which is exactly why a
    # payload replacement does not invalidate it, and why that is worth
    # asserting rather than assuming.
    bi = next((e for e in entries if e["resource_id"] == BUILD_INFO_ID), None)
    if bi and bi["size"] >= 0x46 and bi["flash_start"] + bi["size"] <= len(data):
        raw = data[bi["flash_start"]:bi["flash_start"] + bi["size"]]
        n = _u16(raw, 0x10)
        if n != len(entries):
            problems.append(f"BUILD_INFO count {n} != manifest count "
                            f"{len(entries)}")
        n = min(n, len(entries), (len(raw) - 0x46) // 4)
        for k in range(n):
            rid, ver = struct.unpack_from("<HH", raw, 0x46 + 4 * k)
            e = entries[k]
            if (rid or ver) and (rid != e["resource_id"]
                                 or ver != e["build_version"]):
                problems.append(
                    f"BUILD_INFO[{k}] (0x{rid:04X},{ver}) != manifest "
                    f"(0x{e['resource_id']:04X},{e['build_version']}) {e['name']}")

    spans.append((MANIFEST, MANIFEST + msize, -1, "MANIFEST"))
    spans.sort()
    for (s1, e1, i1, n1), (s2, _e2, i2, n2) in zip(spans, spans[1:]):
        if e1 > s2:
            problems.append(f"overlap: {i1} {n1} [0x{s1:X},0x{e1:X}) vs {i2} {n2} "
                            f"at 0x{s2:X}")

    if original is not None:
        original = bytes(original)
        touched = set(touched or ())
        try:
            olds = {e["index"]: e for e in _entries(original)}
        except ValueError as exc:
            problems.append(f"cannot read the original for comparison: {exc}")
            return problems
        if len(olds) != len(entries):
            problems.append(f"record count changed: {len(olds)} -> {len(entries)}")
        for e in entries:
            i = e["index"]
            if i in touched or i not in olds:
                continue
            o = olds[i]
            for k in ("resource_id", "build_version", "flash_start", "size",
                      "crc16", "flags", "name"):
                if e[k] != o[k]:
                    problems.append(f"untouched record {i} {o['name']}: manifest "
                                    f"{k} changed {o[k]!r} -> {e[k]!r}")
            a = original[o["flash_start"]:o["flash_start"] + o["size"]]
            b = data[e["flash_start"]:e["flash_start"] + e["size"]]
            if a != b:
                problems.append(f"untouched record {i} {o['name']}: "
                                f"{sum(1 for x, y in zip(a, b) if x != y)} bytes "
                                f"differ from the original")
    return problems


# ------------------------------------------------------------------- rebuild

def _run(firmware, patchset, *, tail_policy: str, allow_relocate: bool,
         align: int, min_start: int, strict_ledger: bool):
    from s2build.container import Image                           # noqa: PLC0415
    from s2build.ledger import Ledger, LedgerError                # noqa: PLC0415

    rep = RebuildReport(tail_policy=tail_policy)

    def check(name, ok, detail=""):
        rep.checks.append((name, bool(ok), detail))
        return bool(ok)

    if tail_policy not in ("erase", "keep"):
        rep.refusals.append(f"tail_policy must be 'erase' or 'keep', got "
                            f"{tail_policy!r}")
        return None, rep

    try:
        base = _image_bytes(firmware)
    except (TypeError, OSError) as exc:
        rep.refusals.append(str(exc))
        return None, rep

    pre = verify_image(base)
    if pre:
        rep.refusals.append(
            "the SOURCE image is not self-consistent, so a rebuild of it cannot "
            "be trusted: " + "; ".join(pre[:6])
            + (f" (+{len(pre) - 6} more)" if len(pre) > 6 else ""))
        return None, rep

    if not isinstance(patchset, PatchSet):
        if isinstance(patchset, Patch):
            one, patchset = patchset, PatchSet()
            patchset.add(one)
        elif isinstance(patchset, (list, tuple)):
            seq, patchset = patchset, PatchSet()
            try:
                for p in seq:
                    patchset.add(p)
            except (PatchConflict, TypeError, ValueError) as exc:
                rep.refusals.append(str(exc))
                return None, rep
        else:
            rep.refusals.append(f"expected a PatchSet, got "
                                f"{type(patchset).__name__}")
            return None, rep

    patches = patchset.list()
    if not patches:
        rep.refusals.append("no pending modifications: nothing to generate")
        return None, rep

    entries = {e["index"]: e for e in _entries(base)}
    original_count = _u16(base, MANIFEST + 0x0C)
    es = _optional_editsafety()
    if es is not None:
        try:
            align = max(align, int(getattr(es, "RELOC_ALIGN", align)))
            min_start = max(min_start, int(getattr(es, "MIN_RELOC_START", min_start)))
        except (TypeError, ValueError):
            rep.warnings.append("fwres.editsafety exports a non-integer "
                                "RELOC_ALIGN/MIN_RELOC_START; ignored")

    # ---- phase 1: resolve, gate, encode. Nothing is written yet. -----------
    seen, plans = set(), []
    for p in patches:
        idx = p.resource_index
        if idx in seen:
            rep.refusals.append(f"two pending patches target record {idx}")
            continue
        seen.add(idx)
        if idx not in entries:
            rep.refusals.append(
                f"record {idx} does not exist: the manifest has "
                f"{original_count} entries (0..{original_count - 1})")
            continue
        ctx = _context(base, entries[idx])
        bad = _safety_refusals(ctx, p, es)
        if bad:
            rep.refusals += bad
            continue
        try:
            payload, usize, zbit = p.encode(ctx)
        except Exception as exc:                                  # noqa: BLE001
            rep.refusals.append(f"[{idx}] {ctx.name}: {exc}")
            continue
        if not isinstance(payload, (bytes, bytearray)):
            rep.refusals.append(f"[{idx}] {ctx.name}: {p.kind}.encode() returned "
                                f"{type(payload).__name__}, expected bytes")
            continue
        payload = bytes(payload)
        if zbit and usize <= 0:
            rep.refusals.append(f"[{idx}] {ctx.name}: zlib flag set but "
                                f"uncompressed size is {usize}")
            continue
        if not zbit and usize:
            rep.refusals.append(f"[{idx}] {ctx.name}: uncompressed size {usize} "
                                f"with the zlib flag clear")
            continue
        new_size = HEADER_SIZE + len(payload)
        if new_size > IMAGE_SIZE:
            rep.refusals.append(f"[{idx}] {ctx.name}: 0x{new_size:X} bytes is "
                                f"larger than the whole image")
            continue
        if ctx.kind == "audio":
            if zbit:
                rep.refusals.append(
                    f"[{idx}] {ctx.name}: class 0x1 records are uncompressed "
                    f"8-bit PCM in all 328/328 cases (+0x3C == 0, bit15 clear); "
                    f"a compressed audio payload would not play")
                continue
            if len(payload) > AUDIO_WARN_BYTES:
                rep.warnings.append(
                    f"[{idx}] {ctx.name}: {len(payload)} samples is "
                    f"{len(payload) / 8000.0:.1f} s at 8000 Hz; the longest stock "
                    f"clip is 3.2 s")
        if payload == ctx.payload:
            rep.warnings.append(f"[{idx}] {ctx.name}: the replacement payload is "
                                f"identical to the original")
        plans.append((p, ctx, payload, usize, zbit, new_size))

    if rep.refusals:
        return None, rep

    # ---- phase 2: placement ------------------------------------------------
    placer = _Placer(base, align, min_start)
    placed = []
    for p, ctx, payload, usize, zbit, new_size in plans:
        if new_size <= ctx.size:
            placed.append((p, ctx, payload, usize, zbit, new_size,
                           ctx.flash_start, "in-place"))
            continue
        slack = placer.slack_after(ctx.flash_start, ctx.size)
        if new_size <= ctx.size + slack:
            placer.claim(ctx.flash_start + ctx.size, new_size - ctx.size)
            placed.append((p, ctx, payload, usize, zbit, new_size,
                           ctx.flash_start, "grown-in-place"))
            continue
        blocked = []
        if not allow_relocate:
            blocked.append("relocation is disabled (allow_relocate=False)")
        if es is not None and callable(getattr(es, "relocation_allowed", None)):
            try:
                blocked += [f"fwres.editsafety.relocation_allowed: {r}"
                            for r in _as_reasons(es.relocation_allowed(ctx))]
            except Exception as exc:                              # noqa: BLE001
                blocked.append(f"fwres.editsafety.relocation_allowed raised "
                               f"{type(exc).__name__}: {exc}")
        if blocked:
            rep.refusals.append(
                f"[{ctx.index}] {ctx.name}: needs 0x{new_size:X} bytes but only "
                f"0x{ctx.size + slack:X} are available in place, and it cannot be "
                f"moved: " + "; ".join(blocked))
            continue
        dest = placer.allocate(new_size)
        if dest < 0:
            gs, ge = placer.largest_gap()
            rep.refusals.append(
                f"[{ctx.index}] {ctx.name}: the replacement needs 0x{new_size:X} "
                f"bytes (0x{len(payload):X} payload + 0x40 header) but the record "
                f"only has 0x{ctx.size + slack:X} in place and the largest erased "
                f"gap in this image is 0x{ge - gs:X} bytes at 0x{gs:X}"
                + (f" (short by 0x{new_size - (ge - gs):X})" if ge > gs else "")
                + ". Refusing rather than overwriting somebody else's record.")
            continue
        placed.append((p, ctx, payload, usize, zbit, new_size, dest, "relocated"))

    if rep.refusals:
        return None, rep

    # ---- phase 3: write, through the ledger -------------------------------
    img = Image(base)
    led = Ledger(base)
    led.stage = "fwres.rebuild"
    led.allow(MANIFEST + 0x08, MANIFEST + 0x0A, "manifest CRC field")

    touched = set()
    try:
        _write_all(img, led, placed, rep, touched, tail_policy)
    except LedgerError as exc:
        # Two writes claiming one byte, or a write outside every declared
        # region. Either is a placement bug, and shipping the half-written
        # image would be exactly the silent-plausible-corruption failure the
        # ledger exists to catch.
        rep.refusals.append(f"ledger rejected a write: {exc}")
        return None, rep
    if rep.refusals:
        return None, rep

    # manifest CRC last, over the manifest as it now stands
    msize = _u32(img.data, MANIFEST + 4)
    blob = bytearray(img.data[MANIFEST:MANIFEST + msize])
    mcrc = _solve_crc16(blob, 0x08)
    led.write_half(img, MANIFEST + 0x08, mcrc,
                   "re-solve the manifest CRC so its residue is 0", defect="EDIT",
                   overwrite=True)

    out = img.bytes()
    rep.records_touched = len(touched)
    rep.records_moved = sum(1 for c in rep.changes if c.moved)
    rep.ledger = led.summary()
    rep.bytes_written = rep.ledger.get("bytes_written", 0)

    # ---- phase 4: verify what we actually produced ------------------------
    problems = verify_image(out, original=base, touched=touched)
    check("output length is 0x7B8000", len(out) == IMAGE_SIZE,
          f"0x{len(out):X}")
    check("manifest count unchanged",
          _u16(out, MANIFEST + 0x0C) == original_count,
          f"{original_count} records")
    check("manifest CRC-16/X-25 residue is 0",
          crc16_x25(out[MANIFEST:MANIFEST + msize]) == 0)
    check("every record CRC-16/X-25 residue is 0",
          not [q for q in problems if "CRC-16/X-25 residue" in q])
    check("no record overlaps another or the manifest",
          not [q for q in problems if q.startswith("overlap:")])
    check("every record lies inside the image",
          not [q for q in problems if "outside the" in q])
    check("every manifest entry still has flags bit0 set",
          not [q for q in problems if "flags bit0" in q])
    check("untouched records are byte-identical",
          not [q for q in problems if q.startswith("untouched record")])
    check("header size/crc/id/name agree with the manifest",
          not [q for q in problems if "header " in q])

    other = [q for q in problems if not any(
        k in q for k in ("CRC-16/X-25 residue", "overlap:", "outside the",
                         "flags bit0", "untouched record", "header ",
                         "BUILD_INFO"))]
    check("BUILD_INFO still mirrors the manifest",
          not [q for q in problems if q.startswith("BUILD_INFO")])
    check("no other structural problem", not other, "; ".join(other[:4]))

    for _p, ctx, payload, _u, _z, new_size, dest, _a in placed:
        got = out[dest + HEADER_SIZE:dest + new_size]
        if got != payload:
            check(f"record {ctx.index} payload round-trip", False,
                  f"{len(got)} bytes read back, {len(payload)} written")
            break
    else:
        check("every replaced payload reads back byte-for-byte", True,
              f"{len(placed)} record(s)")

    if strict_ledger:
        rep.unaccounted = led.unaccounted(img)
        check("ledger accounts for every changed byte", not rep.unaccounted,
              "" if not rep.unaccounted
              else f"{len(rep.unaccounted)} unclaimed run(s), first at "
                   f"0x{rep.unaccounted[0][0]:X}")
    else:
        rep.warnings.append("ledger accounting skipped (strict_ledger=False)")

    rep.ok = not rep.failed_checks and not rep.refusals
    if not rep.ok:
        rep.refusals += [f"{n}: {d}" if d else n for n, ok, d in rep.checks if not ok]
        return None, rep

    import hashlib                                                # noqa: PLC0415
    rep.image_size = len(out)
    rep.sha256 = hashlib.sha256(out).hexdigest()
    return out, rep


def _write_all(img, led, placed, rep, touched, tail_policy) -> None:
    """Phase 3: every byte this module changes goes through here, via the ledger."""
    for p, ctx, payload, usize, zbit, new_size, dest, action in placed:
        touched.add(ctx.index)
        flags = _u16(ctx.header, 0x0A)
        flags = (flags | FLAG_ZLIB) if zbit else (flags & ~FLAG_ZLIB)

        rec = bytearray(ctx.header)
        struct.pack_into("<I", rec, 0x04, new_size)
        struct.pack_into("<H", rec, 0x08, 0)
        struct.pack_into("<H", rec, 0x0A, flags & 0xFFFF)
        struct.pack_into("<I", rec, USIZE_OFFSET, usize)
        rec += payload
        crc = _solve_crc16(rec, 0x08)
        if crc16_x25(bytes(rec)) != 0:
            rep.refusals.append(f"[{ctx.index}] {ctx.name}: CRC solver left a "
                                f"non-zero residue")
            return

        why = f"record {ctx.index} {ctx.name}: {p.summary()}"
        led.allow(dest, dest + new_size, why)
        led.write(img, dest, bytes(rec), why, defect="EDIT")

        tail_erased = vacated = 0
        if action == "relocated":
            led.allow(ctx.flash_start, ctx.flash_start + ctx.size,
                      f"record {ctx.index} vacated by relocation")
            led.write(img, ctx.flash_start, b"\xFF" * ctx.size,
                      f"erase the space record {ctx.index} {ctx.name} vacated, so "
                      f"no orphan 0x3377CC55 header is left behind", defect="EDIT")
            vacated = ctx.size
        elif new_size < ctx.size and tail_policy == "erase":
            tail = ctx.size - new_size
            at = ctx.flash_start + new_size
            led.allow(at, at + tail, f"record {ctx.index} shrink tail")
            led.write(img, at, b"\xFF" * tail,
                      f"erase the 0x{tail:X}-byte tail record {ctx.index} "
                      f"{ctx.name} no longer occupies (see module docstring: the "
                      f"panel is size-bounded and 0xFF is what an erase leaves)",
                      defect="EDIT")
            tail_erased = tail

        eo = ctx.entry["offset"]
        led.allow(eo, eo + ENTRY_SIZE, f"manifest entry {ctx.index}")
        if dest != ctx.flash_start:
            led.write_word(img, eo + 0x04, dest,
                           f"manifest entry {ctx.index} flash_start "
                           f"0x{ctx.flash_start:X} -> 0x{dest:X}", defect="EDIT")
        if new_size != ctx.size:
            led.write_word(img, eo + 0x08, new_size,
                           f"manifest entry {ctx.index} size 0x{ctx.size:X} -> "
                           f"0x{new_size:X}", defect="EDIT")
        if crc != ctx.entry["crc16"]:
            led.write_half(img, eo + 0x0C, crc,
                           f"manifest entry {ctx.index} crc16 mirrors the record "
                           f"header +0x08", defect="EDIT")

        rep.changes.append(Change(
            index=ctx.index, resource_id=ctx.resource_id, name=ctx.name,
            kind=ctx.kind, action=action, old_start=ctx.flash_start,
            new_start=dest, old_size=ctx.size, new_size=new_size,
            old_payload=len(ctx.payload), new_payload=len(payload), crc16=crc,
            tail_erased=tail_erased, vacated=vacated, note=p.note))



def rebuild(firmware, patchset, *, tail_policy: str = "erase",
            allow_relocate: bool = True, align: int = RELOC_ALIGN,
            min_start: int = MIN_RELOC_START,
            strict_ledger: bool = True) -> tuple[bytes, RebuildReport]:
    """Apply every pending modification and return (image_bytes, report).

    Raises `RebuildRefused` -- carrying the report -- rather than returning an
    image it could not verify. The image is exactly 0x7B8000 bytes; the
    0x7B8000-0x800000 tail is deliberately NOT synthesised (it holds the live
    Z-Wave node database, scene table and panel config on a configured unit).
    Use `s2build.container.Image.full_flash(tail)` with the operator's own dump
    of that range if a whole-chip image is needed.
    """
    data, report = _run(firmware, patchset, tail_policy=tail_policy,
                        allow_relocate=allow_relocate, align=align,
                        min_start=min_start, strict_ledger=strict_ledger)
    if data is None or not report.ok:
        raise RebuildRefused(report)
    return data, report


def plan(firmware, patchset, **kw) -> RebuildReport:
    """Same work as `rebuild()`, but returns the report instead of raising.

    For the GUI: call this to decide whether Generate Binary is available, and
    show `report.refusals` when it is not.
    """
    _data, report = _run(firmware, patchset,
                         tail_policy=kw.pop("tail_policy", "erase"),
                         allow_relocate=kw.pop("allow_relocate", True),
                         align=kw.pop("align", RELOC_ALIGN),
                         min_start=kw.pop("min_start", MIN_RELOC_START),
                         strict_ledger=kw.pop("strict_ledger", True))
    if kw:
        report.warnings.append(f"ignored unknown option(s): {sorted(kw)}")
    return report


def preview_placement(firmware, resource_index, payload_len, *,
                      allow_relocate: bool = True, align: int = RELOC_ALIGN,
                      min_start: int = MIN_RELOC_START) -> dict:
    """Where a `payload_len`-byte replacement WOULD go, without encoding anything.

    `plan()` is the whole rebuild minus the raising, so it needs the finished
    payload and costs a full image write plus verification. This is the cheap
    half a file picker needs BEFORE it commits: it takes a byte count, touches
    no output buffer, and answers the two questions a user must be shown first -
    "is this allowed at all?" and "does it fit where the record already is, or
    does the record have to move?".

    It runs the SAME gate (`_safety_refusals`) and the SAME allocator
    (`_Placer`) as `rebuild()`, so a preview that says "in place" and a rebuild
    that relocates cannot disagree. Returns a plain dict and never raises:

        ok            bool          - nothing refuses this size
        action        str | None    - in-place | grown-in-place | relocated
        reasons       list[str]     - refusals, verbatim, when ok is False
        warnings      list[str]
        old_start/old_size/old_payload, new_size/new_payload, delta
        dest          int | None    - flash_start the record would end up at
        slack         int           - erased bytes after the record today
        largest_gap   (start, end)  - biggest erased, aligned, unclaimed span
    """
    out = {
        "ok": False, "action": None, "reasons": [], "warnings": [],
        "index": resource_index, "name": "", "resource_id": 0, "kind": "",
        "old_start": 0, "old_size": 0, "old_payload": 0,
        "new_size": 0, "new_payload": 0, "delta": 0,
        "dest": None, "slack": 0, "largest_gap": (0, 0), "moved": False,
    }
    try:
        payload_len = int(payload_len)
    except (TypeError, ValueError):
        out["reasons"].append(f"payload length must be an integer, got "
                              f"{payload_len!r}")
        return out
    try:
        base = _image_bytes(firmware)
    except (TypeError, OSError) as exc:
        out["reasons"].append(str(exc))
        return out
    try:
        entries = {e["index"]: e for e in _entries(base)}
    except (ValueError, struct.error) as exc:
        out["reasons"].append(f"cannot read the manifest: {exc}")
        return out
    if resource_index not in entries:
        out["reasons"].append(
            f"record {resource_index} does not exist: the manifest has "
            f"{len(entries)} entries (0..{len(entries) - 1})")
        return out

    ctx = _context(base, entries[resource_index])
    new_size = HEADER_SIZE + max(0, payload_len)
    out.update({"name": ctx.name, "resource_id": ctx.resource_id,
                "kind": ctx.kind, "old_start": ctx.flash_start,
                "old_size": ctx.size, "old_payload": len(ctx.payload),
                "new_payload": payload_len, "new_size": new_size,
                "delta": new_size - ctx.size})

    reasons = _safety_refusals(ctx, None, _optional_editsafety())
    if payload_len <= 0:
        reasons.append(
            f"[{ctx.index}] {ctx.name}: empty replacement - a record with no "
            f"payload would be 0x40 bytes of bare header, which no decoder and "
            f"no play path accepts")
    if new_size > IMAGE_SIZE:
        reasons.append(f"[{ctx.index}] {ctx.name}: 0x{new_size:X} bytes is "
                       f"larger than the whole image")
    if ctx.kind == "audio" and payload_len > AUDIO_WARN_BYTES:
        out["warnings"].append(
            f"{payload_len} samples is {payload_len / 8000.0:.1f} s at 8000 Hz; "
            f"the longest stock clip is 3.2 s")

    placer = _Placer(base, align, min_start)
    slack = placer.slack_after(ctx.flash_start, ctx.size)
    gs, ge = placer.largest_gap()
    out["slack"] = slack
    out["largest_gap"] = (gs, ge)

    if reasons:
        out["reasons"] = reasons
        return out

    if new_size <= ctx.size:
        out["action"], out["dest"] = "in-place", ctx.flash_start
    elif new_size <= ctx.size + slack:
        out["action"], out["dest"] = "grown-in-place", ctx.flash_start
    elif not allow_relocate:
        reasons.append(
            f"[{ctx.index}] {ctx.name}: needs 0x{new_size:X} bytes but only "
            f"0x{ctx.size + slack:X} are available in place, and it cannot be "
            f"moved: relocation is disabled (allow_relocate=False)")
    else:
        dest = placer.allocate(new_size)
        if dest < 0:
            reasons.append(
                f"[{ctx.index}] {ctx.name}: the replacement needs 0x{new_size:X} "
                f"bytes (0x{payload_len:X} payload + 0x40 header) but the record "
                f"only has 0x{ctx.size + slack:X} in place and the largest erased "
                f"gap in this image is 0x{ge - gs:X} bytes at 0x{gs:X}"
                + (f" (short by 0x{new_size - (ge - gs):X})" if ge > gs else "")
                + ". Refusing rather than overwriting somebody else's record.")
        else:
            out["action"], out["dest"] = "relocated", dest

    out["reasons"] = reasons
    out["ok"] = not reasons
    out["moved"] = bool(out["dest"] is not None
                        and out["dest"] != ctx.flash_start)
    return out


# ------------------------------------------------------------------ self-test

def _selftest(path: str = "") -> int:                             # noqa: C901
    """End-to-end: shorter clip, longer clip, relocation, and every refusal."""
    import hashlib

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = path or os.path.join(
        root, "orig", "GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin")
    fails = []

    def ck(name, ok, detail=""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))
        if not ok:
            fails.append(name)

    print("fwres.rebuild self-test")

    # -- 0. the fast CRC solver is bit-for-bit the container's ---------------
    from s2build.container import (crc16_x25 as slow_crc,
                                   solve_crc_field as slow_solve)
    ck("crc16_x25 agrees with s2build.container",
       all(slow_crc(b) == crc16_x25(b) for b in
           (b"", b"123456789", bytes(range(256)), b"\xFF" * 1000)),
       "check value 0x%04X over '123456789'" % crc16_x25(b"123456789"))
    probe = bytearray(b"\x55\xCC\x77\x33" + bytes(range(120)))
    ck("_solve_crc16 == container.solve_crc_field",
       _solve_crc16(bytearray(probe), 0x08) == slow_solve(bytearray(probe), 0x08))

    if not os.path.exists(path):
        print(f"  (no firmware at {path}; structural tests only)")
        return 1 if fails else 0

    with open(path, "rb") as fh:
        base = fh.read()
    ck("source image verifies clean", not verify_image(base))

    entries = _entries(base)
    by_idx = {e["index"]: e for e in entries}
    audio = [e for e in entries if (e["resource_id"] >> 12) == 1
             and e["resource_id"] >= 0x1000]
    code = [e for e in entries if e["resource_id"] < 0x1000]
    radio = [e for e in entries if (e["resource_id"] >> 12) == 0x7]

    # -- 1. PatchSet semantics ----------------------------------------------
    ps = PatchSet()
    a = ps.add(ReplacePayload(10, b"\x80" * 100, "first"))
    try:
        ps.add(ReplacePayload(10, b"\x80" * 200, "second"))
        ck("second patch on the same record is refused", False)
    except PatchConflict:
        ck("second patch on the same record is refused", True)
    b2 = ps.add(ReplacePayload(10, b"\x80" * 200, "second"), replace=True)
    ck("replace=True supersedes", ps.get(10) is b2)
    ps.undo()
    ck("undo restores the superseded patch", ps.get(10) is a)
    ps.add(ReplacePayload(11, b"\x80" * 10))
    ck("describe() lists both", len(ps.describe(base)) == 2, ps.describe(base)[0])
    n = ps.clear()
    ck("clear() empties and reports the count", n == 2 and len(ps) == 0)
    ps.undo()
    ck("undo of clear restores everything", len(ps) == 2)
    ps.redo()
    ck("redo re-applies the clear", len(ps) == 0)
    while ps.undo():
        pass
    ck("undo unwinds to empty", len(ps) == 0 and not ps.can_undo)

    # -- 2. shorter replacement, in place -----------------------------------
    target = next(e for e in audio if e["name"] == "alarm")
    ctx = _context(base, target)
    short = bytes((0x80 + int(60 * (1 if (i // 40) % 2 else -1))) & 0xFF
                  for i in range(2000))
    ps = PatchSet()
    ps.add(ReplacePayload(target["index"], short, "self-test square wave, 250 ms"))
    out_s, rep_s = rebuild(base, ps)
    print("\n" + rep_s.text() + "\n")
    ck("shorter clip rebuilds", rep_s.ok)
    c = rep_s.changes[0]
    ck("shorter clip stays in place", c.action == "in-place" and not c.moved)
    ck("shrink tail erased to 0xFF",
       c.tail_erased == ctx.size - c.new_size
       and out_s[c.new_start + c.new_size:c.new_start + c.old_size]
       == b"\xFF" * c.tail_erased, f"0x{c.tail_erased:X} bytes")
    ck("output verifies standalone", not verify_image(out_s))
    ck("only one record differs from the source",
       len(verify_image(out_s, original=base, touched={target["index"]})) == 0)

    # tail_policy="keep"
    ps2 = PatchSet()
    ps2.add(ReplacePayload(target["index"], short, "keep-tail variant"))
    out_k, rep_k = rebuild(base, ps2, tail_policy="keep")
    ck("tail_policy='keep' leaves the tail alone",
       rep_k.ok and rep_k.changes[0].tail_erased == 0
       and out_k[c.new_start + c.new_size:c.new_start + c.old_size]
       == base[c.new_start + c.new_size:c.new_start + c.old_size])

    # -- 3. longer replacement ----------------------------------------------
    long_payload = bytes((0x80 + int(50 * (1 if (i // 25) % 2 else -1))) & 0xFF
                         for i in range(40000))
    ps3 = PatchSet()
    ps3.add(ReplacePayload(target["index"], long_payload, "5 s square wave"))
    out_l, rep_l = rebuild(base, ps3)
    print(rep_l.text() + "\n")
    ck("longer clip rebuilds", rep_l.ok)
    cl = rep_l.changes[0]
    ck("longer clip was relocated or grown",
       cl.action in ("relocated", "grown-in-place"), cl.action)
    if cl.action == "relocated":
        ck("vacated space erased to 0xFF",
           out_l[cl.old_start:cl.old_start + cl.old_size] == b"\xFF" * cl.old_size)
        ck("new location is 0x200-aligned", cl.new_start % RELOC_ALIGN == 0,
           f"0x{cl.new_start:X}")
        ck("new location is above 0x10000", cl.new_start >= MIN_RELOC_START)
    ck("output verifies standalone", not verify_image(out_l))
    ck("only the target record differs",
       not verify_image(out_l, original=base, touched={target["index"]}))

    # -- 4. reload through fwres.inventory and decode ------------------------
    try:
        from fwres import inventory, audio as audiomod
        import tempfile
        ok_rt = True
        for tag, blob, want in (("shorter", out_s, short),
                                ("longer", out_l, long_payload)):
            fd, tmp = tempfile.mkstemp(suffix=".bin")
            os.close(fd)
            try:
                with open(tmp, "wb") as fh:
                    fh.write(blob)
                inv = inventory.load_firmware(tmp)
                res = inv.by_index(target["index"])
                got = res.payload
                dec = audiomod.decode(res)
                pcm = struct.unpack(f"<{dec.frames}h", dec.pcm)
                round_trip = bytes((s // 256 + 128) & 0xFF for s in pcm)
                ck(f"{tag}: reload finds the record", res is not None
                   and res.name == target["name"])
                ck(f"{tag}: stored payload matches what we put in", got == want,
                   f"{len(got)} bytes")
                ck(f"{tag}: decodes to {dec.duration:.3f} s / {dec.frames} frames",
                   dec.frames == len(want))
                ck(f"{tag}: decoded samples match the source bytes",
                   round_trip == want)
                ck(f"{tag}: reloaded image has no new problems",
                   not [p for p in inv.problems], "; ".join(inv.problems[:2]))
                ck(f"{tag}: all {len(inv.resources)} records pass CRC",
                   not inv.crc_failures())
            finally:
                os.unlink(tmp)
    except Exception as exc:                                      # noqa: BLE001
        ck("reload through fwres.inventory", False, f"{type(exc).__name__}: {exc}")

    # -- 5. refusals ---------------------------------------------------------
    def refused(name, ps_, **kw):
        try:
            rebuild(base, ps_, **kw)
            ck(name, False, "no refusal")
            return None
        except RebuildRefused as exc:
            ck(name, True, exc.reasons[0][:110])
            return exc

    ps = PatchSet(); ps.add(ReplacePayload(code[1]["index"], b"\x00" * 64, "x"))
    refused("code record is refused", ps)
    ps = PatchSet(); ps.add(ReplacePayload(radio[0]["index"], b"\x00" * 64, "x"))
    refused("radio record is refused", ps)
    bi = next(e for e in entries if e["resource_id"] == BUILD_INFO_ID)
    ps = PatchSet(); ps.add(ReplacePayload(bi["index"], b"\x00" * 64, "x"))
    refused("BUILD_INFO is refused", ps)
    ps = PatchSet(); ps.add(ReplacePayload(target["index"], b"", "empty"))
    refused("empty replacement is refused", ps)
    ps = PatchSet(); ps.add(ReplacePayload(9999, b"\x80" * 64, "x"))
    refused("non-existent record is refused", ps)
    ps = PatchSet(); ps.add(ReplacePayload(target["index"], b"\x80" * 0x100000, "x"))
    exc = refused("too-big replacement is refused, naming the largest gap", ps)
    if exc:
        ck("refusal names a gap size", "largest erased gap" in exc.reasons[0])
    ps = PatchSet()
    ps.add(ReplacePayload(target["index"], long_payload, "x"))
    exc = refused("relocation disabled -> refused", ps, allow_relocate=False)
    if exc:
        ck("that refusal explains it cannot be moved",
           "cannot be moved" in exc.reasons[0])
    ps = PatchSet(); ps.add(ReplacePayload(target["index"], short, "x"))
    refused("bad tail_policy is refused", ps, tail_policy="zero")
    ps = PatchSet()
    ps.add(ReplacePayload(target["index"], short, "audio must not be zlib",
                          encoding="zlib"))
    refused("compressed audio is refused", ps)
    refused("an empty PatchSet is refused", PatchSet())
    corrupt = bytearray(base)
    corrupt[MANIFEST + 0x10] ^= 0xFF          # break a manifest entry -> bad CRC
    ps = PatchSet(); ps.add(ReplacePayload(target["index"], short, "x"))
    try:
        rebuild(bytes(corrupt), ps)
        ck("a corrupt source image is refused", False, "no refusal")
    except RebuildRefused as exc:
        ck("a corrupt source image is refused",
           "not self-consistent" in exc.reasons[0], exc.reasons[0][:90])

    # -- 5b. growing into the record's own erased slack ---------------------
    slack = _Placer(base, RELOC_ALIGN, MIN_RELOC_START).slack_after(
        ctx.flash_start, ctx.size)
    ck("target record has erased slack after it", slack > 0, f"0x{slack:X} bytes")
    grow = bytes(0x80 for _ in range(len(ctx.payload) + slack - 1))
    ps = PatchSet()
    ps.add(ReplacePayload(target["index"], grow, "fill the slack exactly"))
    out_g, rep_g = rebuild(base, ps)
    cg = rep_g.changes[0]
    ck("a small growth stays put and eats the slack",
       rep_g.ok and cg.action == "grown-in-place" and not cg.moved,
       f"{cg.action}, size 0x{cg.old_size:X} -> 0x{cg.new_size:X}")
    ck("grown-in-place output verifies",
       not verify_image(out_g, original=base, touched={target["index"]}))
    over = bytes(0x80 for _ in range(len(ctx.payload) + slack + 1))
    ps = PatchSet()
    ps.add(ReplacePayload(target["index"], over, "one byte too many"))
    _o, rep_o = _run(base, ps, tail_policy="erase", allow_relocate=False,
                     align=RELOC_ALIGN, min_start=MIN_RELOC_START,
                     strict_ledger=True)
    ck("one byte past the slack no longer fits in place",
       not rep_o.ok and "available in place" in rep_o.refusals[0])

    # -- 5d. preview_placement must agree with what rebuild actually does ----
    pv = preview_placement(base, target["index"], len(short))
    ck("preview: a shorter clip stays in place",
       pv["ok"] and pv["action"] == "in-place" and not pv["moved"],
       f"{pv['action']} {pv['reasons'][:1]}")
    pv = preview_placement(base, target["index"], len(grow))
    ck("preview: filling the slack is grown-in-place",
       pv["ok"] and pv["action"] == "grown-in-place" and not pv["moved"],
       f"{pv['action']}")
    pv = preview_placement(base, target["index"], len(long_payload))
    ps = PatchSet(); ps.add(ReplacePayload(target["index"], long_payload, "x"))
    _dl, rep_pv = _run(base, ps, tail_policy="erase", allow_relocate=True,
                       align=RELOC_ALIGN, min_start=MIN_RELOC_START,
                       strict_ledger=True)
    ck("preview: a long clip predicts the destination rebuild really uses",
       pv["ok"] and rep_pv.ok and pv["dest"] == rep_pv.changes[0].new_start
       and pv["action"] == rep_pv.changes[0].action,
       f"preview 0x{(pv['dest'] or 0):X} {pv['action']} vs "
       f"0x{rep_pv.changes[0].new_start:X} {rep_pv.changes[0].action}")
    pv = preview_placement(base, target["index"], 0x400000)
    ck("preview: a clip larger than every gap is refused, naming the gap",
       not pv["ok"] and "largest erased gap" in pv["reasons"][0])
    pv = preview_placement(base, target["index"], 0)
    ck("preview: an empty replacement is refused", not pv["ok"])
    pv = preview_placement(base, code[1]["index"], 64)
    ck("preview: a code task is refused", not pv["ok"])
    pv = preview_placement(base, 9999, 64)
    ck("preview: a non-existent record is refused",
       not pv["ok"] and "does not exist" in pv["reasons"][0])
    pv = preview_placement(b"not firmware at all", 0, 64)
    ck("preview: rubbish input is refused, not raised", not pv["ok"])
    pv = preview_placement(base, target["index"], "twelve")
    ck("preview: a non-integer length is refused", not pv["ok"])

    # -- 5c. a stand-in fwres.editsafety can only ever make us stricter ------
    import types as _t
    fake = _t.ModuleType("fwres.editsafety")
    fake.refuse_reasons = lambda ctx: ["policy says no"] if ctx.index == 21 else []
    fake.relocation_allowed = lambda ctx: False
    fake.is_replaceable = lambda ctx: (True, "")
    fake.check_replacement = lambda ctx, payload: None
    _sys.modules["fwres.editsafety"] = fake
    try:
        ps = PatchSet(); ps.add(ReplacePayload(21, short, "x"))
        r = plan(base, ps)
        ck("editsafety refusal is honoured",
           not r.ok and any("policy says no" in x for x in r.refusals),
           r.refusals[0][:80] if r.refusals else "")
        broken = _t.ModuleType("fwres.editsafety")
        broken.refuse_reasons = lambda ctx: 1 / 0
        _sys.modules["fwres.editsafety"] = broken
        r = plan(base, ps)
        ck("a broken editsafety refuses instead of crashing",
           not r.ok and "ZeroDivisionError" in r.refusals[0],
           r.refusals[0][:80] if r.refusals else "")
    finally:
        _sys.modules.pop("fwres.editsafety", None)
    ps = PatchSet(); ps.add(ReplacePayload(target["index"], short, "x"))
    ck("removing editsafety restores normal operation", plan(base, ps).ok)

    # -- 6. two records at once, one shrinking one growing -------------------
    t2 = next(e for e in audio if e["name"] == "access")
    ps = PatchSet()
    ps.add(ReplacePayload(target["index"], long_payload, "grow"))
    ps.add(ReplacePayload(t2["index"], short, "shrink"))
    out2, rep2 = rebuild(base, ps)
    ck("two records in one rebuild", rep2.ok and len(rep2.changes) == 2)
    ck("both verify", not verify_image(
        out2, original=base, touched={target["index"], t2["index"]}))
    ck("no two changes claim the same bytes",
       len({(c.new_start, c.new_size) for c in rep2.changes}) == 2)

    # -- 7. zlib path (the future bitmap/font route) ------------------------
    bmp = next(e for e in entries if (e["resource_id"] >> 12) == 2)
    bctx = _context(base, bmp)
    ps = PatchSet()
    ps.add(ReplacePayload(bmp["index"], zlib.decompress(bctx.payload),
                          "re-deflate the original bitmap", encoding="zlib"))
    outz, repz = rebuild(base, ps)
    ck("zlib re-encode path rebuilds", repz.ok, repz.changes[0].line()[:100])
    cz = repz.changes[0]
    got = outz[cz.new_start + HEADER_SIZE:cz.new_start + cz.new_size]
    ck("zlib payload inflates to the original",
       zlib.decompress(got) == zlib.decompress(bctx.payload))
    ck("+0x3C carries the uncompressed size",
       _u32(outz, cz.new_start + USIZE_OFFSET) == len(zlib.decompress(bctx.payload)))
    ck("bit15 stays set for a zlib payload",
       bool(_u16(outz, cz.new_start + 0x0A) & FLAG_ZLIB))
    ck("zlib output verifies", not verify_image(outz, original=base,
                                                touched={bmp["index"]}))

    # -- 8. audio header discipline -----------------------------------------
    ck("+0x3C is 0 for the rebuilt audio record",
       _u32(out_s, c.new_start + USIZE_OFFSET) == 0)
    ck("bit15 clear, bit0 kept for the rebuilt audio record",
       (_u16(out_s, c.new_start + 0x0A) & FLAG_ZLIB) == 0
       and (_u16(out_s, c.new_start + 0x0A) & FLAG_VALID) == 1,
       f"flags 0x{_u16(out_s, c.new_start + 0x0A):04X}")
    ck("name/id/build_version survive the rebuild",
       out_s[c.new_start + 0x0C:c.new_start + 0x3C]
       == base[c.old_start + 0x0C:c.old_start + 0x3C])
    ck("manifest entry name untouched",
       out_s[by_idx[target["index"]]["offset"] + NAME_FIELD:
             by_idx[target["index"]]["offset"] + ENTRY_SIZE]
       == base[by_idx[target["index"]]["offset"] + NAME_FIELD:
               by_idx[target["index"]]["offset"] + ENTRY_SIZE])

    # -- 9. ledger ----------------------------------------------------------
    ck("ledger reported no unaccounted bytes", rep_l.unaccounted == [])
    ck("ledger counted the bytes it wrote", rep_l.bytes_written > 0,
       f"{rep_l.bytes_written} bytes in {rep_l.ledger['patches']} entries")

    # -- 9b. verify_image() actually catches things -------------------------
    def catches(name, mutate, needle):
        blob = bytearray(out_s)
        mutate(blob)
        found = verify_image(bytes(blob))
        ck(name, any(needle in p for p in found),
           (found[0][:88] if found else "nothing reported"))

    catches("flipped payload byte -> record CRC residue",
            lambda b: b.__setitem__(c.new_start + 0x100,
                                    b[c.new_start + 0x100] ^ 0xFF),
            "CRC-16/X-25 residue")
    catches("flipped manifest byte -> manifest CRC residue",
            lambda b: b.__setitem__(MANIFEST + 0x14, b[MANIFEST + 0x14] ^ 0xFF),
            "manifest CRC-16/X-25 residue")
    catches("cleared entry flags bit0",
            lambda b: struct.pack_into("<H", b, by_idx[21]["offset"] + 0x0E, 0),
            "flags bit0 clear")
    catches("flash_start pushed past the image end",
            lambda b: struct.pack_into("<I", b, by_idx[21]["offset"] + 0x04,
                                       IMAGE_SIZE - 4),
            "outside the")
    catches("two records made to overlap",
            lambda b: struct.pack_into("<I", b, by_idx[21]["offset"] + 0x04,
                                       by_idx[22]["flash_start"] + 8),
            "overlap:")
    catches("header size desynced from the manifest",
            lambda b: struct.pack_into("<I", b, by_idx[21]["offset"] + 0x08,
                                       by_idx[21]["size"] - 2),
            "header size")
    ck("verify_image survives a non-firmware blob",
       verify_image(b"\x00" * 0x9000)[0].startswith("image is 0x9000"))
    ck("verify_image survives a tiny blob", bool(verify_image(b"hello")))
    ck("verify_image is clean on the stock image", not verify_image(base))
    ck("verify_image is clean on both outputs",
       not verify_image(out_s) and not verify_image(out_l))

    # -- 10. plan() never raises --------------------------------------------
    ps = PatchSet(); ps.add(ReplacePayload(code[1]["index"], b"\x00" * 64, "x"))
    r = plan(base, ps)
    ck("plan() reports a refusal without raising", not r.ok and r.refusals)

    print(f"\nfwres.rebuild: {len(fails)} failure(s)")
    for f in fails:
        print(f"  FAILED: {f}")
    return 1 if fails else 0


def _main(argv) -> int:
    if "--selftest" in argv:
        rest = [a for a in argv if not a.startswith("-")]
        return _selftest(rest[0] if rest else "")
    if len(argv) >= 1 and os.path.exists(argv[0]):
        with open(argv[0], "rb") as fh:
            problems = verify_image(fh.read())
        for p in problems:
            print(p)
        print(f"{argv[0]}: {len(problems)} structural problem(s)")
        return 1 if problems else 0
    print(__doc__.strip().splitlines()[0])
    print("\nusage:  python -m fwres.rebuild --selftest [image.bin]")
    print("        python -m fwres.rebuild image.bin      # verify_image() only")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(_sys.argv[1:]))
