"""2GIG GC2/GC2e firmware container: manifest, records, CRC-16/X-25 repair.

Independently derived from the binaries (see GC2_S2_BACKPORT_ASSESSMENT.md §3.1).
Integrity across the whole image is CRC-16/X-25 only; there is no signature.

Manifest @0x8000:
    +0x00 u32 magic 0x3377CC55
    +0x04 u32 size (0x10 + 0x20*count)
    +0x08 u16 crc16        <- solved so the residue over [0x8000, 0x8000+size) is 0
    +0x0A u16 flags
    +0x0C u16 count
    +0x0E u16 reserved
  then `count` entries of 0x20:
    +0x00 u16 resource_id
    +0x02 u16 build_version
    +0x04 u32 flash_start
    +0x08 u32 size
    +0x0C u16 crc16        <- mirrors the record header's +0x08 low halfword
    +0x0E u16 flags        <- bit0 must be set or Core marks the record invalid
    +0x10 char name[16]

Record container header (task records, index >= 2; CORE's is at 0x10200):
    +0x00 magic  +0x04 size  +0x08 u16 crc16 / u16 pad
    +0x0C u16 build_version, u16 resource_id   (note: opposite order to the manifest)
    +0x10 name[16]  +0x40 priority  +0x44 entry  +0x48 stack  +0x4A queue depth
    +0x4C flash_start  +0x50 flash_end  +0x54 ram_start  +0x58 ram_end
    +0x5C .data descriptor count   +0x60.. descriptors {dst, dst_end, src, src_end}
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

MAGIC = 0x3377CC55
MANIFEST = 0x8000
MANIFEST_HDR = 0x10
ENTRY_SIZE = 0x20
IMAGE_SIZE = 0x7B8000
FLASH_DEVICE_SIZE = 0x800000

CORE_HEADER = 0x10200


def u16(d, o: int) -> int:
    return struct.unpack_from("<H", d, o)[0]


def u32(d, o: int) -> int:
    return struct.unpack_from("<I", d, o)[0]


def p16(d: bytearray, o: int, v: int) -> None:
    struct.pack_into("<H", d, o, v & 0xFFFF)


def p32(d: bytearray, o: int, v: int) -> None:
    struct.pack_into("<I", d, o, v & 0xFFFFFFFF)


def crc16_x25(data) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def solve_crc_field(blob: bytearray, field_offset: int) -> int:
    """Pick the u16 at `field_offset` so crc16_x25(blob) == 0.

    Solved by GF(2) linear algebra over the 16 field bits rather than brute force,
    so it is exact and fast regardless of blob size.
    """
    blob[field_offset:field_offset + 2] = b"\0\0"
    base = crc16_x25(blob)

    effects = []
    for bit in range(16):
        probe = bytearray(blob)
        probe[field_offset:field_offset + 2] = (1 << bit).to_bytes(2, "little")
        effects.append(crc16_x25(probe) ^ base)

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
    if crc16_x25(blob) != 0:
        raise ValueError("CRC solver produced non-zero residue")
    return solution


@dataclass
class Entry:
    index: int
    resource_id: int
    build_version: int
    flash_start: int
    size: int
    crc16: int
    flags: int
    name: str

    @property
    def offset(self) -> int:
        return MANIFEST + MANIFEST_HDR + self.index * ENTRY_SIZE

    @property
    def end(self) -> int:
        return self.flash_start + self.size


@dataclass
class Header:
    """The 0x70 container header that precedes a record's payload."""
    at: int
    magic: int
    size: int
    crc16: int
    build_version: int
    resource_id: int
    name: str
    priority: int
    entry: int
    stack: int
    queue: int
    flash_start: int
    flash_end: int
    ram_start: int
    ram_end: int
    data_desc_count: int
    data_descs: list[tuple[int, int, int, int]] = field(default_factory=list)


