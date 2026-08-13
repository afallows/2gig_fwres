"""fwres._fallback - the explorer's own container reader and no-decoder views.

app.py prefers `fwres.inventory` when that module is present and exposes something
it recognises, but it must never *require* it: this module gives the GUI a working
resource list, a hex dump and an entropy profile for any image, with nothing but
the standard library and `s2build.container`.

Nothing else in `fwres` should import this; it is presentation-layer support.
"""

from __future__ import annotations

import hashlib
import math
import struct
from dataclasses import dataclass, field

from fwres.types import (HEADER_SIZE, MAGIC, NAME_OFFSET, NAME_SIZE, USIZE_OFFSET,
                         Resource, class_label, crc16_x25, kind_for_id, refine_kind)

MANIFEST = 0x8000
MANIFEST_HDR = 0x10
ENTRY_SIZE = 0x20
BUILD_INFO_ID = 0x6FFF


# ------------------------------------------------------------------ header parse

#: Where a record's container header can sit, relative to its flash_start.
#: 0 for everything except BOOTLOADER (index 0) and CORE (index 1), which begin
#: with a 0x200-byte ARM exception-vector table and literal pool and put the
#: header after it - confirmed in GC2 1.19.4: magic 0x3377CC55 at 0x200 (name
#: "BOOTLOADER") and at 0x10200 (name "CORE", matching s2build.container).
HEADER_OFFSETS = (0x00, 0x200)


def find_header_offset(raw: bytes) -> int:
    """Return the offset of the container header within a record, or 0."""
    for off in HEADER_OFFSETS:
        if len(raw) >= off + HEADER_SIZE and \
                struct.unpack_from("<I", raw, off)[0] == MAGIC:
            return off
    return 0


def parse_header(raw: bytes, flash_start: int, at: int = 0) -> dict:
    """Decode the 0x40-byte container header found at `raw[at:]`.

    `word08` is kept whole as well as split: bit31 differs between audio
    (0x00019D78 for `abort`) and bitmaps/fonts (0x800157F8 for SYS_BTN_Bitmap),
    and is believed to mean "load into RAM", so the CRC is only the low halfword.
    """
    if len(raw) < at + HEADER_SIZE:
        return {"truncated": True, "size": len(raw), "header_at": at}
    magic, size, word08 = struct.unpack_from("<III", raw, at)
    build_version, resource_id = struct.unpack_from("<HH", raw, at + 0x0C)
    name_field = raw[at + NAME_OFFSET:at + NAME_OFFSET + NAME_SIZE]
    name = name_field.split(b"\x00", 1)[0].decode("latin1", "replace")
    (usize,) = struct.unpack_from("<I", raw, at + USIZE_OFFSET)
    hdr = {
        "header_at": at,
        "magic": magic,
        "magic_ok": magic == MAGIC,
        "size": size,
        "word08": word08,
        "crc16": word08 & 0xFFFF,
        "word08_hi": (word08 >> 16) & 0xFFFF,
        "flag_bit31": bool(word08 & 0x80000000),
        "build_version": build_version,
        "resource_id": resource_id,
        "name": name,
        "uncompressed_size": usize,
        "header_size": HEADER_SIZE,
        "class_label": class_label(resource_id),
        "flash_start": flash_start,
    }
    if resource_id < 0x1000 and len(raw) >= at + 0x60:
        # Code tasks put the task descriptor where resources put payload.
        (prio, entry) = struct.unpack_from("<II", raw, at + 0x40)
        stack, queue = struct.unpack_from("<HH", raw, at + 0x48)
        fs, fe, rs, re_ = struct.unpack_from("<IIII", raw, at + 0x4C)
        hdr["task"] = {
            "priority": prio, "entry": entry, "stack": stack, "queue": queue,
            "flash_start": fs, "flash_end": fe, "ram_start": rs, "ram_end": re_,
        }
    return hdr


# ------------------------------------------------------------------- build info

