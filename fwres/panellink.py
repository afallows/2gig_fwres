"""fwres.panellink - 2GIG GC2/GC2e panel service-port protocol (standard library only).

This is the wire protocol RFLASHD v2.31 speaks to a GC2 over the panel's UART
service header. It was recovered from Eltima Serial Port Monitor captures of a
complete 1.19.3.1 reflash, cross-checked field by field against the command
reference spreadsheet, and every framing constant below is verified by a test
vector in `selftest()`.

FRAMING
-------
    7E | <stuffed: len_lo len_hi | payload | crc_lo crc_hi> | 7E

`len` is the payload length (the command byte and everything after it, not the
CRC and not the flags). The CRC is **CRC-16/X-25** -- poly 0x1021 reflected,
init 0xFFFF, refin/refout true, xorout 0xFFFF -- taken over the payload only
(the two length bytes are NOT covered) and stored little-endian.

Everything between the flags is then **byte-stuffed, HDLC style**: 0x7E and
0x7D are each sent as 0x7D followed by the byte XOR 0x20. Length field, payload
and CRC are all stuffed; only the two flags are literal. A frame therefore
never contains a raw 0x7E, which is what makes flag-to-flag scanning correct.

This is easy to miss. Every short command -- the knock, a read, an erase, even
the 72-byte panel-data write -- happens to contain no 0x7E or 0x7D, so it is
byte-identical whether or not you stuff it. Only a WRITE carrying 4 KiB of
firmware data reliably contains one, and an unstuffed one is silently dropped
by the panel: the erase is acknowledged, the write is not. Verified against
1593 captured WRITE frames whose unstuffed payloads match the 1.19.3.1 image
byte for byte, with 0x7D and 0x7E the only values ever escaped.

ENTERING DIAGNOSTICS
--------------------
The panel's bootloader listens for a short window during power-up. The host
"knocks" by sending CONNECT (0x01) continuously until the panel answers
ACK(0x01); RFLASHD sent 164 knocks over 4.9 s before the panel replied. Miss the
window and the knock is simply ignored forever -- that is exactly what the
"RFlash Aborted" capture shows (652 knocks, no reply). So: start knocking, THEN
power-cycle the panel.

ERASE END ADDRESS IS EXCLUSIVE
------------------------------
`erase(0x7F1229, 0x7F1229)` is a zero-length no-op. The command reference has a
note reading "OLD command didn't erase single byte" against exactly that frame;
this is why. Ranges here are always [start, end).

NOR WRITE SEMANTICS
-------------------
The code NOR only clears bits on write (1 -> 0). Changing a byte that is not
0xFF requires erasing its sector first, and erase granularity is a whole 4 KiB
sector -- not the byte range you ask for. Every config edit therefore goes
through a read / modify / erase / write / verify cycle over the whole enclosing
sector (`write_config()`), never a bare write. All four editable items --
installer code, user codes, customer code and the panel-data block -- live in
the single sector at 0x007F1000, so one cycle covers any combination of them.
"""

from __future__ import annotations

import os
import struct
import sys
import time
import zlib

# --------------------------------------------------------------------- framing

FLAG = 0x7E
ESCAPE = 0x7D
ESCAPE_XOR = 0x20

#: Longest unstuffed payload the protocol produces. Observed maxima are 4104
#: bytes transmitted (a 4 KiB WRITE) and 2049 received (a 2 KiB READ reply).
MAX_PAYLOAD = 0x2000
#: Worst case on the wire: every byte escaped, plus both flags.
MAX_FRAME = 2 * (MAX_PAYLOAD + 4) + 2


