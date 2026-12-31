"""Z-Wave device screens (door lock, switch, thermostat, their scene-action
editors, lock users, lock codes, "acquiring ..." screens) read through the
widget pointers each screen object keeps.

The constructor stores every widget it later changes in a member of the screen
(`str rN,[r4,#off]` right after the `bl` that builds it), at a fixed offset.  So
one read of the screen object gives the address of every widget that can change,
and one read of +0x40..+0x6F of a widget gives its state:

    +0x44 bit 0  visible        +0x54  PegIcon: bitmap index
    +0x50        vtable         +0x58  text pointer (UTF-16, 0 = empty)
                                +0x6C  text: string id, 0 = set by pointer

The offsets are derived from the loaded image; no address is written here.
"""
import copy
import struct

from fwres import screens as S

_SETPOINTS = ("setpoint up", "setpoint down",
              "heat setpoint up", "heat setpoint down",
              "previous mode", "next mode",
              "previous fan mode", "next fan mode")


def _thermostat(*ids):
    """`ids` in the order of _SETPOINTS."""
    return dict(zip(ids, _SETPOINTS))


_KEYPAD = {10: "cursor right", 11: "cursor left", 13: "delete",
           14: "backspace"}
_PAGE = {1: "page up", 2: "page down"}
_DEVICE = {2: "previous device", 3: "next device"}
_LOCK, _UNLOCK = "LOCK the door", "UNLOCK the door"

#: {screen: {button id: what it does}} for the buttons whose own text or
#: artwork does not say.  "G" is 1.19.4, "E" the 1.21-based image; a plain dict
#: serves both.
LABELS = {
    "DoorLockScreen": {
        "G": {2: "lock user codes", 3: _LOCK, 4: _UNLOCK, 5: "rename",
              6: "auto disarm on/off"},
        "E": {1: _LOCK, 2: _UNLOCK, 3: "auto disarm on/off",
              6: "lock user codes", 7: "rename"}},
    "DoorLockMcEndpointScreen": {1: _LOCK, 2: _UNLOCK},
    "DoorLockActionScreen": _DEVICE,
    "DoorLockUsersScreen": _PAGE,
    "NewLockCodeKeypadScreen": _KEYPAD,
    "NewLockCodePendingScreen": {},
    "RemoveDoorLockUserCodeScreen": {},
    "AcquireDoorLockUserCodeScreen": {},
    "AcquireDeviceModesScreen": {},
    "ZWaveRemoveLockCodeConfirmationScreen": {1006: "REMOVE the code"},
    "SwitchScreen": {},
    "SwitchActionScreen": _DEVICE,
    "SwitchMcEndpointScreen": {},
    "ThermostatScreen": {
        "G": _thermostat(2, 3, 7, 6, 4, 5, 9, 8),
        "E": _thermostat(1, 2, 6, 5, 3, 4, 8, 7)},
    "ThermostatScreen2": {1: "humidity setpoint up",
                          2: "humidity setpoint down",
                          3: "previous humidity mode",
                          4: "next humidity mode"},
    "ThermostatActionScreen": {**_thermostat(1, 2, 11, 9, 3, 12, 13, 14),
                               7: "previous device", 8: "next device"},
    "ThermostatMcEndpointScreen": _thermostat(1, 2, 6, 5, 3, 4, 8, 7),
    "ZWaveAcquireDeviceStateScreen": {},
    "ZWaveAcquireBasicDeviceStateScreen": {},
    "ZWaveAcquireAssociationsScreen": {},
}
SCREENS = frozenset(LABELS)

#: Screens whose picture changes later than the press, when the device answers.
DEVICE_SCREENS = frozenset(n for n in SCREENS if n.startswith(
    ("DoorLockScreen", "DoorLockMc", "SwitchScreen", "SwitchMc",
     "ThermostatScreen", "ThermostatMc")))

#: Screens that sit waiting for the radio until their ok button appears.
WAITING_SCREENS = frozenset((
    "NewLockCodePendingScreen", "ZWaveAcquireDeviceStateScreen"))

#: The constructor's own text in fields the panel always fills in: shown as if
#: real they would be a made-up temperature or door state.
FILLER = frozenset(("30", "cool", "auto", "manual", "unlocked", "locked",
                    "setpoint", "heat setpoint"))
#: ... and the icons that would claim a state nobody has read
STATE_ICONS = ("icon_ui_locked", "icon_ui_unlock", "checkbox_o")

TEXT_KINDS = frozenset(("PegPrompt", "PegTextBox", "PegEditField"))
TITLES = {"TitleControl": (0x9C, 0xA0), "ThinTitleControl": (0x9C,)}
SLIDER = "ThinSliderControl"