class Image:
    """A mutable firmware image with manifest/record awareness."""

    def __init__(self, data: bytes):
        if len(data) != IMAGE_SIZE:
            raise ValueError(f"expected 0x{IMAGE_SIZE:X} bytes, got 0x{len(data):X}")
        self.data = bytearray(data)

    # -- accessors -----------------------------------------------------------
    def u16(self, o: int) -> int:
        return u16(self.data, o)

    def u32(self, o: int) -> int:
        return u32(self.data, o)

    def p16(self, o: int, v: int) -> None:
        p16(self.data, o, v)

    def p32(self, o: int, v: int) -> None:
        p32(self.data, o, v)

    def cstr(self, o: int, limit: int = 64) -> str:
        end = self.data.find(b"\0", o, o + limit)
        if end < 0:
            end = o + limit
        return self.data[o:end].decode("latin1")

    # -- manifest ------------------------------------------------------------
    @property
    def manifest_size(self) -> int:
        return self.u32(MANIFEST + 4)

    @property
    def count(self) -> int:
        return self.u16(MANIFEST + 0x0C)

    def entries(self) -> list[Entry]:
        out = []
        for i in range(self.count):
            o = MANIFEST + MANIFEST_HDR + i * ENTRY_SIZE
            out.append(Entry(
                index=i,
                resource_id=self.u16(o + 0x00),
                build_version=self.u16(o + 0x02),
                flash_start=self.u32(o + 0x04),
                size=self.u32(o + 0x08),
                crc16=self.u16(o + 0x0C),
                flags=self.u16(o + 0x0E),
                name=self.cstr(o + 0x10, 16),
            ))
        return out

    def entry_by_name(self, name: str) -> Entry:
        for e in self.entries():
            if e.name == name:
                return e
        raise KeyError(name)

    def header(self, at: int) -> Header:
        d = self.data
        n = u32(d, at + 0x5C)
        descs = []
        for k in range(min(n, 8)):
            o = at + 0x60 + 0x10 * k
            descs.append((u32(d, o), u32(d, o + 4), u32(d, o + 8), u32(d, o + 12)))
        return Header(
            at=at, magic=u32(d, at + 0x00), size=u32(d, at + 0x04),
            crc16=u16(d, at + 0x08),
            build_version=u16(d, at + 0x0C), resource_id=u16(d, at + 0x0E),
            name=self.cstr(at + 0x10, 16),
            priority=u32(d, at + 0x40), entry=u32(d, at + 0x44),
            stack=u16(d, at + 0x48), queue=u16(d, at + 0x4A),
            flash_start=u32(d, at + 0x4C), flash_end=u32(d, at + 0x50),
            ram_start=u32(d, at + 0x54), ram_end=u32(d, at + 0x58),
            data_desc_count=n, data_descs=descs,
        )

    # -- integrity -----------------------------------------------------------
    def reseal_record(self, start: int, size: int, header_at: int | None = None) -> int:
        """Re-solve a record's inline CRC so its residue is 0. Returns the value."""
        hdr = start if header_at is None else header_at
        blob = bytearray(self.data[start:start + size])
        check = solve_crc_field(blob, hdr + 0x08 - start)
        self.data[start:start + size] = blob
        return check

    def reseal_manifest(self) -> int:
        size = self.manifest_size
        blob = bytearray(self.data[MANIFEST:MANIFEST + size])
        check = solve_crc_field(blob, 0x08)
        self.data[MANIFEST:MANIFEST + size] = blob
        if crc16_x25(self.data[MANIFEST:MANIFEST + size]) != 0:
            raise ValueError("manifest CRC residue non-zero after solve")
        return check

    def verify_all(self) -> list[str]:
        """Return a list of problems; empty means the image is self-consistent."""
        problems = []
        size = self.manifest_size
        if self.u32(MANIFEST) != MAGIC:
            problems.append("manifest magic wrong")
        if size != MANIFEST_HDR + ENTRY_SIZE * self.count:
            problems.append(f"manifest size 0x{size:X} != 0x10+0x20*{self.count}")
        if crc16_x25(self.data[MANIFEST:MANIFEST + size]) != 0:
            problems.append("manifest CRC residue non-zero")

        spans = []
        for e in self.entries():
            if crc16_x25(self.data[e.flash_start:e.end]) != 0:
                problems.append(f"record {e.index} {e.name} CRC residue non-zero")
            if not e.flags & 1:
                problems.append(f"record {e.index} {e.name} flags bit0 clear")
            if e.end > IMAGE_SIZE:
                problems.append(f"record {e.index} {e.name} runs past image end")
            spans.append((e.flash_start, e.end, e.index, e.name))

        spans.sort()
        for (s1, e1, i1, n1), (s2, _e2, i2, n2) in zip(spans, spans[1:]):
            if e1 > s2:
                problems.append(
                    f"overlap: {i1} {n1} [0x{s1:X},0x{e1:X}) vs {i2} {n2} at 0x{s2:X}"
                )
        return problems

    def free_gaps(self, min_size: int = 0x400) -> list[tuple[int, int, bool]]:
        """(start, end, all_0xFF) for every unclaimed span >= min_size."""
        spans = [(MANIFEST, MANIFEST + self.manifest_size)]
        spans += [(e.flash_start, e.end) for e in self.entries()]
        spans.sort()
        gaps, prev = [], 0
        for s, e in spans:
            if s > prev:
                gaps.append((prev, s, all(b == 0xFF for b in self.data[prev:s])))
            prev = max(prev, e)
        if prev < IMAGE_SIZE:
            gaps.append((prev, IMAGE_SIZE, all(b == 0xFF for b in self.data[prev:IMAGE_SIZE])))
        return [g for g in gaps if g[1] - g[0] >= min_size]

    def bytes(self) -> bytes:
        return bytes(self.data)

    def full_flash(self, tail: bytes | None = None) -> bytes:
        """8 MiB whole-chip image.

        `tail` MUST be the operator's own pre-flash dump of 0x7B8000-0x800000 on a
        configured panel: that region holds the live Z-Wave node database, the scene
        table, the SecureNet region and the panel config. Padding it with 0xFF is a
        factory wipe (assessment H1), so no default is provided.
        """
        pad = FLASH_DEVICE_SIZE - IMAGE_SIZE
        if tail is None:
            raise ValueError(
                "refusing to synthesise the 0x7B8000-0x800000 tail: it holds live panel "
                "data on a configured unit. Pass the operator's own dump of that range."
            )
        if len(tail) != pad:
            raise ValueError(f"tail must be 0x{pad:X} bytes, got 0x{len(tail):X}")
        return self.bytes() + tail