def parse_build_info(payload: bytes) -> dict:
    """Pull the date and version strings out of the BUILD_INFO record payload.

    GC2 1.19.4, record 679 (id 0x6FFF), bytes from +0x10 of the record:
        ad 02 01 00                        u16 count=0x02AD=685, u16 unk_12=1
        "12/08/21 13:47:43\\0"              at record +0x14
        "V1.19.4_PRODUCTION_EN_US\\0"       immediately after
    then a {u16 build_version, u16 resource_id} table (6c48 0100 = 18540, CORE).

    `payload` here is record[0x40:], so the strings are already behind us; this
    function therefore takes the WHOLE record and is called with it.
    """
    info: dict = {"date": "", "version": "", "count": 0, "unk_12": 0, "versions": {}}
    if len(payload) < 0x18:
        return info
    count, unk = struct.unpack_from("<HH", payload, 0x10)
    info["count"] = count
    info["unk_12"] = unk

    pos = 0x14
    strings = []
    for _ in range(2):
        end = payload.find(b"\x00", pos)
        if end < 0:
            break
        text = payload[pos:end].decode("latin1", "replace")
        if not text or not all(32 <= ord(c) < 127 for c in text):
            break
        strings.append(text)
        pos = end + 1
    if strings:
        info["date"] = strings[0]
    if len(strings) > 1:
        info["version"] = strings[1]

    # The per-record version table starts after the strings, 4-byte aligned.
    table = (pos + 3) & ~3
    while table + 4 <= len(payload):
        ver, rid = struct.unpack_from("<HH", payload, table)
        if ver == 0 and rid == 0:
            table += 4
            continue
        info["versions"][rid] = ver
        table += 4
    return info


# ----------------------------------------------------------------------- loading

@dataclass
class Firmware:
    """Everything the GUI needs to know about one opened image."""

    path: str
    data: bytes
    sha256: str
    resources: list = field(default_factory=list)
    build_info: dict = field(default_factory=dict)
    problems: list = field(default_factory=list)
    source: str = "builtin"           # which inventory produced `resources`

    @property
    def count(self) -> int:
        return len(self.resources)

    @property
    def short_sha(self) -> str:
        return self.sha256[:12]

    def by_index(self, index: int):
        for r in self.resources:
            if r.index == index:
                return r
        return None

    def summary(self) -> str:
        bad = sum(1 for r in self.resources if not r.crc_ok())
        crc = "all CRC ok" if not bad else f"{bad} CRC FAIL"
        ver = self.build_info.get("version") or "?"
        date = self.build_info.get("date") or "?"
        return (f"{self.count} records | {crc} | {ver} | built {date} | "
                f"sha256 {self.short_sha}")


def _read_manifest(data: bytes) -> list[tuple]:
    """(index, resource_id, build_version, flash_start, size, crc16, flags, name)."""
    if struct.unpack_from("<I", data, MANIFEST)[0] != MAGIC:
        raise ValueError(
            f"no container manifest at 0x{MANIFEST:X} "
            f"(found 0x{struct.unpack_from('<I', data, MANIFEST)[0]:08X}, "
            f"expected 0x{MAGIC:08X}) - is this a GC2/GC2e firmware image?"
        )
    (count,) = struct.unpack_from("<H", data, MANIFEST + 0x0C)
    out = []
    for i in range(count):
        o = MANIFEST + MANIFEST_HDR + i * ENTRY_SIZE
        rid, bver = struct.unpack_from("<HH", data, o)
        start, size = struct.unpack_from("<II", data, o + 4)
        crc, flags = struct.unpack_from("<HH", data, o + 0x0C)
        name = data[o + 0x10:o + 0x20].split(b"\x00", 1)[0].decode("latin1", "replace")
        out.append((i, rid, bver, start, size, crc, flags, name))
    return out