#: DoorLockUsersScreen: three pointers per kind of row, 0 = no such row.
#: {class: (member of row 0, x)}; rows are at y = 55 + 49 k.
USER_ROWS = {"DoorLockUserControl": (0xAC, 13),
             "DoorLockCodeRefreshControl": (0xB8, 324),
             "DoorLockCodeRemoveControl": (0xC4, 324)}
USER_ROW_Y, USER_ROW_PITCH = 55, 49
ROW_LABELS = {"DoorLockUserControl": "set a code: row %d",
              "DoorLockCodeRefreshControl": "read the code from the lock: row %d",
              "DoorLockCodeRemoveControl": "remove the code: row %d"}

#: string id the battery field shows for a low battery
BATTERY_LOW = {"G": 0x48A, "E": 0x4CC}

#: BatteryControl's bar: Color_Table[0x61] from 60 %, PEG's own colours 11
#: (YELLOW) from 20 % and 1 (RED) below.  PEG's palette is not in the image, so
#: the exact shade of the last two is assumed.
BATTERY_GREEN = 0x61
BATTERY_YELLOW, BATTERY_RED = (252, 252, 84, 255), (168, 0, 0, 255)

STATE_OFF, STATE_LEN = 0x40, 0x30
LEVEL_OFF = 0xD4                       # ThinSliderControl: dots lit, 0..12
DOTS, DOT_X, DOT_PITCH, SLIDER_Y = 12, 0x58, 25, 154


def labels(name, tag):
    d = LABELS.get(name) or {}
    return d.get(tag, {}) if "G" in d else d


def _held(data, at, end):
    """Member offset the object built by the `bl` at `at` is stored in."""
    for a in range(at + 4, min(at + 0x44, end), 4):
        v = S.u32(data, a)
        if v >> 24 == 0xEB:                        # the next call
            return None
        if v & 0xFFFF0000 == 0xE5840000 and v & 0xFFF >= 0x9C:
            return v & 0xFFF                       # str rN,[r4,#off]
    return None


def member_map(fw, ctor, widgets):
    """{member offset: widget index} of one constructor's widgets."""
    out = {}
    for i, w in enumerate(widgets):
        at = w.get("at")
        if at and 0 <= at - ctor < 0x3000 and str(w.get("kind"))[:1] != "<":
            off = _held(fw.data, at, len(fw.data) - 4)
            if off is not None:
                out[off] = i
    return out


def built(fw, ctor, cls):
    """Address of the call that builds a `cls`, in `ctor` or in the functions
    of the same class that follow it (the design tree covers only `ctor`)."""
    c = fw.classes.get(cls)
    if not c or not c.ctors:
        return None
    end = min((k for v in fw.classes.values() for k in (v.ctors or ())
               if k > ctor), default=ctor)
    for a in range(ctor, min(end, ctor + 0x3000), 4):
        w = S.u32(fw.data, a)
        if w >> 24 == 0xEB:
            off = w & 0xFFFFFF
            if a + 8 + 4 * (off - ((off & 0x800000) << 1)) == c.ctors[0]:
                return a
    return None


def slider_member(fw, ctor):
    """Member offset of the dimmer slider, or None."""
    at = built(fw, ctor, SLIDER)
    return None if at is None else _held(fw.data, at, len(fw.data) - 4)


def add_titles(fw):
    """The multi-channel screens build their title bar after the constructor:
    give them the one of the screen they are a variant of."""
    by_name = {s["name"]: s for s in fw.screens}
    for name in SCREENS:
        s, donor = by_name.get(name), by_name.get(name.replace("McEndpoint", ""))
        if not s or not donor or donor is s or any(
                w["kind"] == "TitleControl" for w in s["widgets"]):
            continue
        ws, top = s["widgets"], next((w for w in donor["widgets"]
                                      if w["kind"] == "TitleControl"), None)
        at = built(fw, s["ctor"], "TitleControl")
        if top is None or at is None:
            continue
        first = len(ws)
        for i, src in enumerate([top] + [donor["widgets"][k]
                                         for k in top["children"]]):
            w = copy.deepcopy(src)
            w.update(index=first + i, parent=-1 if i == 0 else first,
                     children=[])
            ws.append(w)
        ws[first].update(at=at, children=list(range(first + 1, len(ws))))


def state(block):
    """(vtable, visible, +0x54, text pointer, string id) of a state block."""
    vis, vt, icon, tp = (struct.unpack_from("<I", block, o - STATE_OFF)[0]
                         for o in (0x44, 0x50, 0x54, 0x58))
    return vt, bool(vis & 1), icon, tp, struct.unpack_from("<I", block, 0x2C)[0]


def flash_text(data, at):
    """A constant text in the image."""
    end = at
    while end < at + 0x180 and data[end:end + 2] not in (b"\0\0", b""):
        end += 2
    return data[at:end].decode("utf-16-le", "replace")