def _stuff(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        if b == FLAG or b == ESCAPE:
            out.append(ESCAPE)
            out.append(b ^ ESCAPE_XOR)
        else:
            out.append(b)
    return bytes(out)


def _unstuff(data: bytes):
    """Reverse the stuffing. None if it ends mid-escape (truncated frame)."""
    out = bytearray()
    esc = False
    for b in data:
        if esc:
            out.append(b ^ ESCAPE_XOR)
            esc = False
        elif b == ESCAPE:
            esc = True
        else:
            out.append(b)
    return None if esc else bytes(out)


def crc16_x25(data: bytes) -> int:
    """CRC-16/X-25 over `data`. Verified against 19 reference frames."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if (crc & 1) else crc >> 1
    return crc ^ 0xFFFF


def crc16_mcrf4xx(data: bytes) -> int:
    """CRC-16/MCRF4XX over `data` -- the one the panel's config_info uses.

    Identical to `crc16_x25` except the result is NOT inverted at the end. The
    two are easy to confuse: use this one for config_info (see ADDR_CONFIG_CRC)
    and `crc16_x25` for UART frames and firmware-manifest records.
    """
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if (crc & 1) else crc >> 1
    return crc


def config_crc_of_sector(sector: bytes) -> int:
    """The config_info CRC implied by a 4 KiB sector image based at 0x7F1000.

    `sector` must be the whole CONFIG_SECTOR as `read_config_sector()` returns
    it. Returns the value that belongs at ADDR_CONFIG_CRC for those contents.
    """
    if len(sector) < SECTOR_SIZE:
        raise ValueError(f"need a whole {SECTOR_SIZE}-byte config sector, "
                         f"got {len(sector)}")
    off = CONFIG_CRC_START - CONFIG_SECTOR
    return crc16_mcrf4xx(sector[off:off + CONFIG_CRC_LEN])


def config_crc_stored_in_sector(sector: bytes) -> int:
    """The CRC currently recorded in a config-sector image."""
    off = ADDR_CONFIG_CRC - CONFIG_SECTOR
    return int.from_bytes(sector[off:off + LEN_CONFIG_CRC], "little")


def build_frame(payload: bytes) -> bytes:
    """Wrap a payload in the panel's framing. `payload[0]` is the command."""
    if not payload:
        raise ValueError("empty payload")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload too long: {len(payload)}")
    crc = crc16_x25(payload)
    body = struct.pack("<H", len(payload)) + payload + struct.pack("<H", crc)
    return bytes([FLAG]) + _stuff(body) + bytes([FLAG])


def parse_frame(buf: bytes, pos: int = 0):
    """Try to read one frame out of `buf` at `pos`.

    Returns (payload, next_pos), or (None, advance) when there is no complete
    valid frame here -- `advance` is how far the caller should skip. A short
    buffer returns (None, pos) so the caller knows to read more rather than
    discard a frame that is merely still arriving.

    Stuffing guarantees no raw 0x7E inside a frame, so the closing flag is
    simply the next 0x7E. `next_pos` is that flag's own index, not one past
    it: back-to-back frames may share a flag, and starting the next scan on it
    handles both the shared and the separated case (a doubled flag yields an
    empty frame, which is skipped).
    """
    n = len(buf)
    if pos >= n:
        return None, pos
    if buf[pos] != FLAG:
        return None, pos + 1
    end = buf.find(FLAG, pos + 1)
    if end == -1:
        # Still arriving -- unless it has already run past any legal frame,
        # in which case this 0x7E was noise and we must not stall on it.
        return None, (pos + 1 if n - pos > MAX_FRAME else pos)
    if end == pos + 1:
        return None, pos + 1                   # empty frame / doubled flag
    body = _unstuff(buf[pos + 1:end])
    if body is None or len(body) < 4:
        return None, pos + 1
    length = body[0] | (body[1] << 8)
    if length == 0 or length != len(body) - 4:
        return None, pos + 1
    payload = body[2:2 + length]
    crc = body[2 + length] | (body[3 + length] << 8)
    if crc16_x25(payload) != crc:
        return None, pos + 1
    return bytes(payload), end


# -------------------------------------------------------------------- commands

CMD_CONNECT       = 0x01   # knock; panel answers ACK(0x01) when in bootloader
CMD_TARGET_INFO   = 0x03   # -> 0x82
CMD_WRITE         = 0x0A   # addr4 len2 flag1 data
CMD_RESET         = 0x0B   # bootloader reset
CMD_READ          = 0x0D   # addr4 len2 -> 0x85 + data
CMD_RES_INFO      = 0x12   # -> 0x86
CMD_ACK_BLOCK     = 0x14   # seq1; pulls the next 0x88 block
CMD_WRITE_ZLIB    = 0x16   # addr4 complen2 flag1 zlib
CMD_ERASE         = 0x18   # flag1 start4 end4   (end exclusive)
CMD_READ_INFO     = 0x1A   # addr4 len2 -> 0x8C + addr4 + data
CMD_FLASH_INFO    = 0x1F   # -> 0x8E

RSP_ACK           = 0x80   # 0x80 <echoed command byte>
RSP_TARGET_INFO   = 0x82
RSP_READ          = 0x85   # 0x85 + data
RSP_RES_INFO      = 0x86
RSP_BLOCK         = 0x88
RSP_READ_INFO     = 0x8C   # 0x8C + addr4 + data
RSP_FLASH_INFO    = 0x8E

COMMAND_NAMES = {
    CMD_CONNECT: "CONNECT", CMD_TARGET_INFO: "TARGET_INFO", CMD_WRITE: "WRITE",
    CMD_RESET: "BOOTLOADER_RESET", CMD_READ: "READ", CMD_RES_INFO: "RESOURCE_INFO",
    CMD_ACK_BLOCK: "ACK_BLOCK", CMD_WRITE_ZLIB: "WRITE_ZLIB", CMD_ERASE: "ERASE",
    CMD_READ_INFO: "READ_INFO", CMD_FLASH_INFO: "FLASH_INFO",
    RSP_ACK: "ACK", RSP_TARGET_INFO: "R_TARGET_INFO", RSP_READ: "R_READ",
    RSP_RES_INFO: "R_RESOURCE_INFO", RSP_BLOCK: "R_BLOCK",
    RSP_READ_INFO: "R_READ_INFO", RSP_FLASH_INFO: "R_FLASH_INFO",
}


def frame_read(addr: int, length: int) -> bytes:
    return build_frame(struct.pack("<BIH", CMD_READ, addr, length))


def frame_write(addr: int, data: bytes) -> bytes:
    return build_frame(struct.pack("<BIHB", CMD_WRITE, addr, len(data), 0) + data)


def frame_write_zlib(addr: int, raw: bytes, level: int = 9) -> bytes:
    comp = zlib.compress(raw, level)
    return build_frame(struct.pack("<BIHB", CMD_WRITE_ZLIB, addr, len(comp), 0) + comp)


def frame_erase(start: int, end: int) -> bytes:
    """Erase [start, end). `end` is exclusive -- start == end erases nothing."""
    return build_frame(struct.pack("<BBII", CMD_ERASE, 0, start, end))


def frame_simple(cmd: int) -> bytes:
    return build_frame(bytes([cmd]))


# ------------------------------------------------------------------ memory map

FLASH_SIZE      = 0x800000     # SST39VF6401B, 8 MiB
IMAGE_SIZE      = 0x7B8000     # firmware container; 0x7B8000..0x800000 is spare
SECTOR_SIZE     = 0x1000       # 4 KiB uniform sectors
RESTABLE_START  = 0x008000
RESTABLE_END    = 0x010000

#: The 288 KiB above the firmware container is NOT padding. It holds per-unit
#: panel data written by the panel itself: touchscreen calibration, zones,
#: users, Z-Wave node/scene tables, panel config. A firmware build file ends
#: exactly where this begins, so writing a full-device image whose tail is
#: 0xFF- or zero-filled destroys the panel's configuration.
#: It starts on a 4 KiB sector boundary (sector 1976), so it can be erased and
#: written without touching a single firmware sector.
PANEL_DATA_START = IMAGE_SIZE      # 0x7B8000
PANEL_DATA_END   = FLASH_SIZE      # 0x800000

#: Objects in the panel-data region, for reporting. `calibration_info` is the
#: one that bites first: lose it and the panel boots, lights up and talks, but
#: ignores every screen press.
PANEL_DATA_OBJECTS = [
    ("zwave_node_table",   0x7B8000, 0x15D80),
    ("user_message_entry", 0x7CE000, 0x02000),
    ("zwave_scene_table",  0x7D0000, 0x10000),
    ("calibration_info",   0x7F0000, 0x00078),
    ("panel_info",         0x7F1000, 0x00014),
    ("config_info",        0x7F1014, 0x00400),
    ("eb",                 0x7F12E0, 0x00058),
    ("user_info",          0x7F1414, 0x00400),
    ("zone_info",          0x7F2004, 0x011D0),
]

#: Every editable config item lives in this one 4 KiB sector, so a single
#: read/erase/write cycle can carry any mix of them.
CONFIG_SECTOR   = 0x7F1000

#: The 64 KiB at the top of the device (sectors 2032-2047) holds everything the
#: UI calls "the config area": calibration_info, panel_info, config_info, eb,
#: user_info and zone_info. It is what the "Back up config area" button reads.
CONFIG_AREA_START = 0x7F0000
CONFIG_AREA_END   = FLASH_SIZE

ADDR_INSTALLER_CODE = 0x7F1153   # 4 digits, or 6 in 6-digit mode
ADDR_PANEL_DATA     = 0x7F1224   # 64 bytes; customer code is byte 5 of it
ADDR_CUSTOMER_CODE  = 0x7F1229   # 1 byte  (== ADDR_PANEL_DATA + 5)
ADDR_USER_CODES     = 0x7F1410   # 1024 bytes -- the CAPTURED READ WINDOW only
ADDR_HOME_ID        = 0x7F0034   # 4 bytes, u32 LE (Z-Wave home ID / serial)

#: ------------------------------------------------------------------------
#: user_info -- the real user-code records
#: ------------------------------------------------------------------------
#: `ADDR_USER_CODES` above is the address of a captured RFLASHD READ frame and
#: is kept because that capture pins the framing test. It is NOT where the
#: records start: it is four bytes early, so a 0x400 read from it also truncates
#: the last record. Decode from ADDR_USER_INFO instead.
#:
#: Authority (GC2E V1.24): eight literal-pool references to 0x007F1414 and none
#: at all to 0x007F1410. The access at 0x1C9EC8 computes the record address as
#:     mov r2, r4 ; lsl r2, r2, #4 ; ldr ip, =0x007F1414 ; add r2, r2, ip
#: so records are 16 bytes (`lsl #4`), and `add r3, r2, #8` is the code, printed
#: with "%2d  %4s  %02X %02X %02X %02X" (0x1E8730) -- a 4-character string plus
#: four attribute bytes. The enumeration at 0x1C9F24 is `cmp r4, #0x40`, so
#: there are 64 slots: 64 * 16 == 0x400, exactly filling the block and ending at
#: the config CRC. The factory-default user 1 is `01 00 00 00 ... 31 31 31 31`,
#: which puts its code at 0x7F141C == 0x7F1414+8.
ADDR_USER_INFO      = 0x7F1414
USER_REC_SIZE       = 16
USER_SLOTS          = 64
LEN_USER_INFO       = USER_REC_SIZE * USER_SLOTS      # 0x400
USER_FLAG_OFF       = 0x00   # 1 = in use / enabled; 0 = free slot
USER_CODE_OFF       = 0x08   # 4 or 6 ASCII digits, see code_length()
USER_SLOT_SPECIAL   = 8      # db_set_defaults gives this slot its own code

#: Code length. GC2E firmware has a 6-digit mode; GC2 1.19.x is 4-digit only.
#: GC2E keeps the mode in the byte at config_info+0x37D: 0 is 4 digits, 1 is 6.
#:
#: Authority (GC2E V1.24): get_pin_length (0x0EE4F8) returns 6 or 4 from that
#: byte, and the installer check at 0x0F43A8 copies that many bytes from
#: 0x7F1153. The mode change at 0x02F620 shows the layout: going to 6 digits it
#: appends "11" at code+4 in the installer field and in every user record that
#: is in use, and going back to 4 it zeroes code+4 and code+5. So digits 5 and 6
#: directly follow digit 4 in both places.
CODE_LEN_4          = 4
CODE_LEN_6          = 6
ADDR_CODE_LEN_FLAG  = 0x7F1391

#: 1.19.x never reads that byte, so it can be left at 1 on a panel that went
#: from GC2E back to factory firmware, and six digits there would lock the
#: installer out. The flag is therefore only believed when the firmware has the
#: `ldrb r0, [r8, #0x37d]` of get_pin_length at this address. It is there in
#: GC2E V1.24 and builds derived from it, and in neither 1.19.3.1 nor 1.19.4.
ADDR_PIN_LEN_CODE   = 0x0EE500
PIN_LEN_CODE        = bytes.fromhex("7D03D8E5")

#: The rest of the user record after the code (+0x0C in 4-digit mode, +0x0E in
#: 6-digit mode) is printed by the firmware's user listing. Its meaning has not
#: been traced, so it is carried across unchanged.

#: ------------------------------------------------------------------------
#: config_info integrity CRC
#: ------------------------------------------------------------------------
#: The firmware validates config_info at init and *defaults the whole
#: structure* if the CRC does not match -- the console prints
#: "CRC mismatch  0x%04X  !=  0x%04X" (string 0x089560) and the panel comes up
#: with factory config. Any edit inside the protected span therefore MUST be
#: followed by a recomputed CRC in the same sector write.
#:
#: Authority: the validator in GC2E V1.24 at 0x02CCA8 computes the span
#: arithmetically rather than from a constant --
#:     ldr r1, =0x007F1814 ; ldr r2, =0x007F1000 ; sub r1, r1, r2  -> 0x814
#:     ldr r0, =0x007F1000 ; bl <crc>                              -> crc(start, len)
#: and compares the result against the u16 at 0x7F1814 (0x02CDA4..0x02CDB0).
#: So the span starts at the 0x14-byte HEADER (0x7F1000), not at the
#: config_info data (0x7F1014), and runs up to but excluding the CRC itself.
#:
#: The algorithm is CRC-16 poly 0x8408 reflected, init 0xFFFF, xorout 0x0000
#: (MCRF4XX) -- NOT the CRC-16/X-25 used for the UART framing and the firmware
#: manifest, which differs only in the final xor. Confirmed against real
#: panel dumps.
ADDR_CONFIG_CRC     = 0x7F1814   # 2 bytes, u16 LE
LEN_CONFIG_CRC      = 2
CONFIG_CRC_START    = 0x7F1000   # the header, NOT the 0x7F1014 data base
CONFIG_CRC_LEN      = ADDR_CONFIG_CRC - CONFIG_CRC_START   # 0x814

#: Sensor-UART default/fallback baud, a 4-byte u32 LE inside config_info
#: (config base 0x7F1014 + offset 0x260). The firmware validates it (func
#: 0x4d908) against the fixed whitelist below; the stored word is simply the
#: baud rate as an integer (e.g. 19200 -> 0x00004B00 -> bytes 00 4B 00 00). An
#: invalid or blank word makes the firmware fall back to 115200.
ADDR_SENSOR_UART_BAUD = 0x7F1274   # 4 bytes, u32 LE
LEN_SENSOR_UART_BAUD  = 4
SENSOR_UART_BAUDS     = (9600, 19200, 38400, 57600, 115200, 230400, 460800)

LEN_PANEL_DATA      = 64
LEN_USER_CODES      = 0x400

#: ------------------------------------------------------------------------
#: Restorable panel-data regions
#: ------------------------------------------------------------------------
#: A previously saved .bin of one of these can be written back WITHOUT a full
#: firmware reflash. Every one of them lies wholly inside the panel-data region
#: 0x7B8000..0x800000, which is the only place this path is ever allowed to
#: write: the firmware container below 0x7B8000 is out of bounds by
#: construction, so a restore can never touch a firmware sector.
#:
#: Authority for the boundaries:
#:   * 0x7B8000..0x800000 (0x48000, 294,912 B, sectors 1976-2047) --
#:     MANUAL_JTAG_BACKUP_RESTORE.md 1.3 "Address map" and 4.2, CP1_RECOVERY_
#:     PROCEDURE.md A7, GC2_SERVICE_PROTOCOL.md "Memory map", and
#:     PANEL_DATA_REGION_HANDOVER.md. It is also exactly the span the Diagnostics
#:     tab's "Write configuration data" reflash checkbox programs
#:     (`reflash(write_config=True)` -> PANEL_DATA_START..PANEL_DATA_END).
#:   * 0x7F0000..0x800000 -- the range the tab's "Back up config area" button
#:     already reads; holds calibration_info .. zone_info.
#:   * 0x7F1000..0x7F2000 -- CONFIG_SECTOR, the sector `write_config()` edits.
#:   * 0x7F1410 +0x400 -- ADDR_USER_CODES, from a captured RFLASHD READ frame.
#:     Deliberately NOT sector-aligned, so restoring it exercises the
#:     read-modify-write path that preserves the rest of its sector.
class RestoreRegion(tuple):
    """One restorable panel-data region: (key, label, start, length)."""

    __slots__ = ()

    def __new__(cls, key, label, start, length):
        return tuple.__new__(cls, (key, label, int(start), int(length)))

    key    = property(lambda self: self[0])
    label  = property(lambda self: self[1])
    start  = property(lambda self: self[2])
    length = property(lambda self: self[3])

    @property
    def end(self) -> int:
        """Exclusive end address."""
        return self.start + self.length

    @property
    def erase_start(self) -> int:
        """First byte of the first sector the region touches."""
        return self.start - (self.start % SECTOR_SIZE)

    @property
    def erase_end(self) -> int:
        """Exclusive end of the last sector the region touches."""
        return ((self.end + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE

    @property
    def sectors(self) -> int:
        return (self.erase_end - self.erase_start) // SECTOR_SIZE

    @property
    def aligned(self) -> bool:
        """True when the region fills its sectors exactly (no partial sector)."""
        return self.start == self.erase_start and self.end == self.erase_end

    def describe(self) -> str:
        return (f"{self.label}: 0x{self.start:06X}-0x{self.end:06X}, "
                f"{self.length} bytes ({self.length / 1024:.0f} KiB), "
                f"sector{'s' if self.sectors != 1 else ''} "
                f"{self.erase_start // SECTOR_SIZE}"
                + (f"-{self.erase_end // SECTOR_SIZE - 1}" if self.sectors > 1 else "")
                + ("" if self.aligned else " (partially covered - the rest of the "
                                           "sector is preserved)"))

    def __repr__(self) -> str:                    # pragma: no cover - debug aid
        return f"<RestoreRegion {self.key} 0x{self.start:06X}+{self.length}>"


#: Default first: it is the whole panel-data region, the same span the
#: "Write configuration data" reflash checkbox programs, and the same span the
#: JTAG procedure dumps as `paneldata.bin` (`dump_image ... 0x007B8000
#: 0x00048000`, MANUAL_JTAG_BACKUP_RESTORE.md 4.2).
RESTORE_REGIONS = (
    RestoreRegion("panel_data", "Panel data - whole region (config + user data)",
                  PANEL_DATA_START, PANEL_DATA_END - PANEL_DATA_START),
    RestoreRegion("config_area", "Config area (calibration, config, users, zones)",
                  CONFIG_AREA_START, CONFIG_AREA_END - CONFIG_AREA_START),
    RestoreRegion("config_sector", "Config sector (installer/user codes, panel config)",
                  CONFIG_SECTOR, SECTOR_SIZE),
    RestoreRegion("user_codes", "User codes block only",
                  ADDR_USER_CODES, LEN_USER_CODES),
)

DEFAULT_RESTORE_REGION = RESTORE_REGIONS[0].key


def get_restore_region(key) -> RestoreRegion:
    """Look a region up by key, or pass a RestoreRegion straight through."""
    if isinstance(key, RestoreRegion):
        return key
    for region in RESTORE_REGIONS:
        if region.key == key or region.label == key:
            return region
    raise PanelError(f"unknown panel-data region {key!r} - known regions: "
                     + ", ".join(r.key for r in RESTORE_REGIONS))


def region_for(addr: int, length: int):
    """The restorable region that wholly contains [addr, addr+length), or None."""
    if length <= 0:
        return None
    for region in RESTORE_REGIONS:
        if addr >= region.start and addr + length <= region.end:
            return region
    return None


def check_region_bounds(addr: int, length: int) -> RestoreRegion:
    """Require [addr, addr+length) to lie entirely inside a restorable region.

    This is the restore path's own guard. It is deliberately independent of the
    firmware-reflash guard (which refuses images carrying data above
    0x7B8000): that one protects the firmware path, this one protects
    everything below 0x7B8000 from the panel-data path. Nothing outside
    0x7B8000..0x800000 can ever satisfy it, because every listed region is
    inside that span.
    """
    if length <= 0:
        raise PanelError(f"refusing a zero/negative length write ({length})")
    if addr < PANEL_DATA_START or addr + length > PANEL_DATA_END:
        raise PanelError(
            f"0x{addr:06X}+{length} (to 0x{addr + length:06X}) is outside the "
            f"panel-data region 0x{PANEL_DATA_START:06X}-0x{PANEL_DATA_END:06X}. "
            f"The panel-data restore path never writes a byte below "
            f"0x{PANEL_DATA_START:06X} - that is firmware.")
    region = region_for(addr, length)
    if region is None:
        raise PanelError(
            f"0x{addr:06X}+{length} does not lie inside any single restorable "
            f"region ("
            + "; ".join(f"{r.key} 0x{r.start:06X}-0x{r.end:06X}"
                        for r in RESTORE_REGIONS) + ")")
    return region


def region_erase_span(region) -> tuple:
    """The sector-aligned [start, end) that must be erased to rewrite `region`.

    Re-checked against the panel-data bounds: an erase span is the thing that
    actually destroys data, so it -- not just the region -- has to be in bounds.
    """
    region = get_restore_region(region)
    start, end = region.erase_start, region.erase_end
    if start < PANEL_DATA_START or end > PANEL_DATA_END:
        raise PanelError(
            f"the erase span for {region.key} (0x{start:06X}-0x{end:06X}) "
            f"leaves the panel-data region - refusing")
    return start, end


def region_payload(region, data: bytes, source: str = "") -> dict:
    """Validate a file's bytes against a region and return what to write.

    Accepts exactly two shapes and nothing else:

      * a file exactly `region.length` bytes -> written as-is;
      * a whole-flash / larger dump that is absolutely addressed from 0, and
        long enough to contain the region's absolute range -> the region is
        sliced out of it at `region.start`.

    Anything else is refused rather than padded or truncated: padding the
    panel-data region with 0xFF is precisely what wipes a panel
    (PANEL_DATA_REGION_HANDOVER.md).
    """
    region = get_restore_region(region)
    check_region_bounds(region.start, region.length)
    name = source or "the file"
    n = len(data)
    if n == region.length:
        return {"region": region, "data": bytes(data), "sliced": False,
                "file_bytes": n, "offset": 0}
    if n > FLASH_SIZE:
        raise PanelError(
            f"{name} is {n} bytes, larger than the {FLASH_SIZE}-byte flash "
            f"device. That is not a dump of this panel - refusing.")
    if n >= region.end:
        return {"region": region, "data": bytes(data[region.start:region.end]),
                "sliced": True, "file_bytes": n, "offset": region.start}
    raise PanelError(
        f"{name} is {n} bytes. For '{region.label}' this path accepts either "
        f"exactly {region.length} bytes (0x{region.length:X}, the region on its "
        f"own) or a dump of at least 0x{region.end:06X} bytes addressed from 0 "
        f"(e.g. a whole {FLASH_SIZE}-byte flash image) so the region can be "
        f"sliced out at 0x{region.start:06X}. Refusing to pad or truncate - "
        f"padding this region is what erases a panel's configuration.")


#: Customer / dealer branding byte, from the command reference.
CUSTOMER_CODES = {
    0x00: "Vivint", 0x01: "2GIG", 0x02: "CPI",
    0x03: "Protectron", 0x04: "Monotronics", 0x05: "Slomins",
}

#: Largest read the panel was observed servicing in one frame (RFLASHD used
#: 0x800 for bulk reads and 0x400 for the user-code block).
MAX_READ = 0x800
#: RFLASHD programmed in 4 KiB blocks throughout.
WRITE_BLOCK = 0x1000


class PanelError(RuntimeError):
    """The panel refused, answered wrongly, or stopped answering."""


# ------------------------------------------------------------------- transport

def list_ports() -> list:
    """[(device, description)] for every serial port Windows knows about.

    Prefers pyserial's enumeration; falls back to the SERIALCOMM registry key,
    which is where Windows records every COM device and needs no dependency.
    """
    try:
        from serial.tools import list_ports as _lp       # type: ignore
        found = [(p.device, (p.description or p.device)) for p in _lp.comports()]
        if found:
            return sorted(found, key=_port_sort_key)
    except Exception:
        pass
    out = []
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             r"HARDWARE\DEVICEMAP\SERIALCOMM")
        try:
            i = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                out.append((str(value), str(name)))
                i += 1
        finally:
            winreg.CloseKey(key)
    except Exception:
        pass
    return sorted(out, key=_port_sort_key)


def _port_sort_key(item):
    dev = item[0]
    digits = "".join(c for c in dev if c.isdigit())
    return (int(digits) if digits else 0, dev)


class SerialPort:
    """Minimal 8N1 serial port.

    Uses pyserial when it is installed, otherwise talks to the Win32 API
    through ctypes so the tool works on a stock Python with nothing added.
    """

    def __init__(self, device: str, baud: int = 115200, timeout: float = 0.25):
        self.device = device
        self.baud = int(baud)
        self.timeout = timeout
        self._impl = None
        self._backend = ""
        self._open()

    # -- backends ----------------------------------------------------------
    def _open(self) -> None:
        try:
            import serial                                    # type: ignore
            self._impl = serial.Serial(self.device, self.baud, timeout=self.timeout,
                                       write_timeout=10.0)
            self._backend = "pyserial"
            return
        except ImportError:
            pass
        except Exception as exc:
            raise PanelError(f"cannot open {self.device}: {exc}") from exc
        self._impl = _Win32Serial(self.device, self.baud, self.timeout)
        self._backend = "win32"

    @property
    def backend(self) -> str:
        return self._backend

    def write(self, data: bytes) -> None:
        self._impl.write(data)

    def read(self, size: int = 4096) -> bytes:
        return self._impl.read(size)

    def reset_input(self) -> None:
        try:
            self._impl.reset_input_buffer()
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._impl.close()
        except Exception:
            pass


class _Win32Serial:
    """ctypes CreateFile/SetCommState wrapper - the no-dependency backend."""

    def __init__(self, device: str, baud: int, timeout: float):
        import ctypes
        from ctypes import wintypes
        self._ct = ctypes
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
        OPEN_EXISTING, INVALID = 3, ctypes.c_void_p(-1).value

        self._k32.CreateFileW.restype = wintypes.HANDLE
        self._k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                          wintypes.DWORD, ctypes.c_void_p,
                                          wintypes.DWORD, wintypes.DWORD,
                                          wintypes.HANDLE]
        self._declare(self._k32, ctypes, wintypes)
        self._wintypes = wintypes
        # COM10 and above need the \\.\ prefix; it is harmless for COM1-9.
        path = device if device.startswith("\\\\") else "\\\\.\\" + device
        h = self._k32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, 0, None,
                                  OPEN_EXISTING, 0, None)
        if h == INVALID or h is None:
            err = ctypes.get_last_error()
            hint = " (in use by another program?)" if err == 5 else ""
            raise PanelError(f"cannot open {device}: Win32 error {err}{hint}")
        self._h = h

        class DCB(ctypes.Structure):
            _fields_ = [("DCBlength", wintypes.DWORD), ("BaudRate", wintypes.DWORD),
                        ("_bits", wintypes.DWORD),
                        ("wReserved", wintypes.WORD), ("XonLim", wintypes.WORD),
                        ("XoffLim", wintypes.WORD), ("ByteSize", ctypes.c_byte),
                        ("Parity", ctypes.c_byte), ("StopBits", ctypes.c_byte),
                        ("XonChar", ctypes.c_char), ("XoffChar", ctypes.c_char),
                        ("ErrorChar", ctypes.c_char), ("EofChar", ctypes.c_char),
                        ("EvtChar", ctypes.c_char), ("wReserved1", wintypes.WORD)]

        class TIMEOUTS(ctypes.Structure):
            _fields_ = [("ReadIntervalTimeout", wintypes.DWORD),
                        ("ReadTotalTimeoutMultiplier", wintypes.DWORD),
                        ("ReadTotalTimeoutConstant", wintypes.DWORD),
                        ("WriteTotalTimeoutMultiplier", wintypes.DWORD),
                        ("WriteTotalTimeoutConstant", wintypes.DWORD)]

        dcb = DCB()
        dcb.DCBlength = ctypes.sizeof(DCB)
        if not self._k32.GetCommState(h, ctypes.byref(dcb)):
            self.close()
            raise PanelError(f"{device}: GetCommState failed "
                             f"({ctypes.get_last_error()})")
        dcb.BaudRate = baud
        dcb.ByteSize = 8
        dcb.Parity = 0            # NOPARITY
        dcb.StopBits = 0          # ONESTOPBIT
        # fBinary=1, everything else (flow control, DTR/RTS handshaking,
        # parity checking) off: the panel uses a plain 3-wire link.
        dcb._bits = 0x0001
        if not self._k32.SetCommState(h, ctypes.byref(dcb)):
            self.close()
            raise PanelError(f"{device}: SetCommState failed "
                             f"({ctypes.get_last_error()}) - baud {baud} refused?")

        # Ask for buffers comfortably larger than the biggest frame either way
        # (a 4 KiB WRITE is ~4109 bytes on the wire). Advisory: a driver may
        # ignore it, so this is a best-effort improvement over the default.
        self._k32.SetupComm(h, 16384, 16384)

        # WriteTotalTimeoutMultiplier is per byte: at 9600 baud a 4109-byte
        # frame needs 4.3 s, so a flat constant that suits 115200 would abort
        # a slow link mid-frame. 2 ms/byte covers every offered baud.
        to = TIMEOUTS(0, 0, max(1, int(timeout * 1000)), 2, 5000)
        self._k32.SetCommTimeouts(h, ctypes.byref(to))
        self._k32.PurgeComm(h, 0x000C)       # PURGE_RXCLEAR | PURGE_TXCLEAR

    @staticmethod
    def _declare(k32, ctypes, wintypes) -> None:
        """Pin argument types before any call.

        Without this ctypes marshals the HANDLE as a C int, which truncates a
        pointer-sized handle on 64-bit Python. Real handles are usually small
        enough to survive that, which makes it a bug that shows up rarely and
        looks like flaky hardware.
        """
        H, D, BOOL, LP = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.c_void_p
        for fn, args in (
                (k32.GetCommState, [H, LP]),
                (k32.SetCommState, [H, LP]),
                (k32.SetCommTimeouts, [H, LP]),
                (k32.PurgeComm, [H, D]),
                (k32.SetupComm, [H, D, D]),
                (k32.CloseHandle, [H]),
                (k32.ReadFile, [H, LP, D, LP, LP]),
                (k32.WriteFile, [H, LP, D, LP, LP]),
        ):
            fn.argtypes = args
            fn.restype = BOOL

    def write(self, data: bytes) -> None:
        buf = self._ct.create_string_buffer(bytes(data), len(data))
        written = self._wintypes.DWORD(0)
        if not self._k32.WriteFile(self._h, buf, len(data),
                                   self._ct.byref(written), None):
            raise PanelError(f"write failed ({self._ct.get_last_error()})")
        if written.value != len(data):
            raise PanelError(f"short write: {written.value}/{len(data)} bytes")

    def read(self, size: int = 4096) -> bytes:
        buf = self._ct.create_string_buffer(size)
        got = self._wintypes.DWORD(0)
        if not self._k32.ReadFile(self._h, buf, size, self._ct.byref(got), None):
            raise PanelError(f"read failed ({self._ct.get_last_error()})")
        return buf.raw[:got.value]

    def reset_input_buffer(self) -> None:
        self._k32.PurgeComm(self._h, 0x0008)   # PURGE_RXCLEAR

    def close(self) -> None:
        h = getattr(self, "_h", None)
        if h:
            self._k32.CloseHandle(h)
            self._h = None


