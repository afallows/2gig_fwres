"""Finger presses by position, for pop-ups that a console `touch` cannot close.

`touch <screen> <widget>` posts a ready-made click whose button number (message
offset 0xA) is 0.  A pop-up's standard ok/cancel/yes/no buttons end the pop-up
with exactly that number, and 0 means "no answer yet": the pop-up is destroyed
but the UI keeps waiting on it, so the panel stops taking presses.

The digitizer does it differently: it publishes one event with the raw x, y
when the finger goes down and another when it lifts, and the UI finds the
button under the finger itself.  `os_event_put` publishes the same two events.

Nothing here is assumed about a firmware version.  `find()` works the event
numbers and the calibration address out of the loaded image and returns None
unless every piece is there, in which case the caller must not press.
"""
import struct

CMD = b"\0os_event_put\0"
#: strh of message type 0xA (finger down) / 0xB (finger up)
_DOWN = struct.pack("<2I", 0xE3A0100A, 0xE1C510B8)
_UP = struct.pack("<2I", 0xE3A0000B, 0xE1C100B8)
#: copy of the seven calibration words onto the stack
_CAL = struct.pack("<4I", 0xE8B5000F, 0xE8A4000F, 0xE8950007, 0xE8840007)
_ENTRY = 0xE1A0C00D                      # mov ip, sp
_SWITCH = 0xE08FF106                     # add pc, pc, r6, lsl #2
RAW_MAX = 0xFFF
#: the standard pop-up buttons: ok, cancel, yes, no, retry and their kin
POPUP_ENDS = frozenset(range(1000, 1010))


def _w(d, a):
    return struct.unpack_from("<I", d, a)[0]


def _all(d, pat):
    out, i = [], d.find(pat)
    while i >= 0:
        if not i & 3:
            out.append(i)
        i = d.find(pat, i + 1)
    return out


def _only(d, pat):
    r = _all(d, pat)
    return r[0] if len(r) == 1 else None


def _entry(d, a):
    for b in range(a, max(a - 0x200, 0), -4):
        if _w(d, b) == _ENTRY:
            return b
    return None


def _calls(d, target, lo, hi):
    out = []
    for a in range(lo, hi, 4):
        v = _w(d, a)
        if v >> 24 == 0xEB:
            f = v & 0xFFFFFF
            f -= (f & 0x800000) << 1
            if a + 8 + 4 * f == target:
                out.append(a)
    return out


def find(d):
    """{'down', 'up', 'cal'} for a firmware image, or None if unsupported."""
    try:
        if CMD not in d:
            return None
        dn, up = _only(d, _DOWN), _only(d, _UP)
        if None in (dn, up):
            return None
        maps = [m for m in (_cal_at(d, i) for i in _all(d, _CAL)) if m]
        if len(maps) != 1:
            return None
        lo, hi = max(0, dn - 0x100000), min(len(d) & ~3, dn + 0x100000)
        cd = _calls(d, _entry(d, dn), lo, hi)
        cu = _calls(d, _entry(d, up), lo, hi)
        if len(cd) != 1 or len(cu) != 1:
            return None
        got = {}
        # both calls sit in one switch: `cmp`, table of halfwords, case blocks
        for s in range(max(0, cd[0] - 0x2000), cd[0], 4):
            if _w(d, s) != _SWITCH:
                continue
            first = _case_base(d, s)
            if first is None:
                continue
            for k in range(0x200):
                t = s + 8 + 4 * struct.unpack_from("<H", d, s + 4 + 2 * k)[0]
                for name, c in (("down", cd[0]), ("up", cu[0])):
                    if c - 0x14 <= t <= c and not _branch_between(d, t, c):
                        got.setdefault(name, set()).add(first + k)
                if k >= _case_count(d, s):
                    break
        if any(len(got.get(n, ())) != 1 for n in ("down", "up")):
            return None
        return {"down": got["down"].pop(), "up": got["up"].pop(),
                "cal": maps[0][0], "mode": maps[0][1]}
    except (struct.error, TypeError):
        return None


def _lit(d, a):
    v = _w(d, a)
    return _w(d, a + 8 + (v & 0xFFF) * (1 if v & 0x800000 else -1))


def _cal_at(d, i):
    """(calibration address, address of the mode word or None) for the copy at
    `i`, or None when the code around it is not the calibration routine."""
    ld = [a for a in range(i - 12, i, 4) if _w(d, a) & 0x0F7FF000 == 0x051F5000]
    if len(ld) != 1:
        return None
    n = [_w(d, i + 16 + 4 * k) for k in range(3)]
    if n[0] == 0xE59D401C and n[1] == 0xE3540000:    # divisor straight away
        return _lit(d, ld[0]), None
    if (n[0] & 0xFF7FF000 == 0xE51F1000 and n[1] & 0xFFFFF000 == 0xE5910000
            and n[2] == 0xE3500003):                 # mode 3: x, y used as is
        return _lit(d, ld[0]), _lit(d, i + 16) + (n[1] & 0xFFF)
    return None