def load_firmware(path: str) -> Firmware:
    """Read an image from disk and build the full Resource list. Never partial:
    either it returns a usable Firmware or it raises ValueError with a reason."""
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) < MANIFEST + MANIFEST_HDR:
        raise ValueError(f"{path}: only {len(data)} bytes, far too small")

    entries = _read_manifest(data)
    sha = hashlib.sha256(data).hexdigest()
    fw = Firmware(path=path, data=data, sha256=sha)

    for (i, rid, bver, start, size, mcrc, flags, mname) in entries:
        if start + size > len(data):
            fw.problems.append(
                f"record {i} {mname}: extends to 0x{start + size:X}, past the "
                f"0x{len(data):X}-byte image; skipped"
            )
            continue
        raw = data[start:start + size]
        hat = find_header_offset(raw)
        hdr = parse_header(raw, start, hat)
        hdr["manifest"] = {
            "resource_id": rid, "build_version": bver, "crc16": mcrc,
            "flags": flags, "name": mname, "size": size, "flash_start": start,
        }
        # The header name is authoritative: the manifest truncates to 15 chars
        # (icon_ui_securit -> icon_ui_security_Bitmap).
        name = hdr.get("name") or mname
        if not name or not name.isprintable():
            name = mname or f"record_{i}"
        payload = raw[hat + HEADER_SIZE:]
        kind = refine_kind(kind_for_id(rid), name, payload)
        fw.resources.append(Resource(
            index=i, resource_id=rid, kind=kind, name=name,
            flash_start=start, size=size, payload=payload, header=hdr, raw=raw,
        ))
        if not hdr.get("magic_ok"):
            fw.problems.append(
                f"record {i} {mname}: no 0x{MAGIC:08X} magic at record +0x00 or "
                f"+0x200 (found 0x{hdr.get('magic', 0):08X})"
            )

    for res in fw.resources:
        if res.resource_id == BUILD_INFO_ID:
            fw.build_info = parse_build_info(res.raw)
            break
    return fw


# ------------------------------------------------------------- no-decoder views

def hex_dump(data: bytes, base: int = 0, limit: int = 0x4000,
             width: int = 16) -> str:
    """Classic offset / hex / ASCII dump, capped so the Text widget stays snappy."""
    view = data[:limit]
    lines = []
    for off in range(0, len(view), width):
        chunk = view[off:off + width]
        hexpart = " ".join(f"{b:02x}" for b in chunk).ljust(width * 3 - 1)
        if width == 16:                                 # split the two half-lines
            hexpart = hexpart[:23] + " " + hexpart[23:]
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{base + off:08X}  {hexpart}  |{text}|")
    if len(data) > limit:
        lines.append("")
        lines.append(f"... {len(data) - limit} more bytes "
                     f"({len(data)} total), truncated for display")
    return "\n".join(lines)


def shannon_entropy(block: bytes) -> float:
    """Bits per byte, 0.0-8.0. 8.0 means compressed/encrypted, ~4 means code."""
    if not block:
        return 0.0
    counts = [0] * 256
    for b in block:
        counts[b] += 1
    n = float(len(block))
    total = 0.0
    for c in counts:
        if c:
            p = c / n
            total -= p * math.log2(p)
    return total


def entropy_profile(data: bytes, buckets: int = 96) -> list[float]:
    """Entropy per equal slice of `data`, for the fallback view's sparkline."""
    if not data:
        return []
    buckets = max(1, min(buckets, len(data)))
    step = len(data) / float(buckets)
    return [shannon_entropy(data[int(i * step):max(int((i + 1) * step),
                                                   int(i * step) + 1)])
            for i in range(buckets)]