# ------------------------------------------------------------------ the link

class PanelLink:
    """A conversation with a GC2 bootloader on an open serial port.

    Not thread-safe: drive it from one worker thread and marshal results back
    to the UI thread, which is what `fwres.diagtab` does.
    """

    def __init__(self, port: SerialPort, log=None):
        self.port = port
        self._buf = bytearray()
        self._noise = bytearray()       # bytes that would not frame, for errors
        self._log = log or (lambda msg: None)
        self.target_info: dict = {}
        self.connected = False
        #: Payload bytes per WRITE. RFLASHD used 4096. A bootloader whose UART
        #: ring buffer is smaller than a full block silently drops the frame,
        #: which looks exactly like a dead panel, so `probe_write_block()` can
        #: lower this to whatever the panel actually accepts.
        self.block_size = WRITE_BLOCK

    # -- framing I/O -------------------------------------------------------
    def _pump(self, timeout: float) -> bool:
        """Read whatever has arrived. True if any new bytes landed."""
        deadline = time.time() + timeout
        grew = False
        while True:
            chunk = self.port.read(4096)
            if chunk:
                self._buf.extend(chunk)
                grew = True
                # A large reply arrives in pieces; keep draining while it flows.
                if len(chunk) >= 4096:
                    continue
            if grew or time.time() >= deadline:
                return grew
            time.sleep(0.002)

    def read_frame(self, timeout: float = 2.0):
        """Next valid frame's payload, or None on timeout."""
        deadline = time.time() + timeout
        while True:
            pos = 0
            while pos < len(self._buf):
                payload, nxt = parse_frame(self._buf, pos)
                if payload is not None:
                    del self._buf[:nxt]
                    return payload
                if nxt == pos:
                    break                      # incomplete; wait for more bytes
                pos = nxt
            if pos:
                # Keep what we threw away. "The panel said nothing" and "the
                # panel replied but the bytes would not frame" have completely
                # different causes (dead link vs wrong baud / dropped bytes),
                # and without this the error cannot tell them apart.
                self._noise.extend(self._buf[:pos])
                del self._buf[:pos]
                del self._noise[:-64]
            if time.time() >= deadline:
                return None
            self._pump(min(0.05, max(0.0, deadline - time.time())))

    def send(self, frame: bytes) -> None:
        self.port.write(frame)

    def drain(self, settle: float = 0.05) -> list:
        """Discard anything already buffered; return the frames dropped.

        Without this a command can be satisfied by a stale reply to the
        *previous* command -- a duplicate ACK left in the buffer makes a long
        erase look like it finished instantly, and the next write then lands
        while the panel is still busy.
        """
        stale = []
        self._pump(settle)
        while True:
            payload = self.read_frame(0.0)
            if payload is None:
                break
            stale.append(payload)
        self._buf.clear()
        self.port.reset_input()
        return stale

    def _diagnosis(self, seen: list) -> str:
        """Describe what actually came back, for an error message."""
        bits = []
        if seen:
            counts = {}
            for p in seen:
                key = (f"0x{p[0]:02x}"
                       + (f"/{p[1]:02x}" if p[0] == RSP_ACK and len(p) > 1 else ""))
                counts[key] = counts.get(key, 0) + 1
            bits.append("received " + ", ".join(f"{k} x{v}" if v > 1 else k
                                                for k, v in counts.items()))
        if self._noise:
            bits.append(f"{len(self._noise)} unframeable byte(s): "
                        f"{bytes(self._noise[:24]).hex(' ')}"
                        f"{' ...' if len(self._noise) > 24 else ''} "
                        f"(wrong baud, or bytes dropped mid-frame)")
        if not bits:
            bits.append("the panel sent nothing at all")
        return "; ".join(bits)

    def request(self, frame: bytes, want: int, timeout: float = 3.0,
                retries: int = 2) -> bytes:
        """Send, then wait for a reply whose command byte is `want`.

        Replies for a command we are no longer waiting on (a late duplicate
        ACK, say) are skipped rather than mistaken for ours.
        """
        seen: list = []
        for attempt in range(retries + 1):
            self._noise.clear()
            self.send(frame)
            deadline = time.time() + timeout
            while time.time() < deadline:
                payload = self.read_frame(max(0.05, deadline - time.time()))
                if payload is None:
                    break
                if payload[0] == want:
                    return payload
                seen.append(payload)
            if attempt < retries:
                self._log(f"  no 0x{want:02x} reply "
                          f"({self._diagnosis(seen)}), retrying")
                self.drain()
        raise PanelError(
            f"no 0x{want:02x} ({COMMAND_NAMES.get(want, '?')}) reply - "
            + self._diagnosis(seen))

    def expect_ack(self, frame: bytes, cmd: int, timeout: float = 10.0,
                   retries: int = 1) -> None:
        """Send a command and require ACK echoing that command byte."""
        seen: list = []
        for attempt in range(retries + 1):
            self._noise.clear()
            self.send(frame)
            deadline = time.time() + timeout
            while time.time() < deadline:
                payload = self.read_frame(max(0.05, deadline - time.time()))
                if payload is None:
                    break
                if payload[0] == RSP_ACK and len(payload) > 1 and payload[1] == cmd:
                    return
                seen.append(payload)
            if attempt < retries:
                self._log(f"  no ACK for 0x{cmd:02x} "
                          f"({self._diagnosis(seen)}), retrying")
                self.drain()
        raise PanelError(f"no ACK for 0x{cmd:02x} "
                         f"({COMMAND_NAMES.get(cmd, '?')}) - "
                         + self._diagnosis(seen))

    # -- session -----------------------------------------------------------
    def connect(self, timeout: float = 60.0, interval: float = 0.03,
                progress=None) -> bool:
        """Knock until the bootloader answers.

        The panel only listens during a short window after power-up, so start
        this BEFORE power-cycling and leave it running across the reset.
        """
        knock = frame_simple(CMD_CONNECT)
        deadline = time.time() + timeout
        self.port.reset_input()
        self._buf.clear()
        attempts = 0
        while time.time() < deadline:
            self.send(knock)
            attempts += 1
            payload = self.read_frame(interval)
            if payload is not None and payload[0] == RSP_ACK \
                    and len(payload) > 1 and payload[1] == CMD_CONNECT:
                self._log(f"panel answered after {attempts} knocks")
                self.connected = True
                return True
            if progress and attempts % 20 == 0:
                progress(attempts, max(0.0, deadline - time.time()))
        self.connected = False
        return False

    def get_target_info(self) -> dict:
        """TARGET_INFO (0x03) -> the panel's identity block.

        Only fields corroborated against the RFLASHD log are named; the rest of
        the reply is handed back raw rather than guessed at.
        """
        p = self.request(frame_simple(CMD_TARGET_INFO), RSP_TARGET_INFO)
        info = {"raw": p[1:].hex(" ")}
        if len(p) >= 19:
            info.update({
                "protocol_version": p[1],
                "image_size": struct.unpack_from("<I", p, 8)[0],
                "bootloader_version": p[13],
                "restable_addr": struct.unpack_from("<I", p, 14)[0],
                "target": p[18],
            })
            info["target_name"] = {3: "CP1"}.get(p[18], f"target {p[18]}")
        # The reply ends with two config pointers; the last is the panel-data
        # block, which is how we corroborate ADDR_PANEL_DATA at runtime.
        if len(p) >= 40:
            info["config_ptr_a"] = struct.unpack_from("<I", p, 31)[0]
            info["config_ptr_b"] = struct.unpack_from("<I", p, 35)[0]
        self.target_info = info
        return info

    # -- memory ------------------------------------------------------------
    def read_memory(self, addr: int, length: int, progress=None) -> bytes:
        """Read `length` bytes from `addr`, chunked to what the panel accepts."""
        out = bytearray()
        done = 0
        while done < length:
            n = min(MAX_READ, length - done)
            payload = self.request(frame_read(addr + done, n), RSP_READ)
            data = payload[1:]
            if len(data) != n:
                raise PanelError(f"short read at 0x{addr + done:06X}: "
                                 f"asked {n}, got {len(data)}")
            out.extend(data)
            done += n
            if progress:
                progress(done, length)
        return bytes(out)

    def read_code_length(self) -> tuple:
        """(code length or None, flag byte) for the connected panel."""
        flag = self.read_memory(ADDR_CODE_LEN_FLAG, 1)[0]
        marker = self.read_memory(ADDR_PIN_LEN_CODE, len(PIN_LEN_CODE)) \
            if flag else b""
        return code_length(flag, marker), flag

    def write_memory(self, addr: int, data: bytes, compress: bool = False,
                     progress=None) -> None:
        """Write `data` at `addr` in 4 KiB blocks.

        The target range must already be erased -- this does not erase for you.
        Use `write_config()` for config edits and `reflash()` for a full image.
        """
        done = 0
        total = len(data)
        while done < total:
            block = data[done:done + self.block_size]
            frame = (frame_write_zlib(addr + done, block) if compress
                     else frame_write(addr + done, block))
            self.expect_ack(frame, CMD_WRITE_ZLIB if compress else CMD_WRITE)
            done += len(block)
            if progress:
                progress(done, total)

    def erase(self, start: int, end: int, timeout: float = 120.0,
              verify: bool = False) -> None:
        """Erase [start, end). `end` is EXCLUSIVE."""
        if end <= start:
            raise PanelError(
                f"erase 0x{start:06X}..0x{end:06X} is empty - the end address "
                f"is exclusive, so this would erase nothing")
        self.drain()          # never let a stale ACK end this instantly
        self.expect_ack(frame_erase(start, end), CMD_ERASE, timeout=timeout,
                        retries=0)
        if verify:
            probe = self.read_memory(start, 16)
            if probe.count(0xFF) != len(probe):
                raise PanelError(
                    f"erase 0x{start:06X}..0x{end:06X} reported success but "
                    f"0x{start:06X} still reads {probe.hex(' ')} - the panel "
                    f"acknowledged an erase it did not perform")

    def probe_write_block(self, addr: int, sizes=(0x1000, 0x800, 0x400, 0x200,
                                                  0x100)) -> int:
        """Find the largest WRITE the panel actually accepts, largest first.

        `addr` must point at erased flash: each candidate writes 0xFF there,
        which is a no-op on NOR whether or not it lands, so a probe can never
        alter content or wear a sector. Only the panel's *reply* is the signal.

        This exists because a block larger than the bootloader's receive buffer
        is dropped without any error frame -- indistinguishable from a dead
        link until you try a smaller one.
        """
        for size in sizes:
            self.drain()
            try:
                self.expect_ack(frame_write(addr, b"\xff" * size), CMD_WRITE,
                                timeout=6.0, retries=0)
            except PanelError as exc:
                self._log(f"  {size} B write: no reply ({exc})")
                continue
            self._log(f"  {size} B write: accepted")
            self.block_size = size
            return size
        raise PanelError(
            "the panel acknowledged the erase but will not accept a WRITE of "
            "any size from 4096 down to 256 bytes. The link works in both "
            "directions (the erase was acknowledged), so this is not a wiring "
            "or baud problem - the panel is refusing or ignoring writes.")

    def reset(self) -> None:
        """Bootloader reset (0x0B). The panel restarts and reboots into firmware."""
        self.expect_ack(frame_simple(CMD_RESET), CMD_RESET, timeout=5.0)

    def diagnose(self, log=None) -> dict:
        """Non-destructive check of what this link can actually do.

        Answers the question a bare "no ACK" cannot: is the panel deaf, is the
        baud wrong, or does it simply refuse writes above some size? Nothing
        here erases, and the write probe sends 0xFF, which cannot change a NOR
        cell in any state, so this is safe to run on a live panel.
        """
        say = log or self._log
        report: dict = {}

        say("1. small read (0x7F0034, 4 bytes)")
        try:
            home = self.read_memory(ADDR_HOME_ID, 4)
            report["small_read"] = home.hex(" ")
            say(f"   ok - home ID 0x{int.from_bytes(home, 'little'):08X}")
        except PanelError as exc:
            report["small_read"] = f"FAILED: {exc}"
            say(f"   FAILED: {exc}")
            say("   The link is not usable at all. Check the port and the baud")
            say("   rate, and that the panel is still in its bootloader.")
            return report

        say(f"2. large read ({MAX_READ} bytes) - proves big replies survive")
        try:
            self.read_memory(0, MAX_READ)
            report["large_read"] = "ok"
            say("   ok")
        except PanelError as exc:
            report["large_read"] = f"FAILED: {exc}"
            say(f"   FAILED: {exc}")

        say("3. largest accepted WRITE (probing with 0xFF - changes nothing)")
        try:
            size = self.probe_write_block(ADDR_HOME_ID & ~(SECTOR_SIZE - 1))
            report["write_block"] = size
            if size == WRITE_BLOCK:
                say(f"   ok - accepts the full {size} B block RFLASHD uses")
            else:
                say(f"   accepts {size} B, not {WRITE_BLOCK} B. Reflash will "
                    f"use {size} B blocks automatically.")
        except PanelError as exc:
            report["write_block"] = f"FAILED: {exc}"
            say(f"   FAILED: {exc}")
            say("   Reads work but no write of any size is answered. The panel")
            say("   is ignoring writes rather than mis-receiving them.")
        return report

    # -- config sector -----------------------------------------------------
    def read_config_sector(self) -> bytes:
        return self.read_memory(CONFIG_SECTOR, SECTOR_SIZE)

    def write_config(self, edits: dict, backup_path: str = None,
                     progress=None, verify: bool = True,
                     fix_crc: bool = True) -> dict:
        """Apply {absolute_address: bytes} inside the config sector, safely.

        Read the whole sector, save it, apply the edits in memory, erase the
        sector, write it back, then read it again and compare. Anything outside
        the requested addresses is carried across untouched.

        A failure between erase and write leaves the sector blank, which is why
        `backup_path` is written (and flushed to disk) first.

        With `fix_crc` (the default) the config_info CRC at ADDR_CONFIG_CRC is
        recomputed from the edited contents and written in the same pass. Every
        address this method can reach is inside the protected span, so skipping
        that would leave the panel to default its whole configuration on the
        next boot. Pass `fix_crc=False` only to reproduce the old behaviour in a
        test; it is not a safe option against real hardware.

        The returned dict carries `crc_before` / `crc_after` so a caller can
        report the repair. They are equal when the CRC already matched.
        """
        for addr, blob in edits.items():
            if addr < CONFIG_SECTOR or addr + len(blob) > CONFIG_SECTOR + SECTOR_SIZE:
                raise PanelError(
                    f"0x{addr:06X}+{len(blob)} falls outside the config sector "
                    f"0x{CONFIG_SECTOR:06X}..0x{CONFIG_SECTOR + SECTOR_SIZE:06X}")

        def step(msg, frac):
            if progress:
                progress(msg, frac)

        step("reading config sector", 0.0)
        original = self.read_config_sector()

        if backup_path:
            with open(backup_path, "wb") as fh:
                fh.write(original)
                fh.flush()
                os.fsync(fh.fileno())
            self._log(f"config sector backed up to {backup_path}")

        updated = bytearray(original)
        for addr, blob in edits.items():
            off = addr - CONFIG_SECTOR
            updated[off:off + len(blob)] = blob

        # -- config_info CRC --------------------------------------------------
        # Every field this method can reach -- installer code, user codes,
        # customer code, sensor baud -- lies inside the CRC-protected span
        # 0x7F1000..0x7F1814. Leaving the CRC stale makes the firmware default
        # the whole of config_info on the next boot, which is exactly how the
        # programming codes get lost. The CRC lives in this same sector, so it
        # is repaired as part of the one read-modify-write rather than needing a
        # second erase.
        crc_before = config_crc_stored_in_sector(original)
        crc_after = crc_before
        span_lo = CONFIG_CRC_START - CONFIG_SECTOR
        if fix_crc:
            # Judge "erased" from what was read off the panel, not from the
            # edited buffer: writing one code into an erased sector would
            # otherwise clear the 0xFF and make the sector look populated.
            if all(b == 0xFF for b in original[span_lo:span_lo + CONFIG_CRC_LEN]):
                # A blank config_info is a different problem (the firmware
                # prints "Config Info Sector is erased!" and defaults). Stamping
                # a valid CRC over it would only hide that, and would make the
                # firmware trust a structure that is otherwise all 0xFF.
                self._log("WARNING: config_info is erased (all 0xFF) - leaving "
                          "the CRC alone; the firmware will default it")
            else:
                crc_after = config_crc_of_sector(updated)
                if crc_after != crc_before:
                    off = ADDR_CONFIG_CRC - CONFIG_SECTOR
                    updated[off:off + LEN_CONFIG_CRC] = crc_after.to_bytes(
                        LEN_CONFIG_CRC, "little")
                    self._log(
                        f"config_info CRC 0x{crc_before:04X} -> 0x{crc_after:04X} "
                        f"(recomputed over 0x{CONFIG_CRC_START:06X}"
                        f"+0x{CONFIG_CRC_LEN:X})")
        updated = bytes(updated)

        if updated == original:
            step("no change needed", 1.0)
            return {"changed": False, "original": original, "written": original,
                    "crc_before": crc_before, "crc_after": crc_after}

        step("erasing config sector", 0.25)
        self.erase(CONFIG_SECTOR, CONFIG_SECTOR + SECTOR_SIZE)

        step("writing config sector", 0.45)
        self.write_memory(CONFIG_SECTOR, updated)

        result = {"changed": True, "original": original, "written": updated,
                  "crc_before": crc_before, "crc_after": crc_after}
        if verify:
            step("verifying", 0.85)
            back = self.read_config_sector()
            result["readback"] = back
            if back != updated:
                bad = [i for i in range(SECTOR_SIZE) if back[i] != updated[i]]
                raise PanelError(
                    f"verify FAILED: {len(bad)} byte(s) differ, first at "
                    f"0x{CONFIG_SECTOR + bad[0]:06X} "
                    f"(wrote {updated[bad[0]]:02X}, read {back[bad[0]]:02X}). "
                    f"The sector backup is on disk - restore it before "
                    f"power-cycling the panel.")
        step("done", 1.0)
        return result

    # -- panel-data regions ------------------------------------------------
    def read_region(self, region, progress=None) -> bytes:
        """Read one restorable region off the panel."""
        region = get_restore_region(region)
        check_region_bounds(region.start, region.length)
        return self.read_memory(region.start, region.length, progress=progress)

    def write_region(self, region, data: bytes, backup_path: str = None,
                     progress=None, verify: bool = True,
                     fix_crc: bool = True) -> dict:
        """Restore a saved panel-data region, sector by sector.

        This is `write_config()` generalised from one sector to a whole region,
        and it uses exactly the same primitives in the same order --
        `read_memory` / `backup_flash`, `erase`, `write_memory`, then
        `read_memory` again to compare. No new opcode and no new write path.

        The three rules it adds over `write_config()`:

        * **Bounds.** `check_region_bounds()` and `region_erase_span()` refuse
          anything that is not wholly inside a listed region inside
          0x7B8000..0x800000. A byte of firmware can never be reached.
        * **Multi-sector.** The erase span is walked one 4 KiB sector at a
          time; each sector is erased immediately before it is written, so a
          failure leaves at most one sector blank rather than the whole region.
          Sectors whose contents already match are skipped entirely -- not
          erased, not written.
        * **Partial sectors.** A region that does not fill its first/last
          sector (the user-codes block, say) is merged into the sector image
          that was just read, so the bytes either side are written back
          unchanged. Same read-modify-write the single-word edits use.

        `backup_path` is written and flushed BEFORE the first erase, and those
        same bytes are the merge base, so the file on disk is provably what the
        panel held.
        """
        region = get_restore_region(region)
        check_region_bounds(region.start, region.length)
        span_start, span_end = region_erase_span(region)
        span = span_end - span_start

        if len(data) != region.length:
            raise PanelError(
                f"{region.label} is {region.length} bytes but {len(data)} were "
                f"supplied - refusing to pad or truncate")

        def step(msg, frac):
            if progress:
                progress(msg, frac)

        # 1. current contents -> the mandatory backup file AND the merge base.
        step(f"reading 0x{span_start:06X}-0x{span_end:06X} "
             f"({span // 1024} KiB) for the pre-restore backup", 0.0)
        if backup_path:
            def bprog(done, total, elapsed):
                step(f"backing up {done // 1024}/{total // 1024} KiB",
                     0.30 * done / max(1, total))

            self.backup_flash(backup_path, span_start, span_end, progress=bprog)
            with open(backup_path, "rb") as fh:
                original = fh.read()
            if len(original) != span:
                raise PanelError(
                    f"the pre-restore backup {backup_path} is {len(original)} "
                    f"bytes, expected {span} - refusing to erase anything")
            self._log(f"pre-restore backup of 0x{span_start:06X}-0x{span_end:06X} "
                      f"written to {backup_path}")
        else:
            def rprog(done, total):
                step(f"reading {done // 1024}/{total // 1024} KiB",
                     0.30 * done / max(1, total))

            original = self.read_memory(span_start, span, progress=rprog)

        # 2. merge: only the region's own bytes change, everything else in a
        #    partially covered sector is carried across untouched.
        updated = bytearray(original)
        off = region.start - span_start
        updated[off:off + region.length] = data

        # 2b. config_info CRC. A saved region can stop short of the CRC field --
        #     the user-codes block ends at 0x7F1810, four bytes before it -- so
        #     restoring one would otherwise leave a stale CRC and make the
        #     firmware default config_info. The erase span is sector-aligned, so
        #     whenever the region touches the protected span the CRC field is in
        #     this buffer too and can be repaired in the same pass.
        crc_before = crc_after = None
        touches = (region.start < ADDR_CONFIG_CRC + LEN_CONFIG_CRC
                   and region.start + region.length > CONFIG_CRC_START)
        covers = (span_start <= CONFIG_CRC_START
                  and span_end >= ADDR_CONFIG_CRC + LEN_CONFIG_CRC)
        if fix_crc and touches:
            if not covers:
                raise PanelError(
                    f"{region.label} overlaps the CRC-protected config_info span "
                    f"0x{CONFIG_CRC_START:06X}-0x{ADDR_CONFIG_CRC:06X} but its "
                    f"erase span 0x{span_start:06X}-0x{span_end:06X} does not "
                    f"contain the CRC at 0x{ADDR_CONFIG_CRC:06X} - refusing to "
                    f"write, because the result would not boot with this config")
            lo = CONFIG_CRC_START - span_start
            fld = ADDR_CONFIG_CRC - span_start
            crc_before = int.from_bytes(
                original[fld:fld + LEN_CONFIG_CRC], "little")
            if all(b == 0xFF for b in original[lo:lo + CONFIG_CRC_LEN]):
                # as in write_config(): judged from the panel's own bytes
                crc_after = crc_before
                self._log("WARNING: config_info is erased (all 0xFF) - leaving "
                          "the CRC alone; the firmware will default it")
            else:
                crc_after = crc16_mcrf4xx(bytes(updated[lo:lo + CONFIG_CRC_LEN]))
                if crc_after != crc_before:
                    updated[fld:fld + LEN_CONFIG_CRC] = crc_after.to_bytes(
                        LEN_CONFIG_CRC, "little")
                    self._log(f"config_info CRC 0x{crc_before:04X} -> "
                              f"0x{crc_after:04X} (recomputed)")

        updated = bytes(updated)
        if updated == original:
            step("panel already holds these bytes - nothing written", 1.0)
            return {"changed": False, "region": region, "sectors_written": 0,
                    "sectors_skipped": span // SECTOR_SIZE,
                    "bytes": 0, "span": (span_start, span_end),
                    "original": original, "written": original,
                    "crc_before": crc_before, "crc_after": crc_after}

        # 3. sector-by-sector erase + write, reusing erase()/write_memory().
        t0 = time.time()
        todo = [i for i in range(span // SECTOR_SIZE)
                if updated[i * SECTOR_SIZE:(i + 1) * SECTOR_SIZE]
                != original[i * SECTOR_SIZE:(i + 1) * SECTOR_SIZE]]
        skipped = span // SECTOR_SIZE - len(todo)
        written = 0
        for n, i in enumerate(todo):
            sec = span_start + i * SECTOR_SIZE
            frac = 0.35 + 0.45 * n / max(1, len(todo))
            step(f"sector {i + 1}/{span // SECTOR_SIZE} at 0x{sec:06X}: erasing",
                 frac)
            self.erase(sec, sec + SECTOR_SIZE)
            step(f"sector {i + 1}/{span // SECTOR_SIZE} at 0x{sec:06X}: writing",
                 frac)
            self.write_memory(sec, updated[i * SECTOR_SIZE:(i + 1) * SECTOR_SIZE])
            written += SECTOR_SIZE

        result = {"changed": True, "region": region,
                  "sectors_written": len(todo), "sectors_skipped": skipped,
                  "bytes": written, "span": (span_start, span_end),
                  "seconds": time.time() - t0,
                  "original": original, "written": updated,
                  "crc_before": crc_before, "crc_after": crc_after}

        # 4. verify by reading it all back, exactly as write_config() does.
        if verify:
            def vprog(done, total):
                step(f"verifying {done // 1024}/{total // 1024} KiB",
                     0.80 + 0.20 * done / max(1, total))

            back = self.read_memory(span_start, span, progress=vprog)
            result["readback"] = back
            if back != updated:
                bad = [i for i in range(span) if back[i] != updated[i]]
                raise PanelError(
                    f"verify FAILED: {len(bad)} byte(s) differ, first at "
                    f"0x{span_start + bad[0]:06X} (wrote {updated[bad[0]]:02X}, "
                    f"read {back[bad[0]]:02X}). The pre-restore backup is on "
                    f"disk - restore it before power-cycling the panel."
                    + (f"\n{backup_path}" if backup_path else ""))
        step("done", 1.0)
        return result

    # -- whole-flash operations -------------------------------------------
    def backup_flash(self, path: str, start: int = 0, end: int = FLASH_SIZE,
                     progress=None, chunk: int = MAX_READ) -> dict:
        """Stream [start, end) of flash to `path`.

        Written incrementally so a long dump that dies part-way still leaves
        the bytes it did read. At 115200 baud a full 8 MiB is roughly two
        hours, so the whole range is rarely what you want -- the UI offers the
        config area and the firmware image separately.
        """
        total = end - start
        done = 0
        t0 = time.time()
        with open(path, "wb") as fh:
            while done < total:
                n = min(chunk, total - done)
                payload = self.request(frame_read(start + done, n), RSP_READ)
                data = payload[1:]
                if len(data) != n:
                    raise PanelError(f"short read at 0x{start + done:06X}")
                fh.write(data)
                done += n
                if progress:
                    progress(done, total, time.time() - t0)
            fh.flush()
            os.fsync(fh.fileno())
        return {"path": path, "start": start, "end": end, "bytes": done,
                "seconds": time.time() - t0}

    def reflash(self, image: bytes, progress=None, compress: bool = False,
                skip_blank: bool = True, do_reset: bool = True,
                block_size: int = None, write_config: bool = False) -> dict:
        """Erase and reprogram the panel, as RFLASHD does.

        Mirrors the captured sequence: erase the resource table, erase the
        target range, program it in 4 KiB blocks, then reset. Blocks that are
        entirely 0xFF are skipped -- erased flash already reads 0xFF, and
        RFLASHD skips them too (its captured write addresses are not
        contiguous).

        By default only the firmware container 0x000000-0x7B8000 is written and
        the panel-data region above it is left completely alone. Both a
        0x7B8000 and a 0x800000 file are accepted; anything above 0x7B8000 in
        the file is ignored.

        `write_config=True` additionally erases and programs 0x7B8000-0x800000
        from the file, replacing touchscreen calibration, zones, users, Z-Wave
        node/scene tables and panel configuration. That needs a genuine
        whole-device image -- a short file is refused rather than padded,
        because padding that region is precisely what wipes a panel.
        """
        if write_config:
            # Never pad to reach full size: 0xFF padding over the panel-data
            # region is exactly what erases touchscreen calibration, zones,
            # users and Z-Wave pairings.
            if len(image) != FLASH_SIZE:
                raise PanelError(
                    f"writing configuration data needs a whole-device image of "
                    f"{FLASH_SIZE} bytes (0x{FLASH_SIZE:X}); this file is "
                    f"{len(image)}. Refusing to pad - padding the panel-data "
                    f"region is what wipes the panel's configuration.")
            end = PANEL_DATA_END
        else:
            # A firmware-only write stops at the container end. An 8 MiB file
            # is accepted and everything above 0x7B8000 is simply ignored.
            if len(image) not in (IMAGE_SIZE, FLASH_SIZE):
                raise PanelError(f"image is {len(image)} bytes, expected "
                                 f"{IMAGE_SIZE} (0x{IMAGE_SIZE:X}) or "
                                 f"{FLASH_SIZE} (0x{FLASH_SIZE:X})")
            image = image[:IMAGE_SIZE]
            end = IMAGE_SIZE

        def step(msg, frac):
            if progress:
                progress(msg, frac)

        step(f"erasing resource table "
             f"0x{RESTABLE_START:06X}..0x{RESTABLE_END:06X}", 0.0)
        self.erase(RESTABLE_START, RESTABLE_END)

        what = "image + panel data" if write_config else "image"
        step(f"erasing {what} 0x000000..0x{end:06X} (may take a minute)", 0.02)
        self.erase(0, end, timeout=300.0, verify=True)
        step("erase verified - flash reads back blank", 0.03)

        # Settle on a block size before committing to ~1600 of them. The image
        # is erased at this point, so probing writes 0xFF into space that is
        # already 0xFF and cannot damage anything.
        if block_size:
            size = self.block_size = block_size
            step(f"using the {size} B write block you selected", 0.04)
        else:
            step("checking the largest write the panel accepts", 0.04)
            size = self.probe_write_block(0)
            if size != WRITE_BLOCK:
                step(f"panel accepts {size} B writes, not {WRITE_BLOCK} B - "
                     f"using that", 0.04)

        blocks = [(off, image[off:off + size])
                  for off in range(0, end, size)]
        if skip_blank:
            live = [(o, b) for o, b in blocks if b.count(0xFF) != len(b)]
        else:
            live = blocks
        skipped = len(blocks) - len(live)

        t0 = time.time()
        written = 0
        to_write = sum(len(b) for _, b in live)
        for i, (off, block) in enumerate(live):
            frame = (frame_write_zlib(off, block) if compress
                     else frame_write(off, block))
            self.expect_ack(frame, CMD_WRITE_ZLIB if compress else CMD_WRITE)
            written += len(block)
            if progress and (i % 4 == 0 or i == len(live) - 1):
                frac = 0.05 + 0.90 * (i + 1) / max(1, len(live))
                rate = written / max(0.001, time.time() - t0)
                left = (to_write - written) / max(1.0, rate)
                step(f"programming {written // 1024} KiB / {to_write // 1024} KiB "
                     f"({rate / 1024:.1f} KiB/s, ~{left / 60:.0f} min left)", frac)

        if do_reset:
            step("sending bootloader reset", 0.97)
            self.reset()
        step("done", 1.0)
        return {"blocks_written": len(live), "blocks_skipped": skipped,
                "bytes": written, "seconds": time.time() - t0,
                "end": end, "wrote_config": bool(write_config)}


# ------------------------------------------------------------------- decoding

def decode_digits(blob: bytes) -> str:
    """Read a stored code as decimal digits.

    **The panel stores codes as ASCII digits ('1561' -> 31 35 36 31).** That is
    now proven, not inferred:

    * Real panel dumps hold ASCII digits at 0x7F1153 and in the user records.
    * GC2E 1.24 (0x0F43AC) memcpy's the field into a 9-byte buffer, NUL-
      terminates it, then converts ASCII to an integer: bounds-checks each byte
      against 0x30..0x39 and does `sub r4, fp, #0x30`. A raw digit byte fails
      the bounds and contributes zero.
    * GC2 1.19.3.1 (0x0D78D0) renders the entered code to ASCII
      (`add fp, fp, #0x30`) and byte-compares it against 0x7F1153 directly.

    So a raw one-digit-per-byte value is NOT a format the firmware accepts;
    writing one makes the code unmatchable. 0xFF means "erased / not set".

    This reader stays tolerant -- it still renders raw 0-9 bytes as digits --
    because an older fwres build could have written them and the operator needs
    to see what is actually there. Use `digit_format()` to find out which form a
    blob is in, and show the raw bytes alongside: a byte that is neither a plain
    digit nor an ASCII digit is rendered as `.` rather than silently dropped.
    """
    if not blob or all(b == 0xFF for b in blob):
        return ""
    out = []
    for b in blob:
        if 0 <= b <= 9:
            out.append(str(b))
        elif 0x30 <= b <= 0x39:            # ASCII digit, if that is the format
            out.append(chr(b))
        else:
            out.append(".")
    return "".join(out)


#: What `digit_format()` can report about a stored code field.
DIGIT_FMT_ASCII   = "ascii"    # 0x30..0x39 -- the format the firmware requires
DIGIT_FMT_RAW     = "raw"      # 0x00..0x09 -- what fwres used to write; invalid
DIGIT_FMT_BLANK   = "blank"    # all 0xFF   -- erased / never set
DIGIT_FMT_UNKNOWN = "unknown"  # anything else -- do not touch


def digit_format(blob: bytes) -> str:
    """Classify a stored code field, so a write never guesses.

    Note the one genuine ambiguity: an all-zero field satisfies both the raw
    digit range and "cleared", so it is reported as DIGIT_FMT_RAW. That is the
    conservative answer -- it makes the caller stop and look rather than
    overwrite a field it has not understood.
    """
    if not blob:
        return DIGIT_FMT_UNKNOWN
    if all(b == 0xFF for b in blob):
        return DIGIT_FMT_BLANK
    if all(0x30 <= b <= 0x39 for b in blob):
        return DIGIT_FMT_ASCII
    if all(0x00 <= b <= 0x09 for b in blob):
        return DIGIT_FMT_RAW
    return DIGIT_FMT_UNKNOWN


def code_length(flag: int, pin_len_code: bytes = b""):
    """The panel's code length: 4, 6, or None if it cannot be trusted.

    `flag` is the byte at ADDR_CODE_LEN_FLAG and `pin_len_code` the bytes at
    ADDR_PIN_LEN_CODE, which are only needed when the flag is not 0. None means
    codes must not be written: the flag is a value the firmware never sets, or
    it asks for 6 digits on firmware not known to support them.
    """
    if flag == 0:
        return CODE_LEN_4
    if flag == 1 and pin_len_code == PIN_LEN_CODE:
        return CODE_LEN_6
    return None


def encode_digits(text: str, length: int) -> bytes:
    """Encode a code for storage, in the ASCII form the firmware requires.

    `"1561"` -> `b"1561"` (31 35 36 31), never `bytes([1, 5, 6, 1])`. See
    `decode_digits` for why raw digit bytes are not a valid panel format.

    Input is strict: exactly `length` ASCII digits, with surrounding whitespace
    allowed and nothing else. Non-digits are refused rather than silently
    stripped, so a typo cannot quietly shorten the code it writes.
    """
    stripped = text.strip()
    bad = sorted({c for c in stripped if not ("0" <= c <= "9")})
    if bad:
        raise ValueError(
            "a code may contain digits 0-9 only, not "
            + ", ".join(repr(c) for c in bad))
    if len(stripped) != length:
        raise ValueError(f"need exactly {length} digits, got {len(stripped)}")
    return stripped.encode("ascii")


def decode_sensor_baud(blob: bytes):
    """Read the 4-byte sensor-UART baud word.

    Returns (baud_or_None, description). `baud` is an int only when the stored
    word is one of the whitelisted rates; a blank (0xFF) or off-whitelist word
    returns None with a description noting the firmware falls back to 115200.
    """
    if not blob or len(blob) < LEN_SENSOR_UART_BAUD:
        return None, "(short read)"
    raw = blob[:LEN_SENSOR_UART_BAUD]
    if all(b == 0xFF for b in raw):
        return None, "blank (0xFF) -> firmware default 115200"
    word = int.from_bytes(raw, "little")
    if word in SENSOR_UART_BAUDS:
        return word, f"{word} baud"
    return None, f"non-standard word 0x{word:08X} -> firmware default 115200"


def encode_sensor_baud(baud: int) -> bytes:
    """The 4-byte u32 LE word for a whitelisted sensor-UART baud.

    Anything not on `SENSOR_UART_BAUDS` is refused rather than written, because
    the firmware would reject it and silently fall back to 115200.
    """
    if baud not in SENSOR_UART_BAUDS:
        raise ValueError(
            f"{baud} is not a whitelisted sensor-UART baud - choose one of "
            + ", ".join(str(b) for b in SENSOR_UART_BAUDS))
    return struct.pack("<I", baud)


def panel_data_summary(image: bytes) -> dict:
    """Describe the panel-data region of a whole-device image.

    Used to warn before an opt-in config write: a region that is entirely 0xFF
    is almost always an accident (a firmware file padded out to 8 MiB), and
    writing it erases the panel's configuration.
    """
    if len(image) < PANEL_DATA_END:
        return {"present": False}
    region = image[PANEL_DATA_START:PANEL_DATA_END]
    objs = []
    for name, addr, length in PANEL_DATA_OBJECTS:
        blob = image[addr:addr + length]
        objs.append({"name": name, "addr": addr, "length": length,
                     "blank": blob.count(0xFF) == len(blob)})
    nonblank = len(region) - region.count(0xFF)
    return {"present": True,
            "blank": nonblank == 0,
            "nonblank_bytes": nonblank,
            "objects": objs,
            "blank_objects": [o["name"] for o in objs if o["blank"]]}


# ---------------------------------------------------------- debug unlock code

#: The debug console `unlock <hex>` command gates the privileged commands --
#: `touch` (inject UI button presses over UART, the whole point when the
#: digitizer is dead), plus `poke`, `peek`, `flash_erase`. Re-lock with
#: `lock 12345678`.
#:
#: The code is a daily rolling FNV-1a-32 hash of the serial number and the RTC
#: date. Only day/month/year are used -- not the time -- so it is stable for a
#: whole day. A wrong attempt increments a failure counter and imposes a
#: failcount*5000 ms delay, so compute it rather than guess. Verified against
#: the panel: serial 0x01299905, 01/01/2005 -> 0xBEA488F6.
FNV_OFFSET = 0x811C9DC5
FNV_PRIME = 0x01000193
UNLOCK_TAIL = (0x12, 0x34, 0x56, 0x78)
#: The serial number lives inside calibration_info; read as a little-endian
#: u32, the same field the home-ID read returns.
UNLOCK_SERIAL_ADDR = ADDR_HOME_ID          # 0x7F0034


def fnv1a32(data) -> int:
    h = FNV_OFFSET
    for b in data:
        h = ((h ^ b) * FNV_PRIME) & 0xFFFFFFFF
    return h


def unlock_code(serial: int, day: int, month: int, year: int) -> int:
    """The debug-console unlock code for a serial and RTC date.

    `serial` is the value read from UNLOCK_SERIAL_ADDR as a little-endian u32
    (e.g. 0x01299905); it is fed into the hash big-endian, which is how the
    firmware builds the buffer.
    """
    buf = bytes([(serial >> 24) & 0xFF, (serial >> 16) & 0xFF,
                 (serial >> 8) & 0xFF, serial & 0xFF,
                 day & 0xFF, month & 0xFF, year % 100]) + bytes(UNLOCK_TAIL)
    return fnv1a32(buf)


def describe_customer(code: int) -> str:
    if code == 0xFF:
        return "0xFF (erased / not set)"
    return f"0x{code:02X} ({CUSTOMER_CODES.get(code, 'unknown')})"


def decode_user_codes(blob: bytes, stride: int = 4) -> list:
    """Split the user-code block into slots.

    `stride` is adjustable because the per-slot size is not corroborated by any
    capture; 4 bytes x 256 slots is the default reading of the 1024-byte block.
    """
    slots = []
    for i in range(0, len(blob) - stride + 1, stride):
        raw = blob[i:i + stride]
        fmt = digit_format(raw)
        slots.append({"index": i // stride, "addr": ADDR_USER_CODES + i,
                      "raw": raw, "digits": decode_digits(raw), "fmt": fmt,
                      # Only an ASCII slot is a code. The block has record
                      # structure around the codes -- 0x7F1410 reads
                      # `00 00 00 00 | 01 00 00 00 | 00 00 00 00 | 31 31 31 31`
                      # -- and decode_digits() renders raw 0x00..0x09 as digits,
                      # so without this the flag and padding bytes show up as
                      # plausible codes ("0000", "1000").
                      "is_code": fmt == DIGIT_FMT_ASCII,
                      "blank": all(b == 0xFF for b in raw),
                      "empty": all(b == 0xFF for b in raw) or not any(raw)})
    return slots


def decode_user_records(blob: bytes, code_len: int = CODE_LEN_4) -> list:
    """Split the user_info block into its 64 fixed 16-byte records.

    `blob` is LEN_USER_INFO bytes read from ADDR_USER_INFO. Unlike
    `decode_user_codes` (a raw window at an adjustable stride) this follows the
    layout the firmware actually uses, so an empty slot is reported as an empty
    slot rather than as padding that happens to decode to "0000".
    `code_len` is the panel's code length, from `code_length()`.

    Each entry carries `used` (the +0x00 flag), `code`, `code_fmt`, `attrs` and
    `empty`. A slot is assignable when it is `empty`; `inconsistent` flags the
    two states that should not occur -- a slot marked in use whose code is not
    ASCII digits, and a slot holding a code but not marked in use.
    """
    out = []
    for i in range(USER_SLOTS):
        off = i * USER_REC_SIZE
        raw = blob[off:off + USER_REC_SIZE]
        if len(raw) < USER_REC_SIZE:
            break
        flag = raw[USER_FLAG_OFF]
        code_raw = raw[USER_CODE_OFF:USER_CODE_OFF + code_len]
        fmt = digit_format(code_raw)
        # The firmware's own test is `ldrb; cmp #0; beq -> "NOT USED"`
        # (1.19.4 at 0x278D08, and the same code in every build), so ANY
        # non-zero value means in use -- not specifically 1. A record holding
        # some other non-zero flag must not be reported as a free slot.
        used = flag != 0x00
        has_code = fmt == DIGIT_FMT_ASCII
        blank = all(b == 0xFF for b in raw)
        out.append({
            "index": i,
            "slot": i + 1,                       # the firmware prints 1-based
            "addr": ADDR_USER_INFO + off,
            "code_addr": ADDR_USER_INFO + off + USER_CODE_OFF,
            "raw": raw,
            "flag": flag,
            "used": used,
            "code": decode_digits(code_raw) if has_code else "",
            "code_raw": code_raw,
            "code_fmt": fmt,
            "attrs": raw[USER_CODE_OFF + code_len:],
            "empty": blank or (not used and not any(code_raw)),
            "blank": blank,
            "inconsistent": (used and not has_code) or (has_code and not used),
        })
    return out


def encode_user_record(current: bytes, code: str, enabled: bool = True,
                       code_len: int = CODE_LEN_4) -> bytes:
    """A 16-byte user record with `code` set, preserving everything else.

    Only the code field and the in-use flag are touched; the bytes after
    the code are carried across from `current` precisely because their meaning is
    not established (see ADDR_USER_INFO). An erased (0xFF) record is zeroed
    first, since 0xFF is not a value any populated record is seen to hold.
    """
    if len(current) != USER_REC_SIZE:
        raise ValueError(f"a user record is {USER_REC_SIZE} bytes, "
                         f"got {len(current)}")
    rec = bytearray(current)
    if all(b == 0xFF for b in rec):
        rec = bytearray(USER_REC_SIZE)
    rec[USER_CODE_OFF:USER_CODE_OFF + code_len] = encode_digits(code, code_len)
    rec[USER_FLAG_OFF] = 0x01 if enabled else 0x00
    return bytes(rec)


def hexdump(data: bytes, base: int = 0, width: int = 16) -> str:
    lines = []
    for off in range(0, len(data), width):
        row = data[off:off + width]
        hexpart = " ".join(f"{b:02X}" for b in row).ljust(width * 3 - 1)
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        lines.append(f"{base + off:08X}  {hexpart}  {text}")
    return "\n".join(lines)


# ------------------------------------------------------------------- selftest

#: (name, frame_hex, payload_hex) triples taken from the command reference and
#: the RFLASHD captures. These pin the framing, the CRC and every command
#: builder to bytes a real panel actually accepted.
VECTORS = [
    ("read panel data 0x7F1224 x0x40", "7e 07 00 0d 24 12 7f 00 40 00 e1 3b 7e"),
    ("read installer code 0x7F1153 x4", "7e 07 00 0d 53 11 7f 00 04 00 fb de 7e"),
    ("read user codes 0x7F1410 x0x400", "7e 07 00 0d 10 14 7f 00 00 04 47 d7 7e"),
    ("read customer byte 0x7F1229 x1", "7e 07 00 0d 29 12 7f 00 01 00 80 51 7e"),
    ("erase 0x000000..0x7B8000", "7e 0a 00 18 00 00 00 00 00 00 80 7b 00 83 c0 7e"),
    ("erase 0x008000..0x010000", "7e 0a 00 18 00 00 80 00 00 00 00 01 00 c6 47 7e"),
    ("erase 0x7F1224..0x7F123C", "7e 0a 00 18 00 24 12 7f 00 3c 12 7f 00 30 9a 7e"),
    ("connect knock", "7e 01 00 01 f1 e1 7e"),
    ("target info", "7e 01 00 03 e3 c2 7e"),
    ("bootloader reset", "7e 01 00 0b ab 4e 7e"),
    ("flash info", "7e 01 00 1f 0e 18 7e"),
    ("resource info", "7e 01 00 12 eb c3 7e"),
    ("ack block 0", "7e 02 00 14 00 b6 fd 7e"),
    ("read info 0x3ED000 x0x70", "7e 07 00 1a 00 d0 3e 00 70 00 ad 3d 7e"),
    # A real captured WRITE_ZLIB whose payload contains one 0x7D, sent on the
    # wire as "7d 5d". Every other vector here is escape-free and so passes
    # whether or not stuffing is implemented; this one does not.
    ("write_zlib 0x631000 with an escaped byte",
     "7e 26 00 16 00 10 63 00 1e 00 00 78 9c ed c1 41 11 00 00 0c 02 a0 ea 36 "
     "d7 14 bb 7d 5d 80 04 00 00 00 b8 d6 67 03 d1 19 3f f9 af 39 7e"),
]

#: The unstuffed payload of the vector above, so the test can assert both
#: directions rather than only that it round-trips.
ESCAPED_VECTOR_PAYLOAD = bytes.fromhex(
    "16 00 10 63 00 1e 00 00 78 9c ed c1 41 11 00 00 0c 02 a0 ea 36 d7 14 bb "
    "7d 80 04 00 00 00 b8 d6 67 03 d1 19 3f f9".replace(" ", ""))


def selftest(verbose: bool = True) -> int:
    """Verify framing/CRC/builders against captured bytes. No hardware needed."""
    failures = []

    def check(name, got: bytes, want_hex: str):
        want = bytes.fromhex(want_hex.replace(" ", ""))
        if got != want:
            failures.append(f"{name}\n     built {got.hex(' ')}\n     want  {want_hex}")
        elif verbose:
            print(f"  ok  {name}")

    # round-trip every reference frame through the parser
    for name, hexstr in VECTORS:
        raw = bytes.fromhex(hexstr.replace(" ", ""))
        payload, nxt = parse_frame(raw, 0)
        # next_pos is the closing flag's own index, so a lone frame ends at -1
        if payload is None or nxt != len(raw) - 1:
            failures.append(f"parse {name}: rejected its own reference frame")
            continue
        if build_frame(payload) != raw:
            failures.append(f"rebuild {name}: not byte-identical")
        elif verbose:
            print(f"  ok  parse+rebuild {name}")

    # each builder must produce the exact captured bytes
    check("frame_read(0x7F1224, 0x40)", frame_read(0x7F1224, 0x40),
          "7e 07 00 0d 24 12 7f 00 40 00 e1 3b 7e")
    check("frame_read(0x7F1153, 4)", frame_read(ADDR_INSTALLER_CODE, 4),
          "7e 07 00 0d 53 11 7f 00 04 00 fb de 7e")
    check("frame_read(0x7F1410, 0x400)", frame_read(ADDR_USER_CODES, 0x400),
          "7e 07 00 0d 10 14 7f 00 00 04 47 d7 7e")
    check("frame_read(0x7F1229, 1)", frame_read(ADDR_CUSTOMER_CODE, 1),
          "7e 07 00 0d 29 12 7f 00 01 00 80 51 7e")
    check("frame_erase(0, 0x7B8000)", frame_erase(0, IMAGE_SIZE),
          "7e 0a 00 18 00 00 00 00 00 00 80 7b 00 83 c0 7e")
    check("frame_erase(0x8000, 0x10000)", frame_erase(RESTABLE_START, RESTABLE_END),
          "7e 0a 00 18 00 00 80 00 00 00 00 01 00 c6 47 7e")
    check("frame_simple(CONNECT)", frame_simple(CMD_CONNECT), "7e 01 00 01 f1 e1 7e")
    check("frame_simple(RESET)", frame_simple(CMD_RESET), "7e 01 00 0b ab 4e 7e")

    # the 72-byte panel-data write, customer code set to 0x01 (2GIG)
    panel = bytes([0x0B, 0x03, 0x03, 0x03, 0x04, 0x01, 0x03, 0x03,
                   0x00, 0x03, 0x00, 0x00, 0x07]) + b"\xff" * 51
    check("frame_write(panel data, customer=2GIG)",
          frame_write(ADDR_PANEL_DATA, panel),
          "7e 48 00 0a 24 12 7f 00 40 00 00 0b 03 03 03 04 01 03 03 00 03 00 00 07"
          + " ff" * 51 + " 96 db 7e")

    # the real escaped frame, checked in both directions against captured bytes
    real = bytes.fromhex(VECTORS[-1][1].replace(" ", ""))
    got, _ = parse_frame(real, 0)
    if got != ESCAPED_VECTOR_PAYLOAD:
        failures.append("captured escaped frame did not unstuff to its payload")
    elif build_frame(ESCAPED_VECTOR_PAYLOAD) != real:
        failures.append("stuffing did not reproduce the captured escaped frame")
    elif verbose:
        print("  ok  captured escaped frame stuffs and unstuffs exactly")

    # a payload full of 0x7E/0x7D must survive, and must not appear raw on the
    # wire: an unstuffed 0x7E is read by the panel as an early closing flag.
    tricky = bytes([RSP_READ]) + bytes([0x7E] * 32) + b"\x00\x7e\x7d\xff" * 4
    wire = build_frame(tricky)
    if FLAG in wire[1:-1]:
        failures.append("build_frame emitted a raw 0x7E inside a frame")
    elif ESCAPE not in wire[1:-1]:
        failures.append("build_frame did not escape anything it should have")
    else:
        rebuilt, _ = parse_frame(wire, 0)
        if rebuilt != tricky:
            failures.append("0x7E/0x7D payload did not survive round-trip")
        elif verbose:
            print("  ok  0x7E/0x7D-heavy payload stuffs, and no raw flag leaks")

    # a full 4 KiB WRITE of real-looking data is the frame that actually broke
    body = bytes(range(256)) * 16
    wframe = frame_write(0x3000, body)
    if FLAG in wframe[1:-1]:
        failures.append("a 4 KiB WRITE leaked a raw 0x7E onto the wire")
    else:
        back, _ = parse_frame(wframe, 0)
        if back is None or back[8:] != body:
            failures.append("a 4 KiB WRITE did not round-trip")
        elif verbose:
            print(f"  ok  4 KiB WRITE round-trips ({len(wframe)} B on the wire, "
                  f"{len(wframe) - 4110} escapes)")

    # and it must still be found when buried in noise
    stream = b"\x00\xff\x7e\x01" + build_frame(tricky) + b"\x7e\x7e"
    pos, found = 0, None
    while pos < len(stream):
        payload, nxt = parse_frame(stream, pos)
        if payload is not None:
            found = payload
            break
        if nxt == pos:
            break
        pos = nxt
    if found != tricky:
        failures.append("frame buried in leading noise was not recovered")
    elif verbose:
        print("  ok  frame recovered from noisy stream")

    # erase must refuse the empty range the reference sheet stumbled on
    try:
        PanelLink.erase(object.__new__(PanelLink), 0x7F1229, 0x7F1229)
        failures.append("erase() accepted an empty (start == end) range")
    except PanelError:
        if verbose:
            print("  ok  erase() rejects the empty 0x7F1229..0x7F1229 range")
    except Exception as exc:
        failures.append(f"erase() raised {type(exc).__name__} instead of PanelError")

    # digit round-trip. Codes are stored as ASCII -- "1561" is 31 35 36 31, the
    # factory-default installer code as the firmware stores it at 0x7F1153.
    # This assertion used to expect bytes([1, 5, 6, 1]); writing that is what
    # made a code unmatchable, so the wrong value is checked for explicitly.
    if encode_digits("1561", 4) != b"1561":
        failures.append("encode_digits must produce ASCII digits")
    elif encode_digits("1561", 4) == bytes([1, 5, 6, 1]):
        failures.append("encode_digits regressed to raw digit bytes")
    elif decode_digits(b"1561") != "1561":
        failures.append("decode_digits should read ASCII back as digits")
    elif verbose:
        print("  ok  encode_digits/decode_digits (ASCII)")
    if decode_digits(b"\xff\xff\xff\xff") != "":
        failures.append("erased code should decode to empty")
    # non-digit input must be refused outright, not silently stripped
    for bad_text in ("15a1", "15 1", "156", "15611", "", "-561"):
        try:
            encode_digits(bad_text, 4)
            failures.append(f"encode_digits accepted {bad_text!r}")
        except ValueError:
            pass
    # format classification
    for blob, want in ((b"1561", DIGIT_FMT_ASCII),
                       (bytes([1, 5, 6, 1]), DIGIT_FMT_RAW),
                       (b"\xff\xff\xff\xff", DIGIT_FMT_BLANK),
                       (bytes([0x31, 0x35, 0x00, 0xAB]), DIGIT_FMT_UNKNOWN),
                       (b"", DIGIT_FMT_UNKNOWN)):
        got = digit_format(blob)
        if got != want:
            failures.append(f"digit_format({blob!r}) = {got}, want {want}")
    if not failures and verbose:
        print("  ok  digit_format / strict digit input")

    # user records: a new user has the same shape as the factory-default one,
    # bytes fwres does not understand survive, and zero means "not used"
    default_user = bytes.fromhex("01000000000000003131313100000000")
    free = bytes(USER_REC_SIZE)
    recs = decode_user_records(default_user + free * (USER_SLOTS - 1))
    kept = encode_user_record(bytes(12) + b"\x01\x02\x03\x04", "4321")
    if (len(recs) != USER_SLOTS or not recs[0]["used"]
            or recs[0]["code"] != "1111"
            or any(r["used"] or not r["empty"] for r in recs[1:])
            or recs[-1]["addr"] + USER_REC_SIZE != ADDR_CONFIG_CRC):
        failures.append("decode_user_records mismatch")
    elif encode_user_record(free, "1111") != default_user:
        failures.append("encode_user_record mismatch")
    elif kept[12:] != b"\x01\x02\x03\x04" or kept[8:12] != b"4321":
        failures.append("encode_user_record changed bytes it should keep")
    elif verbose:
        print("  ok  user records (64 x 16 bytes at 0x7F1414)")

    # 6-digit mode: the same default user after the panel's own 4 -> 6 change,
    # which appends "11" straight after the first four digits
    six_user = bytes.fromhex("01000000000000003131313131310000")
    kept6 = encode_user_record(bytes(14) + b"\x03\x04", "654321", code_len=6)
    if decode_user_records(six_user, 6)[0]["code"] != "111111":
        failures.append("6-digit user record not decoded")
    elif encode_user_record(default_user, "111111", code_len=6) != six_user:
        failures.append("6-digit user record mismatch")
    elif kept6[8:] != b"654321\x03\x04":
        failures.append("6-digit encode changed bytes it should keep")
    elif decode_user_records(default_user, 6)[0]["inconsistent"] is not True:
        failures.append("a 4-digit code in 6-digit mode should be flagged")
    for flag, marker, want in ((0, b"", 4), (0, PIN_LEN_CODE, 4),
                               (1, PIN_LEN_CODE, 6), (1, b"", None),
                               (1, bytes.fromhex("0130DCE5"), None),  # 1.19.4
                               (2, PIN_LEN_CODE, None),
                               (0xFF, PIN_LEN_CODE, None)):
        if code_length(flag, marker) != want:
            failures.append(f"code_length({flag}, {marker!r}) should be {want}")
    for text, length in (("1234", 6), ("12345", 6), ("123456", 4)):
        try:
            encode_digits(text, length)
            failures.append(f"{text!r} accepted as a {length}-digit code")
        except ValueError:
            pass
    if not failures and verbose:
        print("  ok  4- and 6-digit code length")

    # config_info CRC. Published check values for the "123456789" vector pin
    # both variants and the one-bit difference between them.
    if crc16_mcrf4xx(b"123456789") != 0x6F91:
        failures.append("crc16_mcrf4xx check value wrong")
    elif crc16_x25(b"123456789") != 0x906E:
        failures.append("crc16_x25 check value wrong")
    elif crc16_mcrf4xx(b"123456789") != crc16_x25(b"123456789") ^ 0xFFFF:
        failures.append("the two CRC variants should differ only by the xorout")
    elif verbose:
        print("  ok  crc16_mcrf4xx / crc16_x25 check values")

    # the protected span must be derived the way the firmware derives it, and
    # must actually cover the code fields this tool can write
    if CONFIG_CRC_LEN != 0x814:
        failures.append(f"config CRC span is 0x{CONFIG_CRC_LEN:X}, want 0x814")
    for name, addr, ln in (("installer code", ADDR_INSTALLER_CODE,
                            CODE_LEN_6),
                           ("user codes", ADDR_USER_CODES, LEN_USER_CODES),
                           ("customer code", ADDR_CUSTOMER_CODE, 1),
                           ("sensor baud", ADDR_SENSOR_UART_BAUD,
                            LEN_SENSOR_UART_BAUD)):
        if not (CONFIG_CRC_START <= addr
                and addr + ln <= CONFIG_CRC_START + CONFIG_CRC_LEN):
            failures.append(f"{name} is outside the CRC-protected span")
    # the CRC field itself must be inside the sector write_config() rewrites
    if not (CONFIG_SECTOR <= ADDR_CONFIG_CRC
            and ADDR_CONFIG_CRC + LEN_CONFIG_CRC <= CONFIG_SECTOR + SECTOR_SIZE):
        failures.append("the config CRC is not inside CONFIG_SECTOR")

    # a synthetic sector round-trips: stamp the CRC, then it validates
    sector = bytearray(b"\x00" * SECTOR_SIZE)
    sector[ADDR_INSTALLER_CODE - CONFIG_SECTOR:
           ADDR_INSTALLER_CODE - CONFIG_SECTOR + 4] = b"1561"
    want = config_crc_of_sector(bytes(sector))
    sector[ADDR_CONFIG_CRC - CONFIG_SECTOR:
           ADDR_CONFIG_CRC - CONFIG_SECTOR + LEN_CONFIG_CRC] = \
        want.to_bytes(LEN_CONFIG_CRC, "little")
    if config_crc_stored_in_sector(bytes(sector)) != want:
        failures.append("config CRC does not round-trip through a sector image")
    elif config_crc_of_sector(bytes(sector)) != want:
        failures.append("stamping the CRC changed the computed CRC")
    else:
        # and changing a protected byte must change the CRC
        sector[ADDR_INSTALLER_CODE - CONFIG_SECTOR] = ord("2")
        if config_crc_of_sector(bytes(sector)) == want:
            failures.append("editing the installer code did not change the CRC")
        elif verbose:
            print("  ok  config CRC span, placement and sensitivity")

    # sensor-UART baud word: the stored u32 LE equals the baud, and every
    # whitelisted rate must round-trip through encode/decode to its captured
    # bytes. 19200 -> 00 4B 00 00 is the one the bench needs today.
    sbaud_bytes = {9600: "80 25 00 00", 19200: "00 4b 00 00", 38400: "00 96 00 00",
                   57600: "00 e1 00 00", 115200: "00 c2 01 00",
                   230400: "00 84 03 00", 460800: "00 08 07 00"}
    sbaud_ok = True
    for baud, want in sbaud_bytes.items():
        got = encode_sensor_baud(baud)
        if got != bytes.fromhex(want) or decode_sensor_baud(got)[0] != baud:
            failures.append(f"sensor baud {baud}: encoded {got.hex(' ')}, "
                            f"want {want}")
            sbaud_ok = False
    try:
        encode_sensor_baud(12345)
        failures.append("encode_sensor_baud accepted an off-whitelist rate")
        sbaud_ok = False
    except ValueError:
        pass
    if decode_sensor_baud(b"\xff\xff\xff\xff")[0] is not None:
        failures.append("blank sensor baud word should decode to None")
        sbaud_ok = False
    if sbaud_ok and verbose:
        print("  ok  sensor UART baud word (19200 -> 00 4B 00 00), "
              "whitelist enforced")

    # debug unlock: canonical FNV-1a vectors, then the two verified panel codes
    fnv_ok = (fnv1a32(b"") == FNV_OFFSET
              and fnv1a32(b"a") == 0xE40C292C
              and fnv1a32(b"foobar") == 0xBF9CF968)
    unlock_ok = (unlock_code(0x01299905, 1, 1, 2005) == 0xBEA488F6
                 and unlock_code(0x01299905, 2, 1, 2005) == 0xD9F0969B)
    if not fnv_ok:
        failures.append("FNV-1a-32 does not match canonical test vectors")
    elif not unlock_ok:
        failures.append("unlock_code does not reproduce the verified panel code")
    elif verbose:
        print("  ok  debug unlock code (serial 0x01299905, 01/01/2005 -> BEA488F6)")

    # ---- restorable panel-data regions (offline; no hardware) -------------
    # 1. the map itself. These numbers are pinned so the restore path and the
    #    backup buttons / reflash checkbox can never drift apart:
    #      config_area  0x7F0000 +0x10000  == the "Back up config area" button
    #      panel_data   0x7B8000 +0x48000  == the "Write configuration data"
    #                                         checkbox's span, and the JTAG
    #                                         paneldata.bin dump (4.2)
    region_ok = True
    cfg_area = get_restore_region("config_area")
    pdata = get_restore_region("panel_data")
    if (cfg_area.start, cfg_area.length) != (0x7F0000, 0x10000):
        failures.append(f"config_area region moved: 0x{cfg_area.start:06X}"
                        f"+{cfg_area.length}, want 0x7F0000+0x10000")
        region_ok = False
    if (pdata.start, pdata.length) != (0x7B8000, 0x48000):
        failures.append(f"panel_data region moved: 0x{pdata.start:06X}"
                        f"+{pdata.length}, want 0x7B8000+0x48000")
        region_ok = False
    # the backup button and the restore must ask for the same bytes
    if cfg_area.end != FLASH_SIZE or cfg_area.length != FLASH_SIZE - 0x7F0000:
        failures.append("config_area no longer matches the 'Back up config "
                        "area (0x7F0000-0x800000)' button's span")
        region_ok = False
    # ...and the panel-data region must equal the reflash checkbox's span
    if (pdata.start, pdata.end) != (PANEL_DATA_START, PANEL_DATA_END):
        failures.append("panel_data no longer matches the 'Write configuration "
                        "data' checkbox span PANEL_DATA_START..PANEL_DATA_END")
        region_ok = False
    if DEFAULT_RESTORE_REGION != "panel_data":
        failures.append("the default restore region is no longer panel_data")
        region_ok = False
    for r in RESTORE_REGIONS:
        if r.start < PANEL_DATA_START or r.end > PANEL_DATA_END:
            failures.append(f"region {r.key} escapes the panel-data region")
            region_ok = False
        es, ee = region_erase_span(r)
        if es > r.start or ee < r.end or es % SECTOR_SIZE or ee % SECTOR_SIZE:
            failures.append(f"region {r.key}: bad erase span "
                            f"0x{es:06X}-0x{ee:06X}")
            region_ok = False
        if es < PANEL_DATA_START or ee > PANEL_DATA_END:
            failures.append(f"region {r.key}: erase span leaves the panel-data "
                            f"region")
            region_ok = False
    if get_restore_region("config_sector").start != CONFIG_SECTOR:
        failures.append("config_sector region does not sit on CONFIG_SECTOR")
        region_ok = False
    # the deliberately unaligned one: its sector span must widen to the sector
    if region_erase_span("user_codes") != (CONFIG_SECTOR,
                                           CONFIG_SECTOR + SECTOR_SIZE):
        failures.append("user_codes erase span is not its enclosing sector")
        region_ok = False
    if get_restore_region("user_codes").aligned:
        failures.append("user_codes should be a partially covered sector")
        region_ok = False
    if region_ok and verbose:
        print("  ok  restore regions: config_area 0x7F0000+0x10000, "
              "panel_data 0x7B8000+0x48000, erase spans sector-aligned")

    # 2. bounds: in-region accepted, out-of-region rejected
    bounds_ok = True
    for addr, n, why in ((0x7F0000, 0x10000, "whole config area"),
                         (0x7F1000, 0x1000, "config sector"),
                         (ADDR_USER_CODES, LEN_USER_CODES, "user codes"),
                         (0x7B8000, 0x48000, "whole panel-data region")):
        try:
            check_region_bounds(addr, n)
        except PanelError as exc:
            failures.append(f"check_region_bounds rejected {why}: {exc}")
            bounds_ok = False
    for addr, n, why in ((0x000000, 0x1000, "firmware sector 0"),
                         (0x7B7FFF, 2, "one byte below the region start"),
                         (0x7FFFFF, 2, "running past the end of flash"),
                         (0x7B7000, 0x2000, "straddling the panel-data start"),
                         (0x7F0000, 0x10001, "one byte past the device"),
                         (0x7F1000, 0, "zero length")):
        try:
            check_region_bounds(addr, n)
            failures.append(f"check_region_bounds ACCEPTED {why} "
                            f"(0x{addr:06X}+{n}) - it must not")
            bounds_ok = False
        except PanelError:
            pass
    if bounds_ok and verbose:
        print("  ok  region bounds: in-region accepted, firmware/straddling/"
              "zero-length rejected")

    # 3. file sizing: exact-size accepted as-is, whole-flash sliced at the
    #    right offset, everything else refused.
    file_ok = True
    exact = bytes(range(256)) * (0x10000 // 256)          # 64 KiB, 0x10000
    res = region_payload("config_area", exact, "config_area.bin")
    if res["sliced"] or res["data"] != exact or res["offset"] != 0:
        failures.append("an exact-size config_area file was not taken as-is")
        file_ok = False

    dump = bytearray(FLASH_SIZE)
    marker = bytes((i * 7 + 3) & 0xFF for i in range(0x10000))
    dump[0x7F0000:0x800000] = marker
    pd_marker = bytes((i * 5 + 11) & 0xFF for i in range(0x48000))
    dump[0x7B8000:0x800000] = pd_marker
    dump[0x7F0000:0x800000] = marker                       # config area on top
    res = region_payload("config_area", bytes(dump), "full_8MiB.bin")
    if not res["sliced"] or res["offset"] != 0x7F0000 or res["data"] != marker:
        failures.append("the 8 MiB slice for config_area is not "
                        "dump[0x7F0000:0x800000]")
        file_ok = False
    res = region_payload("panel_data", bytes(dump), "full_8MiB.bin")
    if (not res["sliced"] or res["offset"] != 0x7B8000
            or res["data"] != bytes(dump[0x7B8000:0x800000])
            or len(res["data"]) != 0x48000):
        failures.append("the 8 MiB slice for panel_data is not "
                        "dump[0x7B8000:0x800000]")
        file_ok = False
    # a panel-data-sized file restores panel_data as-is, but is the wrong size
    # for config_area (it is neither exact nor long enough to slice)
    if region_payload("panel_data", bytes(dump[0x7B8000:]))["sliced"]:
        failures.append("a 0x48000-byte file should be taken as-is for "
                        "panel_data, not sliced")
        file_ok = False
    for blob, key, why in ((b"\xff" * (0x10000 - 1), "config_area", "one byte short"),
                           (b"\xff" * (0x10000 + 1), "config_area", "one byte long"),
                           (b"\xff" * IMAGE_SIZE, "config_area",
                            "a firmware-only image (ends at 0x7B8000)"),
                           (b"\xff" * IMAGE_SIZE, "panel_data",
                            "a firmware-only image (ends at 0x7B8000)"),
                           (b"", "config_area", "an empty file"),
                           (b"\xff" * (FLASH_SIZE + 1), "config_area",
                            "larger than the flash device")):
        try:
            region_payload(key, blob, why)
            failures.append(f"region_payload ACCEPTED {why} ({len(blob)} B) "
                            f"for {key} - it must not")
            file_ok = False
        except PanelError:
            pass
    if file_ok and verbose:
        print("  ok  restore files: exact size taken as-is, 8 MiB dump sliced "
              "at 0x7F0000 / 0x7B8000, wrong sizes refused")

    print()
    if failures:
        print(f"FAILED ({len(failures)}):")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("panellink selftest: all checks passed")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if "--ports" in argv:
        ports = list_ports()
        if not ports:
            print("no serial ports found")
            return 1
        for dev, desc in ports:
            print(f"  {dev:10s} {desc}")
        return 0
    if "--unlock" in argv:
        i = argv.index("--unlock")
        rest = argv[i + 1:]
        if len(rest) < 4:
            print("usage: --unlock <serial-hex> <month> <day> <year>")
            print("   e.g. --unlock 0x01299905 1 1 2005")
            return 2
        sn = int(rest[0], 16)
        mm, dd, yy = int(rest[1]), int(rest[2]), int(rest[3])
        code = unlock_code(sn, dd, mm, yy)
        print(f"serial 0x{sn:08X}  {mm:02d}/{dd:02d}/{yy:04d}  ->  "
              f"unlock {code:08x}")
        return 0
    print(__doc__)
    print("\nUsage: python -m fwres.panellink "
          "[--selftest | --ports | --unlock <sn> <m> <d> <y>]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