def find_keys(d):
    """{'home': event, 'emergency': event} for the two keys beside the glass,
    or None.  Taken from the firmware's own table of event names, which must
    also name the finger-down event where `find` found it."""
    pen = find(d)
    if not pen:
        return None

    def at(name):
        i = d.find(b"\0" + name + b"\0") + 1
        hits = _all(d, struct.pack("<I", i)) if i else []
        return hits[0] if len(hits) == 1 else None

    glass = at(b"PANEL_TOUCH_SCREEN_DOWN")
    out = {"home": at(b"PANEL_HOME_BUTTON_PRESSED"),
           "emergency": at(b"PANEL_EMERGENCY_BUTTON_PRESSED")}
    if glass is None or None in out.values():
        return None
    base = glass - 4 * pen["down"]
    out = {k: (v - base) // 4 for k, v in out.items()}
    return out if all(0 < v < 0x200 for v in out.values()) else None


def key_command(event, pressed):
    return "os_event_put %X %d 0" % (event, 1 if pressed else 0)


def _branch_between(d, a, b):
    return any(_w(d, x) >> 24 == 0xEA for x in range(a, b, 4))


def _imm(v):
    r = ((v >> 8) & 15) * 2
    v &= 0xFF
    return ((v >> r) | (v << (32 - r))) & 0xFFFFFFFF if r else v


def _case_count(d, s):
    for a in range(s - 4, s - 0x20, -4):
        if _w(d, a) & 0xFFF0F000 == 0xE3500000:      # cmp rN, #last
            return _imm(_w(d, a) & 0xFFF)
    return -1


def _case_base(d, s):
    """Event number of case 0: undo the subs/adds in front of the first table."""
    base = 0
    for a in range(s - 4, s - 0x30, -4):
        v = _w(d, a)
        if v & 0xFFF00000 == 0xE2500000:             # subs r0, r0, #n
            base += _imm(v & 0xFFF)
        elif v & 0xFFF00000 == 0xE2900000:           # adds r0, r0, #n
            base -= _imm(v & 0xFFF)
        elif v & 0xFFF0FFFF == 0xE5900000:           # ldr r0, [message]
            return base if base > 0 else None
    return None


def queries(info):
    """Console reads that `calibration_from` needs."""
    out = ["memory_dump %08X 30" % (info["cal"] & ~15)]
    if info["mode"] is not None:
        out.append("memory_dump %08X 20" % (info["mode"] & ~15))
    return out


def calibration_from(info, mem):
    """The map from a {address: byte} store; None while bytes are missing."""
    try:
        raw = bytes(mem[info["cal"] + k] for k in range(28))
        mode = (None if info["mode"] is None else
                struct.unpack("<I", bytes(mem[info["mode"] + k] for k in range(4)))[0])
    except KeyError:
        return None
    return calibration(raw, mode)


def calibration(raw, mode=None):
    """The seven calibration words, or None when they are not a usable map."""
    m = struct.unpack("<7i", raw[:28])
    if m[6] == 0 or mode == 3:
        return (1, 0, 0, 0, 1, 0, 1)                 # the panel uses x, y as is
    return m if m[0] * m[4] - m[1] * m[3] else None


def to_screen(m, rx, ry):
    div = lambda n: int(n / m[6])                    # C division
    return (div(m[0] * rx + m[1] * ry + m[2]), div(m[3] * rx + m[4] * ry + m[5]))


def to_raw(m, x, y):
    """Raw digitizer reading that lands on screen x, y; None if it cannot."""
    det = m[0] * m[4] - m[1] * m[3]
    u, v = (x + .5) * m[6] - m[2], (y + .5) * m[6] - m[5]
    rx = round((m[4] * u - m[1] * v) / det)
    ry = round((m[0] * v - m[3] * u) / det)
    if not (0 <= rx <= RAW_MAX and 0 <= ry <= RAW_MAX):
        return None
    sx, sy = to_screen(m, rx, ry)
    return (rx, ry) if abs(sx - x) <= 3 and abs(sy - y) <= 3 else None


def commands(info, rx, ry):
    """The two console commands (numbers are hex) for one press and release."""
    return ("os_event_put %X %X %X" % (info["down"], rx, ry),
            "os_event_put %X 0 0" % info["up"])