def describe(res: Resource) -> str:
    """Plain-text fact sheet used by the Hex tab and by any tab with no decoder."""
    h = res.header
    man = h.get("manifest", {})
    lines = [
        f"name              {res.name}",
        f"manifest name     {man.get('name', '?')}"
        + ("   (truncated to 15 chars)" if man.get("name") != res.name else ""),
        f"index             {res.index}",
        f"resource_id       0x{res.resource_id:04X}   ({res.kind}"
        f" / {h.get('class_label', '?')})",
        f"build_version     {h.get('build_version', 0)}",
        "",
        f"flash_start       0x{res.flash_start:06X}",
        f"size              {res.size} bytes (0x{res.size:X})",
        f"header +0x04 size {h.get('size', 0)} (0x{h.get('size', 0):X})"
        + ("" if h.get("size") == res.size else "   MISMATCH vs manifest"),
        f"magic             0x{h.get('magic', 0):08X}"
        + ("  ok" if h.get("magic_ok") else "  WRONG"),
        f"word08            0x{h.get('word08', 0):08X}"
        f"  -> crc16=0x{h.get('crc16', 0):04X}, bit31={int(h.get('flag_bit31', False))}"
        " (believed 'load into RAM')",
        f"CRC-16/X-25       residue over whole record = "
        f"{crc16_x25(res.raw) if res.raw else -1}"
        + ("   OK" if res.crc_ok() else "   FAIL"),
        "",
        f"payload           {len(res.payload)} bytes at record +0x{HEADER_SIZE:02X}",
        f"+0x3C uncompressed_size  {h.get('uncompressed_size', 0)}"
        f" (0x{h.get('uncompressed_size', 0):X})",
        f"compression       " + ("zlib (deflate)" if res.compressed else "none / raw"),
    ]
    if res.compressed:
        try:
            inflated = res.data()
            ratio = len(res.payload) / float(len(inflated) or 1)
            lines.append(f"inflates to       {len(inflated)} bytes "
                         f"(ratio {ratio:.3f})")
        except ValueError as exc:
            lines.append(f"inflate FAILED    {exc}")
    if "task" in h:
        t = h["task"]
        lines += [
            "",
            "task descriptor (code records only)",
            f"  priority        {t['priority']}",
            f"  entry           0x{t['entry']:08X}",
            f"  stack / queue   {t['stack']} / {t['queue']}",
            f"  flash           0x{t['flash_start']:08X}..0x{t['flash_end']:08X}",
            f"  ram             0x{t['ram_start']:08X}..0x{t['ram_end']:08X}",
        ]
    lines += [
        "",
        f"manifest flags    0x{man.get('flags', 0):04X}"
        + ("  (bit0 set = valid)" if man.get("flags", 0) & 1 else "  bit0 CLEAR"),
        f"manifest crc16    0x{man.get('crc16', 0):04X}",
        f"entropy           {shannon_entropy(res.payload[:0x10000]):.3f} bits/byte"
        " over the first 64 KiB of payload",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    import sys as _s

    default = "orig/GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin"
    target = _s.argv[1] if len(_s.argv) > 1 else default
    fw = load_firmware(target)
    print(f"loaded {fw.path}")
    print(f"  {fw.summary()}")
    print(f"  build_info: count={fw.build_info.get('count')} "
          f"version table entries={len(fw.build_info.get('versions', {}))}")
    counts: dict = {}
    for r in fw.resources:
        counts[r.kind] = counts.get(r.kind, 0) + 1
    print("  by kind:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    bad = [r for r in fw.resources if not r.crc_ok()]
    print(f"  CRC failures: {len(bad)}")
    zbad = []
    for r in fw.resources:
        if r.compressed:
            try:
                r.data()
            except ValueError as exc:
                zbad.append(f"{r.name}: {exc}")
    print(f"  compressed records: "
          f"{sum(1 for r in fw.resources if r.compressed)}, inflate failures: "
          f"{len(zbad)}")
    for line in zbad[:5]:
        print("    ", line)
    if fw.problems:
        print(f"  problems: {len(fw.problems)}")
        for p in fw.problems[:5]:
            print("    ", p)
    sample = next(r for r in fw.resources if r.kind == "bitmap")
    print("\n--- describe(", sample.name, ") ---")
    print(describe(sample))
