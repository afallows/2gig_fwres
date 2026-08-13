"""Auditable patch ledger.

Every byte this project changes goes through `Ledger.write()` with a reason and a
defect ID. Nothing is written twice without an explicit override, nothing is written
outside a region that was declared writable, and the final report can account for
every differing byte against the stock image. That accounting is the only defence
against the failure mode that produced most of the defects in the first build:
a silent, plausible-looking write in the wrong place.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field


@dataclass
class Patch:
    at: int
    before: bytes
    after: bytes
    reason: str
    defect: str = ""
    stage: str = ""

    @property
    def size(self) -> int:
        return len(self.after)

    @property
    def end(self) -> int:
        return self.at + self.size


class LedgerError(RuntimeError):
    pass


class Ledger:
    def __init__(self, base: bytes):
        self.base = base
        self.patches: list[Patch] = []
        self._claimed: dict[int, Patch] = {}
        self._regions: list[tuple[int, int, str]] = []
        self.stage = ""

    # -- region policy -------------------------------------------------------
    def allow(self, start: int, end: int, why: str) -> None:
        """Declare a byte range as legitimately writable."""
        self._regions.append((start, end, why))

    def _check_region(self, at: int, size: int) -> None:
        for s, e, _ in self._regions:
            if s <= at and at + size <= e:
                return
        raise LedgerError(
            f"write to 0x{at:X}..0x{at + size:X} is outside every declared region; "
            f"declare it with Ledger.allow() and say why"
        )

    # -- writing -------------------------------------------------------------
    def write(self, image, at: int, data: bytes, reason: str,
              defect: str = "", overwrite: bool = False) -> None:
        size = len(data)
        self._check_region(at, size)
        for off in range(at, at + size):
            prior = self._claimed.get(off)
            if prior is not None and not overwrite:
                raise LedgerError(
                    f"0x{off:X} already written by: {prior.reason!r} "
                    f"(at 0x{prior.at:X}); pass overwrite=True if that is intended"
                )
        before = bytes(image.data[at:at + size])
        image.data[at:at + size] = data
        p = Patch(at=at, before=before, after=bytes(data), reason=reason,
                  defect=defect, stage=self.stage)
        self.patches.append(p)
        for off in range(at, at + size):
            self._claimed[off] = p

    def write_word(self, image, at: int, word: int, reason: str,
                   defect: str = "", overwrite: bool = False) -> None:
        self.write(image, at, struct.pack("<I", word & 0xFFFFFFFF), reason, defect, overwrite)

    def write_half(self, image, at: int, value: int, reason: str,
                   defect: str = "", overwrite: bool = False) -> None:
        self.write(image, at, struct.pack("<H", value & 0xFFFF), reason, defect, overwrite)

    # -- accounting ----------------------------------------------------------
    def diff_regions(self, image) -> list[tuple[int, int]]:
        """Contiguous (start, end) runs where the image differs from stock."""
        out, start = [], None
        cur = image.data
        for i in range(len(self.base)):
            if cur[i] != self.base[i]:
                if start is None:
                    start = i
            elif start is not None:
                out.append((start, i))
                start = None
        if start is not None:
            out.append((start, len(self.base)))
        return out

    def unaccounted(self, image) -> list[tuple[int, int]]:
        """Differing byte runs that no ledger entry claims.

        Non-empty means something wrote outside the ledger — always a bug.
        """
        bad, start = [], None
        cur = image.data
        for i in range(len(self.base)):
            differs = cur[i] != self.base[i]
            claimed = i in self._claimed
            if differs and not claimed:
                if start is None:
                    start = i
            elif start is not None:
                bad.append((start, i))
                start = None
        if start is not None:
            bad.append((start, len(self.base)))
        return bad

    def by_stage(self) -> dict[str, list[Patch]]:
        out: dict[str, list[Patch]] = {}
        for p in self.patches:
            out.setdefault(p.stage or "(unstaged)", []).append(p)
        return out

    def summary(self) -> dict:
        changed = sum(p.size for p in self.patches)
        return {
            "patches": len(self.patches),
            "bytes_written": changed,
            "stages": {k: len(v) for k, v in self.by_stage().items()},
            "defects_addressed": sorted({p.defect for p in self.patches if p.defect}),
        }

    def report_lines(self) -> list[str]:
        lines = []
        for stage, patches in self.by_stage().items():
            lines.append(f"## {stage}")
            for p in sorted(patches, key=lambda x: x.at):
                tag = f"[{p.defect}] " if p.defect else ""
                if p.size <= 8:
                    lines.append(
                        f"  0x{p.at:06X} {p.before.hex():<16} -> {p.after.hex():<16} {tag}{p.reason}"
                    )
                else:
                    lines.append(
                        f"  0x{p.at:06X} +0x{p.size:X} bytes {tag}{p.reason}"
                    )
        return lines
