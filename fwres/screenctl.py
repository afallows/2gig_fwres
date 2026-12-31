"""fwres/screenctl.py -- live Screen Controller for the GC2/GC2e panel.

Connects to the panel's diagnostic UART, tracks which screen the panel is on
(by parsing ``SetScreen:  escreenid NN`` from the console), renders that screen
with ``screens.compose()``, and overlays the real touch buttons as click
targets.  Clicking a rendered button sends ``touch 0 <widget_id>`` over the
wire -- so you can drive a panel whose digitizer is dead.

Live-data fidelity
------------------
``screens.compose()`` alone draws the *design-time* template: every widget the
constructor built, with whatever literal the constructor happened to assign.
The real panel hides a lot of that and fills the rest in at run time.  This
module closes the gap by building a **live screen dict** (a deep copy of the
static one with live state applied) and composing THAT:

* feature-gated widgets the unit has disabled are removed, subtree and all
  (``panel_features``; see ``build/RENDER_GAP.md`` s3);
* count badges (alerts / alarms / messages) disappear entirely at zero and
  carry the live number otherwise (RENDER_GAP s5);
* the two ``TitleControl`` prompts get the live status text when the
  constructor left them empty (RENDER_GAP s6);
* placeholder literals a run-time ``SetText`` overwrites are replaced with the
  live value where one is known (RENDER_GAP s1/s2).

The ``EnvironmentControl`` region (``[0,45,187,271]`` -- clock / calendar /
weather) has no widget entries at all because its constructor takes scalars
rather than a ``PegRect*``, so it is painted straight into the composed RGBA
buffer from the sub-rects recovered by re-running the control constructors with
``a1=0, a2=45`` (RENDER_GAP s4).  Painting the buffer rather than the Tk canvas
keeps the saved PNG and the on-screen render identical.

Two ways to run:
    python -m fwres.screenctl [firmware.bin] [COMport]      # standalone window
    from fwres import screenctl; screenctl.build(nb, app)   # embed as a tab

Notes
-----
* The debug console is plain ASCII at 115200 8N1, CR line endings.  It is a
  different protocol from panellink's framed reflash path; we only reuse
  panellink.SerialPort (raw bytes) and list_ports().
* The backlight blanks ~30 s after activity and injected touches do NOT wake it
  (dead digitizer), so we resend ``lcd_brightness 12`` before every touch and on
  a keep-alive timer.
* Debug must already be unlocked for ``touch`` to work (``unlock <code>``); use
  the Unlock field, or do it once in a terminal.  See DEBUG_UNLOCK.md.
* Every live query is READ-ONLY.  Nothing here arms, disarms, sounds or writes.
"""
from __future__ import annotations

import base64
import bisect
import copy
import datetime
import hashlib
import json
import os
import queue
import re
import struct
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
# Only the PARENT goes on sys.path.  Putting the fwres/ dir itself on sys.path
# makes stdlib `import types` resolve to fwres/types.py and breaks tkinter/enum.
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from fwres import screens as S           # noqa: E402
from fwres import progfields as PF       # noqa: E402
from fwres import listfields as LF       # noqa: E402
from fwres import devscreens as DS       # noqa: E402
from fwres import penpress as PP         # noqa: E402
from fwres import panelkeys as PK        # noqa: E402
from fwres import bridgelink as BL       # noqa: E402
from fwres import panellink              # noqa: E402
try:
    from s2build.container import Image  # noqa: E402
except Exception:
    Image = None

DEFAULT_FW = os.path.join(_ROOT, "orig", "cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin")
_RE_SETSCREEN = re.compile(rb"SetScreen:\s+escreenid\s+(\d+)")
CR = b"\r"

#: The debug console runs 115200 8N1 (module header, section 1).  This is the
#: Connect default; the Controller's Baud box can override it.
DEFAULT_BAUD = 115200

# --------------------------------------------------------------------------
# Which screen is the panel on RIGHT NOW?
#
# The panel PUSHES `SetScreen:  escreenid NN` on every screen change but emits
# nothing when a console attaches, so a fresh connection used to render a fixed
# default (HomeScreen 53) and stay wrong until the next transition -- up to 30 s
# away, and indefinitely if nobody touches the panel.  A fixed default is a lie
# on this unit in particular: it idles on SecurityScreen (79), not 53.
#
# The id is readable directly.  `SetScreen` (0x003AD960) prints the line and
# then commits the same values to a small SDRAM record:
#
#       003AD968  sub r0, pc, #0x3c      ; "SetScreen"
#       003AD96C  sub r1, pc, #0x34      ; "escreenid  %d  timeout  %d"
#       003AD970  mov r2, r4             ; r4 = the screen id
#       003AD974  bl  printf
#       003AD978  ldr r0, =0x0103CDDC
#       003AD97C  stm r0, {r4, r6}       ; [+0] = screen id, [+4] = timeout
#
# So 0x0103CDDC is the very number the wire protocol reports, written by the
# same function that reports it, and `memory_dump 0103CDDC 4` reads it back for
# free.  Confirmed on the bench unit: idle on SecurityScreen the dump read
# `4F 00 00 00 1E 00 00 00` = screen 79 / timeout 30, matching the last
# `SetScreen:  escreenid  79  timeout  30` on the wire.
#
# NOT 0x007FA774.  The FATAL_ERROR dump prints THAT one as `Screen_ID` and it
# looks like the obvious source, but it is the crash record rather than live
# state.  The fatal handler at 0x0003343C does
#       0003343C  ldr  r8, =0x0103CDDC
#       00033440  ldrh r1, [r8]              ; read the live id ...
#       00033444  ldr  r8, =0x00002774
#       00033448  add  r8, r8, r4            ; r4 = 0x007F8000
#       0003344C  strh r1, [r8]              ; ... and snapshot it
# i.e. it COPIES this same variable into a record based at 0x007F8000, and
# 0x007F8000 + 0x2774 = 0x007FA774 is exactly the address the dump reads back
# (the same handler stores pxCurrentTCB at [r4,#0x18C] and the dump reads
# 0x007F8000+0x18C, which pins the base).  0x007FA774 also sits in the flash
# panel-data region 0x7B8000-0x7FFFFF, which cannot be rewritten on every
# screen change.  It holds the screen the panel last DIED on -- on the bench
# unit it reads 79 and does not move, agreeing with the live value only by
# luck, because the last crash happened on the idle screen.
#: SDRAM word holding the live screen id.  Read-only.  PER-IMAGE: the address
#: differs between firmware builds (0x0103CDDC on GC2 V1.19.3.1, 0x01046CC0 on
#: the GC2E-derived image -- both live-verified, see GC2E_FIRMWARE_FACTS.md),
#: so it is resolved from FIRMWARE_FACTS at image load, None until then and
#: None for an unrecognised image (the live SDRAM read is then simply not
#: made; screen identity falls back to pushed `SetScreen` lines).
SCREEN_ID_ADDR = None
#: the console command that reads it (memory_dump takes a hex address and a hex
#: length, neither with an 0x prefix).  Resolved with SCREEN_ID_ADDR.
SCREEN_ID_QUERY = None
#: the row its reply comes back on: `0103CDDC    4F 00 00 00    O`
_RE_SCREEN_MEM = None

# --------------------------------------------------------------------------
# Feature flags.  `panel_feature_enables` lives at flash 0x007F1224 and is read
# by exactly two firmware functions: FeatureEnabled(idx) at 0x0033F8D4 and
# FeatureVisible(idx) at 0x0033F9A4.  Both index a byte through the dispatch
# table at 0x0033F8F8; bit0 = enabled, bit1 = visible.  The feature index is
# NOT the byte index -- this is the recovered indirection.
# --------------------------------------------------------------------------
FEATURE_BYTE = {1: 0x00, 2: 0x01, 3: 0x02, 4: 0x03,
                5: 0x06, 6: 0x07, 7: 0x09, 9: 0x0A}
#: indices 0 and 8 share one handler: (fb[0] & 7) == 7
FEATURE_TRIPLE = (0, 8)
#: console `panel_features` names for the indices whose meaning is proven.
FEATURE_NAME = {1: "ZWAVE", 3: "GSM", 5: "ZWAVE_SWITCHES",
                6: "ZWAVE_THERMOSTATS", 7: "ZWAVE_DOOR_LOCKS", 9: "ENERGY"}

#: {screen class name: [(widget_index, "enabled"|"visible", feature_index)]}
#: every feature-gated widget in the image (build/rg_runtime.json ["feature"]).
#: AUTHORED BY CLASS NAME -- numeric screen ids are renumbered between firmware
#: builds (GC2 vs the GC2E-derived image), class names are not.  The numeric
#: view the hot paths use is FEATURE_GATES, rebuilt by resolve_screen_tables()
#: whenever an image is loaded.
FEATURE_GATES_BY_NAME = {
    "DoorLockScreen":  [(3, "enabled", 8), (24, "enabled", 8)],
    "ServicesScreen":  [(0, "visible", 1), (2, "enabled", 1),
                        (5, "visible", 9)],                # 5 = energy tile
    "ZWaveHomeScreen": [(6, "enabled", 5), (9, "enabled", 6),
                        (15, "enabled", 7)],
}
#: {screen_id: ...} -- the numeric view for the LOADED image; empty until
#: resolve_screen_tables() has run (ScreenController.__init__ does it).
FEATURE_GATES = {}

#: Buttons (offset in the screen object) the panel shows only in some states:
#: not drawn, and not to be pressed, until the screen's plan has read which.
UNSURE_BUTTONS = {
    "ServicesScreen": (0xA0, 0xAC),         # failed Z-Wave devices, `energy`
    "AddRemoveDevicesScreen": (0xC8,),      # `Remove Failed Devices`, GC2E
    "AssociationsScreen": (0xA4, 0xA8, 0xAC, 0xB0),
    "ZWaveBasicDeviceScreen": (0x9C, 0xA0),
    "ZWaveAdvancedToolboxScreen": (0x9C, 0xA0, "shift"),
}
#: What to call buttons that carry a picture only: {screen: {id: label}}.
BUTTON_LABELS = {
    "ServicesScreen": {2: "failed Z-Wave devices"},
    "ZWaveBasicDeviceScreen": {3: "value"},
    "AssociationsScreen": {5: "remove associations", 6: "rename"},
}
#: Screens whose title bar is built after the constructor, where the design
#: tree does not look: {screen: a screen with the same bar}.
#: Screens whose title depends on where they were opened from: blank until the
#: plan has read it, not the panel's status and not what the constructor holds.
PLAN_TITLES = ("ZWaveUserDevicesScreen", "ZWaveUserDevicesChildrenScreen",
               "AddRemoveDevicesScreen")
LATE_TITLES = {"ZWaveUserDevicesChildrenScreen": "ZWaveUserDevicesScreen"}

# --------------------------------------------------------------------------
# Constructor-tail visibility gates -- the PHANTOM CONTROL class.
#
# A screen constructor builds its whole widget tree and then, at the very end,
# takes controls back OUT of it for the conditions that do not apply.  It does
# that through one helper:
#
#       SetChildVisible(this, widget_id, visible)   0x003AF008
#           id -> child via vtable+0x64, then 0x003AEFC8, which
#           Add()s the child when visible != 0 and Remove()s it when 0.
#
# fwres records the CONSTRUCTION and never the removal, so every such control
# survives into the static tree.  On the panel it is simply not there, and a
# rendered button that the panel does not have is worse than cosmetic: the
# operator clicks it and the touch lands on empty background.  The same defect
# class as FEATURE_GATES above, one level less direct -- FeatureEnabled() is
# only one of the predicates a screen gates on.
#
# The image contains exactly three of these (scan: every screen constructor,
# from `ctor` to its `ldmdb fp, {..., pc}`, for `bl 0x003AF008` with r2 = 0):
#
#   81 SensorsTestScreen     0x003AC594..0x003AC5D0
#         if (ui_test_mode == 0) hide ids 6,5,3,4
#         = w16 `pass all`, w14 `fail all`, w7 `pass`, w12 `fail`
#    6 AddRemoveDevicesScreen 0x003F9EBC
#         if (ui_test_mode == 0) hide id 4 = w7 `added`
#   59 InstallerToolboxScreen 0x003C0080..0x003C012C
#         if (flash 0x007F1229 != 0)      hide id 4 = w6  `installer test`
#         if (installer test running)     hide ids 4 and 3, else hide id 7
#                                              (w13 `end installer test`)
#         SetChildVisible(id 1 = w0 `radio status`, radio_status_available())
#         if (!(pages & 0x23))            hide ids 10, 9 = the two page arrows
#
# `ui_test_mode` is the word at 0x01641684 (getter 0x003AE7B0, setter
# 0x003AE7C8).  The setter has ONE caller, 0x00339A28, in the PEG message
# dispatcher, reached only by the console debug command that logs
# `Rcvd ui_test_mode cmd: %#x, %d` next to `COMMAND_UI_DEBUG`.  Nothing else in
# the image writes it, so on any panel fwres talks to it is 0 and these five
# controls are never on screen -- confirmed by `081_SensorsTestScreen_real.png`,
# which shows the sensor list and the cancel/ok pair with the 2x2 pass/fail
# block absent from the middle of the screen.
#
# The two InstallerToolbox predicates both have live sources:
#
#   `toolbox_installer_test`  0x003C0080 `ldrb r0, [r5, #0x215]` with
#       r5 = 0x007F1014, i.e. flash 0x007F1229 -- byte 5 of the same
#       `panel_feature_enables` block `_flash_features` reads at 0x007F1224.
#       Nonzero HIDES the button.  This unit reports 0x01.
#
#   `installer_test_running` / `installer_test_idle`  0x003C08C4 reads byte
#       0x54 of the InstallerTest manager singleton at 0x01641BD0, set to 1
#       where the test starts (0x003C0A14) and back to 0 where it ends
#       (0x003C0F34).  The live source is `panel_status`'s
#       `sensor_test_in_progress`, which `_security_tile_keep` already decodes
#       as the same installer-test byte for SecurityScreen's two tiles.  This
#       unit reports 0, so `end installer test` is not on the panel and
#       `walk test` is -- both as captured.
#
#   `radio_modem`  0x003D01E4: FeatureEnabled(3) (GSM) AND the word at
#       0x0100DAE0 + 0x2B0 != 0.  That struct is the one `panel_status` prints
#       from, and +0x2B0 is exactly the member behind its
#       `radio_modem (type)  %s (%d)` line (0x002AB4A8).  This unit answers
#       `radio_modem (type)  None (0)`, so the button is not on the panel --
#       which is what `059_InstallerToolboxScreen_real.png` shows.
#
#   113 ZWaveHomeScreen      0x00415BE4..0x00415C50
#         Five buttons attached by member rather than by id, each with its own
#         expression over FeatureEnabled().  Three of them are the plain
#         feature gates FEATURE_GATES already carries (+0xA0 w6 `switches &
#         controls` = feature 5, +0xA4 w9 `thermostats` = 6, +0xAC w15 `doors
#         and locks` = 7).  The other two are COMPOUND and so could not be:
#             +0x9C w0  `scenes`  visible <=> f5 | f6 | f7
#                 0x00415C10 `mov r2,#1 / orr r0,r7,r6 / orrs r6,r5,r0 /
#                 moveq r2,r5` -- 1 when any device feature is on, else f7,
#                 which in that branch is 0.
#             +0xA8 w12 `rules`   visible <=> FeatureEnabled(0) && (f5|f6|f7)
#                 0x00415C30 `ldrb r0,[sp,#7] / cmp r0,#0 / cmpne r6,#0 /
#                 movne r2,#1`.
#         This unit has f5 and f7 on and f6 off, so `scenes` stays and
#         `thermostats` goes -- which is the capture.  FeatureEnabled(0) is the
#         TRIPLE form, `(fb[0] & 7) == 7`, and fb[0] is 0x0B here, so it is
#         false and `rules` is not on the panel.  We drew it.
#
# Not gated here: ids 9 / 10, the two page arrows.  InstallerToolbox is page 1
# of 2 (page 2 is its own screen, 60 InstallerToolboxScreen2, and the "(1 of 2)"
# / "(2 of 2)" titles are string ids 1104 / 1105), so the `pages & 0x23` test
# passes and the real capture draws both arrows.
#
# ---------------------------------------------------------------------------
# ToolboxScreen3 -- the toolbox page the 2026-08-09 JTAG capture caught at
# 18.8% ROUGH (`build/gc2e/sweep/101_ToolboxScreen3_real.png`): the panel draws
# `telephone test` and `installer toolbox`, fwres drew four buttons.
#
# The removals are NOT in the constructor body, which is why the first scan for
# `bl SetChildVisible` inside `ctor .. ldmdb` found nothing.  They are in the
# helper the constructor tail-calls as its last act, and they go through the
# BY-POINTER form of the helper (GC2 0x003AEFC8 / GC2E 0x00370968) -- the same
# function the by-id form at 0x003AF008 / 0x003709A8 falls through to once it
# has resolved the id.  Both forms have to be scanned for.
#
#   GC2E  ctor 0x003EA4A4, tail helper 0x003EAD8C (bl at 0x003EAD80; the ONLY
#         reference to it in the image, and ToolboxScreen3's vtable holds just
#         one other method, the message handler at 0x003EADFC -- so nothing can
#         put these controls back afterwards)
#   GC2   the identical sequence, inlined at the end of the constructor,
#         0x00424B00..0x00424B4C
#
#   member +0x9C = w9 `cell phone test` (id 5; ctor call 0x003EA994 / 0x00424818)
#         GC2E 0x3EAD9C  bl 0x39292c (singleton) / bl 0x392968 -> r2
#         GC2  0x424B00  bl 0x3d01a8               / bl 0x3d01e4 -> r2
#         then SetChildVisible(this, +0x9C, r2).  0x00392968 / 0x003D01E4 IS
#         the `radio_modem` predicate this table already carries for
#         InstallerToolboxScreen's `radio status`: FeatureEnabled(3) (GSM) AND
#         the word at 0x0100DAE0+0x2B0 != 0, which is exactly what
#         `panel_status` prints as `radio_modem (type)  %s (%d)` (printer
#         0x00202424).  This unit answers `None (0)` -> the button is not on
#         the panel.  Same key, no new predicate.
#
#   member +0xA0 = w13 `Go!Bridge status` (id 7; 0x003EAB78 / 0x004249F0)
#         GC2E 0x3EADB4  bl 0x00010A88 -> veneer -> 0x0004B4C8
#         GC2  0x424B18  bl 0x000109BC -> the same function
#         hidden unless that call returns nonzero AND
#         `[[0x0103C670]+0x40] & 2 == 2` (GC2 pointer 0x0103835C).
#         0x0004B4C8 is `eb_available()` -- named by its one direct caller,
#         0x00052354 `eb_send_udp_packet`, which logs `EB is not available`
#         when it returns 0.  EB = the Ethernet bridge the UI calls Go!Bridge
#         (`eb_network_failure` is a `panel_status` line).  It is:
#               word 0x0100DAE0+0x2B4 == 4 || == 0x0B          <- FIRST clause
#           AND some i in 0..6 with byte [0x007F12A4 + 8*i] == 3
#         +0x2B4 is `sensor_hardware`: the same word `panel_status` prints at
#         0x002023AC (`sensor_hardware  %d (%s)`) and the boot log prints as
#         `sensor_hardware detected %d` (0x0003C61C).  The AND short-circuits,
#         so a `sensor_hardware` we can read live and that is neither 4 nor
#         0x0B decides the whole thing False without needing the flash table --
#         the same shape as `radio_modem`'s GSM short-circuit.  This unit
#         reports `sensor_hardware 1`, so `Go!Bridge status` is not on the
#         panel, which is the capture.
#         The second conjunct is NOT decidable offline and is deliberately not
#         modelled: 0x0103C670 (GC2 0x0103835C) holds a pointer to the ACTIVE
#         network-interface descriptor and +0x40 is that descriptor's flags
#         word.  It is written from a dozen sites -- 0x0015767C picks a flash
#         descriptor per detected modem (0x0016D964 / 0x00179878, both flags
#         6), but 0x00044918, 0x000BD4B0, 0x0013A120 and 0x00213188 install
#         SDRAM descriptors (0x01046CD0, 0x015D6694) whose flags are written at
#         RUN TIME (0x000BD4CC stores 1 into +0x40).  It is the same word
#         InstallerToolboxScreen's page-arrow test reads.  Because the gate is
#         an AND, a decided-false `eb_available()` settles it without the mask;
#         when `eb_available()` might be true the predicate answers UNKNOWN and
#         the control stays, which is the fail-safe direction.
#
#   member +0xA4 = w15 `Go!Wifi` (id 8) -- GC2E ONLY, and removed
#         UNCONDITIONALLY: 0x003EADE8 `ldr r1,[r4,#0xa4] / mov r2,#0 /
#         bl 0x370968`, on the fall-through of BOTH arms of the +0xA0 branch.
#         The control is built at [243,49,467,96] -- the same rect as
#         `Go!Bridge status` -- and taken straight back out.  GC2 V1.19.3.1
#         does not have the control at all (its ToolboxScreen3 has 18 widgets,
#         GC2E's has 20), so this entry is authored per BUILD, below.
#
# InstallerToolboxScreen2 -- the same shape, the same predicates, one page
# along.  The constructor stores five controls in members and the tail takes
# them out (GC2E helper 0x00380E7C, bl at 0x00380E70; GC2 inlined at
# 0x003BF170).  Widget indices 0..15 are identical on both images:
#         +0x9C w0  `image sensors`      hidden unless (flags & 1)
#         +0xA8 w9  `Go!Bridge test`     hidden unless eb_available() && bit1
#         +0xAC w12 `Go!Bridge status`   hidden unless eb_available() && bit1
#         +0xB0 w14 `cell default`       hidden unless (flags & 0x20)
#         +0xB4 w16 `Go!Wifi`            GC2E only, UNCONDITIONAL (0x00380F1C)
# GC2's tail has only the first four calls (0x003BF19C / 0x003BF1AC /
# 0x003BF1D0 / 0x003BF1F4) and its +0xB4 is the TitleControl, so the Go!Wifi
# entry is per BUILD.  The two `eb_available` tiles are authored below; the two
# FLAGS-word tiles are NOT, because that word is run-time state fwres cannot
# read (see the note above) -- an UNKNOWN leaves them on screen.  What would
# settle them: `mdw` on [[0x0103C670]] + 0x40 with the panel up, or a
# framebuffer capture of InstallerToolboxScreen2.
#
# ToolboxScreen2 -- GC2E ONLY.  Its constructor stores w5 `calibrate
# touch-screen` (id 3, ctor call 0x003EB5E4) in member +0x9C at 0x003EB5F4 and
# tail-calls 0x003EBC68:
#       ldr r2,=0x0100DAE0 / ldr r1,[r2,#0x2c0] / cmp r1,#3
#       ldreq r1,[r0,#0x9c] / moveq r2,#0 / bleq 0x370968
# i.e. the calibrate button is removed when `gocontrol_hardware` == 3.
# +0x2C0 is `gocontrol_hardware`: written only by the boot-time hardware probe
# at 0x0003AED4/0x0003AEF0/0x0003AF00 (1, 2 or 3 off the ADC/GPIO block) and
# printed by `panel_status` at 0x00201F90 as `gocontrol_hardware  %d (%s)`;
# 3 is the GC2.1 board (`PLM Enabled on GC2.1`, 0x00200D40).
# GC2 V1.19.3.1 provably does NOT do this -- its ToolboxScreen2 constructor
# ends at 0x00425980 with a title SetText and its +0x9C member is the
# TitleControl, not a button -- and GC2 firmware on GC2.1 hardware is a real
# pairing, so a shared by-name entry would render that combination WRONG.
# It therefore lives in RUNTIME_HIDES_BY_BUILD.
#
# ToolboxScreen1 was swept the same way and has NO constructor-tail removal on
# either image: its tail (GC2E 0x003EC9D4 / GC2 0x004266C8) is a title SetText
# chosen by a collection count, and neither constructor contains a call to
# either form of the helper.  It scores 0.0% today and stays untouched.
# ---------------------------------------------------------------------------
#
#: {screen class name: [(widget_index, predicate_key), ...]}.  The widget's
#: whole subtree detaches when the predicate resolves False; an UNKNOWN
#: predicate leaves the control alone, the same rule the feature gates use.
#: Authored by class name; RUNTIME_HIDES is the resolved numeric view.
RUNTIME_HIDES_BY_NAME = {
    "AddRemoveDevicesScreen": [(7, "ui_test_mode"),        # `added`
                               # the counter and `Specify Type of Device`
                               # windows: hidden by the constructor, for good
                               (9, "ctor_removed"), (17, "ctor_removed")],
    "ZWaveHomeScreen": [(0, "zwave_any_device"),           # `scenes`
                        (12, "zwave_rules")],              # `rules`
    "InstallerToolboxScreen": [
        (0, "radio_modem"),                                # `radio status`
        (4, "installer_test_idle"),                        # `walk test`
        (6, "toolbox_installer_test"),                     # `installer test`
        (13, "installer_test_running")],                   # `end installer test`
    "SensorsTestScreen": [
        (7, "ui_test_mode"), (12, "ui_test_mode"),         # `pass` / `fail`
        (14, "ui_test_mode"), (16, "ui_test_mode")],       # `fail all`/`pass all`
    "ToolboxScreen3": [
        (9, "radio_modem"),                                # `cell phone test`
        (13, "eb_available")],                             # `Go!Bridge status`
    "InstallerToolboxScreen2": [
        (9, "eb_available"),                               # `Go!Bridge test`
        (12, "eb_available")],                             # `Go!Bridge status`
    "DisplayLitScreen": [(21, "display_lit_always")],      # `always` option
}
RUNTIME_HIDES = {}

#: Radio-style bitmap-button selection groups.  The firmware highlights ONE
#: button of a mutually-exclusive set by swapping its face from
#: `button_deselect` to `button_selected`; no console command reports which is
#: lit, so it is reconstructed from the same config_info the ctor reads.
#: Authored by class name (numeric ids renumber between builds) and resolved to
#: a screen id by resolve_screen_tables().  Widget INDICES are stable across
#: BOTH images (verified: idx 6/9/12/15/18 = 1/2/30sec/10/5 on GC2 and GC2E) --
#: the same convention RUNTIME_HIDES uses.
#:   {class name: {"field": (config_offset, byte_width),
#:                 "map": {config_value: widget_index}}}
DISPLAY_SELECT_BY_NAME = {
    "DisplayLitScreen": {                       # backlight-timeout grid, id 33
        "field": (0x07E, 2),                    # seconds, uint16 LE at +0x7E
                                                # (== DISPLAY_LIT_TIMEOUT_OFF,
                                                # defined with the CONFIG block)
        # seconds -> widget index (see the ctor switch 0x003A62C4..0x003A6368
        # and the reverse member<->seconds map at 0x003A6388)
        "map": {30: 12, 60: 6, 120: 9, 300: 18, 600: 15},
    },
}
DISPLAY_SELECT = {}                             # resolved {sid: spec}

#: Screens whose navy title band + caption the firmware paints in its Draw()
#: override rather than building a TitleControl widget, so the ctor-driven
#: widget extraction never sees it and the top strip renders as bare page
#: background.  VersionScreen 107 is the case: its constructor (GC2E 0x003E5078)
#: builds only the back button, the field window and the label/value prompts --
#: no title widget at all -- yet 107_VersionScreen_real.png shows the standard
#: navy band with 'Version'.  Authored by class name; resolved to a screen id.
#:   {class name: caption text}
PROC_TITLE_BY_NAME = {
    "VersionScreen": "Version",
}
PROC_TITLE = {}                                 # resolved {sid: caption}
#: the TitleControl band: full width, 44 px tall, filled with colour index 89
#: (the navy `SetColor(PCI_NORMAL, 0x59)` TitleControl's own ctor installs --
#: see screens.py 0x0039E560).
TITLE_BAND_H = 44
TITLE_BAND_COLOR_INDEX = 89

#: Constructor-tail removals that ONE build performs and the other provably
#: does not.  Same shape as RUNTIME_HIDES_BY_NAME (still authored by class
#: name, never by numeric screen id) but keyed by the FIRMWARE_FACTS "name" of
#: the build whose constructor actually does the removal -- because "this build
#: only" is a per-IMAGE fact and a class name cannot express it.  A shared
#: entry would be a wrong render on the other image, which is worse than the
#: phantom it removes.  Merged into RUNTIME_HIDES by resolve_firmware_facts(),
#: which runs AFTER resolve_screen_tables() (see ScreenController.__init__);
#: an unrecognised image gets no overlay at all.
RUNTIME_HIDES_BY_BUILD = {
    "GC2E-derived (GC2_FROM_GC2E_OTWFIX)": {
        # 0x003EBC68: hidden when gocontrol_hardware == 3 (GC2.1 board).
        "ToolboxScreen2": [(5, "gocontrol_touch_calibrate")],
        # 0x003EADE8: built and removed unconditionally, every time.
        "ToolboxScreen3": [(15, "ctor_removed")],          # `Go!Wifi`
        # 0x00380F1C, likewise.  GC2's widget 16 is the TitleControl.
        "InstallerToolboxScreen2": [(16, "ctor_removed")],  # `Go!Wifi`
        # 0x003D631C: `device associations` is not on the GC2.1 board
        "ZWaveToolboxScreen": [(9, "gocontrol_touch_calibrate")],
    },
}

#: `panel_feature_enables` byte read directly by InstallerToolboxScreen's
#: constructor (flash 0x007F1229 - 0x007F1224).  It is not reachable through
#: FeatureEnabled(): that dispatch only maps indices 0..9 onto bytes
#: 0,1,2,3,6,7,9,0x0A.
TOOLBOX_TEST_FEATURE_BYTE = 5

#: Placeholder literals that a run-time SetText overwrites (RENDER_GAP Table B,
#: computed by build/rg_runtime.py).  {screen class name: {widget_index, ...}};
#: PLACEHOLDERS is the resolved numeric view.
PLACEHOLDERS_BY_NAME = {
    "CalibrationScreen": {7}, "CodeScreen": {29},
    "EnergyHistoryScreen": {9, 10, 16, 17, 18, 19, 21, 22, 23, 24, 25, 26,
                            27, 76},
    "EventRuleScreen": {7}, "GarageDoorScreen": {9},
    "InstallerToolboxScreen": {1, 16}, "SecurityScreen": {10, 13, 16},
    "SensorsTestScreen": {20}, "ServicesScreen": {4},
}
PLACEHOLDERS = {}

# --------------------------------------------------------------------------
# Status-bar line 2 -- the `TitleControl` second prompt at [12,24,478,43].
#
# This is a PER-SCREEN source lookup, never a blanket fill.  35 screens leave
# the prompt empty at design time, but only 11 of them have a run-time
# `SetText` writer proven in build/rg_runtime.json -- and those 11 do NOT share
# a source.  Disassembling each writer (bounded from the function entry to the
# recorded SetText site) splits them cleanly:
#
#   trouble ticker (writer calls the builder at 0x003A5F40)
#       53 HomeScreen        0x0033EA04     73 ReadyToArmScreen  0x0043CD24
#       79 SecurityScreen    0x00434EC8     80 SecurityMenuScreen 0x00433634
#     Each of these has the identical shape: if the active-trouble count is
#     zero the writer pushes the empty literal (HomeScreen 0x0033EB2C ->
#     0x0045AF00 = L"", SecurityScreen 0x00434FA8 -> the same), otherwise it
#     builds the ticker.  NOTE the brief said HomeScreen is special and always
#     pushes "" -- it is not.  0x0033EAA4..0x0033EAFC is the same conditional
#     as SecurityScreen's 0x00434F30..0x00434FA8 and calls the same builder,
#     so with troubles present HomeScreen shows the ticker too.
#
#   counted summaries (writer resolves fixed string ids and formats a count)
#        8 AlarmsScreen  ids 1230/1200/1223/139   0x003F81B0
#        9 AlertsScreen  ids 1231/1201/1224/140   0x00358EE8
#       63 MsgsScreen    id 1608 '%d message(s), %d unread, %d emergency,
#                                 %d urgent'      0x003BA158
#
#   proven writer but NO live source on this unit -- deliberately left blank:
#       13 AssociationsScreen  id 1792 'Unsupported Z-Wave Device' -- a
#          conditional error state we cannot observe.
#       18 BypassedScreen / 83 StatusBypassScreen  ids 1435 'There is 1
#          bypassed sensor.' / 1434 'There are %d bypassed sensors.' -- needs a
#          bypassed-zone count; the console `zones` reply never arrived in this
#          transcript, so `_zones` is empty and 0 would be a guess, not a read.
#       100 UsersScreen  id 1598 '%d of %d in use' -- no user-slot census is
#          exposed on the debug console.
#   The remaining 24 blank line-2 screens have no proven writer at all and stay
#   empty, which is what the firmware does.
#
#: End-icon substitutions for a spliced control.  `SliderControl`'s ctor
#: hard-codes the two brightness icons and the caller then overwrites them
#: through the PegIcon vtable (+0xDC) from stack args 5 and 6.  On
#: BrightnessVolumeScreen the first slider keeps the defaults
#: (0x003ED0C0 `stm sp,{r0,r3,r6}` with r0=0x7E, r3=0x7C) but the second is
#: re-skinned for volume (0x003ED100 with r0=0x7B, r3=0x7D).  Resource id is
#: the index + 8185, so 0x7B -> 8308 `icon_low_volume` and 0x7D -> 8310
#: `icon_high_volume`, replacing 8311 / 8309.
#: {(screen class name, widget_index): {old_bitmap: new_bitmap}};
#: ICON_SWAP is the resolved numeric view keyed (screen_id, widget_index).
ICON_SWAP_BY_NAME = {
    ("BrightnessVolumeScreen", 13): {8311: 8308, 8309: 8310},
}
ICON_SWAP = {}

#: Scalar-argument controls whose geometry fwres cannot recover, and the
#: constructor arguments the host screen passes.  See `_splice_controls`.
#: {screen_id: {widget_index: (class, a1, a2, parent_dx, parent_dy)}}
#: a1 None => derive (a1, a2) from the parent window's rect plus (dx, dy).
CONTROL_BINDS_BY_NAME = {
    "BrightnessVolumeScreen": {12: ("SliderControl", 0, 55, 0, 0),
                               13: ("SliderControl", 0, 128, 0, 0)},
    "SwitchActionScreen": {24: ("ThinSliderControl", 0, 154, 0, 0)},
}
CONTROL_BINDS = {}

#: {screen class name: source key}; TITLE_LINE2 is the resolved numeric view.
TITLE_LINE2_BY_NAME = {
    "HomeScreen": "troubles", "ReadyToArmScreen": "troubles",
    "SecurityScreen": "troubles", "SecurityMenuScreen": "troubles",
    "AlarmsScreen": "alarms", "AlertsScreen": "alerts",
    "MsgsScreen": "messages", "ScenesScreen": "scenes",
    "StatusBypassScreen": "bypass",
}
TITLE_LINE2 = {}
#: StatusBypassScreen line 2, formatted like the panel's own strings
#: 'There is 1 bypassed sensor.' / 'There are %d bypassed sensors.' (GC2 ids
#: 1435 / 1434, GC2E ids 1506 / 1505 -- the ids are renumbered between builds
#: but the English is identical on both, verified against the string table, and
#: matches `085_StatusBypassScreen_real.png` for count 0).  Hard-coded rather
#: than read by id for exactly that reason -- an id that points at 'seconds' on
#: the other build is worse than the stable literal -- the same choice
#: `_ack_summary` makes for the alerts/alarms line.
BYPASS_LINE2_SINGULAR = "There is 1 bypassed sensor."
BYPASS_LINE2_PLURAL = "There are %d bypassed sensors."
#: ScenesScreen's two line-2 strings, chosen by the scene count at 0x00436908
#: (`mov r0,#80,#28 / add #0x46` and `#0x47`).  `078_ScenesScreen_real.png`
#: scrolls the empty one, which is how the pair was told apart.
SCENES_LINE2_EMPTY = 1353     # 'No scenes are defined. Push "add scene" ...'
SCENES_LINE2_SOME = 1352      # 'Push a scene button to edit the scene.'

# Colours sampled out of the panel's own Color_Table (see fw.colors):
WHITE = (255, 255, 255, 255)          # Color_Table[21]
STEEL = (115, 113, 115, 255)          # Color_Table[44] -- the "Lo" temperature
RED = (189, 0, 0, 255)                # Color_Table[42] -- the "Hi" temperature
GREY = (197, 194, 197, 255)           # Color_Table[41]

#: Full, capitalised month / weekday names.  REF_SCREENS read the printed user
#: guide as lower-case ("jan" / "saturday"); the real panel disagrees.  The
#: framebuffer capture `build/live_render/real_079_SecurityScreen_idle.png`
#: shows the date tile reading `January` / `1` / `Saturday`, so the live panel
#: wins over the guide.
MONTHS = ("January", "February", "March", "April", "May", "June",
          "July", "August", "September", "October", "November", "December")
#: `rtc` prints "DOW n"; the panel numbers 0 = Sunday.
DOWS = ("Sunday", "Monday", "Tuesday", "Wednesday",
        "Thursday", "Friday", "Saturday")

# --------------------------------------------------------------------------
# Trouble ticker -- the second status-bar line on the four screens whose
# run-time writer calls the trouble-string builder at 0x003A5F40.
#
# That builder (disassembled) walks five trouble subsystems; for each active
# item it emits, via the per-item helper at 0x0035A998:
#
#       <source name> + ": " + TypeToDescription(type)      (": " @ 0x00453E74)
#
# and joins the items with ", " (separator literal @ 0x00457A0C).  So the whole
# line is e.g. `Console: Panel Tamper, Console: Low Battery`.
#
# The wording is NOT the wording `trouble_memory` prints -- the panel uses its
# own display strings out of the resource string table.  Resource id N lives at
# `fw.strings[N - fw.string_bias]` (bias 100, verified against all 976 design
# -time id/text pairs in the image).  The four this unit can raise:
#
#       id 1530  'Sensor Receiver Loss of Supervision'
#       id 1533  'Loss of Transceiver Supervision'
#       id 1526  'Panel Tamper'
#       id 1525  'Low Battery'
#       id 1699  'Console'                (the source prefix)
#
# Both real captures confirm the mapping independently:
#   * real_079_SecurityScreen_idle.png -- line 2 begins
#     `Console: Sensor Receiver Loss of Supervision, Conso...`
#   * real_084_StatusScreen.png -- the alert rows read `Console: Sensor
#     Receiver`, `Console: Loss of Transceiv...`, `Console: Panel Tamper`,
#     `Console: Low Battery`, in trouble_memory order.
# --------------------------------------------------------------------------
TROUBLE_SOURCE = "Console"                     # string id 1699

#: `trouble_memory` wording (lower-cased) -> the panel's own display wording.
TROUBLE_DISPLAY = {
    "sw loss of supervision":   "Sensor Receiver Loss of Supervision",   # 1530
    "xcvr loss of supervision": "Loss of Transceiver Supervision",       # 1533
    "panel tamper":             "Panel Tamper",                          # 1526
    "panel low battery":        "Low Battery",                           # 1525
}

#: CalendarControl widget 3 -- the weekday line under the day number.
#: RENDER_GAP s4 lists this rect as "not recovered": `_run_class` gives up
#: because the constructor loads the shared x1/x2 back out of the frame with
#: `ldmib sp, {r3, r8, sb}` (0x00355FF8) instead of recomputing them, so the
#: emulator sees a stale PegRect and reports rect_fresh=False.  Read straight
#: off the instruction stream at 0x00355FF0..0x00356010, with y = 45:
#:      x1 = 36                       (r8, = x + 0x24)
#:      y1 = y + 0x5E = 45 + 94 = 139 (0x00355FF0  add r0, r5, #0x5e)
#:      x2 = 151                      (sb, = x + 0x97)
#:      y2 = y + 0x73 = 45 + 115= 160 (0x00355FF4  add r1, r5, #0x73)
#: The same arithmetic reproduces the two sibling rects the emulator DID
#: recover ([36,73,151,94] and [36,101,151,137]), so the decode is confirmed.
CAL_WEEKDAY_RECT = [36, 139, 151, 160]

# --------------------------------------------------------------------------
# The status-icon strip.  `TitleControl` (ctor 0x0039E560) owns an
# `IconStatusControl` at [124,3,479,42] holding 11 PegIcons, and compose()
# never sees them: they hang off TitleControl's own widget list, not the host
# screen's, so the strip is simply absent from the render (RENDER_GAP s6).
# Re-running the TitleControl constructor brings them back with their rects.
#
# The panel shows only the icons that are currently true and packs them
# against the RIGHT edge of the strip -- both confirmed by the user guide
# (build/pdf_ref/page_10.png): the Security/Home bars carry ONE icon, the
# plain plug, sitting hard against the right edge even though its design-time
# rect is [223,3,245,42]; the "Ready to Arm" bar carries four, packed together
# at the same edge.  So visibility AND position are both run-time.
#
# Glyphs identified by decoding each bitmap (build/live_render/_iconstrip.png).
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Marquee.  The panel SCROLLS any text too wide for its rect; it does not clip
# or ellipsise.  Both real captures caught a moving line mid-cycle, which is
# what made them look truncated.
#
# The scroll is a Tk canvas overlay, never a re-compose: compose() costs ~0.18s
# and its PNG is cached, so animating through it would make the tab unusable.
# The cached base image is composed with the overflowing text REMOVED, and a
# pre-rendered strip of the full string (panel font, panel colour, panel
# background) is slid across a clipping child canvas on top of it.  Only the
# item coordinates move per frame -- no allocation, no redraw of the base.
# --------------------------------------------------------------------------
MARQUEE_PX_PER_S = 42        # readable pace; ~7 s for the 4-trouble ticker
MARQUEE_TICK_MS = 50         # 20 fps
MARQUEE_GAP_PX = 56          # blank run between the tail and the next head

ICON_STRIP_RECT = [124, 3, 479, 42]
#: Where the packed strip actually ends, measured off the real panel rather
#: than taken from the design-time rect.  In
#: ``real_079_SecurityScreen_idle.png`` the two active icons ink at x 419..441
#: (battery, bitmap ink x0..22) and x 443..463 (plug, ink x1..22); both bitmaps
#: are 23 px wide, so they are blitted at 419 and 442 -- i.e. BUTTED TOGETHER
#: (gap 0) with the last column at 464.  The design rect's 479 and the old
#: 2 px gap put the group 15 px too far right.  464 is also where the panel's
#: content column ends elsewhere (the SecurityScreen speaker tile is
#: [401,128,465,191]), so the 14 px right margin is a layout constant.
ICON_STRIP_RIGHT = 464
ICON_STRIP_GAP = 0
ICON_AC_OK = 8217        # plain mains plug          -- running on AC
ICON_AC_LOSS = 8218      # mains plug with a red X   -- AC loss
ICON_LOW_BATTERY = 8221  # battery with a red bar    -- low / missing battery
ICON_PHONE_FAIL = 8317   # handset with a red X      -- phone line failure
ICON_INSTALLER = 8220    # circled "T"               -- installer test mode

# --------------------------------------------------------------------------
# Status-bar text vs the icon strip.
#
# `TitleControl`'s two prompts are built as [12,4,479,23] and [12,24,478,43].
# Both rects run the full width of the panel and therefore run straight THROUGH
# `IconStatusControl` at [124,3,479,42].  Nothing in the design-time tree says
# so, because the icons are not the host screen's widgets -- which is why the
# collision survived seven detectors.
#
# The real panel stops the text short of the icons.  In
# ``real_079_SecurityScreen_idle.png`` the two active icons ink from x 419
# (battery) and the line-2 text ends at x 414, mid-glyph -- a hard clip, not a
# word break, and not the rect edge (478).  So:
#
#       text clip x2 = <x of the LEFTMOST icon actually drawn> - 5
#
# It has to be computed from the icons actually drawn, never hard-coded: the
# strip is right-packed and only carries the conditions that are currently
# true, so the boundary moves as panel state moves.  With no icon drawn there
# is nothing to collide with and the widget keeps its own x2.
#
# This is ALSO the reason screen 9's line 2 never scrolled.  The overflow test
# measured the string against the full 467 px rect, which it fits; against the
# 403 px that is actually free it does not, so the panel scrolls it and we did
# not.  Clip first, measure second -- one fix, both defects.
STATUS_TEXT_ICON_GAP = 5

# --------------------------------------------------------------------------
# config_info -- the per-unit configuration record in flash, and the toggle
# buttons whose checked/unchecked bitmap it drives.
#
# `SecurityMenuScreen` holds `chime` (widget 7) and `voice` (widget 8) as
# stateful toggles.  Their initial bitmap is chosen at 0x004334F0..0x004335D8
# from two bytes of one flash record, read through a single base pointer:
#
#       0x00433518  ldr  r5, =0x007F1014        ; config_info
#       0x00433524  ldrb r1, [r5, #0xac]        ; chime
#       0x0043352C  cmp  r1, #0
#       0x00433534  mov  r1, #0x62              ; -> resource 8283 checkbox_on
#       0x00433558  mov  r1, #0x61              ; -> resource 8282 checkbox_off
#       0x00433544  strb r0, [r4, #0xcc]        ; ... and cached in member 0xCC
#       0x0043357C  ldrb r1, [r5, #0x183]       ; voice -- same shape, member 0xCD
#
# (The icon argument is a resource INDEX; resource id = index + 8185, so
# 0x61 -> 8282 and 0x62 -> 8283, matching the two bitmaps the ctor installs.)
# The touch handler at 0x0043395C toggles the same two members and re-issues
# the same two indices, so the members are a cache of the flash bytes and the
# flash bytes are the source of truth.
#
# The offsets are confirmed independently by the panel's own schema dump
# (`db_info` on the debug console), which names them:
#
#       0x32  chime_enabled                                1  0x00AC
#       0x65  user_selectable_voice_announcements_enabled   1  0x0182
#       0x66  voice_announcements_enabled                   1  0x0183
#
# so config_info+0xAC = 0x007F10C0 and +0x183 = 0x007F1197.  Both are inside
# the flash panel-data region and are read with the same read-only
# `memory_dump` the live screen id already uses.  Until that read arrives the
# state is UNKNOWN and the design-time bitmap is left alone -- a toggle is
# never guessed.
CONFIG_INFO_ADDR = 0x007F1014
#: {name: byte offset into config_info}
CONFIG_FIELDS = {
    "chime_enabled": 0x0AC,
    "user_selectable_voice_announcements_enabled": 0x182,
    "voice_announcements_enabled": 0x183,
}
#: DisplayLitScreen 33 reads its whole state straight out of config_info.  Both
#: images' constructors do it byte-for-byte the same (GC2 0x003E0C84 /
#: 0x003E0C9C, GC2E 0x003A62AC / 0x003A62C4 -- identical offsets):
#:   +0x07E  uint16 LE  backlight timeout, in SECONDS (30 / 60 / 120 / 300 / 600)
#:   +0x28F  uint8      the `always` option is visible IFF this byte is nonzero
#:                      (SetChildVisible in the ctor tail)
DISPLAY_LIT_TIMEOUT_OFF = 0x07E
DISPLAY_LIT_ALWAYS_OFF = 0x28F
#: (offset, length) blocks to pull with `memory_dump`; 16-byte aligned so the
#: reply rows parse, and small enough not to overflow the console TX buffer.
#: 0x070 covers the DisplayLit timeout halfword (+0x7E); 0x280 covers its
#: `always` gate byte (+0x28F).
CONFIG_READS = ((0x070, 0x20), (0x0A0, 0x20), (0x180, 0x20), (0x280, 0x20))

# --------------------------------------------------------------------------
# LIVE WIDGET TEXT -- strings the panel composes at run time and that no
# console command reports.
#
# InstallerKeypadScreen 58 is the case that forced this.  Its title and entry
# field are built by the installer programming engine (`Q%d:` is string 555,
# the range suffixes are 453/454/455, assembled at 0x003C4660..0x003C4720 from
# a question descriptor at screen+0xB8) and they CHANGE ON EVERY KEYPRESS.
# Modelling that engine is not viable, and a sweep of the whole image's console
# symbol space turns up no command that reports programming state.
#
# So we read the panel's OWN composed strings out of SDRAM, through the same
# read-only `memory_dump` the live screen id and config_info already use.  The
# chain, every hop verified against `build/heap58*.bin` by `build/walk58.py`:
#
#       [0x01641668]          -> the screen object currently presented
#           The PEG navigation singleton.  Its accessor at 0x003AD598 reads
#           `ldr ip,=0x01641664 ; ldr r0,[ip] ; addne r0, ip, #4`, so word 0 is
#           a constructed flag and the object proper starts at +4, whose first
#           member is the current screen.
#       screen + 0x9C         -> the PegEditField        (member 156)
#       screen + 0xA4         -> the ThinTitleControl    (member 164)
#       titlecontrol + 0x2C   -> its PegPrompt
#       widget + 0x50         -> the widget's vtable     (identity check)
#       widget + 0x58         -> mpText: UTF-16LE, NUL-terminated
#
# The two member offsets are the same numbers `build/rg_runtime.json` already
# records as `path` for this screen's run-time SetText sites, so they come out
# of the extraction rather than out of one capture.
#
# Validated across three dumps taken at different moments: the screen object
# moved 0x016944DC -> 0x01693B8C and the field read `(01) front door`, then
# `4`, then `(01) front door` again.  It re-resolves; it is not matching a
# recorded layout.  An independent locator agreed every time (a widget's
# design-time PegRect sits at vtable-0x4C, so the rect bytes find the same
# object without going through the screen at all).
#
# The title hop is the less proven of the two: no capture caught the title
# actually CHANGING, only re-resolving.  That is why an empty read counts as a
# FAILURE rather than as an empty title -- see `_live_text_walk`.
#: The PEG navigation manager.  Word 0 is the presented screen object; the
#: accessor at 0x003AD598 hands this address out (`ldr ip,=0x01641664 ;
#: ldr r0,[ip] ; addne r0, ip, #4`).  Read-only.  PER-IMAGE: 0x01641668 on
#: GC2, 0x01670A34 on the GC2E-derived image (same manager-minus-4 literal
#: convention, live-verified).  Resolved from FIRMWARE_FACTS at image load;
#: None until then and for an unrecognised image, which disables the live
#: PEG walks rather than letting them chase a wrong pointer.
SCREEN_OBJ_PTR = None
#: manager header: current and previous screen id, as plain words
SCREEN_MGR_CUR = 0x08
SCREEN_MGR_PREV = 0x0C
#: every screen object carries its own id here as a HALFWORD (0x003ADA68)
SCREEN_OBJ_ID = 0x48
#: manager + 0x04 is the MODAL SLOT: non-zero exactly while a pop-up is up.
#: `0x003AD614`, the goto method, tests it first --
#:      003AD628  ldr r0,[r5,#4] / 003AD630 cmp r0,#0 / 003AD634 bne 0x3AD994
#: -- and live reads confirm it: 0 on an ordinary screen, the dialog object
#: while "Disable Sounder?" is showing, 0 again once it is gone.
#:
#: The dialog is NOT a catalogued screen.  Its object carries 0 at +0x48 (no
#: screen id) and its vtable belongs to one of 19 dedicated classes --
#: MessageDialog, LearnRFIDDialog, ProgrammingSummaryScreen and friends -- none
#: of which shares a vtable with any screen.  `manager+0x08` keeps reporting the
#: screen UNDERNEATH, which is the right answer for "what is this covering".
#:
#: A non-zero pointer is NOT sufficient on its own: immediately after the dialog
#: is dismissed the slot can still hold the old pointer for a moment.  So the
#: vtable must also resolve to a known dialog class, which a pointer into freed
#: memory will not.
SCREEN_MGR_MODAL = 0x04
#: MessageScreen's title and body live in a STATIC BUFFER, not in its widget
#: tree, and they OUTLIVE the screen -- read live at manager+0x17C / +0x244 with
#: 'Notification' and 'A device has been removed from another network.' on the
#: glass, and still readable there after the panel had moved on to screen 6.
#:
#: That is why a PEG walk is the wrong tool here: by the time anything notices
#: the screen, the message may be drawn from a buffer whose widgets are already
#: gone.  Two fixed reads are also far cheaper than a multi-round tree walk,
#: which matters at 19200 baud.
#:
#: Offsets are relative to SCREEN_OBJ_PTR so they follow the per-image manager
#: (GC2 0x01641668 / GC2E 0x01670A34) instead of being pinned to one build.
#: VERIFIED ON THE GC2E IMAGE ONLY -- the reader validates that what it finds is
#: a NUL-terminated printable UTF-16 string and returns nothing otherwise, so on
#: an image where this offset is wrong the boxes stay blank (today's behaviour)
#: rather than filling with garbage.
MESSAGE_TEXT_TITLE_OFF = 0x17C
MESSAGE_TEXT_BODY_OFF = 0x244
MESSAGE_TEXT_MAX = 0xC8
#: classes that can appear in the modal slot.  Recognised by name off the
#: firmware's own class table -- anything ending in `Dialog`, plus the summary
#: views and the Z-Wave S2 bootstrapping modals, which are all built the same
#: way and presented the same way but are named `...Screen`.
#:
#: The S2 three matter because without them the panel sits on a full-screen
#: modal that fwres cannot see: `AddRemoveDevicesScreen` renders underneath
#: while the glass actually shows the DSK keypad, so an operator driving the
#: render has nothing to click and no way to know why.  Confirmed live on the
#: GC2E/V1.24 panel: the modal slot held 0x016D3CDC whose vtable 0x0164E9EC
#: resolves to ZWaveS2DSKAuthScreen, self_rect (0,0,479,271).
DIALOG_CLASS_SUFFIX = "Dialog"
DIALOG_CLASS_EXTRA = frozenset({
    "ProgrammingSummaryScreen", "DeviceSummaryScreen",
    "ZWaveS2DSKAuthScreen",          # DSK entry keypad (S2 authenticated join)
    "ZWaveS2KeysRequestScreen",      # "grant these S2 key classes?" prompt
    "ZWaveS2DisplayRequestScreen",   # DSK display / confirm variant
})
#: modal classes whose text boxes are ALL filled at run time, so the live string
#: wins even where the constructor left a placeholder rather than a blank.
#:
#: `_dialog_text_walk` normally fills only boxes the ctor left EMPTY, which is
#: what stops a button's static label being overwritten by a stale read.  The S2
#: modals break that assumption: the ctor seeds the two DSK lines with "0" and
#: the panel replaces them with the device's real key at run time, so a
#: blank-only rule renders `0 / 0` where the glass shows
#: `XXXXX-02813-41698-32527 / 07883-35552-00253-17172`.  Overwriting is safe for
#: these three because every one of their boxes is either runtime-owned or is
#: re-read as the identical static string.
DIALOG_LIVE_TEXT_ALL = frozenset({
    "ZWaveS2DSKAuthScreen", "ZWaveS2KeysRequestScreen",
    "ZWaveS2DisplayRequestScreen",
})
#: offsets inside any PegThing-derived widget object
WIDGET_VTABLE_OFF = 0x50
WIDGET_TEXT_OFF = 0x58
#: PegThing muStatusFlags word (StatusIsSet at 0x003115C4 reads `[this,#0x44]`)
#: and the bit that means "presented / on the glass".  SetVisible(false) clears
#: it (0x00370968 -> Remove 0x00311FF0); a live button whose bit0 is clear is
#: not drawn, which is how InstallerKeypadScreen shows a per-question subset of
#: one fixed layout.  Verified against heap_installerkeypad60.bin /
#: heap_keypad_q44.bin (skip/sum flags 0x245D visible vs 0x1245C hidden).
WIDGET_STATUS_OFF = 0x44
PSF_VISIBLE = 0x1
#: plausible SDRAM for a live object; anything else means the walk went wrong
SDRAM_LO, SDRAM_HI = 0x01000000, 0x01800000
#: {class name: vtable address} for the LOADED image, filled by
#: resolve_firmware_facts() from `fwres.screens.analyze(img).classes` -- the
#: analyzer's vtables reproduce the previously hard-coded GC2 values exactly
#: and match live GC2E heap observations exactly (GC2E_FIRMWARE_FACTS.md), so
#: they are derived per-image rather than baked to one build's numbers.
WIDGET_VTABLE = {}
# --------------------------------------------------------------------------
# THE PEG CHILD LIST
#
# `LIVE_TEXT` reaches a live widget by FIXED MEMBER hops off the screen object
# -- screen +0x9C is 58's entry field, and so on.  That only works for a widget
# the screen keeps a named pointer to.  Rows do not qualify: SystemHistoryScreen
# 88 has no member anywhere in +0x00..+0x140 that points at its rows (checked),
# because they are reached the way PEG reaches everything, through the parent's
# child list.
#
# Measured on `build/heap88.bin` (panel frozen on 88, 0x01600000..0x016FFFFF).
# Every offset below is confirmed against at least four objects in that dump:
#
#       +0x04  mReal        four int16: x1, y1, x2, y2  (inclusive)
#       +0x2C  mpLast       the LAST child, or 0
#       +0x30  mpPrev       previous sibling, 0 at the head
#       +0x34  mpParent     the owner
#       +0x38  mpNext       next sibling, 0 at the tail
#       +0x40  mStyle
#       +0x50  vtable       (WIDGET_VTABLE_OFF, already known)
#       +0x58  text pointer (WIDGET_TEXT_OFF, already known)
#
# So a child list is enumerated by reading the parent's +0x2C and following
# +0x30 back to the head; reversing that gives PEG's own draw order.  The dump
# checks out both ways round: from 88's first row container 0x0169FA60,
# mpLast 0x0169F9BC walks back 0x0169F824 -> 0x0169F8AC -> 0x0169F934 -> 0,
# and forward from 0x0169F934 through +0x38 returns the same four in reverse.
# Every one of those four carries mpParent 0x0169FA60.
#
# What the dump then says about screen 88, which is the whole of its defect:
# the screen has eight children, three of them `EventControl` (0x0162B760) at
# [13,55,389,100], [13,103,389,148] and [13,151,389,196] -- one per visible row
# -- and each holds three `PegPrompt` children whose rects are EXACTLY the
# boxes `_paint_event_rows` already computes:
#
#       heap 0x0169F934 [27,58,351,75]  'Walk test terminated'      = EVENT_LINE1
#       heap 0x0169F8AC [355,59,382,76] '1'                         = EVENT_NUMBER
#       heap 0x0169F824 [27,78,382,95]  '01-01-05 12:43 am'         = EVENT_LINE2
#
# EVENT_ROW_X 13 + EVENT_LINE1 (14,3,338,20) is [27,58,351,75] to the pixel, and
# the same holds for all nine prompts across the three rows.  The event painter
# was never wrong; it had no rows to draw.  `LIVE_LISTS[88]` says
# `source: None` because no console command dumps the flash-backed
# `core_history_*` store in this form -- `events 1` returns the uptime-stamped
# debug log, which is a different thing.  The panel's own heap is the source.
#: PegThing child-list links -- see the note above
THING_RECT = 0x04
THING_LAST = 0x2C
THING_PREV = 0x30
THING_PARENT = 0x34
THING_NEXT = 0x38
#: how far a child walk is allowed to run before it calls the chain corrupt.
#: 88 has 8 children on the screen and 4 in a row; the title control has 12.
THING_MAX_CHILDREN = 64
#: bytes of one widget object a walk needs: rect at +0x04 through the text
#: pointer at +0x58, rounded up
THING_OBJ_BYTES = 0x60
#: how far `_peg_text` will grow a string read looking for the terminator.
#: 0x180 is 192 UTF-16 characters; the longest string on 88 is the 49-character
#: filter line, and 88's rows are the widest text the panel puts on a screen.
PEG_TEXT_MAX = 0x180
# --------------------------------------------------------------------------
# SCREEN IDENTITY FROM THE VTABLE
#
# `0x0103CDDC` is the id the panel writes when it CHANGES screen, and it is not
# the same thing as "what is on the glass".  Two cases where it lies:
#
#   * A confirmation dialog -- "Disable Sounder?", the Summary, the learn-mode
#     cancel -- is presented OVER the current screen without rewriting the
#     variable.  The panel reports 59 while showing the dialog, so we render 59,
#     the dialog is invisible to us, and its 1002/1003/1004 buttons are not in
#     59's map, so the operator cannot dismiss it.  Those dialogs are ordinary
#     catalogued screens: a real capture of "Disable Sounder?" matches
#     PanelTestScreen 70 at 5.1% bad, ahead of a cluster of sibling
#     confirmation screens (3 / 29 / 31 / 76 at ~8.4%), the residual being the
#     message text.  So nothing new has to be drawn; the id is simply wrong.
#   * A screen change we did not cause -- this unit bounces to AlertsScreen 9
#     whenever its unacknowledged troubles re-assert -- leaves the variable
#     stale.  That is what produced the mislabelled 122 capture.
#
# The NAVIGATION MANAGER knows better, and it is the panel's own answer rather
# than one we invented.  `0x003ADA64` is what the firmware itself calls to ask
# what screen it is on -- 537 call sites, nearly all `bl 0x3ad598 ; bl 0x3ada64
# ; cmp r0,#<id>`:
#
#       003ADA64  ldr  r0, [r0]          ; manager -> presented screen object
#       003ADA68  ldrh r0, [r0, #0x48]   ; the object's own id, a halfword
#
# and the manager keeps the same ids in its own header, so ONE 16-byte read
# answers everything:
#
#       manager + 0x00   the presented screen object
#       manager + 0x08   CURRENT screen id      <- the authority
#       manager + 0x0C   PREVIOUS screen id     (0x003ADA7C returns this)
#
# Confirmed on all three `build/heap58*.bin`: +0x08 = 58, +0x0C = 59, and the
# object's own +0x48 halfword reads 58 to match, having arrived at
# InstallerKeypad 58 from InstallerToolbox 59.
#
# +0x08 IS THE ONLY AUTHORITY.  The object's +0x48 and its vtable are kept as
# cross-checks and only ever logged, never used to overrule -- two authorities
# is how a resolver starts disagreeing with itself.  `0x0103CDDC` stays as the
# last-resort fallback and is still reported, because a disagreement between it
# and the manager is precisely the tell-tale for both failure modes above.
#
# Two things the dumps ruled OUT, recorded so they are not re-investigated:
#   * `manager + 0x04` is non-zero in one dump only and is NOT a second
#     presented screen: its +0x48 reads 0 and its vtable is no screen's.  It is
#     a full-screen PEG object (three 480x272 rects), not a dialog slot.
#   * The confirmation screens are structurally identical to ordinary ones --
#     full-screen `self_rect`, the same background bitmap 8298.  There is no
#     geometric marker that says "this one is a dialog", so nothing here claims
#     to detect one; it reports the ids and lets the disagreement speak.
#
# CAVEAT no saved dump can settle: all three captures were taken with NO dialog
# on screen.  They prove the resolver is right for an ordinary screen; they say
# nothing about whether the manager tracks a presented dialog.  If it does not,
# this changes nothing for the worse -- it would agree with 0x0103CDDC and
# report no disagreement.  A dump taken with a dialog up is what decides it.
#: {screen class name: {widget_index: (member hops from the screen object,
#: class)}}; LIVE_TEXT is the resolved numeric view.  NOTE the member offsets
#: were derived from the GC2 image's disassembly; they resolve on any image
#: whose build keeps the same screen layout, and the vtable identity check in
#: `_live_text_walk` makes a wrong hop fail the probe rather than lie.
LIVE_TEXT_BY_NAME = {
    "InstallerKeypadScreen": {
        40: ((0x9C,), "PegEditField"),           # the programming entry field
        82: ((0xA4, 0x2C), "PegPrompt")},        # the `Q<n>: ...` title
}
LIVE_TEXT = {}
#: how much of a text buffer to pull.  36 chars is the longest string either
#: field holds in any capture; 96 bytes covers 48 and stays well inside one
#: console reply burst.
LIVE_TEXT_BYTES = 0x60
#: A press changes the field, and WE originate every press, so the read is
#: triggered by our own touch rather than by a timer -- nothing is read at all
#: while the operator is not pressing anything.  The delay lets the panel
#: finish handling the touch before we look at its heap.
LIVE_TEXT_DELAY_MS = 200
#: ... and after a press anywhere but a date/time spinner: long enough for the
#: panel to announce a screen change first, so we do not read a screen it is
#: just leaving.
LIVE_PRESS_DELAY_MS = 500
#: A spinner is re-read until a read begun this long after the last press.
LIVE_SETTLE_S = 0.6
#: After a key that moves between programming questions, how long to go on
#: looking for the new question before concluding that it did not move.  The
#: panel takes 0.3-0.7 s to act on a touch.
PROG_MOVE_S = 0.8
#: Flash address of the vocabulary's word-id list, in the order of the words.
PLAN_WORD_IDS = {"E": 0x0009CB50, "G": 0x0008A688}
#: {nav manager address: address of ProgrammingSummaryScreen's "save changes"
#: flag byte}.  Only where it has been seen to follow the tick on a panel.
SAVE_FLAG_ADDR = {0x01670A34: 0x0166729C}
#: InstallerKeypadScreen child ids that type or edit rather than move
PROG_EDIT_KEYS = frozenset(range(2, 11)) | {18, 19, 20, 25, 38, 39}
#: Console reads for the live text.  Wanted blocks this close together share a
#: read, because at 19200 a small gap costs less than another command.  Never
#: less than 0x20: a 0x10 read is answered in a form with no address.
PROBE_JOIN, PROBE_MIN, PROBE_MAX = 0x50, 0x20, 0x180
PROBE_MISSES = 3
#: Lists whose rows scroll when a name is too long for them.  Three such rows
#: keep the panel's UI task so busy that its console stops (both firmwares have
#: the code).  The panel does not scroll with its backlight off, so it is off
#: while one of these is up.
SCROLL_LISTS = frozenset(("ZWaveUserDevicesScreen", "ZWaveDevicesScreen"))
DEAF_RETRY_MS = 10000       # panel not answering: one read this often...
DEAF_TRIES = 12             # ...and this many of them (it can queue 64)
DEAF_START = 9              # startup queries sent without a single reply

#: Minimum gap between two commands to the panel, in seconds.  Panel
#: protection, not tuning: faster traffic makes the UI task fall behind, and it
#: has taken a Data Abort and rebooted under that load.
TX_GAP_S = 0.25
#: How long the reader waits in one port read.  The Win32 backend always waits
#: this long, even when the reply is already in, so it is kept short.
RX_WAIT_S = 0.03
#: how often the window looks for received lines
PUMP_MS = 20
#: one read covers the screen object's own id at +0x48, its vtable at +0x50 and
#: every member hop below, so the walk costs a handful of reads rather than one
#: round trip per pointer
LIVE_TEXT_HDR = 0x70
#: hard stop on a probe that never converges, so a chain that has gone wrong
#: cannot sit in a read loop against the panel's console
LIVE_TEXT_MAX_ROUNDS = 12
#: the same stop for a LIVE_ROWS walk, which reads a tree rather than a handful
#: of member hops.  `build/rows88_offline.py` replays the real walk against
#: `build/heap88.bin` block by block, exactly as `_probe_run` would over the
#: console, and it completes in 31 reads / 3280 bytes: the manager, the screen
#: object, its 8 children, the 12 children of the 3 EventControls, and 9
#: strings.  That is ONE read per object -- a pointer chase cannot prefetch,
#: because the address of the next sibling is in the block not yet read -- so
#: 31 is the floor, not slack to be tuned out.  64 is that with headroom for a
#: history page whose strings straddle more blocks.
#:
#: At roughly 0.4 s a read this is a ~12 s probe.  It is a ONE-SHOT: it fires on
#: arrival at 88 and on our own presses, never on a timer, and the result is
#: cached until the panel leaves the screen.
LIVE_ROWS_MAX_ROUNDS = 64
#: A LIVE_VIS_SCREENS walk reads ~40 buttons plus each one's label child, and on
#: InstallerKeypadScreen the digit labels live in a FAR SDRAM region (0x0158xxxx)
#: that does not coalesce with the 0x016xxxxx button cluster -- ~20 extra
#: pointer chases.  Give it double the rows budget so the walk never runs out
#: mid-sweep and abandons (which would draw the whole layout).  It still
#: terminates: each round asks for strictly fewer blocks.
LIVE_VIS_MAX_ROUNDS = 128
#: `mColors[PCI_NTEXT]` of the answer field, read out of the live object at
#: base+0x1C in `build/heap58.bin` (87/89/89/87).  Color_Table[89] is
#: (24,68,98), which is the (24,69,99) the capture inks the answer text in --
#: one RGB565 step apart.
ENTRY_TEXT_COLOR = 89
#: the prompt font the row painters already use; the field recovers none
ENTRY_TEXT_FONT = 12289

# --------------------------------------------------------------------------
# LIVE COLLECTION COUNTS -- read the same way as the live text, and for the
# same reason: no console command reports them.
#
# ScenesScreen 78 is the case.  Its three `run` buttons are REAL design-time
# widgets (w10 / w16 / w13, top to bottom), not run-time rows, and its refresh
# at 0x0043693C shows only as many of them as there are scenes -- 0x00436A34
# onwards, with `total` in [sp+4] and the scroll offset in [0x016433D0]:
#
#       +0xA8 row 1  visible <=> total > 0
#       +0xB0 row 2  visible <=> offset < total - 1
#       +0xAC row 3  visible <=> offset < total - 2
#       +0xA0 up     visible <=> offset > 0        (the usual pager pair)
#       +0x9C down   visible <=> offset < total - 3
#
# On the first page -- offset 0, which is the only page we ever render -- that
# reduces to "row k is there when total > k".  `078_ScenesScreen_real.png`
# shows no rows and no arrows at all, i.e. this unit has no scenes, while we
# drew three `run` buttons and both arrows.
#
# A scan of every screen for that idiom found the `-#1` / `-#2` row slots ONLY
# on 78.  On the other thirteen screens carrying it the same shape is just the
# down pager, whose rows are painted at run time and already handled.  So this
# is a one-screen table by evidence, not a class waiting to be generalised.
#
# The count is one word.  The refresh reaches it as
#       bl 0x00392D94   -> the scene collection singleton
#       bl 0x00392D84   -> passthrough
#       bl 0x00392940   -> `ldr r0,[r0]`, i.e. its first member
# and 0x00392D94 is the same construct-on-demand accessor shape as the
# navigation singleton: `ldr ip,=0x0163C500 ; ldr r0,[ip] ; addne r0, ip, #4`.
# So word 0 is a CONSTRUCTED FLAG and word 1 is the count.
#
# The flag matters.  All three `build/heap58*.bin` dumps read 0/0 here -- the
# right answer, but only by accident: the panel had never opened a scenes
# screen, so the collection did not exist and that zero is uninitialised memory
# rather than a census.  A zero flag therefore means UNKNOWN, not "no scenes".
# In practice it is set by the time it matters, because the screen's own
# refresh constructs the singleton before it draws.
#: {screen class name: how to DERIVE its (guard, count) addresses from the
#: loaded image}.  The count always lives inside a construct-on-demand
#: SINGLETON: word 0 of the singleton is its CONSTRUCTED FLAG (the `guard`) and
#: the object proper begins at flag + 4, so the count is the word at
#: `guard + 4 + count_off`.  The singleton is the one built by the named
#: `control`'s refresh routine, which is the SAME anchor `_derive_collection_
#: facts` uses -- so the concrete SDRAM addresses are DERIVED per loaded image
#: by `_derive_count_facts` (into COUNT_FACTS) and never hard-coded.  An image
#: whose refresh routine does not match yields no facts, which resolves the
#: count to UNKNOWN rather than pointing it at another build's memory.
#:
#: The GC2 addresses this reproduces (verified in build/name_resolve_test.py):
#: ScenesScreen guard 0x0163C500 / count 0x0163C504; ReadyToArmScreen guard
#: 0x0163C588 / count 0x0163C91C.  `rows` is the (row widget indices, top
#: first) tuple the compose() pass hides as far as the count reaches.
LIVE_COUNTS_BY_NAME = {
    # ScenesScreen's scene collection is a construct-on-demand singleton whose
    # refresh at 0x0043693C reaches it as `bl 0x00392D94 -> singleton /
    # bl 0x00392940 -> ldr r0,[r0]`, and 0x00392D94 is the accessor shape
    # `ldr ip,=0x0163C500 ; ldr r0,[ip] ; addne r0,ip,#4` -- so guard 0x0163C500,
    # object 0x0163C504, and the count is the object's FIRST word (count_off 0).
    # SceneControl is the row control that refresh builds, so it is the anchor
    # `_derive_count_facts` locates the singleton by, per image.
    "ScenesScreen": {"control": "SceneControl", "count_off": 0x0,
                     "rows": (10, 16, 13)},
    # ReadyToArmScreen 73's `bypassed sensors` button.  Its refresh at
    # 0x0043CDA0 asks the bypass collection for its size and hides the button
    # when it is zero (`cmp r0,#0 / ble 0x43CDEC / mov r2,#0`), appending
    # " (N)" to the label when it is not.  The collection is reached as
    #     bl 0x003943FC  -> singleton, guard 0x0163C588, object 0x0163C58C
    #     bl 0x00394794  -> + 0x390            (`add r0,r0,#228,#30`)
    #     bl 0x003943CC  -> ldr r0,[r0]        (its first member = the count)
    # so the count is the word at 0x0163C58C + 0x390 = 0x0163C91C.  That
    # singleton at 0x0163C588 is the SAME one the CHIME collection hangs off
    # (its guard, verified by _derive_collection_facts), so it is located per
    # image by ChimeControl's refresh routine and the count read at the bypass
    # collection's structural offset 0x390 inside the object.  Unlike the scene
    # collection this one is genuinely BUILT on the bench unit -- guard 1,
    # count 0 in all three heap dumps -- so its zero is a real census, and
    # `073_ReadyToArmScreen_real.png` shows no such button.  One row slot: the
    # button is "row 0" and goes when the count reaches it.
    "ReadyToArmScreen": {"control": "ChimeControl", "count_off": 0x390,
                         "rows": (9,)},
    # StatusBypassScreen 83/85's bypassed-sensor count.  It is the SAME bypass
    # collection ReadyToArmScreen reads -- structural offset 0x390 inside the
    # singleton ChimeControl's refresh routine builds -- so the address is
    # derived per image exactly the same way.  Two uses, both fed by this one
    # count: line 2 of the title (`There are %d bypassed sensors.`) and the
    # per-row bypass icon (hidden on every row when the count is zero, which is
    # what `085_StatusBypassScreen_real.png` shows -- 0 bypassed, no icons).
    # `rows` is EMPTY: the screen's rows are run-time StatusBypassControl objects
    # drawn by `_append_row_controls`, not design-time widgets, so there is
    # nothing for the count-driven row-hide (step 1c) to detach -- it lists ALL
    # sensors regardless of the bypass count.
    "StatusBypassScreen": {"control": "ChimeControl", "count_off": 0x390,
                           "rows": ()},
}
LIVE_COUNTS = {}
#: {screen class name: row container class}.  A screen listed here has its rows
#: read
#: out of the live PEG child list (see THE PEG CHILD LIST) rather than from a
#: console query, because the panel has no command that dumps them.
#:
#: SystemHistoryScreen 88 is the case that needs it: the unit holds 453 events
#: in the flash-backed `core_history_*` store, the screen draws three of them,
#: and `LIVE_LISTS[88]` had no source at all -- so `_list_rows` returned None
#: and 88 rendered as an empty panel at 40% bad, the worst screen on the unit.
#: `events 1` is NOT the source: it answers with the uptime-stamped debug log,
#: which is a different collection.
LIVE_ROWS_BY_NAME = {
    "SystemHistoryScreen": "EventControl",
}
LIVE_ROWS = {}
#: {screen class name: run-time row spec}.  A screen listed here builds its rows
#: as whole CONTROL OBJECTS at run time -- they are not in the design-time widget
#: tree at all -- so `compose()` draws nothing where they belong.
#:
#: `LIVE_ROWS` above solves only half of that: it recovers the row TEXT from the
#: live PEG tree, and then a hand-written painter (`_paint_event_rows` and its
#: siblings) re-creates the row artwork from colours sampled out of a capture,
#: one painter per row class.  This table takes the other route and needs no
#: painter at all: the row control's own CONSTRUCTOR is re-run at the (x, y) the
#: refresh routine passes -- the same recovery `_splice_controls` and
#: `_env_pages` already use -- and the widgets it yields are appended to the
#: screen, so the ordinary renderer draws them with the loaded image's real
#: bitmaps, fonts, frames and colours.  Nothing is sampled by eye, and nothing
#: is firmware-specific: a second image resolves the same class name to its own
#: constructor and gets its own artwork.
#:
#: ChimeScreen is the first case.  Its geometry is read straight off the refresh
#: routine (GC2E `0x003AE784`), which is unusually legible:
#:
#:      mov  r1, #0xd           x     = 13
#:      mov  r7, #0x37          y0    = 55
#:      add  r7, r7, #0x30      pitch = 48
#:      cmp  r5, #3 / blo       3 rows per page
#:      bl   0x003AEBEC         ChimeControl(0, x, y, entry)
#:
#: and re-running that constructor at (13, 55) reproduces the capture to the
#: pixel: plate `[13,55,386,97]` (`button_up_wides`), name prompt
#: `[20,59,321,76]`, state prompt `[20,76,321,93]` defaulting to string 350
#: `disabled`, the chime icon `[325,67,350,85]` (`icon_status_chi`) and the slot
#: number `[354,59,379,76]`.  The three plate tops measured off
#: `build/gc2e/sweep/021_ChimeScreen_real.bin` are y 55 / 103 / 151, which is
#: that grid exactly.
#:
#: THE PEG WALK IS THE FALLBACK, NOT THE PREFERRED ROUTE.  See
#: LIVE_COLLECTIONS below: where the screen's underlying COLLECTION has been
#: decoded, reading that is both cheaper and trustworthy, and a screen listed
#: in both tables takes the collection route.  This table stays for screens
#: whose collection is not decoded, and it is deliberately gated by
#: `_coherent_page` because a multi-round console walk of a tree the panel is
#: still rebuilding can return a row that is half old and half new.
LIVE_ROW_CONTROLS_BY_NAME = {
    "ChimeScreen": {"control": "ChimeControl", "x": 13, "y0": 55,
                    "pitch": 48, "per_page": 3},
    # --- the same shape, proved by disassembly on BOTH images -------------
    #
    # Every entry below was found by the same mechanical search, not by eye:
    # take each `*Control` class's constructor, find every `bl` to it, take the
    # enclosing function, and keep the ones whose enclosing function is a
    # screen's refresh routine that passes literal (x, y) and bounds its loop
    # at three.  The propagator (`screens._Prop.run`) reports the ctor call's
    # arguments, so `x` and the FIRST `y` are read off the call rather than
    # guessed, and the pitch is the `add rN,rN,#imm` that advances y.  The
    # addresses are quoted GC2 / GC2E; both images produce identical geometry.
    #
    # Only screens whose refresh loop constructs exactly ONE row class are
    # listed.  AddRemoveDevicesScreen (AddDeviceControl / DeviceDiscoveredControl
    # / RemoveDeviceControl) and DoorLockUsersScreen (DoorLockUserControl /
    # DoorLockCodeRefreshControl / DoorLockCodeRemoveControl) each pick one of
    # three classes per row, which this table cannot express: a row of the
    # unlisted class would be invisible to the vtable match, and the rows that
    # DID match would then be packed up the grid into slots they do not
    # occupy.  They are left out deliberately.
    #
    #   mov r1,#0xd (x=13) / mov rN,#0x37 (y0=55) / add rN,rN,#0x30 (pitch 48)
    #   / cmp rN,#3
    "StatusBypassScreen": {"control": "StatusBypassControl",     # 0x003A9C28
                           "x": 13, "y0": 55, "pitch": 48,       # 0x0036B3C4
                           "per_page": 3,
                           # the lone PegIcon is the BYPASS indicator, not a
                           # chime/mute default.  Its polarity is the OPPOSITE of
                           # ChimeControl's: it is shown ONLY on a sensor that is
                           # actually bypassed, so it is hidden when NONE are (see
                           # `_append_row_controls`).
                           "state_icon": "bypass"},
    "GdcAlertsScreen": {"control": "GdcAlertControl",            # 0x003D0A1C
                        "x": 13, "y0": 55, "pitch": 48,          # 0x003931A0
                        "per_page": 3},
    "MsgsScreen": {"control": "MsgControl",                      # 0x003BA240
                   "x": 13, "y0": 55, "pitch": 48,               # 0x0037BCBC
                   "per_page": 3},
    "AlarmsScreen": {"control": "EventControl",                  # 0x003F8314
                     "x": 13, "y0": 55, "pitch": 48,             # 0x003BCCD4
                     "per_page": 3},
    "BypassScreen": {"control": "BypassControl",                 # 0x003EC120
                     "x": 13, "y0": 55, "pitch": 48,             # 0x003B0A94
                     "per_page": 3},
    "BypassedScreen": {"control": "BypassControl",               # 0x003EB6AC
                       "x": 13, "y0": 55, "pitch": 48,           # 0x003B0020
                       "per_page": 3},
    "PanelTestsScreen": {"control": "PanelTestControl",          # 0x003B0714
                         "x": 13, "y0": 55, "pitch": 48,         # 0x0037210C
                         "per_page": 3},
    "UserSchedulesScreen": {"control": "UserScheduleControl",    # 0x00421C1C
                            "x": 13, "y0": 55, "pitch": 48,      # 0x003E7D84
                            "per_page": 3},
    "ZWaveControllersScreen": {"control": "AddDeviceControl",    # 0x00418A24
                               "x": 13, "y0": 55, "pitch": 48,   # 0x003DE8E8
                               "per_page": 3},
    "ZWaveRemoveFailedDevicesScreen": {
        "control": "ZWaveRemoveDeviceControl",                   # 0x00412A24
        "x": 13, "y0": 55, "pitch": 48, "per_page": 3},          # 0x003D84E4
    # --- the two lists whose row class is a *Button*, not a *Control* -----
    #
    # These were missed by the search above for a mechanical reason worth
    # recording: it looked for `*Control` classes only, and PEG's own
    # `PegBitmapButton` subclasses are named `...Button`.  Both Z-Wave USER
    # device lists build `ZWaveDeviceButton` rows, and `ZWaveDevicesScreen`
    # builds `ZWaveBasicDeviceButton` ones (that one has a console census and a
    # painter of its own -- see LIVE_LISTS / ZDEV_ROW_CLASS -- so it is not
    # listed here).  Found the same way as every entry above: take the ctor,
    # take every `bl` to it, take the enclosing function.
    #
    # `ZWaveDeviceButton::ctor` has TWO call sites on the GC2E-derived builds
    # and ONE on stock GC2 -- which is itself the cross-check that the second
    # one belongs to `ZWaveUserDevicesChildrenScreen`, a screen that exists
    # only on the GC2E builds (multi-channel endpoints).  Both loops are the
    # standard shape: `mov r1,#0xd` / `mov rN,#0x37` / `add rN,rN,#0x30` /
    # `cmplt rN,#3`, three row pointers stored in the screen object, then the
    # usual pager pair (up = screen+0xA0 iff offset > 0, down = screen+0x9C iff
    # offset < total - 3).
    #
    #   ZWaveUserDevicesScreen        ctor 0x00336E3C  refresh 0x00331E84
    #     (GC2 V1.19.3.1              ctor 0x0037F668  refresh 0x0037F16C)
    #     collection at screen+0xB0, scroll offset in the global 0x0166B094,
    #     rows at screen+0xA4/A8/AC.
    #   ZWaveUserDevicesChildrenScreen ctor 0x00336E3C refresh 0x003D5854
    #     (GC2E-derived builds only -- absent from V1.19.3.1)
    #     total at screen+0xB4, scroll offset at screen+0xB8, rows at
    #     screen+0xA8/AC/B0.
    #
    # Rows come from the PEG walk, so nothing about WHICH devices the panel
    # lists is modelled here: whatever objects the panel built are what gets
    # drawn, and a screen the panel is not showing reads nothing at all.  That
    # matters for this pair in particular -- the "switches & controls" list is
    # a FILTERED view of the node table (the panel's own device manager decides
    # what belongs in it) and no console command dumps that filtered list, so
    # guessing it from `zwave_node_table` would have been an invented census.
    "ZWaveUserDevicesScreen": {"control": "ZWaveDeviceButton",
                               "x": 13, "y0": 55, "pitch": 48, "per_page": 3},
    "ZWaveUserDevicesChildrenScreen": {"control": "ZWaveDeviceButton",
                                       "x": 13, "y0": 55, "pitch": 48,
                                       "per_page": 3},
    # ChimeSetupScreen -- a DIFFERENT screen from ChimeScreen, and its loop is
    # double-bounded: `cmp r5,#0xe` (the 14 chime settings) then
    # `cmplo sl,#3`, so three to a page as usual.  GC2 0x003E8E1C /
    # GC2E 0x003AD794, pitch from `add r0,r1,#0x30` at 0x003AD850.
    "ChimeSetupScreen": {"control": "ChimeSetupControl",
                         "x": 13, "y0": 55, "pitch": 48, "per_page": 3},
    #
    #   the same but pitch 49 -- `add rN,rN,#0x31`.  Not a typo in this file:
    #   four screens genuinely step their rows one pixel further apart.
    "EventRulesScreen": {"control": "EventRuleControl",          # 0x003D532C
                         "x": 13, "y0": 55, "pitch": 49,         # 0x00398C20
                         "per_page": 3},
    "SceneScreen": {"control": "ActionControl",                  # 0x0043792C
                    "x": 13, "y0": 55, "pitch": 49,              # 0x003FECB8
                    "per_page": 3},
    "ActionTypeScreen": {"control": "ActionTypeControl",         # 0x003FEA7C
                         "x": 13, "y0": 55, "pitch": 49,         # 0x003C3AC8
                         "per_page": 3},
    #
    #   and one with its own grid entirely: y0 = 51 (`mov r0,#0x33`),
    #   pitch = 52 (`add r0,r0,#0x34`).
    "EnergyMeterSetupScreen": {"control": "EnergyMeterSetupControl",
                               "x": 13, "y0": 51, "pitch": 52,   # 0x003D84F4
                               "per_page": 3},                   # 0x0039BDE0
    #
    # NOT listed, and why:
    #   SystemHistoryScreen / AlertsScreen / SensorsTestScreen -- already
    #     covered by LIVE_ROWS + a painter that is verified against captures.
    #   UsersScreen -- has a cheaper and COMPLETE source (the `users` census)
    #     and a painter that MEASURES BETTER.  Tried and rejected with numbers,
    #     offline against `build/gc2e/sweep/105_UsersScreen_real.png` with the
    #     real census (`master user 1111 / add user 2 / add user 3`):
    #     the existing painter scores body 2.9%, re-running the UserControl
    #     constructor scores 5.0%.  The reason is that UserControl builds FIVE
    #     PegIcons -- person, person-with-plus, a red cross, a key and a
    #     schedule badge -- and the panel shows a different subset per row
    #     through SetChildVisible, which the ctor re-run cannot know: an
    #     occupied slot draws person + key, an empty one draws person-with-plus
    #     only, and drawing all five overprints them.  ChimeControl has one
    #     icon and no such gating, which is why the mechanism suits it and not
    #     this screen.  Left alone deliberately.
    #   ScenesScreen -- its three `run` slots ARE design-time widgets
    #     (LIVE_COUNTS hides the unused ones); SceneControl is built at
    #     x=164, y0=49, pitch=52 as a decoration beside them.
    #   EN50131OverrideScreen / AssociationsScreen -- their refresh routines
    #     have several ctor call sites on different branches; the row a given
    #     slot gets depends on state this table cannot express.
    #   (ZWaveUserDevicesScreen used to be listed here as "constructs NO
    #     *Control at all -- its rows come from somewhere else".  That was
    #     right about the search and wrong about the conclusion: its row class
    #     is a *Button*.  It is now listed above.)
}
LIVE_ROW_CONTROLS = {}

#: {screen class name: run-time row spec, sourced from the screen's own
#: COLLECTION rather than from its widget tree}.
#:
#: This is the preferred route for a run-time row list and the PEG walk above
#: is the fallback.  The reason is measured, not aesthetic: a console PEG walk
#: costs many round-trips, and the panel keeps repopulating the screen
#: underneath it -- a freed row's memory is handed straight back to its
#: replacement, so a later round can read an object that is half old and half
#: new.  Observed live on ChimeScreen: row 1 came back as the single character
#: `D` on one visit and `S` on the next.  `_coherent_page` now rejects such a
#: page, so the walk renders nothing rather than something wrong -- correct,
#: but still nothing.
#:
#: The COLLECTION behind the screen has none of that trouble.  It is a plain
#: vector in SDRAM that changes only when the installer changes the panel's
#: configuration, so reading it over several round-trips is safe, and it is
#: FIVE WORDS rather than a tree walk.  It is also the same reasoning that made
#: UsersScreen read the `users` census instead of walking PEG.
#:
#: ChimeScreen, read off its refresh routine (GC2 `0x003E9E10`, GC2E
#: `0x003AE784` -- identical instruction sequence):
#:
#:      bl   <getter>      ldr ip,[pc,#0x840] / ldr r0,[ip] / addne r0,ip,#4
#:                         -> a construct-on-demand singleton: word 0 is the
#:                            CONSTRUCTED FLAG, the object itself starts at +4
#:      bl   <accessor>    add r0,r0,#0x850    -> the chime collection
#:      ldr  r4,[<scroll>] the first visible row (the scroll offset)
#:      bl   <count>       ldr r0,[r0]         -> count at collection+0
#:      bl   <at>          add r0,r0,#4 / lsl r1,#2 / add r0,r1,r0
#:                                             -> &entry at collection+4+4*i
#:      ldr  r3,[r0]       the entry VALUE, passed as ChimeControl's 4th arg
#:
#: and inside `ChimeControl::ctor` (GC2E 0x003AEBEC) that value is stored at
#: `[control+0xAC]` and then used two ways:
#:
#:      add r0,r4,#0xac / bl <deref>   ->  index-checked (< 0x4B) and turned
#:                                         into a 60-byte record at
#:                                         0x007F2004 + 60*index -- i.e. the
#:                                         entry IS A ZONE INDEX
#:      ldr r1,[sp,#0x70] / add r2,r1,#1  ->  the row NUMBER is the collection
#:                                         index + 1, not the zone number
#:
#: so a row needs only the collection index and the zone index it holds.  The
#: zone NAME comes from the same `zone_info` decode SensorsTestScreen already
#: uses -- the panel builds it from the zone's voice descriptor, and
#: `_voice_name` reproduces that.
#:
#: Verified offline against FOUR heap dumps and both firmwares:
#: `build/gc2e/heap_idle_81.bin` (GC2E) and `build/heap{58,88,100}.bin` (GC2)
#: all read flag 1, count 6, entries [1, 2, 3, 4, 5, 7], scroll 0 -- the six
#: chimeable zones of this unit (zone 6 is the fire detector and is NOT in the
#: collection, which is exactly why the collection has to be read rather than
#: assumed to be `_zone_names()`).  `021_ChimeScreen_real.png` shows page one
#: as `front door / back door / garage door`, numbered 1/2/3, with the DOWN
#: arrow only -- count 6 > 3 rows a page, offset 0.
#:
#: `state_slot` is DELIBERATELY not filled.  The state line's string is
#: `[0x007F2004 + 60*zone + 0x30]` indexed into a 12-byte SDRAM table whose +4
#: is a string id (GC2E 0x0165937C: setting 0 -> string 350 `disabled`, which
#: is the constructor's own default and what the capture shows for all three
#: visible rows).  Only zone 4 has the chime flag set on this unit and it is on
#: page two, so nothing about a non-zero setting can be checked against a
#: capture yet; drawing an unverified state word is worse than leaving the
#: constructor's default in place.
LIVE_COLLECTIONS_BY_NAME = {
    "ChimeScreen": {"control": "ChimeControl", "x": 13, "y0": 55,
                    "pitch": 48, "per_page": 3,
                    "entry": "zone",       # entry value -> a zone index
                    "name_slot": 1,        # ChimeControl child 1 = name prompt
                    "number_slot": 4,      # ... child 4 = the row number
                    "state_slot": 2},      # ... child 2 = the chime setting
}
LIVE_COLLECTIONS = {}

#: {screen class name: the one prompt whose text a MODE WORD selects}.
#:
#: CodeScreen's title line is the screen's whole context and fwres had it
#: wrong on both firmwares: the design-time constructor writes `Enter your code
#: to disarm the system.` and the panel overwrites it with one of twenty-odd
#: alternatives depending on WHY the code is being asked for.  Arriving from
#: the toolbox the glass says `Enter your code to access the Toolbox.`, which
#: is what `build/gc2e/sweep/024_CodeScreen_real.png` shows.  A prompt that
#: names the wrong action on a code-entry screen is the high-impact class of
#: render error, not a cosmetic one.
#:
#: The panel does not compose that string -- it SELECTS it, from a jump table
#: on a single SDRAM word.  `_derive_prompt_facts` finds the switch statically
#: (there is exactly ONE instruction sequence of this shape in each image) and
#: reads both the word's address and the whole case -> string-id map out of the
#: image, so the mechanism costs ONE console read at run time and needs no
#: model of which screen navigated in.
#:
#: The mode word is verified against four heap dumps: GC2 `heap100.bin`,
#: `heap88.bin` and `heap94.bin` -- all taken while the panel was inside the
#: toolbox branch -- read **16**, and case 16 is string `Enter your code to
#: access the Toolbox.`  `heap58.bin`, taken on InstallerKeypad reached by a
#: different route, reads 0, and `build/gc2e/heap_idle_81.bin`, taken after a
#: reboot with no code entry since, also reads 0.
#:
#: `container` / `kind` name the widget rather than its index, because the
#: index differs between the two images (GC2 39, GC2E 38) while `the PegPrompt
#: inside the ThinTitleControl` does not.
LIVE_PROMPT_BY_NAME = {
    "CodeScreen": {"container": "ThinTitleControl", "kind": "PegPrompt"},
}
LIVE_PROMPT = {}
#: {screen class name: {"mode_addr", "ids": {mode value: string id}}} for the
#: loaded image, derived by `_derive_prompt_facts`.  Never hard-coded.
PROMPT_FACTS = {}

#: {screen class name: {"mask_addr", "flag_addr", "byte_bit"}} for the loaded
#: image, derived by `_derive_filter_facts` -- the SDRAM address of the history
#: filter singleton's enable BITMASK, which moves between builds and so must be
#: read out of the image's own code rather than hard-coded.  Empty for an image
#: whose SystemHistoryFilterScreen store routine does not match the shape, which
#: leaves the checkboxes at their design-time bitmap rather than reading another
#: build's memory.
FILTER_FACTS = {}

#: {screen class name: {"guard", "collection", "scroll"}} for the loaded image,
#: DERIVED from the image by `_derive_collection_facts` -- never hard-coded.
#: Empty for an image whose refresh routine does not match the shape, which
#: disables the collection read rather than pointing it at another build's
#: memory.
COLLECTION_FACTS = {}
#: {screen class name: {"guard", "count"}} for the loaded image, DERIVED by
#: `_derive_count_facts` from the same singleton anchor -- never hard-coded.
#: Empty for an image whose refresh routine does not match the shape, which
#: resolves the count to UNKNOWN rather than pointing it at another build's
#: memory (the LIVE_COUNTS_BY_NAME note has the addresses this reproduces).
COUNT_FACTS = {}
#: a count larger than this is poison, not a census
COLLECTION_MAX = 0x1000
#: Screens whose TITLE lines are written at run time, recovered from the same
#: PEG walk LIVE_ROWS does (see `_live_tree_text_walk`).
#:
#: 88's two title prompts are built EMPTY by the constructor -- the design-time
#: tree has widgets 10 and 11 with rects and no strings -- and filled in as the
#: screen refreshes: line 1 is the screen name plus string 1454 `': %d events'`
#: giving `System History: 453 events`, line 2 is the current filter list.  So
#: the title band rendered blank, 14% bad against
#: `088_SystemHistoryScreen_real.png` even once the rows were right.
#:
#: A live prompt is matched to its design-time widget by the TOP-LEFT CORNER of
#: its rect, not the whole rect: the panel narrows these two to x2=435 to clear
#: the icon strip while the constructor builds them full width (479 / 478), and
#: `_text_clip_x2` already documents that same difference from the other side.
#: The origin is what does not move.
LIVE_TREE_TEXT_BY_NAME = {
    "SystemHistoryScreen": "TitleControl",
    # AddRemoveDevicesScreen (GC2E 6) repaints its TITLE BAND at run time:
    # while Z-Wave inclusion is running the glass reads "Add Z-Wave Devices" /
    # "Discovering devices ..." in the TitleControl's two prompts, which the
    # constructor leaves EMPTY (design origins (12,4) and (12,24)).  Read live
    # over the console at rects (12,4,412,23) / (12,24,412,43) in a container
    # whose vtable resolved to TitleControl -- i.e. exactly the
    # SystemHistoryScreen shape: container-scoped walk, matched by rect ORIGIN
    # (the panel narrows x2 to clear the icon strip; the origin is what does
    # not move).  `_fill_title` supplies the design-time band and the live
    # string is applied AFTER it (`_live_screen` step 4a), so the live band
    # wins when read and the design band stays when the probe fails.  Pairs
    # with the LIVE_VIS entry for the same screen, which hides the
    # "Specify Type of Device to Add" panel the design tree carries.
    "AddRemoveDevicesScreen": "TitleControl",
    # MessageScreen (GC2 61 / GC2E 63) is the generic panel message box: two
    # PegTextBoxes -- a title and a wrapped body paragraph -- each built EMPTY by
    # the constructor and filled at RUN TIME (the strings are pushed into the
    # widgets after construction, e.g. `The system date / time must first be set`
    # over `Please perform 'set date' and 'set time' ...`).  So the design-time
    # tree has widgets 6 (title, origin 20,10) and 4 (body, origin 20,68) with
    # rects and no strings, and the boxes rendered blank.
    #
    # This is the TARGETED read the message box needs, NOT the global
    # `LIVE_TREE_ANY` walk (which is disabled for the ~120-widget keypad screens
    # whose first-visit cost is felt).  The container-scoped walk is cheap here:
    # MessageScreen is SEVEN widgets, each title/body box sits one level below
    # its own PegWindow, and `_live_tree_text_walk` reaches both because it
    # iterates every child of the named container class -- both boxes' parents
    # are PegWindows.  It fills only BLANK design-time widgets, matched by the
    # top-left corner of the live rect, and uses `_peg_text` (terminator
    # required, read grows to the string's length) so the 79-char body is not
    # truncated the way the old `_live_text_walk` silently was.
    #
    # Driven on render arrival by `mcpsvc.t_render` -> `_live_text_probe` (the
    # screen is in LIVE_PROBE_SCREENS via `frozenset(LIVE_TREE_TEXT)`), parsed
    # off its own `memory_dump` replies by `_probe_run`, and skipped once the
    # strings are in hand -- the same shape as `_ensure_filter_mask`.
    "MessageScreen": "PegWindow",
    # DateScreen (GC2/GC2E 26) and TimeScreen (GC2 92 / GC2E 97) are the
    # date/time SPINNERS.  The up/down arrow rows, the month/day/year and
    # hours/minutes labels, the colon and cancel/ok are all static, but the
    # VALUE fields between the arrow columns -- the month NAME, the two day
    # digits, the two year digits, and on TimeScreen the two hour digits, two
    # minute digits and am/pm -- are PegPrompts the constructor leaves EMPTY
    # and the panel fills at RUN TIME from the RTC, rewriting them as the
    # operator presses an arrow.  So the design tree has them with a rect and
    # no string (DateScreen widgets 23,24,25,26,30; TimeScreen 26,27,28,29,32)
    # and they rendered blank.
    #
    # Unlike MessageScreen's boxes (one level down, under a PegWindow) these
    # value prompts are Add()ed straight onto the screen -- parent -1 in the
    # design tree -- so the CONTAINER IS THE SCREEN ITSELF.  That case is named
    # by giving the screen's OWN class as the container; `_live_tree_text_walk`
    # detects it by vtable (owner == the live screen object's vtable) and walks
    # the screen's direct children instead of descending a level.  It still
    # fills only design-time widgets the constructor left BLANK, matched by the
    # top-left corner of the live rect, so the 'month'/'day'/'year' labels, the
    # ':' and cancel/ok (all non-blank) and the arrows (not text widgets) are
    # left untouched.  No RTC read is needed -- the live walk is authoritative
    # and, unlike an RTC snapshot, stays correct after the operator spins a
    # field.  Both entries resolve per image (26 on both; TimeScreen 92 vs 97).
    "DateScreen": "DateScreen",
    "TimeScreen": "TimeScreen",
    # VersionScreen (GC2E 107) is the build/serial info panel.  Its LABELS are
    # static ('Serial Number:', 'Firmware Version:', ...) but the VALUE column
    # -- Z-Wave Home ID, Serial, IOP/Firmware/Build/Radio-Modem/Z-Wave versions,
    # Customer ID -- is eight PegPrompts the constructor leaves EMPTY and the
    # panel fills at run time from the unit's own identity, so they rendered
    # blank.  Same shape as MessageScreen: the values sit one level below the
    # info PegWindow [50,32,428,196] (the screen's only PegWindow child), so the
    # container-scoped walk reaches all eight and pairs them to the blank
    # design-time prompts by rect origin.  Verified against
    # build/gc2e/heap_version107.bin (D4DBB882 / 01299905 / 714.2010 /
    # V1.24_PRODUCTION_EN_US / 18620 / 6193 / 2GIG-b 3.42 / 01).  The title band
    # is drawn separately (PROC_TITLE); the ctor builds no TitleControl here.
    "VersionScreen": "PegWindow",
}
LIVE_TREE_TEXT = {}

#: Date/time spinners: the VALUES behind the digits.
#:
#: These screens keep each field as a plain integer in the screen object; the
#: arrow handlers edit it in place and re-print the prompts from it (GC2E
#: 0x003AC198 / 0x0035EE4C / 0x0035D6xx; GC2 1.19.4 has the same offsets).  So
#: one small read gives the whole date, where the widget walk needs ~180 blocks.
#: Listed left to right as drawn: (member offset, text for each value).  A value
#: with no text means this is not the layout we know: use the widget walk.
_DIGITS = tuple("0123456789")
_MONTHS = (None, "jan", "feb", "mar", "apr", "may", "jun",
           "jul", "aug", "sep", "oct", "nov", "dec")
LIVE_VALUES_BY_NAME = {
    "DateScreen": ((0xB0, _MONTHS), (0xB4, _DIGITS[:4]), (0xB8, _DIGITS),
                   (0xBC, _DIGITS), (0xC0, _DIGITS)),
    "TimeScreen": ((0xB8, _DIGITS[:2]), (0xBC, _DIGITS), (0xC0, _DIGITS[:6]),
                   (0xC4, _DIGITS), (0xB4, ("am", "pm"))),
    "Time24Screen": ((0xB0, _DIGITS[:3]), (0xB4, _DIGITS), (0xB8, _DIGITS[:6]),
                     (0xBC, _DIGITS)),
}
LIVE_VALUES = {}
#: Screens whose object holds direct pointers to its value prompts:
#: ((member offset, rect origin of the design-time prompt), ...), top line
#: first.  Each pointer is still checked by vtable.  Same order in the GC2E
#: (0x003E5078) and GC2 1.19.4 (0x0041EF54) constructors.
LIVE_SLOTS_BY_NAME = {"VersionScreen": tuple(
    (off, (285, y)) for off, y in (
        (0xBC, 35), (0xA0, 55), (0xB4, 75), (0xA4, 95), (0xA8, 115),
        (0xAC, 135), (0xB8, 155), (0xB0, 175)))}
LIVE_SLOTS = {}

#: Screens that get the GENERAL tree walk (`_live_alltext_walk`) rather than
#: the container-scoped one above.
#:
#: `LIVE_TREE_TEXT` needs a container class per screen, which means knowing the
#: screen's structure in advance.  These two were reported by the user and
#: neither could be given a container without guessing:
#:
#:   94 ToolboxScreen1 -- "while typing in numbers, the text box doesn't
#:      update".  Its entry field is filled at run time and no table reached it.
#:   24 CodeScreen -- shows the design-time prompt "Enter your code to disarm
#:      the system" where the panel had composed "...to access the Toolbox".
#:
#: 24 is also why this walk is allowed to OVERWRITE a non-blank design-time
#: string, which `_live_tree_text_walk` deliberately will not do.  That rule is
#: right when the static string is merely incomplete; it is wrong here, because
#: the static string is actively misleading -- the prompt depends on which
#: screen navigated in, so the constructor's copy is one of several and usually
#: not the one on the glass.  The safety comes from the pairing being STRICTER
#: instead: the general walk matches on the FULL rect, not just the origin, so a
#: live widget that is not plainly the same widget contributes nothing.
#: DISABLED after live testing -- see the cost note below.
#:
#: Enabling this for 24 and 94 made the keypad entry screen "almost unusable":
#: the general walk costs ONE READ PER WIDGET the first time it runs, which on
#: a keypad-shaped screen is ~120 blocks, i.e. ~40 s of console traffic on
#: arrival, during which the panel is busy answering us instead of the user.
#: The site cache makes every LATER refresh cheap (measured 44 -> 6 blocks on
#: 88, 44 -> 16 on 94), but the first visit is the one the operator feels, and
#: on this panel console traffic is the scarce resource.
#:
#: The walk itself is correct and validated against real dumps for 58, 88 and
#: 94.  What is missing is a way to pay for it: either a coalescing read that
#: fetches the widget headers in a few large blocks instead of ~120 small ones,
#: or a per-screen table of just the handful of widgets worth reading (which is
#: what LIVE_TEXT does, at the cost of needing offsets per screen).
#:
#: Re-enable only with one of those in place.  Authored as SCREEN CLASS NAMES.
LIVE_TREE_ANY_BY_NAME = frozenset()
LIVE_TREE_ANY = frozenset()
#: screens worth probing at all -- live strings, live counts, live rows.
#: Recomputed from the resolved numeric tables by resolve_screen_tables().
LIVE_PROBE_SCREENS = frozenset()
#: The Z-Wave lock, switch and thermostat screens (devscreens.py).
LIVE_DEVICES = frozenset()

#: the two halves of every toggle bitmap pair in the image
CHECKBOX_OFF, CHECKBOX_ON = 8282, 8283
RADIO_OFF, RADIO_ON = 8450, 8451
#: {either bitmap: (off_bitmap, on_bitmap)} -- what makes a widget a TOGGLE
TOGGLE_PAIR = {
    CHECKBOX_OFF: (CHECKBOX_OFF, CHECKBOX_ON),
    CHECKBOX_ON: (CHECKBOX_OFF, CHECKBOX_ON),
    RADIO_OFF: (RADIO_OFF, RADIO_ON),
    RADIO_ON: (RADIO_OFF, RADIO_ON),
}
#: Toggles the screen sets to a FIXED state every time it is entered, with no
#: live input at all.  ReadyToArmScreen 73's refresh (0x0043CD24) opens with
#: `mov r0,#1 / strb r0,[r4,#0xB4]` and then an UNCONDITIONAL
#: `SetBitmap(0x62)` on member +0xA4 -- resource 0x62 is index 98, and
#: 98 + 8185 = 8283, `checkbox_on`.  The design-time tree has it as 8282, so we
#: drew it clear when the panel always draws it set.  +0xA4 is the earlier of
#: the screen's two checkbox members and w12 `entry delay` is the earlier of its
#: two checkbox buttons, which is what pairs them.
#:
#: The OTHER checkbox (+0xAC, `silent exit`) is conditional -- 0x0043CD60 tests
#: byte 0x30 of the panel_status struct at 0x0100DAE0, which the console prints
#: as `sensor_test_in_progress` -- and is deliberately NOT bound here: this unit
#: reports that field as 0, which says CLEAR, while the real capture shows it
#: SET.  Until that contradiction is resolved the honest answer is to leave it
#: at the design-time bitmap rather than pick whichever looks better.
TOGGLE_FIXED_BY_NAME = {("ReadyToArmScreen", 13): True}
TOGGLE_FIXED = {}

#: {(screen class name, widget_index): config_info field name}.  Only bindings
#: whose firmware reader has actually been disassembled appear here; every
#: other toggle in the image is reported as unbound rather than guessed.
#: TOGGLE_BINDS is the resolved (screen_id, widget_index) view.
TOGGLE_BINDS_BY_NAME = {
    ("SecurityMenuScreen", 19): "chime_enabled",
    ("SecurityMenuScreen", 22): "voice_announcements_enabled",
}
TOGGLE_BINDS = {}

# --------------------------------------------------------------------------
# SystemHistoryFilterScreen's four filter checkboxes.
#
# Unlike SecurityMenuScreen's chime/voice, these are NOT config_info flash
# bytes: the ctor (GC2E 0x003F37A8, GC2 0x0042F550) builds all four checkboxes
# unconditionally with resource index 0x61 (`checkbox_off`) and reads nothing.
# The checked state lives in a lazily-constructed GLOBAL singleton -- the
# history-filter manager -- whose word 0 is a "constructed" flag and whose
# `+8` is a 4-bit ENABLE MASK.  The screen's store routine (GC2E 0x003F4428)
# writes the mask from four cached member bytes, and the SystemHistoryScreen
# title builder reads the SAME mask to compose the live "Filters: alarms,
# alerts, arms / disarms, bypasses" line -- so the mask is the observable
# source of truth for every one of these boxes.
#
# The bit each checkbox reflects is fixed by the firmware source and identical
# on both builds (store routine maps container member -> mask bit, ctor maps
# creation order -> widget index):
#
#       widget  8 (top-left)      bit 2   arms / disarms   (string 994)
#       widget 11 (bottom-left)   bit 3   bypasses         (string 995)
#       widget 14 (top-right)     bit 0   alarms           (string 992)
#       widget 17 (bottom-right)  bit 1   alerts           (string 993)
#
# The mask's SDRAM ADDRESS moves between builds (GC2E 0x016727F0, GC2
# 0x016433F8) and is therefore DERIVED per image by `_derive_filter_facts`
# from the class's own store routine -- never hard-coded.  Until the live read
# arrives, or on an image without the class, the state is UNKNOWN and the
# design-time (unchecked) bitmap is left alone: a checkbox is never guessed.
#: {(screen class name, widget_index): mask bit index}
HISTORY_FILTER_BITS_BY_NAME = {
    ("SystemHistoryFilterScreen", 8): 2,
    ("SystemHistoryFilterScreen", 11): 3,
    ("SystemHistoryFilterScreen", 14): 0,
    ("SystemHistoryFilterScreen", 17): 1,
}
#: resolved {(screen_id, widget_index): mask bit index} for the loaded image
HISTORY_FILTER_BINDS = {}

# --------------------------------------------------------------------------
# Live lists -- screens whose body is a column of rows built at RUN TIME.
#
# The rows are separate control objects (`SystemStatusControl`,
# `SystemStatusHeadingControl`, `SystemHistoryControl`, `MsgControl`,
# `StatusBypassControl`, `GdcAlertControl`) that the screen NEWs one per row as
# it populates, so they are not in the constructor's widget list and compose()
# has nothing to draw.  StatusScreen 84 rendered as an empty panel for exactly
# that reason.
#
# The row grid is read off StatusScreen's own builder at 0x00430E60..0x00431308.
# Every one of its five row call sites computes the child position the same way:
#
#       0x00430EA0  sub r0, r0, r1            ; r0 = row index within the page
#       0x00430EA4  mov r1, #0x12             ; x  = 18
#       0x00430EA8  add r0, r0, r0, lsl #2    ; r0 = 5 * row
#       0x00430EAC  lsl r0, r0, #2            ; r0 = 20 * row
#       0x00430EB0  add r2, r0, #0x22         ; y  = 34 + 20 * row
#
# and the row control's own ctor re-run gives its width and height
# ([0,0,367,20]).  The three COLUMN offsets come from the sibling row class
# `SystemHistoryControl`, whose ctor re-run recovers all three of its prompts
# ([4,2,77,18] / [81,2,160,18] / [164,2,363,18]) where SystemStatusControl's
# stops after the first.  Those offsets land the three fields at x 22 / 99 /
# 182, and `real_084_StatusScreen.png` inks them at 24 / 101 / 184 -- the same
# 2 px glyph left-bearing on all three, i.e. the recovered grid is the grid the
# panel uses.
#: StatusScreen's row grid, from 0x00430EA0..0x00430EB0
STATUS_ROW_X = 18
STATUS_ROW_Y0 = 34
STATUS_ROW_PITCH = 20
STATUS_ROW_W = 368
STATUS_ROW_H = 21
#: (x1, y1, x2, y2) of each field inside one row, from SystemHistoryControl.
#: These come from a SIBLING row class, so they are the one part of the grid
#: that is an approximation rather than StatusScreen's own arithmetic.  The
#: real capture inks the three columns at 24 / 101 / 184 and these put them at
#: 23 / 100 / 183 -- the same 1 px on all three, i.e. a constant the sibling
#: class does not share, applied as STATUS_COL_DX rather than by nudging the
#: three offsets independently.  The row's Y band needs no correction: the two
#: heading rows land on 37..51 and 77..88, exactly the capture.
STATUS_COL_DX = 1
STATUS_COL_DATE = (4, 2, 77, 18)
STATUS_COL_TIME = (81, 2, 160, 18)
STATUS_COL_TEXT = (164, 2, 363, 18)
#: rows per page -- `add r0, sl, #8` / `cmp r4, r0` at 0x00430FE0 bounds it to 8
STATUS_ROWS_PER_PAGE = 8
#: SystemStatusHeadingControl draws centred in Color_Table[91]; the plain
#: SystemStatusControl draws left in Color_Table[21] (white).  Both recovered
#: from `_text_colors` on the ctor re-run, and (139,198,230) is exactly the
#: colour the real capture inks the two heading rows in.
LIST_HEADING_COLOR = (139, 198, 230, 255)

# --------------------------------------------------------------------------
# AlertsScreen 9 / AlarmsScreen 8 use a DIFFERENT row class, `EventControl`
# (ctor 0x003D473C), and a different grid.  Both builders are identical:
#
#       0x00359074  mov r0, #0x37        ; y0 = 55      (0x003F8340 on AlarmsScreen)
#       0x003591AC  mov r1, #0xd         ; x  = 13      (0x003F846C)
#       0x003591A0  add r3, r4, #1       ; arg 4 = 1-based row number
#       0x003591F4  add r8, r8, #0x30    ; pitch = 48   (0x003F84B0)
#       0x0035920C  cmp sl, #3           ; 3 rows per page (0x003F84CC)
#
# and the ctor re-run gives the row's four children relative to (x, y):
#
#       PegWindow [ 0, 0,  9,42]   the left severity stripe
#       PegPrompt [14, 3,338,20]   line 1, white, left      -- the description
#       PegPrompt [342,4,369,21]   the row number, right
#       PegPrompt [14,23,369,40]   line 2, GREY, left       -- the timestamp
#
# Which string goes on which line is read off the two builders the loop calls:
# 0x00359A9C runs the trouble through the description formatter 0x00394B08 and
# is passed as stack arg 1 (line 1); the date/time string built at 0x003590C8
# is stack arg 2 (line 2).
EVENT_ROW_X = 13
EVENT_ROW_Y0 = 55
EVENT_ROW_PITCH = 48
EVENT_ROWS_PER_PAGE = 3
EVENT_LINE1 = (14, 3, 338, 20)
EVENT_LINE2 = (14, 23, 369, 40)
EVENT_NUMBER = (342, 4, 369, 21)
EVENT_STRIPE = (0, 0, 9, 42)
EVENT_LINE2_COLOR = GREY

#: The row plate the panel draws behind every event row, and the gold tab down
#: its left edge.  Without these the rows were being written straight onto the
#: page background: white-on-pale-blue instead of white-on-navy, which is what
#: made AlertsScreen 9 score 40% wrong pixels while its text was correct.
#:
#: Measured off a JTAG framebuffer grab of the real screen 9 rather than
#: guessed -- stripe x 13..22, plate x 24..385, row band y 56..97:
#:   stripe (214,190,0)   plate (24,65,99)   page bg (99,170,214)
EVENT_PLATE = (0, 0, 372, 42)
EVENT_PLATE_COLOR = (24, 65, 99, 255)
EVENT_STRIPE_COLOR = (214, 190, 0, 255)
#: The row number sits in a thin black box, not bare on the plate.
EVENT_NUMBER_BOX_COLOR = (0, 0, 0, 255)

# --------------------------------------------------------------------------
# SensorsTestScreen 81 -- the walk-test rows (`ZoneTestControl`, ctor
# 0x0041C5C0).  Its refresh at 0x003ACF7C reuses the EVENT grid exactly:
#
#       0x003ACFA0  mov r0, #0x37        ; y0 = 55
#       0x003ACFE0  mov r1, #0xd         ; x  = 13
#       0x003ACFC8  add r3, r6, #1       ; arg 4 = 1-based ROW number, not the
#                                        ;         zone number
#       0x003AD048  add r0, r1, #0x30    ; pitch = 48
#       0x003AD060  cmp sl, #3           ; 3 rows per page
#
# so ZONETEST_PLATE / _STRIPE are EVENT_PLATE / EVENT_STRIPE unchanged, and the
# three rows land on y 55 / 103 / 151 -- which is where the real capture inks
# them.  The row's own children come from re-running the ctor at (13, 55):
#
#       PegWindow [ 13,55, 22,97]   the left tab
#       PegPrompt [ 29,58,317,75]   line 1  -- the sensor name
#       PegPrompt [355,59,382,76]   the row number, right
#       PegPrompt [ 29,78,193,95]   line 2  -- the trigger state
#       PegIcon   [319,60,354,95]   \  the two RSSI glyphs, drawn only once a
#       PegIcon   [321,62,356,97]   /  sensor has answered; absent in capture
#
# Unlike the event rows these three prompts are FRAMED: a 1 px black outline on
# the prompt rect with a very slightly lighter fill inside it.  Every colour
# below is sampled out of `081_SensorsTestScreen_real.png`, not guessed:
#   tab (33,85,115)   plate (24,65,99)   prompt fill (24,69,99)
#   line 1 white      line 2 (198,195,198) = GREY   outline black
ZONETEST_ROW_X = 13
ZONETEST_ROW_Y0 = 55
ZONETEST_ROW_PITCH = 48
ZONETEST_ROWS_PER_PAGE = 3
ZONETEST_PLATE = EVENT_PLATE
ZONETEST_STRIPE = EVENT_STRIPE
ZONETEST_STRIPE_COLOR = (33, 85, 115, 255)
ZONETEST_FIELD_COLOR = (24, 69, 99, 255)
ZONETEST_LINE1 = (16, 3, 304, 20)
ZONETEST_LINE2 = (16, 23, 180, 40)
ZONETEST_NUMBER = (342, 4, 369, 21)

#: `sensor has not been triggered` -- pushed by the refresh at 0x003AD020 for
#: any row whose trigger word is still zero; `sensor was triggered` is the other
#: half of the pair.  No console feed reports per-sensor trigger state, so a
#: rendered walk test is always at its start (all rows untriggered).
#:
#: The string ID RENUMBERS between builds -- it is 1382 on the stock GC2 but
#: 1451 on the GC2E-derived build, where 1382 is a wholly different string
#: ('remove devices').  Rendering GC2E 83 with the baked-in 1382 therefore drew
#: 'remove devices' on every row.  So the id is resolved BY CONTENT per image
#: (like USER_STRING_ID), keyed off the stable en-US text below, verified
#: against build/gc2e/heap_sensorstest83.bin (all three rows read the
#: untriggered text 'sensor has not been triggered').
ZONETEST_STATUS_TEXT = {
    "untriggered": "sensor has not been triggered",
    "triggered": "sensor was triggered",
}
ZONETEST_STATUS_ID = {}                        # resolved {key: string id}

#: The panel's speech vocabulary, which is what a zone is NAMED with.
#:
#: `zone_info 1` prints a 15-hex-digit `VoiceDesc` per zone; it is five packed
#: 12-bit indices into a table of words held in the image as 32-byte records:
#:
#:      +0  u32   0x00011000 | index      +16  char[16]  the word, NUL-padded
#:      +4  u32   audio pointer
#:      +8  u32   audio length
#:      +12 u32   checksum
#:
#: 328 records, indices 0x002..0x149 contiguous, at 0x8250 in this image -- but
#: located by structure rather than by that address, so a rebuilt image still
#: resolves.  Decoding zone 01's `06203A0...` gives 0x062 `front` + 0x03A `door`
#: = "front door", which is exactly what `081_SensorsTestScreen_real.png` row 1
#: reads, and what `058_InstallerKeypadScreen_real.png` shows as `(01) front
#: door`.  `_` in a vocabulary word is a spoken-phrase joiner (`glass_break`,
#: `motion_detector`) and displays as a space.
VOICE_REC_SIZE = 32
VOICE_ID_BASE = 0x00011000
VOICE_DESC_WORDS = 5
VOICE_DESC_BITS = 12

#: `zone_info 1`, captured once by hand and kept on disk: zone names are static
#: configuration, so paying for a 75-row console dump on every connect would be
#: pure cost.  Missing file -> no rows, never an exception.
ZONE_INFO_PATH = os.path.join(_ROOT, "build", "zone_info_1.txt")
#: the decoded table is mirrored here so the vocabulary decode is inspectable
#: without re-deriving it from the console dump
ZONE_NAMES_PATH = os.path.join(_ROOT, "build", "zone_names.json")
#: `^nn  <type>  P Fl VoiceDesc RFid En In CZ Ch Em Op Tx Eq`
_RE_ZONE_INFO = re.compile(
    r"^\s*(\d{2})\s+(.+?)\s\s+(\d+)\s+([0-9A-F]{4})\s+([0-9A-F]{15,16})\s+"
    r"([0-9A-F]{8})\s+(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d+)\s*$")

# --------------------------------------------------------------------------
# UsersScreen 100 -- the user slots (`UserControl`).
#
# The design-time tree has TEN widgets and not one of them is a row: back
# (id 1), the two pagers (ids 2 and 3), and an empty TitleControl.  The three
# slots are built entirely at run time, which is why the screen rendered as a
# bare blue panel with nothing to click -- there was nothing in the image to
# draw.
#
# Everything below is read off `build/heap100.bin`, a JTAG dump of
# 0x01600000+0x100000 taken with the panel halted on screen 100 and verified
# against `manager+08` before the dump (see MANUAL_JTAG_BACKUP_RESTORE.md for
# why the halt matters).  The live tree was:
#
#   UsersScreen 100                      obj 0x01695818  vtable 0x01622E14
#     PegBitmapButton [13,218,133,263]   id 1   back
#     PegBitmapButton [398, 55,465, 97]  id 2   pager up
#     PegBitmapButton [398,153,465,195]  id 3   pager down
#     UserControl     [13, 55,386, 97]   id 0   <- slot 1
#     UserControl     [13,103,386,145]   id 0   <- slot 2
#     UserControl     [13,151,386,193]   id 0   <- slot 3
#     TitleControl    [0,0,479,44]
#       PegPrompt [12, 4,435,23]  'User Management'
#       PegPrompt [12,24,435,43]  '1 of 64 in use'
#
# so the grid is the EVENT grid unchanged -- x 13, y0 55, pitch 48, three to a
# page -- and the y bands 55..97 / 103..145 / 151..193 are where
# `build/s100.bin` inks them.  EVENT_ROW_* is reused rather than duplicated.
#
# Each row is `UserControl -> PegBitmapButton (the whole row) -> fields`, so
# the text sits THREE levels below the screen object.  Field offsets are
# relative to the row origin and were identical on all three rows:
#
#     PegIcon    [ 10, 3, 41,37]   person
#     PegIcon    [ 13, 3, 42,37]   person, second layer
#     PegIcon    [ 46, 6, 75,34]   badge
#     PegIcon    [286, 9,312,32]   key
#     PegTextBox [ 81, 0,282,42]   the label  'master user' / 'add user 2'
#     PegTextBox [318, 0,366,42]   the code   '1111' / '' when unused
#
# The four icons are NOT drawn: their bitmap ids live in the PegIcon objects
# and were not decoded, and inventing artwork would be worse than leaving the
# plate bare.  Label and code are the content; the icons are decoration.
#: the grid IS the event grid -- aliased, not re-measured, so the two cannot
#: drift apart
USER_ROW_X = EVENT_ROW_X
USER_ROW_Y0 = EVENT_ROW_Y0
USER_ROW_PITCH = EVENT_ROW_PITCH
USER_ROWS_PER_PAGE = EVENT_ROWS_PER_PAGE
USER_ROW_W = 373
USER_ROW_H = 42
USER_LABEL = (81, 0, 282, 42)
USER_CODE = (318, 0, 366, 42)

#: The row plate is a glossy button bitmap, not a flat fill: a light band
#: across the top third, a dark body, and a bright lip at the bottom edge.
#: Sampled straight out of `build/s100.bin` at x=350 down row 3 -- a column
#: that is bare artwork in every row (past the label box, clear of the key
#: icon, and rows 2 and 3 have no code text).  Rows 2 and 3 are byte-identical
#: there, and row 1 differs only in the 12 scanlines where '1111' is drawn,
#: which is the check that this column is plate and not glyph.
USER_PLATE_COLUMN = (
    (24, 56, 82), (32, 80, 115), (32, 80, 123), (41, 89, 123),
    (24, 64, 90), (24, 56, 82), (24, 56, 82), (24, 56, 82),
    (16, 56, 82), (16, 56, 82), (16, 56, 74), (24, 56, 82),
    (16, 48, 74), (24, 48, 74), (16, 56, 74), (16, 48, 74),
    (16, 48, 74), (16, 48, 74), (16, 48, 57), (0, 24, 49),
    (0, 32, 49), (0, 24, 49), (0, 32, 41), (0, 32, 41),
    (8, 24, 49), (0, 24, 41), (8, 32, 49), (0, 32, 49),
    (0, 32, 41), (8, 32, 49), (0, 32, 49), (8, 32, 49),
    (8, 32, 49), (8, 40, 57), (8, 40, 65), (16, 40, 65),
    (16, 48, 65), (16, 48, 65), (16, 48, 82), (41, 97, 131),
    (41, 89, 131), (49, 97, 131), (24, 56, 90),
)

#: The two title prompts the constructor leaves EMPTY, filled at run time, plus
#: the three slot labels.  Composed here from the `users` census rather than
#: read back over the wire, which costs no console traffic at all.
#:
#: These are resolved from the string table BY CONTENT, not by a fixed id: the
#: numeric string ids are renumbered between the GC2 and GC2E-derived builds --
#: 1598 is `%d of %d in use` on GC2 but `Loss of Smoke Supervision` on the GC2E
#: image, 1599/1171/1618 are likewise different -- and formatting the wrong
#: string as a count raised a TypeError that compose() silently swallowed,
#: dropping the WHOLE live layer (rows, title, status strip).
#: `resolve_firmware_facts` fills USER_STRING_ID with each key's id for the
#: loaded image; the en-US text below is both the search key and the fallback
#: for a build (or locale) whose table lacks the string.
USER_STRING_TEXT = {
    "line1": "User Management",
    "count": "%d of %d in use",
    "master": "master user",
    "add": "add user",
    "user": "user",
}
#: key -> resolved string id for the loaded image, filled per image by
#: resolve_firmware_facts().  A key the image's table does not contain is
#: omitted and the literal in USER_STRING_TEXT is used instead.
USER_STRING_ID = {}
#: `users` prints one line per slot: ` 1  1111` or `12  NOT USED`, 64 of them.
#:
#: This pattern is ONLY ever applied to the reply of a `users` command we
#: issued ourselves (see `_parse_users_reply`), NEVER to the general console
#: line stream.  It was originally wired into `_parse_live` and that was a real
#: bug: `<small number> <four digits>` describes output from several other
#: commands, so ` 1  0000` and `10  0100` from an unrelated query matched too.
#: Every false match both corrupted the census AND set the dirty flag, so
#: ordinary console traffic caused a re-render storm and the whole UI stopped
#: updating cleanly.  Narrowing the regex would not have fixed it -- the shape
#: is genuinely ambiguous, so the fix is to scope it to a known reply.
_RE_USER_ROW = re.compile(r"^\s*([1-9]|[1-5]\d|6[0-4])\s+(NOT USED|\d{4})\s*$")

#: `zwave_node_table 1` prints one BLOCK per node, starting with a
#: `Node  0xNN  (...)` header, then indented detail lines.  These patterns are
#: applied ONLY to the reply of a `zwave_node_table 1` command we issued (see
#: `_parse_zwave_reply`), never to the shared line stream.
_RE_ZW_NODE = re.compile(r"^\s*Node\s+0x([0-9A-Fa-f]{1,2})\b")
#: the device-class line `<basic>  <generic>  <specific>  (Type | SpecificType)`
_RE_ZW_CLASS = re.compile(r"\(([^|)]+?)\s*\|\s*([^)]+?)\)\s*$")
_RE_ZW_MFR = re.compile(r"^\s*Mfr\s+0x([0-9A-Fa-f]+)\s+ProdType\s+0x([0-9A-Fa-f]+)"
                        r"\s+ProdID\s+0x([0-9A-Fa-f]+)")
#: markers that mean the panel never finished this node's inclusion -- any one
#: of them makes the row an inclusion failure (amber), exactly the condition the
#: firmware records in `[node_record+0x174]` bit 0 and shows with the amber
#: `button_up_wides` face.  Read live from `zwave_node_table 1`, cross-checked
#: against `zwave_node_list` (an incomplete node shows empty `()  ()` name/loc
#: fields and no manufacturer).
_ZW_FAIL_MARKERS = ("Node Info Is Not Complete", "Version Info not available",
                    "SECURITY_KEYS are missing")
#: Z-Wave manufacturer id -> display name, for the line-2 manufacturer field of
#: a COMPLETE device.  An id not listed falls back to `Mfr 0xNNNN`; an
#: INCOMPLETE device shows `unknown manufacturer` regardless (the panel never
#: received its manufacturer-specific report).  0x014F is Linear/Nortek, the
#: panel's own controller node on this unit.
_ZW_MFR_NAMES = {0x014F: "Linear"}

#: Screens whose body is a run-time row list.  `source` names the live feed;
#: `layout` picks the row grid decoded above.  A screen whose source has no
#: live value on this unit draws NO rows -- an empty list is a real state, and
#: inventing rows for it would be worse than leaving it empty.  The screens
#: listed with source None are the ones whose row class was found in the image
#: (`GdcAlertControl`, `MsgControl`, `StatusBypassControl`,
#: `SystemHistoryControl`) but for which this unit exposes no console feed;
#: they are declared so the audit can report them rather than miss them.
LIVE_LISTS_BY_NAME = {
    "StatusScreen": {"source": "status", "layout": "status"},
    "AlertsScreen": {"source": "alerts", "layout": "event"},
    "AlarmsScreen": {"source": "alarms", "layout": "event"},
    "MsgsScreen": {"source": "messages", "layout": None},  # MsgControl 0x003BB920
    "StatusBypassScreen": {"source": "bypass", "layout": None},
    # EventControl too (0x0042F144).  No console command dumps the flash-backed
    # `core_history_*` store, so the rows come out of the panel's live PEG tree
    # instead -- see LIVE_ROWS.  `source` stays None because there is no query;
    # `_list_rows` routes 88 through LIVE_ROWS before it looks at `source`.
    "SystemHistoryScreen": {"source": None, "layout": "event"},
    "GdcAlertsScreen": {"source": None, "layout": None},  # GdcAlertControl 0x003D0A98
    # SensorsTestScreen's walk-test list.  Same grid as the event rows but a
    # different row class; see the ZONETEST_* notes.  The source is the saved
    # `zone_info 1` dump rather than a live query -- zone configuration does not
    # change between sessions, so it is read from disk once.
    "SensorsTestScreen": {"source": "sensors", "layout": "zonetest"},
    # ScenesScreen's three `run` slots are design-time widgets, so there is no
    # row layout to paint -- LIVE_COUNTS hides the unused ones.  Declared here
    # purely so the pager rules see it as a list: with no scenes the panel
    # draws neither arrow, which is what `078_ScenesScreen_real.png` shows.
    # `per_page` because the row count IS known here even though no row
    # layout is painted: the refresh bounds its loop with `cmplt sl, #3`
    # (0x00436998) and gates the down arrow on `offset < total - 3`
    # (0x00436A18).
    "ScenesScreen": {"source": "scenes", "layout": None, "per_page": 3},
    # ZWaveUserDevicesScreen -- the "switches & controls" list, i.e. the screen
    # an operator actually uses to reach a light or a lock.  A scrollable device
    # list with no console feed for its row count, declared so the up-pager rule
    # reaches it.  Its real capture draws the DOWN arrow and leaves the up one
    # out, which is that rule exactly -- measured on the button rect, which
    # reads as bare page background (107,170,206) where the down button reads
    # (82,158,198).
    #
    # `layout` stays None because its rows are NOT painted here: they are
    # run-time `ZWaveDeviceButton` objects spliced in by `_append_row_controls`
    # from the panel's own PEG tree (LIVE_ROW_CONTROLS).  `source` stays None
    # because no console command dumps this list -- it is the panel's FILTERED
    # user-device view, not the raw node table.
    "ZWaveUserDevicesScreen": {"source": None, "layout": None},
    # ZWaveUserDevicesChildrenScreen -- the same list one level down, for a
    # multi-channel device's endpoints.  GC2E-derived builds only (it has no
    # entry on V1.19.3.1, which is why `ZWaveDeviceButton` has one call site
    # there and two here).  Declared for the same two reasons as its parent;
    # no capture of it exists yet, so only pager rule 1 applies.
    "ZWaveUserDevicesChildrenScreen": {"source": None, "layout": None},
    # UsersScreen.  The rows are run-time `UserControl` objects (see the
    # USER_ROW_* notes), but unlike SystemHistoryScreen 88 they do NOT need a
    # PEG walk to read: `users` dumps all 64 slots in one command, which is
    # both cheaper than a per-visit tree walk and complete, so the pager count
    # is real rather than capped at the three on screen.
    "UsersScreen": {"source": "users", "layout": "user", "per_page": 3},
    # ChimeScreen's per-zone rows are run-time `ChimeControl` objects drawn by
    # `_append_row_controls`, so there is no `layout` painter here -- the entry
    # exists so the pager rules see the screen as a list.  That alone is a real
    # correction: `021_ChimeScreen_real.png` draws the DOWN arrow and no UP
    # arrow, and fwres drew both.  `source` stays None because no console
    # command dumps the chime collection; `_list_rows` routes it through
    # LIVE_ROW_CONTROLS before it looks at `source`.
    #
    # `per_page` is MEANINGFUL here now: since the screen reads its collection
    # (LIVE_COLLECTIONS) the true total is known, so `_pager_hide` can drop the
    # DOWN arrow when the whole list fits instead of only ever applying rule 1.
    # It is the same 3 the refresh routine's `cmp r5,#3` bounds the loop with.
    "ChimeScreen": {"source": None, "layout": None, "per_page": 3},
    # ZWaveDevicesScreen's rows are run-time `ZWaveDeviceButton` objects drawn
    # by `_append_row_controls` from the `zwave_node_table 1` census (see the
    # LIVE_ROW_CONTROLS note), so there is no `layout` painter here.  The entry
    # exists so the pager rules see it as a list AND -- because the console
    # source gives the true device total and the live scroll offset is read from
    # the screen object (+0xb8) -- so `_pager_hide` can reproduce the firmware's
    # own tests (UP iff offset>0, DOWN iff offset < total-3): `s117_devices_real`
    # page one (offset 0, 4 devices) draws the DOWN arrow only, and a scrolled
    # page draws UP.  `source` is `zwave_devices` so `_list_rows`/`_pager_hide`
    # know the count without a PEG walk.
    "ZWaveDevicesScreen": {"source": "zwave_devices", "layout": "zwavedevice",
                           "per_page": 3, "control": "ZWaveDeviceButton",
                           "x": 13, "y0": 55, "pitch": 48,
                           "plate_ok": 8304, "plate_fail": 8402},
}
LIVE_LISTS = {}

#: Screens whose scrollable-looking window is NOT a list: a fixed set of
#: labelled fields, all of which fit, so the up/down pager the design-time tree
#: builds is never shown.  `049_RadioModemInfoScreen_real.png` is the evidence:
#: eight radio fields drawn, both arrows absent.
FIXED_FIELD_SCREENS_BY_NAME = frozenset({"RadioModemInfoScreen"})
FIXED_FIELD_SCREENS = frozenset()
#: Screens whose button set is chosen at RUN TIME per context, by the firmware
#: flipping each widget's PEG visibility flag (object+0x44 bit 0x1) rather than
#: adding/removing it -- so the design tree carries EVERY button and the render
#: must read the live flags to know which are actually shown.
#:
#: InstallerKeypadScreen (58/60) is the case: it reuses one keypad+function-key
#: layout for dozens of installer questions and shows a different subset each
#: time.  A sensor-entry question (Q1) shows skip + sum; a config-enum question
#: (Q44 'Select lock installer programming') hides both -- decoded from
#: build/gc2e/heap_installerkeypad60.bin (Q1) and heap_keypad_q44.bin (Q44),
#: where skip(32)/sum(27) read bit0x1 SET on Q1 and CLEAR on Q44.  Live widgets
#: are matched to design ones by (rect, button label) -- the labels ('skip',
#: 'sum', 'next', 'end', ...) disambiguate the many buttons that share a rect;
#: icon-only buttons (the UP/DOWN/LEFT/RIGHT arrows) have unique rects.  See
#: `_live_vis_walk`.
#: AddRemoveDevicesScreen is the second case, and it is the one an operator
#: notices.  The design tree carries the whole "Specify Type of Device to Add"
#: panel (Standard / Protected AT / Unprotected AT), both pagers, the counter
#: and "Remove Failed Devices" -- but while Z-Wave inclusion is running the
#: panel HIDES all of them and shows only `back`, repainting its title band to
#: "Add Z-Wave Devices" / "Discovering devices ...".  Rendering the design tree
#: then looks like a completely different screen, which is exactly how it was
#: reported.  Confirmed against a JTAG framebuffer captured mid-discovery
#: (build/gc2e/s006_adddev_real.png) with the manager reading screen 6.
LIVE_VIS_BY_NAME = frozenset({"InstallerKeypadScreen", "AddRemoveDevicesScreen"})
LIVE_VIS_SCREENS = frozenset()
#: the two text colours the AttributeControl constructor installs on its label
#: and value prompts (PCI_NTEXT): index 91 is the light-blue (139,198,230) the
#: labels ink in, 87 is white for the values.  Resolved through the image's own
#: palette by `_color_rgba`, so they can never drift from a real capture.
FIXED_FIELD_LABEL_COLOR = 91
FIXED_FIELD_VALUE_COLOR = 87

#: Screens whose stacked ALTERNATIVE-PANEL group has a "none of them" default.
#:
#: `_panel_group_hide` normally keeps the first-constructed member, on the rule
#: that it is the state the screen powers up in.  CodeScreen 24 is the case that
#: rule cannot express: its left half is a CONTEXT pane -- an alerts summary, a
#: request-a-service-call panel, or an entry-delay timer -- chosen by whatever
#: navigated to it, and arriving from the toolbox selects none of them.
#: `024_CodeScreen_real.png` shows that left half as bare background gradient
#: (99,166,206)-(107,170,206) with the keypad alone on the right, while the
#: design-time tree made us draw the `Alerts` plate over it.
#:
#: Hiding the whole group costs no navigation: the only button any member owns
#: is `request a service call`, which lives in a member the group already hid.
PANEL_GROUP_NONE_BY_NAME = frozenset({"CodeScreen"})
PANEL_GROUP_NONE = frozenset()


# ===========================================================================
# NAME -> ID TABLE RESOLUTION -- one codebase, any firmware build.
#
# Numeric screen ids are RENUMBERED between firmware builds: on the stock GC2
# image (122 screens) id 79 is SecurityScreen and 100 is UsersScreen; on the
# GC2E-derived image (131 screens) 79 is SceneScreen and 100 is
# ToolboxScreen2.  Screen CLASS NAMES are stable across both.  Every
# firmware-dependent table above is therefore AUTHORED by class name
# (*_BY_NAME) and resolved into the numeric dicts the hot paths use, ONCE,
# when an image is loaded -- ScreenController.__init__ calls
# resolve_screen_tables() with the by_id mapping of whatever BIN it was given.
#
# A class name the loaded image does not contain simply DROPS OUT of the
# numeric view: that build does not have the screen, so there is nothing the
# entry could apply to.  That rule is correct for these render/live-data
# tables ONLY -- the arm/crash SAFETY denylists in fwres.mcpsvc fail CLOSED
# instead (see mcpsvc.resolve_safety).
#
# The numeric tables are module globals, so the resolution is process-wide:
# two ScreenControllers with different images in one process would fight over
# them.  That was already true of the old hard-coded tables and no supported
# entry point creates two controllers on two images.
# ===========================================================================

#: {screen class name: screen id} for the loaded image, e.g.
#: SCREEN_ID_OF.get("SecurityScreen").  Filled by resolve_screen_tables().
SCREEN_ID_OF = {}
#: tag (firmware path) of the image the tables are currently resolved for
TABLES_RESOLVED_FOR = None


def resolve_screen_tables(name_to_id, tag=None):
    """Rebuild every numeric screen-id-keyed table from its *_BY_NAME source.

    ``name_to_id`` is {screen class name: screen id} for the loaded image.
    Idempotent and repeatable: each call rebuilds purely from the authored
    name-keyed tables, never from a previous resolution, so re-resolving for
    the same image is a no-op and re-resolving for a different image replaces
    every entry.  Returns a report dict with any dropped (unresolvable) names
    per table -- dropping is the CORRECT behaviour here; only the safety
    tables in mcpsvc treat an unresolvable name as an error.
    """
    global TABLES_RESOLVED_FOR, LIVE_TREE_ANY, LIVE_PROBE_SCREENS
    global LIVE_DEVICES
    global FIXED_FIELD_SCREENS, PANEL_GROUP_NONE, LIVE_VIS_SCREENS
    dropped = {}

    def _keyed(dst, src, label):
        dst.clear()
        for name, val in src.items():
            sid = name_to_id.get(name)
            if sid is None:
                dropped.setdefault(label, []).append(name)
            else:
                dst[sid] = val

    def _pair_keyed(dst, src, label):
        dst.clear()
        for (name, ix), val in src.items():
            sid = name_to_id.get(name)
            if sid is None:
                dropped.setdefault(label, []).append(name)
            else:
                dst[(sid, ix)] = val

    def _nameset(src, label):
        out = set()
        for name in src:
            sid = name_to_id.get(name)
            if sid is None:
                dropped.setdefault(label, []).append(name)
            else:
                out.add(sid)
        return frozenset(out)

    SCREEN_ID_OF.clear()
    SCREEN_ID_OF.update(name_to_id)

    _keyed(FEATURE_GATES, FEATURE_GATES_BY_NAME, "FEATURE_GATES")
    _keyed(RUNTIME_HIDES, RUNTIME_HIDES_BY_NAME, "RUNTIME_HIDES")
    _keyed(DISPLAY_SELECT, DISPLAY_SELECT_BY_NAME, "DISPLAY_SELECT")
    _keyed(PROC_TITLE, PROC_TITLE_BY_NAME, "PROC_TITLE")
    _keyed(PLACEHOLDERS, PLACEHOLDERS_BY_NAME, "PLACEHOLDERS")
    _pair_keyed(ICON_SWAP, ICON_SWAP_BY_NAME, "ICON_SWAP")
    _keyed(CONTROL_BINDS, CONTROL_BINDS_BY_NAME, "CONTROL_BINDS")
    _keyed(TITLE_LINE2, TITLE_LINE2_BY_NAME, "TITLE_LINE2")
    _keyed(LIVE_TEXT, LIVE_TEXT_BY_NAME, "LIVE_TEXT")
    # LIVE_COUNTS carries its own screen class name so `_live_count_walk` can
    # find the per-image addresses `_derive_count_facts` keyed by name -- the
    # same shape LIVE_COLLECTIONS uses below.
    LIVE_COUNTS.clear()
    for name, val in LIVE_COUNTS_BY_NAME.items():
        sid = name_to_id.get(name)
        if sid is None:
            dropped.setdefault("LIVE_COUNTS", []).append(name)
        else:
            LIVE_COUNTS[sid] = dict(val, screen=name)
    _keyed(LIVE_ROWS, LIVE_ROWS_BY_NAME, "LIVE_ROWS")
    _keyed(LIVE_ROW_CONTROLS, LIVE_ROW_CONTROLS_BY_NAME, "LIVE_ROW_CONTROLS")
    # the collection route carries its own screen class name so the walk can
    # find the per-image addresses `_derive_collection_facts` keyed by name
    LIVE_COLLECTIONS.clear()
    for name, val in LIVE_COLLECTIONS_BY_NAME.items():
        sid = name_to_id.get(name)
        if sid is None:
            dropped.setdefault("LIVE_COLLECTIONS", []).append(name)
        else:
            LIVE_COLLECTIONS[sid] = dict(val, screen=name)
    LIVE_PROMPT.clear()
    for name, val in LIVE_PROMPT_BY_NAME.items():
        sid = name_to_id.get(name)
        if sid is None:
            dropped.setdefault("LIVE_PROMPT", []).append(name)
        else:
            LIVE_PROMPT[sid] = dict(val, screen=name)
    _keyed(LIVE_TREE_TEXT, LIVE_TREE_TEXT_BY_NAME, "LIVE_TREE_TEXT")
    _keyed(LIVE_VALUES, LIVE_VALUES_BY_NAME, "LIVE_VALUES")
    _keyed(LIVE_SLOTS, LIVE_SLOTS_BY_NAME, "LIVE_SLOTS")
    _pair_keyed(TOGGLE_FIXED, TOGGLE_FIXED_BY_NAME, "TOGGLE_FIXED")
    _pair_keyed(TOGGLE_BINDS, TOGGLE_BINDS_BY_NAME, "TOGGLE_BINDS")
    _pair_keyed(HISTORY_FILTER_BINDS, HISTORY_FILTER_BITS_BY_NAME,
                "HISTORY_FILTER_BINDS")
    _keyed(LIVE_LISTS, LIVE_LISTS_BY_NAME, "LIVE_LISTS")
    LIVE_DEVICES = frozenset(i for n, i in name_to_id.items()
                             if n in DS.SCREENS)
    LIVE_TREE_ANY = (_nameset(LIVE_TREE_ANY_BY_NAME, "LIVE_TREE_ANY")
                     | LIVE_DEVICES)
    FIXED_FIELD_SCREENS = _nameset(FIXED_FIELD_SCREENS_BY_NAME,
                                   "FIXED_FIELD_SCREENS")
    LIVE_VIS_SCREENS = _nameset(LIVE_VIS_BY_NAME, "LIVE_VIS_SCREENS")
    PANEL_GROUP_NONE = _nameset(PANEL_GROUP_NONE_BY_NAME, "PANEL_GROUP_NONE")
    LIVE_PROBE_SCREENS = (frozenset(LIVE_VALUES) | frozenset(LIVE_SLOTS)
                          | frozenset(LIVE_TEXT) | frozenset(LIVE_COUNTS)
                          | frozenset(LIVE_ROWS) | frozenset(LIVE_TREE_TEXT)
                          | frozenset(LIVE_ROW_CONTROLS)
                          | frozenset(LIVE_COLLECTIONS)
                          | frozenset(LIVE_PROMPT) | LIVE_TREE_ANY)
    TABLES_RESOLVED_FOR = tag
    return {"tag": tag, "screens": len(name_to_id), "dropped": dropped}


# ===========================================================================
# PER-IMAGE FIRMWARE FACTS -- absolute addresses that CANNOT be keyed by name.
#
# The name-keyed tables above cover everything that is per-SCREEN.  Two SDRAM
# addresses are per-IMAGE and were found by disassembly: the live screen-id
# variable and the PEG navigation manager.  Both moved between the GC2 and
# the GC2E-derived builds and both are live-verified on each (see
# GC2E_FIRMWARE_FACTS.md).  They are resolved here at image load, first by
# the image's sha1, then by a (screen count, SecurityScreen id) fingerprint
# so that repacked variants of a known build (e.g. *_WITH_PANELDATA) still
# match.  An image matching NEITHER gets None for both: the live SDRAM reads
# and PEG walks are then disabled rather than pointed at another build's
# memory -- reading a wrong address is how a stale denylist lies about which
# screen is on the glass.
#
# Manager field layout (+00/+04/+08/+0C), SCREEN_OBJ_ID 0x48,
# WIDGET_VTABLE_OFF 0x50, WIDGET_TEXT_OFF 0x58 and the PEG child-list offsets
# 0x2C/0x30/0x34/0x38 are PEG ABI and verified unchanged across both builds,
# so they stay shared module constants.  Note the GC2E build logs
# `SetScreen:  escreenid  N  duration  N` where GC2 said `timeout` --
# _RE_SETSCREEN matches only the `escreenid  N` part and covers both.
# ===========================================================================
FIRMWARE_FACTS = (
    {"name": "GC2 V1.19.3.1",
     "sha1": {"8683e33eed382739fa1aa3cc409b2cf3b7afa6fd"},
     "fingerprint": (122, 79),          # (screen count, SecurityScreen id)
     "screen_id_addr": 0x0103CDDC,
     "screen_obj_ptr": 0x01641668},
    {"name": "GC2E-derived (GC2_FROM_GC2E_OTWFIX)",
     "sha1": {"671ea6cee9552dee805de2feff9555e41db68c8e"},
     "fingerprint": (131, 81),
     "screen_id_addr": 0x01046CC0,      # anchored to the `escreenid %d
     "screen_obj_ptr": 0x01670A34},     # duration %d` literal; live-verified
)

#: which FIRMWARE_FACTS entry (its "name") the loaded image matched, or None
FIRMWARE_FACTS_MATCHED = None


def _startup_queries():
    """The connect-time query list for the CURRENT image.  SCREEN_ID_QUERY is
    per-image and may be None (unrecognised image), in which case the live
    screen-id read is simply not queued."""
    return tuple(q for q in
                 ("cal_values", "rtc", SCREEN_ID_QUERY, "trouble_memory",
                  "panel_features", "weather_info", "alarm_memory",
                  "user_messages", "zones", "alarm_eeprom_info",
                  "panel_status", "events 1") if q) + tuple(
        # config_info, for the stateful toggle buttons.  Read-only, and the
        # same `memory_dump` form the live screen id already uses.
        "memory_dump %08X %X" % (CONFIG_INFO_ADDR + off, ln)
        for off, ln in CONFIG_READS)
    # NOTE: the history-filter enable mask is deliberately NOT read here.  Its
    # singleton is constructed LAZILY -- it does not exist until the panel has
    # visited SystemHistoryFilterScreen -- so a connect-time read (issued while
    # the panel sits on SecurityScreen) finds the constructed-flag clear and
    # resolves UNKNOWN.  It is fetched on arrival at the filter screen instead;
    # see `_ensure_filter_mask` / `_parse_filter_reply`.


def _arm_rot_imm(w):
    """The 32-bit value of an ARM data-processing rotated 12-bit immediate.

    Written out rather than read off a disassembler's `#96, #26` notation,
    which has already cost this project two invalid runs (see the digitizer
    section of HANDOFF.md)."""
    v, r = w & 0xFF, (w >> 8) & 0xF
    if not r:
        return v
    return ((v >> (2 * r)) | (v << (32 - 2 * r))) & 0xFFFFFFFF


def _pc_literal(d, at):
    """The address a ``ldr rX,[pc,#imm]`` at `at` reads, or None."""
    if at + 4 > len(d):
        return None
    w = struct.unpack("<I", d[at:at + 4])[0]
    if (w & 0x0F7F0000) != 0x051F0000:         # LDR, Rn = pc, immediate
        return None
    imm = w & 0xFFF
    return at + 8 + (imm if (w >> 23) & 1 else -imm)


def _derive_collection_facts(img):
    """{screen class name: {"guard", "collection", "scroll"}} read out of the
    image's own code, for every LIVE_COLLECTIONS_BY_NAME entry.

    Nothing here is a stored address.  The anchor is the ONE `bl` in the whole
    image that targets the row control's constructor; that identifies the
    screen's refresh routine, and the routine's own first two calls identify
    the singleton and the collection inside it:

        bl <getter>    ldr ip,[pc,#imm] / ldr r0,[ip] / addne r0,ip,#4
                       -- `imm` resolves to the CONSTRUCTED-FLAG word; the
                          object begins at flag + 4
        bl <accessor>  add r0,r0,#imm      -- the collection's offset in it
        ldr rX,[pc,#imm] / ldr r4,[rX]     -- the scroll offset variable, the
                          first pc-relative literal in the routine that is an
                          SDRAM address (the routine loads the same literal
                          twice, once for the rows and once for the pagers)

    So a build that moved the singleton, the collection offset or the scroll
    variable is followed automatically, and a build whose refresh routine does
    not have this shape yields no entry at all -- which disables the read
    rather than pointing it at the wrong memory."""
    out = {}
    try:
        fw = S.analyze(img)
        d, lo, hi = fw.data, fw.code_lo, fw.code_hi
    except Exception:
        return out
    for name, spec in LIVE_COLLECTIONS_BY_NAME.items():
        try:
            cls = fw.classes.get(spec["control"])
            ctor = (getattr(cls, "ctors", None) or [None])[0] if cls else None
            if not ctor:
                continue
            # 1. the single call site of that constructor -> the refresh routine
            fn = None
            a = lo
            while a + 4 <= hi and a + 4 <= len(d):
                w = struct.unpack("<I", d[a:a + 4])[0]
                if (w & 0x0F000000) == 0x0B000000:
                    off = w & 0xFFFFFF
                    if off & 0x800000:
                        off -= 0x1000000
                    if a + 8 + off * 4 == ctor:
                        i = bisect.bisect_right(fw.fn_starts, a) - 1
                        fn = fw.fn_starts[i] if i >= 0 else None
                        break
                a += 4
            if fn is None:
                continue
            k = bisect.bisect_right(fw.fn_starts, fn)
            end = fw.fn_starts[k] if k < len(fw.fn_starts) else hi
            # 2. its first two calls, and its first SDRAM pc-literal
            bls, scroll = [], None
            b = fn
            while b + 4 <= end and b + 4 <= len(d):
                w = struct.unpack("<I", d[b:b + 4])[0]
                if (w & 0x0F000000) == 0x0B000000 and len(bls) < 2:
                    off = w & 0xFFFFFF
                    if off & 0x800000:
                        off -= 0x1000000
                    bls.append(b + 8 + off * 4)
                if scroll is None:
                    la = _pc_literal(d, b)
                    if la is not None and la + 4 <= len(d):
                        v = struct.unpack("<I", d[la:la + 4])[0]
                        if SDRAM_LO <= v < SDRAM_HI:
                            scroll = v
                b += 4
            if len(bls) < 2:
                continue
            getter, accessor = bls
            # 3. the getter's own literal is the constructed-flag word
            guard = None
            b = getter
            while b < getter + 0x40 and b + 4 <= len(d):
                la = _pc_literal(d, b)
                if la is not None and la + 4 <= len(d):
                    v = struct.unpack("<I", d[la:la + 4])[0]
                    if SDRAM_LO <= v < SDRAM_HI:
                        guard = v
                        break
                b += 4
            # 4. the accessor is a one-instruction `add r0,r0,#imm`
            coff = None
            b = accessor
            while b < accessor + 0x20 and b + 4 <= len(d):
                w = struct.unpack("<I", d[b:b + 4])[0]
                if (w & 0x0FFF0000) == 0x02800000 and ((w >> 12) & 0xF) == 0:
                    coff = _arm_rot_imm(w)
                    break
                b += 4
            if guard is None or coff is None:
                continue
            out[name] = {"guard": guard, "collection": guard + 4 + coff,
                         "scroll": scroll, "refresh": fn}
        except Exception:
            continue
    return out


def _singleton_guard(fw, control):
    """The construct-on-demand SINGLETON's CONSTRUCTED-FLAG address for the
    refresh routine that builds ``control`` -- or None if the shape is absent.

    This is the first two steps `_derive_collection_facts` performs, isolated
    so `_derive_count_facts` can reuse the exact same anchor: the ONE `bl` in
    the whole image that targets the row control's constructor identifies the
    screen's refresh routine, and that routine's FIRST `bl` (the getter) loads
    the singleton's constructed-flag word as its first SDRAM pc-relative
    literal.  The object proper begins at flag + 4.  A build whose routine does
    not have this shape returns None, which disables the read rather than
    pointing it at another image's memory."""
    d, lo, hi = fw.data, fw.code_lo, fw.code_hi
    cls = fw.classes.get(control)
    ctor = (getattr(cls, "ctors", None) or [None])[0] if cls else None
    if not ctor:
        return None
    # 1. the single call site of that constructor -> the refresh routine
    fn = None
    a = lo
    while a + 4 <= hi and a + 4 <= len(d):
        w = struct.unpack("<I", d[a:a + 4])[0]
        if (w & 0x0F000000) == 0x0B000000:
            off = w & 0xFFFFFF
            if off & 0x800000:
                off -= 0x1000000
            if a + 8 + off * 4 == ctor:
                i = bisect.bisect_right(fw.fn_starts, a) - 1
                fn = fw.fn_starts[i] if i >= 0 else None
                break
        a += 4
    if fn is None:
        return None
    k = bisect.bisect_right(fw.fn_starts, fn)
    end = fw.fn_starts[k] if k < len(fw.fn_starts) else hi
    # 2. its FIRST bl is the getter
    getter = None
    b = fn
    while b + 4 <= end and b + 4 <= len(d):
        w = struct.unpack("<I", d[b:b + 4])[0]
        if (w & 0x0F000000) == 0x0B000000:
            off = w & 0xFFFFFF
            if off & 0x800000:
                off -= 0x1000000
            getter = b + 8 + off * 4
            break
        b += 4
    if getter is None:
        return None
    # 3. the getter's own first SDRAM literal is the constructed-flag word
    b = getter
    while b < getter + 0x40 and b + 4 <= len(d):
        la = _pc_literal(d, b)
        if la is not None and la + 4 <= len(d):
            v = struct.unpack("<I", d[la:la + 4])[0]
            if SDRAM_LO <= v < SDRAM_HI:
                return v
        b += 4
    return None


def _derive_count_facts(img):
    """{screen class name: {"guard", "count"}} read out of the image's own
    code, for every LIVE_COUNTS_BY_NAME entry.

    Each count lives inside a construct-on-demand SINGLETON located by the
    named ``control``'s refresh routine (`_singleton_guard`, the SAME anchor
    `_derive_collection_facts` uses).  The object proper begins at flag + 4, so

        guard = <singleton constructed-flag>
        count = guard + 4 + count_off

    ScenesScreen's count is that singleton's first word (SceneControl, offset
    0); ReadyToArmScreen's bypass count hangs off the SAME singleton as the
    chime collection (ChimeControl) at structural offset 0x390.  A build whose
    refresh routine does not match yields no entry, so the count resolves to
    UNKNOWN rather than to another build's memory.  On the GC2 image the
    derived addresses come out to the historical 0x0163C500/4 and
    0x0163C588/0x0163C91C -- verified in build/name_resolve_test.py."""
    out = {}
    try:
        fw = S.analyze(img)
    except Exception:
        return out
    for name, spec in LIVE_COUNTS_BY_NAME.items():
        try:
            guard = _singleton_guard(fw, spec["control"])
            if guard is None:
                continue                  # shape not found: UNKNOWN, not guessed
            out[name] = {"guard": guard,
                         "count": guard + 4 + spec.get("count_off", 0)}
        except Exception:
            continue
    return out


#: only a case whose selected string reads like a code-entry prompt is
#: accepted, which is what keeps a stray `mov r1,#imm` in a case body from
#: being mistaken for a string id.  Content, not a numeric range: the ids are
#: renumbered between builds and the text is not.
PROMPT_TEXT_PREFIX = "Enter "


def _derive_prompt_facts(img):
    """{screen class name: {"mode_addr", "ids"}} read out of the image's code.

    The anchor is one instruction sequence, and there is exactly ONE of it in
    each image -- verified by counting matches on both:

        ldr  rA,[pc,#imm]        ; -> the MODE word's address
        ldr  r0,[rA]
        cmp  r0,#N               ; N = the highest case
        bhi  <default>
        add  rB,pc,#8            ; -> the halfword offset table
        lsl  r0,r0,#1
        ldrh rB,[rB,r0]
        add  pc,pc,rB,lsl #2

    Each case body then loads the title prompt and calls its SetTextId slot
    with a literal built as ``mov r1,#a`` optionally plus ``add r1,r1,#b``.

    A case whose prompt is CONDITIONAL is deliberately left unmapped.  Two of
    them are (the Z-Wave toolbox pair, which picks between `Enter installer
    code...` and `Enter master or installer code...` on a config byte at
    `+0x267` of another table): a state-dependent string cannot be resolved
    from a mode word alone, and leaving the case out means the design-time
    string stays, which is the existing behaviour rather than a new wrong
    answer."""
    out = {}
    if not LIVE_PROMPT_BY_NAME:
        return out
    try:
        fw = S.analyze(img)
        d, lo, hi = fw.data, fw.code_lo, fw.code_hi
    except Exception:
        return out
    hits = []
    a = lo
    while a + 32 <= hi and a + 32 <= len(d):
        w = struct.unpack("<8I", d[a:a + 32])
        if ((w[0] & 0x0F7F0000) == 0x051F0000            # ldr rA,[pc,#imm]
                and (w[2] & 0x0FFF0000) == 0x03500000    # cmp r0,#N
                and (w[3] & 0x0F000000) == 0x0A000000    # b<cond>
                and (w[7] & 0x0FFFFFF0) == 0x008FF100):  # add pc,pc,rB,lsl #2
            la = a + 8 + ((w[0] & 0xFFF) if (w[0] >> 23) & 1 else -(w[0] & 0xFFF))
            if la + 4 <= len(d):
                v = struct.unpack("<I", d[la:la + 4])[0]
                if SDRAM_LO <= v < SDRAM_HI:
                    hits.append((a, v, _arm_rot_imm(w[2] & 0xFFF)))
        a += 4
    for at, mode_addr, ncase in hits:
        ids = {}
        tbl, jmp = at + 32, at + 28
        for m in range(ncase + 1):
            if tbl + 2 * m + 2 > len(d):
                break
            tgt = jmp + 8 + struct.unpack("<H", d[tbl + 2 * m:tbl + 2 * m + 2])[0] * 4
            sid, conditional, b = None, False, tgt
            for _ in range(24):
                if b + 8 > len(d):
                    break
                iw = struct.unpack("<I", d[b:b + 4])[0]
                if (iw & 0x0FFFF000) == 0x03A01000:       # mov r1,#imm
                    val = _arm_rot_imm(iw & 0xFFF)
                    nx = struct.unpack("<I", d[b + 4:b + 8])[0]
                    if (nx & 0x0FFFF000) == 0x02811000:   # add r1,r1,#imm
                        val += _arm_rot_imm(nx & 0xFFF)
                    if (iw >> 28) != 0xE:
                        conditional = True
                    elif sid is None:
                        sid = val
                    b += 4
                    continue
                if (iw & 0x0FFFFFFF) == 0x012FFF1C:       # bx ip -- the call
                    break
                if (iw & 0x0F000000) == 0x0A000000:       # branched out
                    break
                b += 4
            if sid is None or conditional:
                continue
            txt = S.string_text(fw, sid) or ""
            if txt.startswith(PROMPT_TEXT_PREFIX):
                ids[m] = sid
        if len(ids) >= 8:
            # one switch, one screen: the table has a single entry today and
            # the shape is unique per image, so the match is unambiguous
            for name in LIVE_PROMPT_BY_NAME:
                out[name] = {"mode_addr": mode_addr, "ids": ids, "switch": at}
    return out


def _derive_filter_facts(img):
    """{'SystemHistoryFilterScreen': {'mask_addr', 'flag_addr', 'byte_bit'}}.

    The history-filter enable mask is a global singleton the ctor never touches,
    so its SDRAM address cannot be read off the ctor.  It IS read off the class's
    store routine, which is unmistakable: a lazy-singleton getter call followed
    by four `ldrb rX,[r5,#member] ; mov r1,#bit ; bl <set>` blocks that share one
    `set` target.  The getter's pc-relative literal is the singleton's global
    word; the enable mask sits at `+8` of it (word 0 is the constructed flag,
    the object proper starts at +4, its mask member is +4 of that).

    Anchoring on the store block is what disambiguates this getter from the PEG
    navigation-manager getter, which the analyzer folds into the same function
    range on the GC2E build: the filter getter is the last getter call BEFORE the
    first `set` call of the four-block run.  Returns {} for an image without the
    class or whose store routine does not match."""
    out = {}
    if not HISTORY_FILTER_BITS_BY_NAME:
        return out
    try:
        fw = S.analyze(img)
        d = fw.data
    except Exception:
        return out
    cname = "SystemHistoryFilterScreen"
    c = fw.classes.get(cname)
    if not c or not c.get("ctors"):
        return out

    def u32(a):
        return struct.unpack_from("<I", d, a)[0]

    def getter_global(f):
        # A lazy-singleton getter opens `ldr ip,[pc,#imm] ; ldr r0,[ip] ;
        # cmp r0,#0` within its first few instructions; the literal is the
        # global word.  Returns the word's address or None.
        for k in range(3, 8):
            if f + 4 * (k + 2) + 4 > len(d):
                break
            i0 = u32(f + 4 * k)
            if (i0 & 0x0F7F0000) == 0x051F0000 and ((i0 >> 12) & 0xF) == 12:
                i1, i2 = u32(f + 4 * (k + 1)), u32(f + 4 * (k + 2))
                if (i1 & 0x0FFFFFFF) == 0x059C0000 \
                        and (i2 & 0x0FFF0000) == 0x03500000:
                    imm = i0 & 0xFFF
                    return u32(f + 4 * k + 8 + (imm if (i0 >> 23) & 1 else -imm))
        return None

    ctor = c["ctors"][0]
    getters, helpers = [], []            # (addr, global) ; (addr, bit, member, tgt)
    p, last_mem, last_bit = ctor, None, None
    end = min(len(d) - 4, ctor + 0x1800)
    while p < end:
        w = u32(p)
        if (w & 0x0FF00000) == 0x05D00000 and ((w >> 16) & 0xF) == 5:   # ldrb rX,[r5,#imm]
            last_mem = w & 0xFFF
        if (w & 0x0FFF0000) == 0x03A00000 and ((w >> 12) & 0xF) == 1:   # mov r1,#imm
            last_bit = w & 0xFF
        if (w & 0x0F000000) == 0x0B000000:                             # bl
            off = w & 0xFFFFFF
            off -= 0x1000000 if off & 0x800000 else 0
            tgt = p + 8 + off * 4
            g = getter_global(tgt)
            if g is not None and SDRAM_LO <= g < SDRAM_HI:
                getters.append((p, g))
            else:
                helpers.append((p, last_bit, last_mem, tgt))
                last_mem = None
        p += 4
    from collections import Counter
    blk = [(a, bit, mem) for (a, bit, mem, t) in helpers
           if bit in (0, 1, 2, 3) and mem is not None]
    tgtc = Counter(t for (a, bit, mem, t) in helpers
                   if bit in (0, 1, 2, 3) and mem is not None)
    if not tgtc:
        return out
    common, cnt = tgtc.most_common(1)[0]
    if cnt < 4:
        return out
    run = [(a, bit, mem) for (a, bit, mem, t) in helpers if t == common
           and bit in (0, 1, 2, 3) and mem is not None]
    h0 = min(a for a, _, _ in run)
    pre = [g for (a, g) in getters if a < h0]
    if not pre:
        return out
    mask_global = max((a, g) for (a, g) in getters if a < h0)[1]
    byte_bit = {mem: bit for (a, bit, mem) in run}
    out[cname] = {"flag_addr": mask_global, "mask_addr": mask_global + 8,
                  "byte_bit": byte_bit}
    return out


#: The chime SETTING -> label table, in setting order, for the loaded image.
#:
#: A chime row's second line is not a fixed string: the zone's chime setting
#: selects it.  The setting is a byte in panel-data flash
#: (`ZONE_REC_BASE + ZONE_REC_SIZE*zone + ZONE_CHIME_OFF`) and it indexes a
#: table of 12-byte records in the image's initialised data whose `+4` is a
#: string id.  Setting 0 is `disabled`, which is also the constructor's own
#: default -- which is why every row on page 1 of this unit looked right while
#: the mechanism was missing entirely.
#:
#: Resolved by CONTENT, not by address, for the same reason the UsersScreen
#: strings are (see USER_STRING_TEXT): string ids are renumbered between builds
#: and the table's address moves with the data section, but the ENGLISH TEXT of
#: the first two settings is stable and the pair is distinctive.  Read out of
#: the image, so it costs no console traffic at all.
#:
#: Verified against the panel 2026-08-09: zone 4's setting byte reads 1, the
#: table's entry 1 is string 351 `voice only`, and
#: `021_ChimeScreen_p2_real.png` -- a JTAG capture taken halted on page 2 --
#: shows `garage glass break / voice only`.  Every other zone reads 0.
CHIME_STATE_ANCHOR = ("disabled", "voice only")
CHIME_STATE_REC = 12
CHIME_STATE_MAX = 16
CHIME_STATE_TEXTS = []

#: Panel-data flash: the per-zone configuration records, and the chime setting
#: inside one.  `panel_features` reports the same layout on both builds (see
#: GC2E_FIRMWARE_FACTS.md), so these are panel data rather than firmware and do
#: not move with the image -- but they are read live rather than assumed.
ZONE_REC_BASE = 0x007F2004
ZONE_REC_SIZE = 60
ZONE_CHIME_OFF = 0x30


def _derive_chime_states(img):
    """The chime setting -> label list for `img`, or [] if not found.

    Scans the image's initialised data for a 12-byte-stride run whose `+4`
    fields resolve, through THIS image's string table, to the anchor texts.
    Anchoring on two consecutive labels rather than one is what makes the match
    unambiguous: `disabled` alone appears in several unrelated tables."""
    # `data_lo`/`data_hi` are FILE offsets already, not RAM addresses -- the
    # initialised-data image is where it will be copied FROM, so no ram_delta
    # is applied here.  Subtracting it walked the scan off the front of the
    # section and found nothing at all.
    try:
        fw = S.analyze(img)
        d = fw.data
        lo = max(0, fw.data_lo or 0)
        hi = min(len(d) - CHIME_STATE_REC * 2, fw.data_hi or len(d))
    except Exception:
        return []

    def label(off):
        if off + CHIME_STATE_REC > len(d):
            return None
        sid = struct.unpack_from("<I", d, off + 4)[0]
        if not (0 < sid < 0x10000):
            return None
        return S.string_text(fw, sid)

    for off in range(max(lo, 0), max(hi, 0), 4):
        if label(off) != CHIME_STATE_ANCHOR[0]:
            continue
        if label(off + CHIME_STATE_REC) != CHIME_STATE_ANCHOR[1]:
            continue
        out = []
        for k in range(CHIME_STATE_MAX):
            t = label(off + CHIME_STATE_REC * k)
            if not t:
                break
            # The NEXT table in the data section starts with its own
            # `disabled`, so an unbounded scan runs straight into it and
            # reports 16 settings where there are 14 -- the run past the end
            # reads `disabled` / `activated when armed`, which belongs to a
            # different setting entirely.  A repeat of the anchor is the end.
            if k and t == CHIME_STATE_ANCHOR[0]:
                break
            out.append(t)
        return out
    return []


def resolve_firmware_facts(img, name_to_id, tag=None):
    """Resolve the per-image SDRAM facts and per-class vtables for ``img``.

    Sets SCREEN_ID_ADDR / SCREEN_ID_QUERY / _RE_SCREEN_MEM / SCREEN_OBJ_PTR
    (None for an unrecognised image -- live reads disabled, never guessed)
    and rebuilds WIDGET_VTABLE from the analyzer's own class table, which is
    correct for ANY parseable image.  Idempotent per image."""
    global SCREEN_ID_ADDR, SCREEN_ID_QUERY, _RE_SCREEN_MEM, SCREEN_OBJ_PTR
    global FIRMWARE_FACTS_MATCHED

    # per-class vtables: derived from the image itself, never hard-coded
    WIDGET_VTABLE.clear()
    try:
        for cname, c in S.analyze(img).classes.items():
            vt = getattr(c, "vtable", None)
            if vt:
                WIDGET_VTABLE[cname] = vt
    except Exception:
        pass                     # no class table -> vtable checks all fail,
                                 # which fails the walks safely

    # UsersScreen title/label strings, resolved by CONTENT for this image (the
    # numeric ids are renumbered between builds -- see USER_STRING_TEXT).  Build
    # a text -> id map once from the string table and look up each wanted text.
    USER_STRING_ID.clear()
    try:
        fw = S.analyze(img)
        bias = getattr(fw, "string_bias", 0)
        by_text = {}
        for i, txt in enumerate(fw.strings):
            by_text.setdefault(txt, i + bias)   # first id wins on duplicates
        for key, txt in USER_STRING_TEXT.items():
            sid = by_text.get(txt)
            if sid is not None:
                USER_STRING_ID[key] = sid
        # SensorsTestScreen row line-2 status strings, same content resolution
        ZONETEST_STATUS_ID.clear()
        for key, txt in ZONETEST_STATUS_TEXT.items():
            sid = by_text.get(txt)
            if sid is not None:
                ZONETEST_STATUS_ID[key] = sid
    except Exception:
        pass                     # unresolved -> literals in USER_STRING_TEXT

    # collection addresses, derived from this image's own refresh routines
    COLLECTION_FACTS.clear()
    COLLECTION_FACTS.update(_derive_collection_facts(img))
    # live-count singleton addresses, derived the same way (LIVE_COUNTS)
    COUNT_FACTS.clear()
    COUNT_FACTS.update(_derive_count_facts(img))
    # the code-entry prompt switch, likewise derived
    PROMPT_FACTS.clear()
    PROMPT_FACTS.update(_derive_prompt_facts(img))
    # the history-filter enable-mask SDRAM address, derived from this image's
    # own SystemHistoryFilterScreen store routine (never hard-coded -- it moves)
    FILTER_FACTS.clear()
    FILTER_FACTS.update(_derive_filter_facts(img))
    # the chime setting -> label table, resolved by CONTENT (see the note)
    CHIME_STATE_TEXTS[:] = _derive_chime_states(img)

    sha = None
    try:
        raw = None
        if isinstance(img, (bytes, bytearray)):
            raw = bytes(img)
        elif hasattr(img, "data"):
            raw = bytes(img.data)
        if raw:
            sha = hashlib.sha1(raw).hexdigest()
    except Exception:
        sha = None
    fp = (len(name_to_id), name_to_id.get("SecurityScreen"))

    match = None
    for facts in FIRMWARE_FACTS:
        if sha and sha in facts["sha1"]:
            match = facts
            break
    if match is None:
        for facts in FIRMWARE_FACTS:
            if facts["fingerprint"] == fp:
                match = facts
                break

    if match is None:
        SCREEN_ID_ADDR = SCREEN_ID_QUERY = _RE_SCREEN_MEM = None
        SCREEN_OBJ_PTR = None
        FIRMWARE_FACTS_MATCHED = None
    else:
        SCREEN_ID_ADDR = match["screen_id_addr"]
        SCREEN_ID_QUERY = "memory_dump %08X 4" % SCREEN_ID_ADDR
        _RE_SCREEN_MEM = re.compile(r"^\s*%08X\s{2,}((?:[0-9A-F]{2} )+)"
                                    % SCREEN_ID_ADDR)
        SCREEN_OBJ_PTR = match["screen_obj_ptr"]
        FIRMWARE_FACTS_MATCHED = match["name"]

    # Constructor-tail removals that only THIS build performs.  Appended to
    # the numeric RUNTIME_HIDES resolve_screen_tables() has already built --
    # that call rebuilds the dict from scratch every time, so the overlay is
    # never doubled up and an image that matches no FIRMWARE_FACTS entry (or a
    # class the image does not define) simply gets nothing.
    overlay = RUNTIME_HIDES_BY_BUILD.get(FIRMWARE_FACTS_MATCHED, {})
    for cname, entries in overlay.items():
        sid = name_to_id.get(cname)
        if sid is None:
            continue
        RUNTIME_HIDES[sid] = list(RUNTIME_HIDES.get(sid, ())) + list(entries)

    # STARTUP_QUERIES embeds SCREEN_ID_QUERY, so it is rebuilt per image (the
    # class exists by the time any image is loaded; guarded for import order)
    try:
        ScreenController.STARTUP_QUERIES = _startup_queries()
    except NameError:
        pass
    return {"tag": tag, "sha1": sha, "fingerprint": fp,
            "matched": FIRMWARE_FACTS_MATCHED,
            "screen_id_addr": SCREEN_ID_ADDR,
            "screen_obj_ptr": SCREEN_OBJ_PTR,
            "widget_vtables": len(WIDGET_VTABLE),
            "runtime_hides_overlay": sorted(overlay),
            "collections": dict(COLLECTION_FACTS),
            "counts": dict(COUNT_FACTS)}


def feature_enabled(fb, idx):
    """FeatureEnabled(idx) -- 0x0033F8D4.  None when fb is unknown."""
    if not fb:
        return None
    try:
        if idx in FEATURE_TRIPLE:
            return (fb[0] & 7) == 7
        b = FEATURE_BYTE.get(idx)
        if b is None or b >= len(fb):
            return False
        return bool(fb[b] & 1)
    except Exception:
        return None


def feature_visible(fb, idx):
    """FeatureVisible(idx) -- 0x0033F9A4.  Only 0,1,2,3,9 answer true."""
    if not fb:
        return None
    try:
        if idx in FEATURE_TRIPLE:
            return (fb[0] & 6) == 6
        if idx not in (1, 2, 3, 9):
            return False
        b = FEATURE_BYTE.get(idx)
        if b is None or b >= len(fb):
            return False
        return bool(fb[b] & 2)
    except Exception:
        return None


def status_text(state, armed):
    """The status-bar line HomeScreen::UpdateStatus (0x0033EA04) builds at run
    time.  Only POWERUP / INIT / READY are hardware-confirmed on this unit, so
    everything else degrades to a literal rendering of the state name rather
    than to an invented phrase."""
    if not state:
        return None
    st = str(state).upper().strip()
    tail = ", Armed" if armed else ", Not Armed"
    if st == "READY":
        return "System Ready" + tail
    if st == "NOT_READY":
        return "System Not Ready" + tail
    if st.startswith("ARMED"):
        mode = st[5:].strip("_ ").lower().replace("_", " ")
        return "System Armed" + (" (%s)" % mode if mode else "")
    if "EXIT" in st or st.startswith("ARMING"):
        return "Arming ..."
    if "ENTRY" in st:
        return "Enter your code to disarm the system."
    if "ALARM" in st:
        return "System In Alarm"
    return "System " + st.replace("_", " ").title()


def text_clip_x2(rect, strip_left):
    """Right-hand limit a status-bar text rect may draw to, given the x of the
    leftmost icon the strip is currently drawing (None = no icons).

    A free function rather than only a method so the audit detectors can ask
    the same question of a tree built with the clip switched off -- otherwise a
    probe that disables the fix would disable the detector with it, and the
    detector could never be shown to catch its own bug."""
    if not rect or len(rect) != 4:
        return None
    if rect[3] < ICON_STRIP_RECT[1] or rect[1] > ICON_STRIP_RECT[3]:
        return rect[2]
    if strip_left is None:
        return rect[2]
    limit = strip_left - STATUS_TEXT_ICON_GAP
    return min(rect[2], limit) if limit > rect[0] else rect[2]


def _overflows(fnt, text, width):
    """True when `text` is wider than `width` px in `fnt`.

    Nothing in this module shortens overflowing text.  The panel SCROLLS a
    string that does not fit its rect -- confirmed by direct observation of the
    bench unit -- so both the ellipsis this module used to add and REF_SCREENS'
    claim that long subtitles "truncate with an ellipsis" were wrong.  The
    mid-word cut in ``real_079_SecurityScreen_idle.png`` ("... Supervision,
    Conso") is a single frame of that marquee frozen by the framebuffer grab,
    not the panel clipping the string; reproducing it would be copying an
    artefact of the capture.

    We therefore keep the FULL string and let ``_draw_text`` lay it out from the
    start of the rect.  This predicate is what a future marquee would drive its
    phase from, and it is what the render notes report."""
    if not text or fnt is None or width <= 0:
        return False
    try:
        return S._text_width(fnt, text) > width
    except Exception:
        return False


#: narrowest the information column beside the panel may get, in pixels
SIDE_MIN = 236

#: the last bridge address that worked.  The address only, never the password.
BRIDGE_FILE = os.path.join(os.path.expanduser("~"), ".fwres_bridge")


def _load_bridge_address():
    try:
        with open(BRIDGE_FILE, encoding="utf-8") as fh:
            return fh.readline().strip()[:200]
    except (OSError, ValueError):
        return ""


def _save_bridge_address(text):
    try:
        with open(BRIDGE_FILE, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except OSError:
        pass


class ScreenController(ttk.Frame):
    def __init__(self, master, app=None, firmware=None, scale=2):
        super().__init__(master)
        self.app = app
        self.scale = scale
        self.port = None                 # panellink.SerialPort
        self.reader = None
        self.reader_stop = threading.Event()
        self.rx_q = queue.Queue()
        self.cur_sid = None
        self.photo = None                # keep a ref so Tk doesn't GC it
        self.btn_rects = []              # [(x0,y0,x1,y1,widget_id,label)]
        self._last_backlight = 0.0

        # --- firmware / screens ---
        # `firmware` may be: raw bytes (the BIN loaded in fwres), an s2build
        # Image, a file path, or None (falls back to the bundled V1.19.3.1).
        # Navigation is always derived from whatever BIN is passed here.
        src = firmware if firmware is not None else DEFAULT_FW
        if isinstance(src, (bytes, bytearray)):
            self.fw_path = "(loaded image)"
            self.img = Image(bytes(src)) if Image else bytes(src)
        elif Image is not None and isinstance(src, Image):
            self.fw_path = "(loaded image)"
            self.img = src
        else:
            self.fw_path = str(src)
            raw = open(self.fw_path, "rb").read()
            self.img = Image(raw) if Image else raw
        fw = S.analyze(self.img)
        DS.add_titles(fw)
        self.by_id = {s["screen_id"]: s for s in fw.screens if s.get("screen_id")}
        self._add_late_titles()
        self.name_by_id = {k: v.get("name") for k, v in self.by_id.items()}
        #: {class name: id} for THIS image -- what the name-keyed tables
        #: resolve through.  Names are unique per image (verified on both the
        #: GC2 and GC2E-derived builds).
        self.id_by_name = {v: k for k, v in self.name_by_id.items() if v}
        # Resolve every firmware-dependent table for this image (module-wide;
        # see the NAME -> ID TABLE RESOLUTION note).  Runs once per loaded
        # image; a class the image lacks drops out of the numeric tables.
        self.table_resolution = resolve_screen_tables(self.id_by_name,
                                                      tag=self.fw_path)
        # Per-image SDRAM facts (screen-id variable, PEG manager, per-class
        # vtables) -- see the PER-IMAGE FIRMWARE FACTS note.  An unrecognised
        # image gets None addresses, which disables the live SDRAM reads.
        self.firmware_facts = resolve_firmware_facts(self.img,
                                                     self.id_by_name,
                                                     tag=self.fw_path)
        #: finger presses by position (see penpress.py): None when this image
        #: lacks any piece of it, and `touch` is used instead
        self._pen = PP.find(bytes(fw.data))
        self._pen_mem = {}
        self._pen_map = None              # the panel's touch calibration
        self._pen_down = False
        #: the home and emergency keys beside the glass: {name: event} or None
        self._panel_keys = PP.find_keys(bytes(fw.data))
        self._key_down = None             # the one being held
        # IP link (bridgelink.py)
        self._dialing = None              # the login under way
        self._finishing = None            # thread closing the last IP link
        self._last_up = None              # touch/key event last given to it
        self._owed = []                   # releases a lost link never delivered
        geo = S.screen_geometry(self.img)
        self.lcd_w, self.lcd_h = int(geo.get("width", 480)), int(geo.get("height", 272))

        # auto-unlock + live data state
        self._pending_unlock = False
        self._auto_serial = None          # panel serial (from cal_values)
        self._rtc_base = None             # (yr, mo, da, hh, mi, ss) last synced
        self._rtc_mono = None             # time.monotonic() at that sync
        self._rtc_dow = None              # panel's own DOW (0 = Sunday)
        self._battery = None              # live battery status string
        self._pstat = {}                  # scalars scraped from `panel_status`
        self._troubles = {}               # {description: active_bool}
        #: [(description, active, raise_tick)] in `trouble_memory` order.  The
        #: tick is the panel's own hundredths-of-a-second uptime stamp; with the
        #: RTC and the console's uptime prefix it turns into the wall-clock time
        #: the alert rows print (see `_tick_clock`).
        self._trouble_rows = []
        #: True between sending `trouble_memory` and the first row of its reply.
        #: The reply is a full re-dump, so that first row resets the table.
        self._trouble_dump = False
        self._uptime = None               # seconds, from a `[H:MM:SS.hh]` prefix
        self._uptime_mono = None          # time.monotonic() when it was seen
        #: {config_info byte offset: value} filled by the read-only memory_dump
        #: of CONFIG_READS.  Empty until the panel answers -- a toggle with no
        #: entry here is UNKNOWN and is left at its design-time bitmap.
        self._cfg = {}
        #: the SystemHistoryFilterScreen enable bitmask (int) once the panel has
        #: answered the read of FILTER_FACTS' address, or None while UNKNOWN --
        #: not read yet, singleton not constructed, or no address for this image.
        #: A None here leaves every filter checkbox at its design-time bitmap.
        self._filter_mask = None
        #: {address: byte} for every `memory_dump` reply row seen during the
        #: CURRENT live-text probe.  Cleared at the start of each probe, because
        #: the strings are fresh heap allocations and a cached address is a
        #: stale address the moment the panel rebuilds them.
        self._mem = {}
        #: {(screen_id, widget_index): text} actually read off the panel
        self._live_text = {}
        #: {screen_id: collection size} read off the panel (see LIVE_COUNTS)
        self._live_count = {}
        #: {screen_id: [(date, time, text)]} read out of the live PEG child
        #: list (see LIVE_ROWS).  Absent means unknown, which paints nothing.
        self._live_rows = {}
        #: {screen_id: {(x1,y1,x2,y2): text}} -- the whole label+value text of a
        #: FIXED_FIELD_SCREENS info panel (RadioModemInfoScreen), read live off
        #: the panel's own PEG tree because BOTH the labels and the values are
        #: built at run time (the ctor leaves the info PegWindow empty).  Absent
        #: means unread, which paints nothing.  See `_fixed_fields_walk`.
        self._live_fields = {}
        #: {screen_id: scroll offset (first visible row)} for a LIVE_COLLECTIONS
        #: screen, read off the panel's own scroll word.  Absent means unknown,
        #: which the pager rule treats as the arrival state (page 1).  It is what
        #: lets `_pager_hide` show the UP arrow on a scrolled page instead of
        #: always drawing from row 0 -- see `021_ChimeScreen_p2_real.png`.
        self._live_offset = {}
        #: {screen_id: {widget index: live widget address}} learned by the one
        #: full tree walk done on arrival, so later refreshes read only the
        #: text pointers instead of re-walking.  Dropped when the panel leaves
        #: the screen -- those objects are freed and the addresses become traps.
        self._text_sites = {}
        #: (class name, object address) of the modal on screen, or None
        self._dialog = None
        #: (dialog object address, {design-time widget index: live string}) for
        #: the title/body strings the modal filled in after its constructor ran
        #: -- keyed by object address so a new dialog's read cannot show the
        #: previous one's text.  See `_dialog_text_walk` / `_paint_dialog`.
        self._dialog_text = None
        #: (dialog object address, {rect: (text, colour index)}) for a dialog
        #: whose BODY is a run-time AttributeControl list (DeviceSummaryScreen).
        #: See `_dialog_fields_walk` / `_paint_dialog`.
        self._dialog_fields = None
        #: {screen_id: frozenset of (rect, label sig) that are live-VISIBLE} for
        #: a LIVE_VIS_SCREENS screen (InstallerKeypadScreen).  Absent means the
        #: flags have not been read -- draw the full design set, hide nothing.
        self._live_vis = {}
        #: True while a probe has reads outstanding
        self._text_probe = False
        self._text_rounds = 0
        self._probe_rd = None             # (address, length) being read
        self._probe_cmd = None
        self._probe_timer = None          # reply timeout, or the next probe
        self._sent_words = set()
        self._probe_misses = 0
        self._probe_start = 0.0
        self._last_touch = 0.0
        self._stages = []                 # see _live_text_step
        self._plan_seen = {}              # texts that stay while a screen is up
        self._plan_zones = {}             # {zone: spoken name} read off rows
        self._plan_info = {}              # {screen: (first row, how many)}
        self._plan_look = {}              # {screen: (shown, faces, dead)}
        self._member_cache = {}
        self._live_state = {}             # {screen: state} -- see _device_walk
        self._prog_parent = {}            # {address: sensor/fob/keypad index}
        self._id_misses = 0
        #: marquee specs contributed by the painters (rows are not widgets, so
        #: `_marquee_specs` cannot find them in the screen dict)
        self._painted_marquees = []
        self._alerts = None               # alert badge (non-supervision troubles)
        self._alarms = None               # alarm-memory badge
        self._messages = None             # message badge
        self._unread = None               # unread-message dot
        self._msg_slots = {}              # {slot: in_use} from `user_messages`
        #: {1-64: '1111' | None} from `users` -- None is an empty slot.  Absent
        #: means the census has not been read, which paints no rows at all.
        self._user_slots = {}
        self._users_asked = False         # one lazy `users` per session
        #: [(node, label, mfr, ids, complete)] from `zwave_node_table 1` --
        #: ZWaveDevicesScreen's row source (see `_parse_zwave_reply`).  None
        #: means the table has not been read; [] would be "no devices".
        self._zwave_devices = None
        self._feat_bytes = self._flash_features()   # panel_feature_enables
        self._feat_named = {}             # {NAME: (enabled, visible)}
        self._alarm_state = None          # READY / NOT_READY / ARMED_* ...
        self._is_armed = False
        #: True once the panel has actually TOLD us whether it is armed.
        #: `_is_armed` alone cannot say so: False is both "disarmed" and "no
        #: data yet", and that ambiguity is what left SecurityScreen drawing
        #: the arm/disarm/quick-exit widgets stacked on a mid-session connect.
        self._armed_known = False
        self._zones = {}                  # {zone: OPEN|CLOSED|BYPASSED}
        self._hue_cache = {}              # {bitmap id: 'green'|'amber'|'red'|None}
        self._weather = None              # {"id","dom","low","high"}
        self._env_cache = None            # per-page widget lists
        self._render_cache = (None, None)  # (key, png bytes)
        #: strings too wide for their rect.  The panel scrolls these; we render
        #: them in full from the start rather than cutting them (see _overflows).
        self._marquee = set()
        self._marquees = []               # live scrolling overlays
        self._last_buf = None             # (sid, W, H, composed RGBA)
        self._cmd_q = []                  # pending startup queries
        self._tx_q = []                   # commands waiting for TX_GAP_S
        self._tx_timer = None
        self._last_tx = 0.0
        #: True once the panel has actually told us which screen it is on --
        #: either a pushed `SetScreen` or a successful read of SCREEN_ID_ADDR.
        #: While False and connected, the canvas shows the explicit unknown
        #: state rather than a render, because a guessed screen is not merely
        #: cosmetic here: see `_show_unknown`.
        self._screen_known = False

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy)
        # HomeScreen as a placeholder until connected -- resolved by name, the
        # id differs between firmware builds (53 on GC2, 55 on the GC2E build)
        self._show_screen(SCREEN_ID_OF.get("HomeScreen")
                          or min(self.by_id, default=0))
        self.after(100, self._pump)
        self.after(1000, self._backlight_keepalive)
        self.after(1000, self._clock_tick)
        self.after(250, self._drain_cmd_q)
        self.after(MARQUEE_TICK_MS, self._marquee_tick)

    # -------------------------------------------------------------- UI
    def _build_ui(self):
        top = ttk.Frame(self); top.pack(side="top", fill="x", padx=6, pady=4)
        self.link_var = tk.StringVar(value="Serial")
        link = ttk.Combobox(top, textvariable=self.link_var, width=6,
                            state="readonly", values=("Serial", "IP"))
        link.pack(side="left", padx=(0, 8))
        link.bind("<<ComboboxSelected>>", lambda _e: self._show_link())
        where = ttk.Frame(top); where.pack(side="left")
        ser = self._serial_row = ttk.Frame(where)
        # IP: the ESP32 bridge's telnet console (bridgelink.py)
        net = self._ip_row = ttk.Frame(where)
        ttk.Label(net, text="Bridge address:").pack(side="left")
        self.host_var = tk.StringVar(value=_load_bridge_address())
        ttk.Entry(net, textvariable=self.host_var, width=24).pack(side="left", padx=(2, 8))
        ttk.Label(net, text="Password:").pack(side="left")
        self.pass_var = tk.StringVar()
        pw = ttk.Entry(net, textvariable=self.pass_var, width=14, show="\u2022")
        pw.pack(side="left", padx=(2, 8))
        pw.bind("<Return>", lambda _e: self.port or self.toggle_connect())
        self._show_link()
        ttk.Label(ser, text="Port:").pack(side="left")
        self.port_var = tk.StringVar()
        ports = [d for d, _desc in panellink.list_ports()]
        self.port_cb = ttk.Combobox(ser, textvariable=self.port_var, values=ports, width=10)
        if ports:
            self.port_var.set(ports[0])
        self.port_cb.pack(side="left", padx=(2, 8))
        # Baud: the debug console is 115200 8N1 (see the module header), which is
        # why that stays the default -- but it is selectable because a panel whose
        # console has been reconfigured, or a different UART on the board, is
        # otherwise unreachable without editing source.
        ttk.Label(ser, text="Baud:").pack(side="left")
        self.baud_var = tk.StringVar(value=str(DEFAULT_BAUD))
        self.baud_cb = ttk.Combobox(
            ser, textvariable=self.baud_var, width=8, state="readonly",
            values=("9600", "19200", "38400", "57600",
                    "115200", "230400", "460800"))
        self.baud_cb.pack(side="left", padx=(2, 8))
        self.connect_btn = ttk.Button(top, text="Connect", command=self.toggle_connect)
        self.connect_btn.pack(side="left")
        ttk.Label(top, text="  Unlock:").pack(side="left")
        self.unlock_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.unlock_var, width=10).pack(side="left", padx=2)
        ttk.Button(top, text="Send unlock", command=self._send_unlock).pack(side="left", padx=(0, 8))
        ttk.Button(top, text="Backlight", command=self._backlight).pack(side="left")
        ttk.Label(top, text="   Left panel:").pack(side="left")
        self.env_var = tk.StringVar(value="calendar")
        env_cb = ttk.Combobox(top, textvariable=self.env_var, width=9, state="readonly",
                              values=["calendar", "weather", "energy", "off"])
        env_cb.pack(side="left", padx=2)
        env_cb.bind("<<ComboboxSelected>>", lambda e: self._rerender())
        self.live_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text="live data", variable=self.live_var,
                        command=self._rerender).pack(side="left", padx=(8, 0))

        # --- serial console (packed first so it keeps a few lines; it takes
        # whatever height the panel picture leaves) ---
        console = ttk.LabelFrame(self, text="Serial console  ( > = sent to panel,  plain = received )")
        console.pack(side="bottom", fill="both", expand=True, padx=6, pady=(0, 6))
        cmdrow = ttk.Frame(console); cmdrow.pack(side="bottom", fill="x", padx=4, pady=4)
        ttk.Label(cmdrow, text="cmd:").pack(side="left")
        self.cmd_var = tk.StringVar()
        ent = ttk.Entry(cmdrow, textvariable=self.cmd_var)
        ent.pack(side="left", fill="x", expand=True, padx=4)
        ent.bind("<Return>", self._on_manual_send)
        ttk.Button(cmdrow, text="Send", command=self._on_manual_send).pack(side="left")
        ttk.Button(cmdrow, text="Clear", command=self._console_clear).pack(side="left", padx=(4, 0))
        self.autoscroll = tk.BooleanVar(value=True)
        ttk.Checkbutton(cmdrow, text="autoscroll", variable=self.autoscroll).pack(side="left", padx=(6, 0))
        cf = ttk.Frame(console); cf.pack(side="top", fill="both", expand=True, padx=4, pady=(4, 0))
        self.console = tk.Text(cf, height=3, width=100, wrap="none", state="disabled",
                               font=("Consolas", 9), bg="#101418", fg="#d0d0d0",
                               insertbackground="#d0d0d0")
        vsb = ttk.Scrollbar(cf, orient="vertical", command=self.console.yview)
        self.console.configure(yscrollcommand=vsb.set)
        self.console.tag_configure("tx", foreground="#79d0ff")
        self.console.tag_configure("sys", foreground="#c9a35a")
        self.console.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        # --- middle: rendered screen + side panel ---
        mid = ttk.Frame(self); mid.pack(side="top", fill="x", padx=6, pady=4)
        # The panel's faceplate: the glass, and below it the two round keys.
        # Mouse down presses and mouse up lets go, so holding one works as it
        # does on the panel.  Greyed out when the firmware has no such events.
        gw, gh = self.lcd_w * self.scale, self.lcd_h * self.scale
        face = self.face = PK.PanelFace(
            mid, gw, gh, S.to_png,
            back=ttk.Style(self).lookup("TFrame", "background") or "#f0f0f0")
        face.pack(side="left", anchor="n")
        self.canvas = tk.Canvas(face, width=gw, height=gh, bg="black",
                                highlightthickness=1, highlightbackground="#1b1b1d")
        self.panel_keys = PK.PanelKeys(face, gw, S.to_png, self._panel_key,
                                       enabled=bool(self._panel_keys))
        face.place_parts(self.canvas, self.panel_keys)
        # the speaker is only for looks: it goes first when space is short
        mid.bind("<Configure>", lambda e: face.speaker(
            e.width >= face.width_with(True) + SIDE_MIN))
        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Motion>", self._on_motion)

        side = ttk.Frame(mid); side.pack(side="left", fill="both", expand=True, padx=(8, 0))
        self.status = tk.StringVar(value="disconnected")
        ttk.Label(side, textvariable=self.status, font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.livestat = tk.StringVar(value="live: (no panel data)")
        ttk.Label(side, textvariable=self.livestat, foreground="#1a6b1a",
                  justify="left", wraplength=SIDE_MIN - 20).pack(anchor="w", pady=(2, 0))
        self.phstat = tk.StringVar(value="")
        ttk.Label(side, textvariable=self.phstat, foreground="#a05000",
                  justify="left", wraplength=SIDE_MIN - 20).pack(anchor="w")
        row = ttk.Frame(side); row.pack(fill="x", pady=4)
        ttk.Label(row, text="Preview screen:").pack(anchor="w")
        self.jump_var = tk.StringVar()
        names = ["%d %s" % (k, self.name_by_id[k]) for k in sorted(self.by_id)]
        self.jump_cb = ttk.Combobox(row, textvariable=self.jump_var, values=names, width=24)
        self.jump_cb.pack(fill="x")
        self.jump_cb.bind("<<ComboboxSelected>>", self._on_jump)
        ttk.Label(side, text="Buttons on this screen\n(double-click to press):").pack(anchor="w", pady=(6, 0))
        self.btn_list = tk.Listbox(side, height=8, width=26)
        self.btn_list.pack(anchor="w", fill="both", expand=True)
        self.btn_list.bind("<Double-Button-1>", self._on_list_press)

    # ---- console ----
    def _console_append(self, text, tag=None):
        try:
            self.console.configure(state="normal")
            self.console.insert("end", text.rstrip("\r\n") + "\n", (tag,) if tag else ())
            if int(self.console.index("end-1c").split(".")[0]) > 1200:
                self.console.delete("1.0", "300.0")
            if self.autoscroll.get():
                self.console.see("end")
            self.console.configure(state="disabled")
        except Exception:
            pass

    def _console_clear(self):
        self.console.configure(state="normal")
        self.console.delete("1.0", "end")
        self.console.configure(state="disabled")

    def _on_manual_send(self, ev=None):
        cmd = self.cmd_var.get()
        if cmd.strip():
            self._send(cmd)
        self.cmd_var.set("")

    def _log(self, msg):
        self._console_append(msg, tag="sys")

    # -------------------------------------------------------------- serial
    def toggle_connect(self):
        if self.port:
            self._disconnect()
        elif self._dialing:
            self._dialing = None          # give up on it; see _dialed
            self.connect_btn.configure(text="Connect")
            self.status.set("disconnected")
        elif self.link_var.get() == "IP":
            self._connect_ip()
        else:
            self._connect()

    def _show_link(self):
        ip = self.link_var.get() == "IP"
        (self._serial_row if ip else self._ip_row).pack_forget()
        (self._ip_row if ip else self._serial_row).pack(side="left")

    def _connect_ip(self):
        """Log in to the bridge.  That can take seconds, so not on this thread."""
        try:
            host, port = BL.split_address(self.host_var.get())
        except BL.BridgeError as e:
            messagebox.showerror("Bridge", str(e)); return
        password, old = self.pass_var.get(), self._finishing
        if not password:
            messagebox.showerror("Bridge", "Enter the bridge password first."); return
        self._dialing = ticket = object()
        self.connect_btn.configure(text="Cancel")
        self.status.set("connecting to the bridge ...")
        self._log("connecting to the bridge at %s, port %d" % (host, port))

        def work():
            try:
                if old is not None:
                    old.join(20.0)        # it takes one connection at a time
                res = BL.BridgePort(host, port, password, timeout=RX_WAIT_S)
            except Exception as e:
                res = e
            self.rx_q.put(("dialed", (ticket, res, "%s:%d" % (host, port))))
        threading.Thread(target=work, daemon=True).start()

    def _dialed(self, ticket, res, where):
        if ticket is not self._dialing:   # cancelled meanwhile
            if isinstance(res, BL.BridgePort):
                self._finishing = res.finish()
            return
        self._dialing = None
        if isinstance(res, Exception):
            self.connect_btn.configure(text="Connect")
            self.status.set("disconnected")
            self._log("bridge: %s" % " ".join(str(res).split()))
            messagebox.showerror("Bridge", str(res)); return
        _save_bridge_address(self.host_var.get().strip())
        self.port = res
        self._connected("%s through the bridge" % where)

    @property
    def _over_ip(self):
        return isinstance(self.port, BL.BridgePort)

    def _releases(self):
        """Commands that let go of whatever is, or may be, held down."""
        out = []
        for k, e in (self._panel_keys or {}).items():
            c = PP.key_command(e, False)
            if k == self._key_down or c in self._tx_q or c == self._last_up:
                out.append(c)
        if self._pen:
            c = PP.commands(self._pen, 0, 0)[1]
            if self._pen_down or c in self._tx_q or c == self._last_up:
                out.append(c)
        if self._dimmed:
            out.append("lcd_brightness 12")
        return out

    def _link_lost(self, why):
        """The bridge or the network went away."""
        self._owed = self._releases()     # sent first when we are back
        self._log("connection lost: %s" % why)
        self._drop("connection lost")

    def _drop(self, status):
        """Forget the IP link; the port itself is closed elsewhere."""
        if self._deaf_timer is not None:
            self.after_cancel(self._deaf_timer)
        self._deaf_timer, self._deaf, self._unanswered = None, 0, 0
        self._probe_cancel()
        self._tx_q, self._cmd_q = [], []
        if self._tx_timer is not None:
            self.after_cancel(self._tx_timer)
            self._tx_timer = None
        self.reader_stop.set()
        self.port = None
        self._pen_down = self._pending_unlock = self._screen_known = False
        self._key_down = self._last_up = None
        self.connect_btn.configure(text="Connect")
        self.status.set(status)

    def _on_destroy(self, ev):
        if ev.widget is self and self._over_ip:   # the window was closed
            self.reader_stop.set()
            self.port.finish(self._releases(), after=self.reader)
            self.port = None

    #: read-only startup queries.  The console is a shared diagnostic UART and
    #: is not transactional, so they are drained one at a time (LIVE_DATA s8).
    #:
    #: SCREEN_ID_QUERY sits THIRD, not first, and the position is deliberate.
    #: `memory_dump` is a debug command, so it needs the console unlocked, and
    #: the unlock is derived from the panel's own serial + date -- which is
    #: what `cal_values` and `rtc` fetch.  `_maybe_unlock` fires the moment the
    #: second of those replies lands (~1.0 s in), while the 700 ms drain does
    #: not reach slot three until ~1.7 s, so the unlock is always already out.
    #: Everything after it is unchanged, and `_screen_query_retry` covers the
    #: case where that race is lost anyway.
    #: rebuilt by resolve_firmware_facts() for each loaded image, because
    #: SCREEN_ID_QUERY is a per-image fact (see _startup_queries)
    STARTUP_QUERIES = _startup_queries()

    def _connect(self):
        dev = self.port_var.get().strip()
        if not dev:
            messagebox.showerror("No port", "Pick a COM port first."); return
        try:
            baud = int(str(self.baud_var.get()).strip())
        except (AttributeError, TypeError, ValueError):
            baud = DEFAULT_BAUD
        try:
            self.port = panellink.SerialPort(
                dev, baud=baud, timeout=RX_WAIT_S)
        except Exception as e:
            messagebox.showerror("Open failed", "%s: %s" % (dev, e)); self.port = None; return
        self._connected("%s @ %d baud" % (dev, baud))

    def _connected(self, what):
        self.reader_stop = threading.Event()
        self.reader = threading.Thread(target=self._reader_loop, daemon=True)
        self.reader.start()
        self.connect_btn.configure(text="Disconnect")
        self.status.set("connected: %s" % what)
        self._log("connected %s" % what)
        self._deaf = self._unanswered = 0
        self._dimmed = False
        self._live_text.clear()          # may be a different panel
        self._live_state.clear()
        self._prog_parent.clear()
        self._probe_sid = None
        self._last_up = None
        owed, self._owed = self._owed, []
        for c in owed:                    # a press the last link never finished
            self._send(c)
        self._backlight()
        # auto-unlock: ask the panel for its serial + RTC date, then compute and
        # send the daily rolling code (see DEBUG_UNLOCK.md).  Only the DATE matters.
        self._pending_unlock = True
        self._auto_serial = None
        self._rtc_base = None
        self._log("auto-unlock: querying serial + date; then live UI state...")
        self._cmd_q = list(self.STARTUP_QUERIES)
        self._pen_down = False
        self._key_down = None
        self._pen_read()
        # Whatever is on the canvas right now was a preview or a previous
        # session; it says nothing about the panel we just attached to.  Drop
        # it and say so until SCREEN_ID_QUERY (or a pushed SetScreen) answers.
        self._screen_known = False
        self._show_unknown("asking the panel which screen it is on ...")
        self.after(15000 if self._over_ip else 6000, self._screen_query_retry)

    def _drain_cmd_q(self):
        # one at a time, and never between a press and its release: a press
        # must not wait behind these, nor be held longer because of them
        if (self.port and self._cmd_q and not self._tx_q and not self._deaf
                and not self._pen_down and not self._key_down):
            if self._unanswered >= DEAF_START:
                self._deaf_begin()
            else:
                self._send(self._cmd_q.pop(0))
        self.after(700, self._drain_cmd_q)

    def _screen_query_retry(self):
        """One re-ask, then give up and leave the unknown state up.

        The console silently drops commands queued too fast, and the screen
        read goes out early in the startup burst -- just after the auto-unlock
        -- so it is the one query with a race to lose.  Re-queueing it once,
        long after the burst has drained, recovers that case.  It is not
        rescheduled: if the panel still will not answer, an honest "unknown"
        is the correct end state, and the pushed `SetScreen` path will fix it
        the moment the screen next changes."""
        if not self.port or self._screen_known:
            return
        if not SCREEN_ID_QUERY:
            return          # per-image fact unresolved -- no live id read
        self._log("current screen still unknown -- re-asking")
        self._cmd_q.append(SCREEN_ID_QUERY)

    def _pen_read(self):
        """Ask for the touch calibration, ahead of the slower queries."""
        self._pen_mem, self._pen_map = {}, None
        if self._pen:
            at = (self._cmd_q.index(SCREEN_ID_QUERY) + 1
                  if SCREEN_ID_QUERY in self._cmd_q else 0)
            q = [x for x in PP.queries(self._pen) if x not in self._cmd_q]
            self._cmd_q[at:at] = q

    def _pen_row(self, line):
        row = self._mem_row(line)
        if row:
            for k, v in enumerate(row[1]):
                a = row[0] + k
                if (0 <= a - self._pen["cal"] < 28
                        or 0 <= a - (self._pen["mode"] or a + 9) < 4):
                    self._pen_mem[a] = v
            self._pen_map = PP.calibration_from(self._pen, self._pen_mem)

    def _pen_raw(self, x, y):
        """Raw digitizer reading for LCD point x, y; None = cannot press so."""
        if not (self.port and self._pen and self._pen_map
                and self._screen_known and self.cur_sid):
            return None
        return PP.to_raw(self._pen_map, x, y)

    def _disconnect(self):
        # re-lock debug before dropping the link.  Anything still queued is
        # dropped, and the lock is written here and now: the port is about to
        # close, so it cannot wait its turn on a timer.
        if self._over_ip:
            # No lock: the bridge keeps the console unlocked for its own use.
            port, held = self.port, self._releases()
            self._drop("disconnected")
            self._finishing = port.finish(held, after=self.reader)
            self._log("disconnected; the bridge is back in monitor mode")
            return
        self._probe_cancel()
        up = PP.commands(self._pen, 0, 0)[1] if self._pen else None
        lift = self._pen_down or up in self._tx_q
        for k, e in (self._panel_keys or {}).items():
            if PP.key_command(e, False) in self._tx_q:
                self._key_down = k        # its release was still waiting
        self._tx_q = []
        if self._tx_timer is not None:
            self.after_cancel(self._tx_timer)
            self._tx_timer = None
        if self.port:
            try:
                if self._key_down:        # nor a key held
                    time.sleep(max(0.0, self._tx_wait()))
                    self._tx_write(PP.key_command(
                        self._panel_keys[self._key_down], False))
                    self._key_down = None
                if lift:                  # never leave a finger down
                    time.sleep(max(0.0, self._tx_wait()))
                    self._tx_write(PP.commands(self._pen, 0, 0)[1])
                    self._pen_down = False
                if self._dimmed:
                    self._dimmed = False
                    time.sleep(max(0.0, self._tx_wait()))
                    self._tx_write("lcd_brightness 12")
                time.sleep(max(0.0, self._tx_wait()))
                self._tx_write("lock 12345678")
                time.sleep(0.15)          # let it flush out the port
            except Exception:
                pass
        self.reader_stop.set()
        try:
            if self.port:
                self.port.close()
        except Exception:
            pass
        self.port = None
        self._pending_unlock = False
        self._cmd_q = []
        # the canvas keeps its last render as a static preview, but we are no
        # longer tracking a panel, so the next connect must re-establish this
        self._screen_known = False
        self.connect_btn.configure(text="Connect")
        self.status.set("disconnected")
        self._log("re-locked + disconnected")

    def _reader_loop(self):
        # Consume COMPLETE lines only and emit each SetScreen exactly once, in
        # order.  Parsing the whole accumulating buffer re-fired stale matches
        # and lost fresh ones on trim, so a timeout back to the idle screen
        # never reached the UI.
        buf = b""
        port, stop = self.port, self.reader_stop
        notes = getattr(port, "notes", None)
        while not stop.is_set():
            try:
                data = port.read(4096)
            except Exception as e:
                if notes is not None and not stop.is_set():
                    self.rx_q.put(("lost", (port, str(e))))
                break
            while notes and not stop.is_set():
                self.rx_q.put(("note", notes.popleft()))
            if not data:
                time.sleep(0.005); continue
            buf += data.replace(b"\r", b"\n")
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                line, buf = buf[:nl], buf[nl + 1:]
                txt = line.decode("latin1", "replace").rstrip()
                if txt:
                    self.rx_q.put(("rx", txt))       # stream to the console
                m = _RE_SETSCREEN.search(line)
                if m:
                    self.rx_q.put(("screen", int(m.group(1))))
            if len(buf) > 4096:            # runaway guard on a line with no newline
                buf = buf[-1024:]

    def _send(self, text):
        """Queue a command.  It goes out at once unless another was sent less
        than TX_GAP_S ago; this runs on the Tk thread, so it never sleeps."""
        if not self.port:
            self._console_append("> " + text, tag="tx")
            self._console_append("(not connected)", tag="sys"); return
        self._tx_q.append(text)
        self._tx_pump()

    def _tx_wait(self):
        """Seconds until the next command may be written (<= 0: now)."""
        if self._over_ip:
            return self.port.tx_wait()    # the bridge sets the pace
        return TX_GAP_S - (time.monotonic() - self._last_tx)

    def _tx_pump(self):
        while self._tx_q and self.port and self._tx_timer is None:
            wait = self._tx_wait()
            if wait > 0:
                self._tx_timer = self.after(int(wait * 1000) + 1, self._tx_fire)
                return
            self._tx_write(self._tx_q.pop(0))

    def _tx_fire(self):
        self._tx_timer = None
        self._tx_pump()

    def _tx_write(self, text):
        """The one place a command reaches the panel."""
        self._console_append("> " + text, tag="tx")      # echo everything sent
        if text.strip().lower().startswith("trouble_memory"):
            # the reply is a FULL re-dump of trouble memory, so the table we
            # already hold is superseded by it.  Arm the reset here rather than
            # clearing now: if the command is dropped (the console silently
            # drops commands queued too fast) we keep the old rows instead of
            # blanking the alert list on a lost query.
            self._trouble_dump = True
        self._last_tx = time.monotonic()
        self._unanswered += 1
        self._sent_words.add(text.split(" ")[0])
        if self._over_ip and text.startswith("os_event_put "):
            self._last_up = text          # may still be waiting in the bridge
        elif self._over_ip:
            self._last_up = None          # it was let through before this one
        try:
            self.port.write(text.encode("latin1") + CR)
        except Exception as e:
            self._console_append("write error: %s" % e, tag="sys")

    def _backlight(self):
        self._send("lcd_brightness %d" % (0 if self._dimmed else 12))
        self._last_backlight = time.time()

    _dimmed = False                    # backlight off for a scrolling list

    def _dim(self, sid):
        """Backlight off on a SCROLL_LISTS screen, on again anywhere else.
        It has to get there within 1.5 s, before the scrolling starts."""
        dim = self.name_by_id.get(sid) in SCROLL_LISTS
        if dim == self._dimmed or not self.port:
            return
        self._dimmed = dim
        if dim:
            self._log("panel backlight off while this list is open: scrolling "
                      "its long names would stop the panel's console")
        self._backlight()

    def _backlight_keepalive(self):
        if (self.port and (time.time() - self._last_backlight) > 20
                and not self._pen_down and not self._key_down
                and not self._deaf):
            self._backlight()
        self.after(1000, self._backlight_keepalive)

    def _send_unlock(self):
        """The Unlock button.  Types its own code.

        The field is now optional: the daily rolling code is derived from the
        panel's own serial + RTC date (`_unlock_code`), which the GUI already
        knows how to do on connect, so there is no reason to make a human copy
        it in.  A typed code still wins, for the case where the panel's clock
        is wrong and the derivation is therefore wrong too."""
        code = self.unlock_var.get().strip()
        # Clear the pending flag FIRST.  `_refresh_live_state` re-queues
        # `cal_values` and `rtc`, and `_maybe_unlock` fires off their replies --
        # so leaving this set makes the button send a SECOND unlock a moment
        # after the one it just sent.
        self._pending_unlock = False
        if code:
            self._send("unlock " + code)
            self._refresh_live_state()
            return
        if self._auto_serial and self._rtc_base:
            yr, mo, da = self._rtc_base[0], self._rtc_base[1], self._rtc_base[2]
            derived = self._unlock_code(self._auto_serial, da, mo, yr)
            self._log("unlock: derived %08x from serial %08X date %02d/%02d/%04d"
                      % (derived, self._auto_serial, mo, da, yr))
            self._send("unlock %08x" % derived)
            self._refresh_live_state()
            return
        # serial/date not in hand yet -- ask for them; `_maybe_unlock` fires
        # (and re-primes) the moment both replies land.
        self._log("unlock: fetching serial + date first...")
        self._pending_unlock = True
        for q in ("rtc", "cal_values"):
            if q not in self._cmd_q:
                self._cmd_q.insert(0, q)

    def _refresh_live_state(self):
        """Re-run the startup queries so the render has live data again.

        Unlocking is exactly the moment this is needed: every debug query the
        render depends on -- panel_status, trouble_memory, panel_features, the
        config reads -- returns NOTHING while the console is locked.  A panel
        that was locked when we connected therefore renders every screen from
        defaults: no alarm state, no badges, an empty icon strip.  That reads
        as a broken renderer and is really just missing data, so any unlock
        re-asks rather than leaving the controller holding nulls."""
        added = 0
        if self._pen_map is None:
            self._pen_read()
        for q in self.STARTUP_QUERIES:
            if q not in self._cmd_q:
                self._cmd_q.append(q)
                added += 1
        if added:
            self._log("unlock: re-queued %d live-state queries" % added)

    # ------------------------------------------------ auto-unlock + live data
    @staticmethod
    def _unlock_code(serial, day, month, year):
        """Daily rolling code = FNV-1a-32 over serial(BE) + day + month +
        year%100 + 12 34 56 78.  Depends only on the DATE (not the time)."""
        buf = [(serial >> 24) & 0xff, (serial >> 16) & 0xff, (serial >> 8) & 0xff, serial & 0xff,
               day & 0xff, month & 0xff, (year % 100) & 0xff, 0x12, 0x34, 0x56, 0x78]
        h = 0x811C9DC5
        for x in buf:
            h ^= x
            h = (h * 0x01000193) & 0xFFFFFFFF
        return h

    def _flash_features(self):
        """panel_feature_enables from an 8 MiB dump, when the loaded image is
        one.  The plain 0x7B8000 code image stops short of 0x7F1224, so this
        normally returns None and the bytes come off the wire instead."""
        try:
            raw = getattr(self.img, "data", None)
            if raw is None:
                raw = self.img
            if isinstance(raw, (bytes, bytearray)) and len(raw) >= 0x7F1224 + 0x40:
                blob = bytes(raw[0x7F1224:0x7F1224 + 0x40])
                if blob and set(blob) != {0xFF} and set(blob) != {0x00}:
                    return blob
        except Exception:
            pass
        return None

    # ---- console line parsers -------------------------------------------
    _RE_TROUBLE = re.compile(r"^\s*#(\d+)\s+Zone\s+\d+\s+\S+\s+(.+?)\s+"
                             r"(not restored|restored)\b"
                             r"(?:\s+(?:un)?ack'd\s+([0-9A-Fa-f]{8}))?")
    #: any `memory_dump` reply row: `007F10C0    01 00 ...`.  Generalises the
    #: old panel_feature_enables-only form so config_info reads land too.
    _RE_MEMROW = re.compile(r"^\s*(00[0-9A-F]{6})\s{2,}((?:[0-9A-F]{2} )+)")
    #: the same row, for any address rather than only the 0x00xxxxxx flash the
    #: config reads live in.  The live-text walk reads SDRAM at 0x0164xxxx /
    #: 0x016Axxxx, which `_RE_MEMROW` silently never matched -- a probe would
    #: bank nothing and give up after one read.
    #:
    #: The hex column is deliberately NOT parsed by the pattern.  A 16-byte row
    #: comes back with `|` between the four-byte groups --
    #:      01641660   00 00 00 00 | 01 00 00 00 | 8C 3C 69 01 | 00 00 00 00
    #: -- so a `((?:[0-9A-F]{2} )+)` capture stops dead at the first bar and
    #: banks four bytes out of sixteen.  That is what made the first live probe
    #: re-read one block and give up: the block could never fill.  Nothing had
    #: hit it before because every other `memory_dump` in the service asks for
    #: FOUR bytes, which is one group with no bar in it.  `_mem_row` splits the
    #: column instead, where the trailing ASCII can be cut off properly.
    _RE_MEMROW_ANY = re.compile(r"^\s*(0[0-9A-F]{7})\s{2,}([0-9A-F]{2}[ |].*)$")

    #: bytes per `memory_dump` reply row -- the cap that stops the trailing
    #: ASCII column being mistaken for more hex
    MEM_ROW_BYTES = 16

    @classmethod
    def _mem_row(cls, line):
        """``(address, [byte, ...])`` for one `memory_dump` reply row, or None.

        Tolerates the `|` group separators and drops the ASCII column, which
        the console sets off with a run of two or more spaces."""
        m = cls._RE_MEMROW_ANY.match(line)
        if not m:
            return None
        hexcol = re.split(r"\s{2,}", m.group(2).strip(), 1)[0]
        vals = []
        for tok in re.split(r"[\s|]+", hexcol):
            if len(tok) != 2:
                break
            try:
                vals.append(int(tok, 16))
            except ValueError:
                break
            if len(vals) >= cls.MEM_ROW_BYTES:
                break
        return (int(m.group(1), 16), vals) if vals else None
    #: the console stamps most pushed lines with the panel's uptime.  Two forms
    #: are in use -- `[0:38:26.96]` and the charger task's `CH[0:41:07.18]`.
    #: Uptime plus the RTC is what turns a trouble's raise TICK into the
    #: wall-clock time the alert list prints.
    _RE_UPTIME = re.compile(r"^\s*(?:[A-Z]{2})?\[(\d+):(\d\d):(\d\d)\.(\d\d)\]")
    _RE_FEATNAME = re.compile(r"^\s*([A-Z][A-Z_ ]+):\s+(ENABLED|disabled)\s+"
                              r"(VISIBLE|not visible)")
    _RE_FEATHEX = re.compile(r"^\s*(007F1[0-9A-F]{3})\s{2,}((?:[0-9A-F]{2} )+)")
    #: a config-field ECHO line.  When a config-backed toggle (chime, voice) is
    #: flipped -- by a GUI click OR an MCP touch, the panel echoes it either way
    #: -- the console prints the feature name and its new integer value, heavily
    #: space-indented, e.g. `                 chime_enabled           0`.  The
    #: WHOLE line (after strip) must be exactly `<name> <value>`: name lower-case
    #: `[a-z_]+`, value all digits, both anchored so it can never fire on other
    #: console chatter.  The name is then checked against CONFIG_FIELDS so ONLY
    #: known feature names update `_cfg`.  This is distinct from `_RE_FEATNAME`,
    #: which matches UPPER-CASE `NAME: ENABLED VISIBLE` panel_features lines.
    _RE_CFG_ECHO = re.compile(r"^\s*([a-z_]+)\s+(\d+)\s*$")
    _RE_WEATHER = re.compile(r"weather:\s+id\s+(\d+),\s+day of month\s+(\d+),"
                             r"\s+low\s+(-?\d+),\s+high\s+(-?\d+)")
    _RE_WEATHER_RAW = re.compile(r"weather\s+icon\s+0x([0-9A-Fa-f]+)\s+day\s+(\d+)"
                                 r"\s+low/high\s+(\d+)/(\d+)")
    _RE_MSGROW = re.compile(r"^\s*(\d\d)\s+(\d+)\s+\((\d+)/(\d+)\)\s+"
                            r"(\d\d):(\d\d):(\d\d)\s+(\d\d)/(\d\d)/(\d{4})")
    _RE_STATE_PUSH = re.compile(r"alarm_set_state:\s+(\S+)\s+-->\s+(\S+)")
    _RE_STATE_LOG = re.compile(r"ALARM_STATE_CHANGE\s+\(([A-Z_ ]+?)\s+-->\s+([A-Z_ ]+?)\)")
    _RE_TROUBLE_PUSH = re.compile(r"TROUBLE_MEMORY_UPDATED\s+\(([0-9A-Fa-f]{8})\s+"
                                  r"([0-9A-Fa-f]{8})\)")
    _RE_ARMED = re.compile(r"is_armed\s+(\d)")
    #: the handful of `panel_status` scalars the icon strip depends on
    _RE_PSTAT = re.compile(r"^\s*(AC_loss_filtered|AC_loss_instantaneous|"
                           r"phone_line_failure|panel_tamper|RF_jam_detect|"
                           r"sensor_test_in_progress|"
                           r"programming_mode_in_progress)\s+(\d+)\s*$")
    #: `panel_status`'s radio line: `radio_modem (type)              None (0)`.
    #: The number in the brackets is the member at 0x0100DAE0+0x2B0 (printed at
    #: 0x002AB4A8), which is the word InstallerToolboxScreen's `radio status`
    #: gate reads -- see RUNTIME_HIDES.  It is stashed under a plain key so it
    #: joins the rest of `_pstat`.
    _RE_RADIO_MODEM = re.compile(r"^\s*radio_modem \(type\)\s+\S+\s+\((\d+)\)\s*$")
    #: `panel_status`'s two board/receiver scalars, printed `%d (%s)` on the
    #: GC2E build and bare `%d` on GC2 (`sensor_hardware` only) -- both forms
    #: accepted.  They back the ToolboxScreen2 / ToolboxScreen3 constructor-tail
    #: gates: `gocontrol_hardware` is 0x0100DAE0+0x2C0, `sensor_hardware` is
    #: +0x2B4.  See RUNTIME_HIDES.  `sensor_hardware_baud_rate` cannot match --
    #: the name is followed by an underscore, not whitespace.
    _RE_HW = re.compile(r"^\s*(gocontrol_hardware|sensor_hardware)"
                        r"\s+(\d+)(?:\s+\(.*\))?\s*$")
    _RE_ZONE = re.compile(r"^Zone\s+(\d{2})\s+(.+?)\s\s+[0-9A-F]{8}\s+[0-9A-F]{8}"
                          r"\s+(OPEN|CLOSED|BYPASSED)\b")

    def _adopt_screen_read(self, hexbytes):
        """Adopt the id returned by `memory_dump SCREEN_ID_ADDR 4`.

        Defensive on every axis, because the whole point of the change is to
        stop showing a screen we are not sure about:

        * a pushed `SetScreen` always wins -- it is fresher than a query that
          was answered up to a second ago, and it is the authority this module
          has always followed;
        * an id the loaded firmware does not define is refused, not rendered.
          That covers a short/garbled reply, a panel running a different build
          from the BIN loaded in fwres, and the reply arriving before the
          console was unlocked;
        * any parse failure at all just returns, which leaves the explicit
          unknown state on screen.
        """
        if self._screen_known:
            return
        try:
            b = [int(x, 16) for x in hexbytes.split()]
            if len(b) < 2:
                return
            sid = b[0] | (b[1] << 8)      # little-endian; the id is 16 bits
        except Exception:
            return
        if sid not in self.by_id:
            self._log("current screen: %08X reads %d, which is not a screen id "
                      "in this image -- staying unknown" % (SCREEN_ID_ADDR, sid))
            return
        self._screen_known = True
        self._dim(sid)
        self._log("current screen: %d %s (read live from %08X)"
                  % (sid, self.name_by_id.get(sid, "?"), SCREEN_ID_ADDR))
        self._show_screen(sid, force=True)
        self._probe_later(LIVE_TEXT_DELAY_MS)

    def _parse_live(self, line):
        dirty = False
        said = line.strip()
        if said and not re.match(r"(CH)?\[\d+:", said) and not said.startswith(
                tuple(self._sent_words)):
            self._unanswered = 0       # a reply, not chatter and not our echo
            if self._deaf:
                self._deaf_end()
        if self._pen and self._pen_map is None:
            self._pen_row(line)
        # --- the live screen id, read out of SDRAM at connect time ---------
        # (_RE_SCREEN_MEM is a per-image fact; None for an unrecognised image)
        m = _RE_SCREEN_MEM.match(line) if _RE_SCREEN_MEM else None
        if m:
            self._adopt_screen_read(m.group(1))
        m = re.search(r"Serial Number\s+([0-9A-Fa-f]{8})", line)
        if m:
            self._auto_serial = int(m.group(1), 16)
            self._maybe_unlock()
        m = re.search(r"RTC\s+(\d\d)/(\d\d)/(\d{4})\s+(\d\d):(\d\d):(\d\d)"
                      r"(?:\s+DOW\s+(\d))?", line)
        if m:
            mo, da, yr, hh, mi, ss = (int(x) for x in m.groups()[:6])
            self._rtc_base = (yr, mo, da, hh, mi, ss)
            self._rtc_mono = time.monotonic()
            # the panel's own day-of-week wins over anything we compute
            self._rtc_dow = int(m.group(7)) if m.group(7) is not None else None
            self._maybe_unlock()
            dirty = True
        # battery streams continuously: "... Battery Problem   No Battery  11707 mV"
        m = re.search(r"Battery\s+(?:Problem\s+)?(.*?)\s+(\d+)\s*mV", line)
        if m:
            self._battery = "%s %smV" % (m.group(1).strip() or "OK", m.group(2))
            dirty = True

        # --- panel_status scalars (drive the status-icon strip) ----------
        m = self._RE_PSTAT.match(line)
        if m:
            try:
                self._pstat[m.group(1)] = int(m.group(2))
                dirty = True
            except ValueError:
                pass
        m = self._RE_RADIO_MODEM.match(line)
        if m:
            try:
                self._pstat["radio_modem_type"] = int(m.group(1))
                dirty = True
            except ValueError:
                pass
        m = self._RE_HW.match(line)
        if m:
            try:
                self._pstat[m.group(1)] = int(m.group(2))
                dirty = True
            except ValueError:
                pass

        # --- alert / trouble badge -------------------------------------
        # The badge is the TOTAL number of `not restored` trouble-memory
        # entries.  No filtering of any kind.
        #
        # LIVE_DATA s3 claimed active-troubles-EXCEPT-/loss of supervision$/i,
        # giving 2.  The panel LCD shows 4 -- and that document itself admits
        # (s9 note 6) "the badge value was inferred, not read off the screen".
        # The panel wins.  The `TROUBLE_MEMORY_UPDATED (aaaaaaaa bbbbbbbb)`
        # pair was misread as (displayed, total); the panel's own event log
        # disproves that, because arg1 is 2 in BOTH of these:
        #
        #   00:00:03.43  TROUBLE_MEMORY_UPDATED (00000002  00000003)
        #   00:00:07.19  TROUBLE_MEMORY_UPDATED (00000002  00000004)
        #
        # At 3.43 s only three troubles existed and only ONE of them
        # (Panel Tamper) was non-supervision -- a "displayed" field would have
        # read 1, not 2.  arg1 is a constant event sub-type; arg2 tracks the
        # running TOTAL (3 -> 4), which is the number on the badge.
        m = self._RE_TROUBLE.match(line)
        if m:
            slot = int(m.group(1))
            desc, active = m.group(2).strip(), (m.group(3) == "not restored")
            tick = int(m.group(4), 16) if m.group(4) else None
            if getattr(self, "_trouble_dump", False):
                # first row of a fresh `trouble_memory` reply: the old table is
                # stale.  A trouble the panel has CLEARED (a reboot clears the
                # transient ones) is not restated as `restored` -- it simply
                # stops being printed -- so a merge can never drop it and the
                # entry lives forever.  That is what left AlertsScreen 9 saying
                # "new alerts (4)" over a 3-row list, and left a battery icon on
                # the status strip after the battery trouble had gone.
                self._trouble_dump = False
                self._trouble_rows = []
                self._troubles = {}
            # keep the slot order the panel prints: the alert list is drawn in
            # trouble_memory order, which both real captures confirm.
            self._trouble_rows = [r for r in self._trouble_rows if r[0] != slot]
            self._trouble_rows.append((slot, desc, active, tick))
            self._trouble_rows.sort()
            # Derive BOTH the description map and the badge from the row table,
            # so the count, the alert rows and the status-strip icons are always
            # the same set of facts.  `_troubles` used to be keyed by
            # DESCRIPTION while the rows were keyed by SLOT: a re-dump that
            # reused a slot replaced the row but left the old description
            # behind, and the two disagreed.
            self._troubles = {d: a for _s, d, a, _t in self._trouble_rows}
            self._alerts = sum(1 for _s, _d, a, _t in self._trouble_rows if a)
            dirty = True
        # The panel pushes (subtype, total) on every change.  Trouble memory has
        # just MOVED, so the right response is to re-read it: the push carries a
        # running total that includes entries the list does not draw, and taking
        # it as the badge is what desynchronised the count from the rows.  Only
        # fall back to the pushed number while we have no row table at all.
        m = self._RE_TROUBLE_PUSH.search(line)
        if m:
            if self._trouble_rows:
                if "trouble_memory" not in self._cmd_q:
                    self._cmd_q.append("trouble_memory")
            else:
                self._alerts = int(m.group(2), 16)
            dirty = True

        # --- alarm-memory badge ----------------------------------------
        if "alarm memory is clear" in line.lower():
            self._alarms = 0
            dirty = True

        # --- message badge (`user_messages`: 32 slots) -------------------
        m = self._RE_MSGROW.match(line)
        if m:
            slot = int(m.group(1))
            used = not (m.group(2) == "0" and m.group(10) == "0000")
            self._msg_slots[slot] = used
            self._messages = sum(1 for v in self._msg_slots.values() if v)
            self._unread = self._messages       # no separate read flag is exposed
            dirty = True

        # NOTE: the `users` census is deliberately NOT parsed here.  See
        # `_parse_users_reply` for why a line-stream regex was the wrong tool.

        # --- feature flags ---------------------------------------------
        m = self._RE_FEATNAME.match(line)
        if m:
            name = m.group(1).strip()
            self._feat_named[name] = (m.group(2) == "ENABLED", m.group(3) == "VISIBLE")
            dirty = True
        m = self._RE_FEATHEX.match(line)
        if m and m.group(1) == "007F1224":
            try:
                self._feat_bytes = bytes(int(b, 16) for b in m.group(2).split())
                dirty = True
            except Exception:
                pass

        # --- any memory_dump row: keep the config_info bytes ---------------
        m = self._RE_MEMROW.match(line)
        if m:
            try:
                addr = int(m.group(1), 16)
                vals = [int(v, 16) for v in m.group(2).split()]
                for k, v in enumerate(vals):
                    off = addr + k - CONFIG_INFO_ADDR
                    if 0 <= off < 0x400:
                        self._cfg[off] = v
                        dirty = True
            except Exception:
                pass

        # --- config-field echo: a toggle was flipped on the panel -----------
        # `memory_dump` populates `_cfg` once at connect but is NOT re-issued
        # after a toggle, so without this branch `_cfg` stays stale, the
        # render key (which includes `tuple(sorted(self._cfg.items()))`) does
        # not move, and the cache returns the OLD checkbox image.  The panel
        # echoes every config-backed toggle on the console regardless of who
        # pressed the checkbox, so catching the echo here makes the redraw
        # deterministic for BOTH the GUI-click and MCP-touch paths.  If the
        # panel prints old-then-new, each line is processed in order and the
        # LAST assignment -- the new state -- wins.
        m = self._RE_CFG_ECHO.match(line)
        if m and m.group(1) in CONFIG_FIELDS:
            self._cfg[CONFIG_FIELDS[m.group(1)]] = int(m.group(2))
            dirty = True

        # --- the history-filter enable mask, if this row carries it -------
        # The reply row for this SDRAM address is NOT matched by `_RE_MEMROW`
        # (which is scoped to the 0x00xxxxxx flash config lives in), so it is
        # parsed with the general `_mem_row` splitter.  The read is normally
        # driven from the render path (`_ensure_filter_mask`), whose reply also
        # streams through here; decoding it in both places is idempotent.
        if FILTER_FACTS.get("SystemHistoryFilterScreen"):
            row = self._mem_row(line)
            if row:
                old = self._filter_mask
                if self._take_filter_row(*row) and self._filter_mask != old:
                    dirty = True
        if self._text_probe:
            try:
                if self._probe_line(line):
                    dirty = True
            except Exception as e:
                self._probe_cancel()
                self._log("live text: %s" % e)

        # a press on the panel's own screen: look at what it did, as we do for
        # our own presses
        if "UI OS Message forward:" in line and self._probe_timer is None:
            self._probe_later(LIVE_PRESS_DELAY_MS)

        # --- panel uptime, for the alert rows' wall-clock stamps -----------
        m = self._RE_UPTIME.match(line)
        if m:
            h, mi, s, cs = (int(x) for x in m.groups())
            self._uptime = h * 3600 + mi * 60 + s + cs / 100.0
            self._uptime_mono = time.monotonic()

        # --- alarm state / status bar ----------------------------------
        m = self._RE_STATE_PUSH.search(line) or self._RE_STATE_LOG.search(line)
        if m:
            self._alarm_state = m.group(2).strip()
            if self._alarm_state.upper().startswith("ARMED"):
                self._is_armed = True
                self._armed_known = True
            elif self._alarm_state.upper() in ("READY", "NOT_READY", "DISARMED"):
                self._is_armed = False
                self._armed_known = True
            dirty = True
        # `alarm_eeprom_info` prints "is_armed  N" on demand, so this is the
        # one armed-state source that works on a connection opened long after
        # boot (the ALARM_STATE_CHANGE lines only stream during startup).
        m = self._RE_ARMED.search(line)
        if m:
            self._is_armed = (m.group(1) != "0")
            self._armed_known = True
            dirty = True

        # --- zones: drives the arm button's green/yellow state ----------
        m = self._RE_ZONE.match(line)
        if m:
            self._zones[int(m.group(1))] = m.group(3)
            dirty = True

        # --- weather ----------------------------------------------------
        m = self._RE_WEATHER.search(line)
        if m:
            self._weather = {"id": int(m.group(1)), "dom": int(m.group(2)),
                             "low": int(m.group(3)), "high": int(m.group(4))}
            dirty = True
        elif self._weather is None:
            m = self._RE_WEATHER_RAW.search(line)
            if m:                              # panel_misc raw form: degF = raw-107
                self._weather = {"id": int(m.group(1), 16), "dom": int(m.group(2)),
                                 "low": int(m.group(3)) - 107,
                                 "high": int(m.group(4)) - 107}
                dirty = True

        if dirty:
            self._live_status_line()
            self._rerender()

    def _live_status_line(self):
        bits = []
        if self._alarm_state:
            bits.append("state %s%s" % (self._alarm_state,
                                        "" if self._ready_to_arm() is not False
                                        else " (zone open)"))
        if self._alerts is not None:
            bits.append("alerts %d" % self._alerts)
        if self._alarms is not None:
            bits.append("alarms %d" % self._alarms)
        if self._messages is not None:
            bits.append("msgs %d" % self._messages)
        if self._feat_bytes:
            hidden = [n for i, n in FEATURE_NAME.items()
                      if not (feature_enabled(self._feat_bytes, i)
                              or feature_visible(self._feat_bytes, i))]
            if hidden:
                bits.append("hidden " + ",".join(hidden))
        if self._weather:
            bits.append("wx %d/%dF day %d" % (self._weather["low"],
                                              self._weather["high"],
                                              self._weather["dom"]))
        if self._battery:
            bits.append(self._battery)
        self.livestat.set("live: " + ("  |  ".join(bits) if bits else "(no panel data)"))

    def _maybe_unlock(self):
        if self._pending_unlock and self._auto_serial and self._rtc_base:
            yr, mo, da = self._rtc_base[0], self._rtc_base[1], self._rtc_base[2]
            code = self._unlock_code(self._auto_serial, da, mo, yr)
            self._pending_unlock = False
            self._log("auto-unlock: serial %08X  date %02d/%02d/%04d  code %08X"
                      % (self._auto_serial, mo, da, yr, code))
            self._send("unlock %08x" % code)
            # everything queued BEFORE the unlock went out to a locked console
            # and came back empty; ask again now that it will answer.
            self._refresh_live_state()

    def _clock_tick(self):
        if self._rtc_base and self._rtc_mono is not None:
            self._rerender()                      # cheap: no-op unless the key moved
            if self.port and (time.monotonic() - self._rtc_mono) > 60:
                self._send("rtc")                 # periodic date/time resync
                self._send("trouble_memory")      # refresh alert count
        self.after(1000, self._clock_tick)

    def _current_clock(self):
        try:
            yr, mo, da, hh, mi, ss = self._rtc_base
            base = datetime.datetime(yr, mo, da, hh, mi, ss)
        except (ValueError, TypeError):
            return None
        return base + datetime.timedelta(seconds=time.monotonic() - self._rtc_mono)

    # ================================================================== live
    # Everything below turns panel state into a screen dict compose() can draw.
    # ==================================================================
    def _live_on(self):
        try:
            return bool(self.live_var.get())
        except Exception:
            return True

    def _feature_show(self, query, idx):
        """True / False / None(unknown) for one FeatureEnabled/Visible gate.

        The console `panel_features` names are ground truth where a name exists;
        the byte table is the fallback and covers index 8, which the console
        never names."""
        name = FEATURE_NAME.get(idx)
        if name and name in self._feat_named:
            en, vis = self._feat_named[name]
            return vis if query == "visible" else en
        fn = feature_visible if query == "visible" else feature_enabled
        return fn(self._feat_bytes, idx)

    def _runtime_show(self, key):
        """True / False / None(unknown) for one RUNTIME_HIDES predicate.

        Each key is one decoded constructor-tail condition; see the RUNTIME_HIDES
        commentary for the disassembly behind it.  None is returned whenever the
        live value the firmware reads has not reached us, so an unknown never
        removes a control."""
        if key == "ui_test_mode":
            # 0x01641684, written only by the COMMAND_UI_DEBUG message handler
            # at 0x00339A28.  fwres never sends it, so it is 0 for us -- not an
            # unknown, a decided False.
            return False
        if key == "toolbox_installer_test":
            fb = self._feat_bytes
            if not fb or len(fb) <= TOOLBOX_TEST_FEATURE_BYTE:
                return None
            return not fb[TOOLBOX_TEST_FEATURE_BYTE]
        if key in ("zwave_any_device", "zwave_rules"):
            # ZWaveHomeScreen's two compound gates; see RUNTIME_HIDES
            devs = [self._feature_show("enabled", i) for i in (5, 6, 7)]
            if any(d is None for d in devs):
                return None
            any_dev = any(devs)
            if key == "zwave_any_device":
                return any_dev
            rules = self._feature_show("enabled", 0)
            if rules is None:
                return None
            return bool(rules) and any_dev
        if key in ("installer_test_running", "installer_test_idle"):
            test = self._pstat.get("sensor_test_in_progress")
            if test is None:
                return None
            return bool(test) if key == "installer_test_running" else not test
        if key == "radio_modem":
            gsm = self._feature_show("enabled", 3)
            if gsm is False:
                return False                   # short-circuits before the read
            kind = self._pstat.get("radio_modem_type")
            if kind is None:
                return None
            return gsm is True and bool(kind)
        if key == "eb_available":
            # 0x0004B4C8 -- see RUNTIME_HIDES.  `sensor_hardware` (the word
            # 0x0100DAE0+0x2B4, `panel_status`) must be 4 or 0x0B before the
            # panel-data table at 0x007F12A4 is even consulted, so a value we
            # HAVE read and that is neither decides False on its own.  A value
            # in the set leaves us needing that table, which fwres does not
            # read -- unknown, so the control stays.
            hw = self._pstat.get("sensor_hardware")
            if hw is None:
                return None
            return None if hw in (4, 0x0B) else False
        if key == "gocontrol_touch_calibrate":
            # 0x003EBC68 -- `calibrate touch-screen` goes when
            # gocontrol_hardware == 3 (the GC2.1 board).
            hw = self._pstat.get("gocontrol_hardware")
            if hw is None:
                return None
            return hw != 3
        if key == "ctor_removed":
            # the constructor Add()s the control and Remove()s it again with
            # no condition at all, and no other method of the class ever puts
            # it back.  A decided False, not an unknown.
            return False
        if key == "display_lit_always":
            # DisplayLitScreen's ctor tail: SetChildVisible(`always`,
            # config_info+0x28F != 0)  (GC2 0x003E0C84, GC2E 0x003A62AC).
            # Unread -> None -> keep the design-time button.
            v = self._cfg.get(DISPLAY_LIT_ALWAYS_OFF)
            return None if v is None else bool(v)
        return None

    # ------------------------------------------------- stateful toggle buttons
    def _config_field(self, name):
        """One `config_info` flag as True / False / None(not read yet).

        The byte comes from the read-only `memory_dump` of CONFIG_READS issued
        at connect.  None is the honest answer before the reply lands, and it
        is what keeps `_apply_toggles` from inventing a state."""
        off = CONFIG_FIELDS.get(name)
        if off is None:
            return None
        v = self._cfg.get(off)
        return None if v is None else bool(v)

    def _config_value(self, off, width=1):
        """The little-endian `config_info` integer of `width` bytes at `off`,
        or None if any byte has not been read yet.  `_config_field` is the
        boolean view of one byte; this is the wider read the DisplayLit
        backlight timeout (a uint16) needs."""
        v = 0
        for k in range(width):
            b = self._cfg.get(off + k)
            if b is None:
                return None
            v |= b << (8 * k)
        return v

    # ------------------------------------------------- live widget text
    def _screen_by_vtable(self):
        """`{vtable: screen_id}` for every catalogued screen.

        Built from the loaded image, not from a file, so it can never describe
        a different firmware than the one being rendered.  A vtable shared by
        two screens would make the identity ambiguous, so the FIRST id wins and
        the clash is logged rather than silently resolved; there are none in
        V1.19.3.1."""
        cached = getattr(self, "_vt_cache", None)
        if cached is not None:
            return cached
        cached, clash = {}, []
        for sid, sc in sorted(self.by_id.items()):
            vt = sc.get("vtable")
            if not isinstance(vt, int) or not vt:
                continue
            if vt in cached:
                clash.append((vt, cached[vt], sid))
                continue
            cached[vt] = sid
        if clash:
            self._log("screen vtable clashes (identity ambiguous): %r" % (clash,))
        self._vt_cache = cached
        return cached

    def _dialog_by_vtable(self):
        """`{vtable: class name}` for every class that can be a modal.

        Generated from the loaded image like `_screen_by_vtable`.  It used to be
        DISJOINT from that map, and the S2 bootstrapping modals broke that: on
        the GC2E build `ZWaveS2DSKAuthScreen` / `ZWaveS2KeysRequestScreen` /
        `ZWaveS2DisplayRequestScreen` are real screens (ids 127 / 126 / 128) AND
        are presented in the modal slot over another screen -- observed live with
        the DSK keypad in manager+0x04 while manager+0x08 still read 6.

        Overlap is safe because neither map is ever consulted for the other's
        slot: this one is applied only to the modal pointer at manager+0x04, and
        `_screen_by_vtable` only to the presented object at manager+0x00 (and
        there only as a log-only crosscheck that never overrules the manager).
        Do not "restore" disjointness by dropping these -- the panel really does
        use one class both ways."""
        cached = getattr(self, "_dlg_cache", None)
        if cached is not None:
            return cached
        cached = {}
        try:
            fw = self._fw_analysis()
            for nm, cl in fw.classes.items():
                if not (nm.endswith(DIALOG_CLASS_SUFFIX) or nm in DIALOG_CLASS_EXTRA):
                    continue
                vt = getattr(cl, "vtable", None)
                if isinstance(vt, int) and vt:
                    cached[vt] = nm
        except Exception:
            cached = {}
        self._dlg_cache = cached
        return cached

    def _dialog_screen(self, cls):
        """The whole synthetic screen dict for a modal class, ctor re-run.

        `_run_control` keeps only `widgets`, which is all a spliced-in control
        needs.  A modal needs the rest of it: `self_rect` says how much of the
        panel it covers and `background_bitmap` is the texture it lays down
        first.  Both come back from the same `_make_screen` call, so this is
        the same recovery with nothing thrown away.

        What the re-run says about the two classes there are real captures for:
        MessageDialog and ProgrammingSummaryScreen both report
        `self_rect [0,0,479,271]` and `background_bitmap 8298 texture_backgro`
        -- FULL SCREEN and opaque.  `build/now59.png` and `build/summary.png`
        agree: neither shows one pixel of the screen underneath.  So the
        "would compose() erase what is beneath it" worry has an answer for
        these two -- erasing is what the panel does.  `_paint_dialog` still
        clips to `self_rect` rather than assuming it, so a modal that really
        is a panel gets treated as one.

        Cached alongside `_run_control`'s entries under a distinct key."""
        key = ("<dialog>", cls, 0)
        cache = getattr(self, "_ctl_cache", None)
        if cache is None:
            cache = self._ctl_cache = {}
        if key in cache:
            return cache[key]
        out = None
        try:
            fw = S.analyze(self.img)
            prop = S._Prop(fw.data, fw.code_lo, fw.code_hi)
            prop.child_fields = S._child_field_provider(fw, prop)
            resname = {}
            for e in fw.img.entries():
                r = getattr(e, "resource_id", None)
                if isinstance(r, int):
                    resname[r] = getattr(e, "name", "?")
            c = fw.classes.get(cls)
            if c and getattr(c, "ctors", None):
                ctor = c.ctors[0]
                tr = S._run_class(fw, prop, ctor, binds={"a1": 0, "a2": 0})
                out = S._make_screen(fw, prop, c, ctor, tr, {}, resname,
                                     self.lcd_w, self.lcd_h)
        except Exception:
            out = None
        cache[key] = out
        return out

    def _dialog_text_walk(self, mem=None):
        """``({dialog design-time widget index: live string}, want)`` for the
        modal that is up.

        MessageDialog / ProgrammingSummaryScreen fill their title and body
        boxes by SetText AFTER the constructor runs, so `_dialog_screen`'s ctor
        re-run draws them empty (see `_paint_dialog`).  The live strings live
        only in the panel's own dialog object, whose address the modal probe
        recorded in ``self._dialog[1]``.  This walks that object's PEG child
        tree exactly as `_live_alltext_walk` walks a screen's -- matching each
        live text widget to the dialog's design-time widget BY RECT, the honest
        anchor -- and reads its +0x58 string.  Only a design-time box the ctor
        left BLANK is filled, so a button's static label is never overwritten.

        Pure: issues no console traffic, records the blocks it still needs in
        `want`, so the offline harness replays it against a saved heap.  Verified
        against `build/gc2e/heap_disablesounder.bin` (MessageDialog at
        0x016BE154): title 'Disable Sounder?', body 'Press OK to disable ...'."""
        dlg = getattr(self, "_dialog", None)
        if not dlg:
            return {}, []
        cls, obj = dlg[0], dlg[1]
        if mem is None:
            mem = self._mem
        quick = self._dialog_quick_walk(cls, obj, mem)
        if quick is not None:
            return quick
        raw, ptr, want = self._mem_reader(mem)
        if not obj or raw(obj, THING_OBJ_BYTES) is None:
            return {}, want
        # confirm the live object really is this dialog class before trusting a
        # single byte of it -- a stale modal pointer reads someone else's heap
        if ptr(obj + WIDGET_VTABLE_OFF) != WIDGET_VTABLE.get(cls):
            return {}, []
        ws = self._dialog_widgets(cls)
        if not ws:
            return {}, []
        # blank text boxes only, by rect: the title and body, never the buttons
        # -- unless this class is one whose boxes are all runtime-owned, where a
        # ctor placeholder ("0" on the S2 DSK lines) must lose to the live value.
        take_all = cls in DIALOG_LIVE_TEXT_ALL
        by_rect = {}
        for i, w in enumerate(ws):
            r = w.get("rect")
            if (r and w.get("kind") in self.TEXT_CLASSES
                    and (take_all
                         or not any(t.get("text")
                                    for t in (w.get("strings") or [])))):
                by_rect.setdefault(tuple(r), i)
        if not by_rect:
            return {}, []
        text_vts = {WIDGET_VTABLE[c] for c in self.TEXT_CLASSES
                    if c in WIDGET_VTABLE}
        found, stack = {}, [(obj, 0)]
        while stack:
            o, depth = stack.pop()
            if depth >= self.TEXT_WALK_DEPTH:
                continue
            kids = self._peg_children(raw, ptr, o)
            if kids is None:
                return {}, want                # need more; caller re-runs
            for k in kids:
                vt = ptr(k + WIDGET_VTABLE_OFF)
                if vt is None:
                    return {}, want
                stack.append((k, depth + 1))
                if vt not in text_vts:
                    continue
                r = self._peg_rect(raw, k)
                if r is None:
                    return {}, want
                ix = by_rect.get(tuple(r))
                if ix is None:
                    continue                   # no blank design-time twin: skip
                t = self._peg_text(raw, ptr, k)
                if t:
                    found[ix] = t
        return found, want

    def _dialog_quick_walk(self, cls, obj, mem):
        """``(texts, want)`` for a pop-up whose object points straight at its
        parts (progfields.OTHER_SCREENS), or None to walk its tree instead.

        Also learns `_dialog_state`: which optional buttons are really up --
        MessageDialog builds ok/cancel/yes/no/retry on top of each other and
        shows two -- and ProgrammingSummaryScreen's "save changes" tick."""
        spec = PF.OTHER_SCREENS.get(cls)
        if cls not in ("MessageDialog", "ProgrammingSummaryScreen") or (
                not spec or not obj):
            return None
        raw, ptr, want = self._mem_reader(mem)
        vt = raw(obj + WIDGET_VTABLE_OFF, 4)
        if vt is None:
            return {}, want
        if struct.unpack("<I", vt)[0] != WIDGET_VTABLE.get(cls):
            return None
        off, n = spec["state"]
        if raw(obj + off, n) is None:
            return {}, want
        hidden = set()
        for m, wid in spec["buttons"].items():
            q = ptr(obj + m)
            if not q:
                return None
            idb = raw(q + PF.WIDGET_FLAGS, 8)
            if idb is None:
                return {}, want
            if struct.unpack_from("<H", idb, 4)[0] != wid:
                return None                    # not the layout we know
            if not idb[0] & 1:
                hidden.add(wid)
        tick = None
        if cls == "ProgrammingSummaryScreen" and SCREEN_OBJ_PTR in (
                SAVE_FLAG_ADDR):
            b = raw(SAVE_FLAG_ADDR[SCREEN_OBJ_PTR], 1)
            if b is None:
                return {}, want
            tick = {0: False, 1: True}.get(b[0])
        self._dialog_state = (obj, frozenset(hidden), tick)
        out = {}
        if spec.get("texts"):
            by_xy = {}
            for i, w in enumerate(self._dialog_widgets(cls)):
                if w.get("rect") and w.get("kind") in self.TEXT_CLASSES:
                    by_xy.setdefault(tuple(w["rect"][:2]), i)
            for m in spec["texts"]:
                q = ptr(obj + m)
                if not q:
                    return None
                if raw(q, THING_OBJ_BYTES) is None:
                    return out, want
                ix = by_xy.get(tuple(self._peg_rect(raw, q)[:2]))
                if ix is None:
                    return None
                t = self._peg_text(raw, ptr, q)
                if want:
                    return out, want
                if t:
                    out[ix] = t
        return out, want

    def _dialog_hidden(self, dlg):
        """Ids of the pop-up's buttons that are not up.  A MessageDialog's are
        all held back until the panel has said which: a wrong "ok" drawn over
        "yes" is worse than a short wait."""
        st = self._dialog_state
        if st and dlg and st[0] == dlg[1]:
            return st[1]
        if dlg and dlg[0] == "MessageDialog" and self._stages:
            return frozenset(PF.OTHER_SCREENS["MessageDialog"][
                "buttons"].values())
        return frozenset()

    _dialog_state = None               # (object, hidden button ids, tick)
    _dialog_drawn = None

    def _dialog_text_publish(self, obj, texts):
        """Adopt a dialog-text probe result, keyed to the object it came from."""
        self._dialog_text = (obj, dict(texts or {}))
        self._render_cache = (None, None)      # force a repaint with the text

    def _apply_dialog_text(self, dlg, sc):
        """Return `sc` with the live title/body strings written into the modal's
        blank boxes AND its UP pager removed when it is a scrolled list dialog.

        The title/body fill only happens when a probe has resolved them for THIS
        dialog object.  The UP-pager removal is unconditional for any dialog that
        builds one: a modal list appears at the TOP of its list, so its UP arrow
        is not shown -- the same 'UP is never on the first page' rule
        `_pager_hide` applies to list screens, confirmed by
        060_DeviceSummaryDialog2_real.png (DOWN pager only) and by the live
        object (the UP button's PEG visibility flag is clear)."""
        dt = getattr(self, "_dialog_text", None)
        ws0 = sc.get("widgets") or []
        up = self._pager_buttons(ws0, (self.PAGER_UP,))
        has_text = bool(dt and dlg and dt[0] == dlg[1] and dt[1])
        hidden = self._dialog_hidden(dlg)
        st = self._dialog_state
        tick = st[2] if st and dlg and st[0] == dlg[1] else None
        if not up and not has_text and not hidden and tick is None:
            return sc
        sc = copy.deepcopy(sc)
        ws = sc.get("widgets") or []
        if has_text:
            for ix, t in dt[1].items():
                if 0 <= ix < len(ws) and t:
                    self._set_text(ws[ix], t)
        for i in [i for i, w in enumerate(ws)
                  if w.get("widget_id") in hidden]:
            for k in self._subtree(ws, i):
                self._blank(ws[k])
        if tick is not None:
            for w in ws:
                pair = TOGGLE_PAIR.get((w.get("bitmaps") or [None])[0])
                if pair:
                    w["bitmaps"] = [pair[1] if tick else pair[0]] + list(
                        w["bitmaps"][1:])
                    w["bitmap_names"] = []
        for ix in up:                          # detach the first-page UP pager
            if 0 <= ix < len(ws):
                self._blank(ws[ix])
        return sc

    def _dialog_widgets(self, cls):
        """The modal's widgets, from re-running its constructor.

        Every one of these classes has exactly one ctor and it takes no
        geometry from its caller, so the re-run yields the real rects, widget
        ids and labels -- MessageDialog comes back with 1002 `ok`, 1003
        `cancel`, 1006 `yes`, 1007 `no`, 1008 `retry`.  Same recovery
        `_splice_controls` and `_env_pages` use.  Cached by `_run_control`."""
        sc = self._dialog_screen(cls)
        if sc:
            return sc.get("widgets") or []
        return self._run_control(cls, 0, 0) or []

    def dialog_buttons(self):
        """[(widget_id, label, rect)] for the modal on screen, or [].

        This is what makes a pop-up dismissable: its controls belong to the
        dialog class, not to the screen underneath, so they are absent from
        that screen's button map and nothing on the panel can be clicked until
        they are published."""
        dlg = getattr(self, "_dialog", None)
        if not dlg:
            return []
        out = []
        ws = self._dialog_widgets(dlg[0])
        hidden = self._dialog_hidden(dlg)
        for i, w in enumerate(ws):
            wid = w.get("widget_id")
            r = w.get("rect")
            if (not isinstance(wid, int) or not wid or not r
                    or wid in hidden):
                continue
            lab = ""
            for k in (list(w.get("children") or []) + [i]):
                if 0 <= k < len(ws):
                    for t in (ws[k].get("strings") or []):
                        if t.get("text"):
                            lab = t["text"]
                            break
                if lab:
                    break
            out.append((wid, lab, list(r)))
        return out

    @staticmethod
    def _mem_reader(mem):
        """`(raw, ptr, want)` over a {address: byte} map.

        `raw`/`ptr` return None for anything not yet read, recording the
        16-aligned block needed in `want`; `ptr` returns 0 for a value that is
        not a plausible SDRAM address, which covers freed-heap poison
        (0xBBBBBBBB) without a special case."""
        want = []

        def raw(a, n):
            if a is None:
                # per-image fact unresolved (unrecognised image) -- nothing to
                # read and nothing to request; the walk converges empty
                return None
            gone = [k for k in range(n) if (a + k) not in mem]
            if gone:                           # ask only for what is missing
                lo = (a + gone[0]) & ~0xF
                want.append((lo, ((a + gone[-1] + 1 - lo) + 0xF) & ~0xF))
                return None
            return bytes(mem[a + k] for k in range(n))

        def ptr(a):
            b = raw(a, 4)
            if b is None:
                return None
            v = struct.unpack("<I", b)[0]
            return v if SDRAM_LO <= v < SDRAM_HI else 0

        return raw, ptr, want

    def _screen_id_walk(self, mem=None):
        """``(screen_id, previous_id, want)`` for the screen actually presented.

        ONE 16-byte read of the navigation manager -- see the SCREEN IDENTITY
        note.  `screen_id` is None when the read cannot finish or names no
        catalogued screen; an unknown falls back to `0x0103CDDC` and never
        blanks the UI.

        The screen object's own `+0x48` id and its vtable are checked against
        the manager whenever those bytes happen to be banked already (they are
        during a live-text probe, so the check costs nothing); a disagreement is
        logged and changes nothing.  The manager stays the single authority."""
        if mem is None:
            mem = self._mem
        raw, _ptr, want = self._mem_reader(mem)
        hdr = raw(SCREEN_OBJ_PTR, 0x10)
        if hdr is None:
            return None, None, None, want
        obj, modal, cur, prev = struct.unpack("<4I", hdr)
        sid = cur if cur in self.by_id else None
        under = prev if prev in self.by_id else None
        if sid is not None and SDRAM_LO <= obj < SDRAM_HI:
            self._screen_id_crosscheck(mem, obj, sid)
        dialog = None
        if SDRAM_LO <= modal < SDRAM_HI:
            vt = raw(modal + WIDGET_VTABLE_OFF, 4)
            if vt is None:
                return sid, under, None, want
            cls = self._dialog_by_vtable().get(struct.unpack("<I", vt)[0])
            if cls:                            # a stale pointer resolves to no
                dialog = (cls, modal)          # class and is ignored
        return sid, under, dialog, []

    def _screen_id_crosscheck(self, mem, obj, sid):
        """Log-only agreement check on the presented object.  Never overrules."""
        try:
            raw, _ptr, _w = self._mem_reader(dict(mem))
            b = raw(obj + SCREEN_OBJ_ID, 2)
            if b is not None:
                own = struct.unpack("<H", b)[0]
                name = self.name_by_id.get(sid)
                if own != self.id_by_name.get(LF.BUILT_AS.get(name, name)):
                    self._log("screen identity: manager says %d but the object "
                              "at 0x%08X carries %d at +0x48" % (sid, obj, own))
            b = raw(obj + WIDGET_VTABLE_OFF, 4)
            if b is not None:
                vt = struct.unpack("<I", b)[0]
                got = self._screen_by_vtable().get(vt)
                if got is not None and got != sid:
                    self._log("screen identity: manager says %d but the object "
                              "at 0x%08X has screen %d's vtable 0x%08X"
                              % (sid, obj, got, vt))
        except Exception:
            pass

    def _live_text_walk(self, sid, mem=None):
        """Walk the SDRAM chain for `sid` over whatever `mem` already holds.

        Returns ``(texts, want)``: the strings resolved so far, and the blocks
        still needed.  Pure -- it issues no console traffic, so the same code
        runs against a saved dump in `build/walk58.py`.

        `mem` defaults to `self._mem`, the GUI path's accumulator.  `mcpsvc`
        passes its OWN dict: it drives the probe synchronously from a worker
        thread and must not share mutable state with the Tk thread to do it.

        Every hop is checked: a pointer outside SDRAM, a vtable that is not the
        class we expect, or an empty string all abandon that widget and leave
        the design-time text in place.  A vtable mismatch on the SCREEN object
        abandons everything, because it means the panel has moved to a screen
        other than the one we are rendering and anything read would belong to
        someone else."""
        table = LIVE_TEXT.get(sid)
        if not table:
            return {}, []
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr:
            return {}, want
        # one block covers the object's own id, its vtable and every member hop
        if raw(scr + SCREEN_OBJ_ID, LIVE_TEXT_HDR) is None:
            return {}, want
        if struct.unpack("<H", raw(scr + SCREEN_OBJ_ID, 2))[0] != sid:
            return {}, []                      # panel is elsewhere; read nothing
        texts = {}
        for ix, (hops, cls) in sorted(table.items()):
            p = scr
            for h in hops:
                p = ptr(p + h)
                if not p:
                    break
                if raw(p + WIDGET_VTABLE_OFF, 0x10) is None:
                    p = None
                    break
            if not p or ptr(p + WIDGET_VTABLE_OFF) != WIDGET_VTABLE.get(cls):
                continue
            tp = ptr(p + WIDGET_TEXT_OFF)
            if not tp:
                continue
            b = raw(tp, LIVE_TEXT_BYTES)
            if b is None:
                continue
            s = b.decode("utf-16-le", "replace").split("\0")[0]
            if s:                              # empty reads as a FAILED read
                texts[ix] = s
        return texts, want

    def _live_count_walk(self, sid, mem=None):
        """``(count, want)`` for a screen with a LIVE_COUNTS entry.

        `count` is None until both words are in hand, and stays None when the
        collection's constructed flag is clear -- an unbuilt collection reads
        as zero whether or not there is anything in it, and calling that "no
        scenes" would be inventing a census out of uninitialised memory."""
        if sid in LIVE_COLLECTIONS:
            # a decoded collection knows its own true total, which is what the
            # pager rule needs to tell a list that fits from one that does not
            _rows, count, _off, want = self._live_collection_walk(sid, mem)
            return count, want
        spec = LIVE_COUNTS.get(sid)
        if not spec:
            return None, []
        facts = COUNT_FACTS.get(spec.get("screen"))
        if not facts:
            return None, []                    # shape not found: unknown
        if mem is None:
            mem = self._mem
        guard, addr = facts["guard"], facts["count"]
        raw, _ptr, want = self._mem_reader(mem)
        lo, hi = min(guard, addr), max(guard, addr) + 4
        if raw(lo, hi - lo) is None:
            return None, want

        def u32(a):
            return struct.unpack("<I", raw(a, 4))[0]

        if not u32(guard):
            return None, []                    # collection not built: unknown
        n = u32(addr)
        return (n if 0 <= n < 0x1000 else None), []

    @staticmethod
    def _peg_children(raw, ptr, obj):
        """The child list of a live PEG object, in the panel's own draw order.

        `None` while any block is still missing (the caller re-runs once the
        reader has banked more), `[]` for a childless object.

        PEG keeps mpLast at +0x2C and chains backwards through mpPrev at +0x30,
        so this walks to the head and reverses -- see THE PEG CHILD LIST.  Two
        guards, both of which mean the chain is not a chain: a node that leaves
        SDRAM, and a node already seen (a cycle, which a partially-freed list
        can produce).  Either abandons the whole list rather than returning
        half of one, because half a row list drawn as if it were the whole
        thing is a lie the operator cannot detect."""
        c = ptr(obj + THING_LAST)
        if c is None:
            return None
        out, seen = [], set()
        while c:
            if c in seen or len(out) >= THING_MAX_CHILDREN:
                return []                      # cycle or runaway: no children
            seen.add(c)
            if raw(c, THING_OBJ_BYTES) is None:
                return None                    # need this object; come back
            out.append(c)
            c = ptr(c + THING_PREV)
            if c is None:
                return None
        out.reverse()
        return out

    @staticmethod
    def _peg_rect(raw, obj):
        """`[x1, y1, x2, y2]` from a live widget's mReal, or None."""
        b = raw(obj + THING_RECT, 8)
        if b is None:
            return None
        return list(struct.unpack("<4h", b))

    def _peg_text(self, raw, ptr, obj, n=LIVE_TEXT_BYTES):
        """The run-time string on a live widget, or None for unknown.

        The pointer at +0x58, then UTF-16LE up to its terminator.

        THE TERMINATOR IS REQUIRED, and that is the whole point of this not
        being a copy of the two lines in `_live_text_walk`.  That one reads a
        fixed LIVE_TEXT_BYTES and takes whatever is in front of the first NUL,
        which is safe for the fields it names (36 characters is the longest
        either holds) but silently TRUNCATES anything longer -- 88's filter
        line, `Filters: alarms, alerts, arms / disarms, bypasses`, is 49
        characters and came back as 48 with the final `s` shaved off and no
        indication anything was missing.  A string that is quietly one
        character short is worse than no string: it reads as recovered data.

        So the read grows until a NUL is found, and an unterminated string
        within PEG_TEXT_MAX is UNKNOWN rather than a truncation."""
        tp = ptr(obj + WIDGET_TEXT_OFF)
        if not tp:
            return None
        while n <= PEG_TEXT_MAX:
            b = raw(tp, n)
            if b is None:
                return None                    # not banked yet; come back
            for k in range(0, len(b) - 1, 2):
                if b[k] == 0 and b[k + 1] == 0:
                    return b[:k].decode("utf-16-le", "replace") or None
            n *= 2
        return None                            # no terminator: unknown

    #: Widget classes that carry a run-time string at +0x58.  Anything else in
    #: the live tree is skipped -- we are looking for text, not geometry.
    TEXT_CLASSES = ("PegPrompt", "PegTextBox", "PegEditField")

    #: How deep to walk the live tree looking for text.  The screen's own
    #: children are depth 1; a TitleControl's prompts and a row container's
    #: fields are depth 2.  Nothing we need sits deeper, and each extra level
    #: costs console reads on a panel whose UI task falls over under load.
    TEXT_WALK_DEPTH = 3

    def _fixed_fields_walk(self, sid, mem=None):
        """``({(x1,y1,x2,y2): text}, want)`` for a FIXED_FIELD_SCREENS info
        panel whose WHOLE content -- labels and values -- is built at run time.

        RadioModemInfoScreen (GC2 49 / GC2E 50) is the case: its constructor
        leaves the info PegWindow [13,32,391,196] empty and a populate routine
        fills it later with eight `label: value` prompt pairs (Signal Strength,
        Serial Number, Subscriber ID, Registration/Connection/Power/Sim Status,
        Radio Frequency), so the design tree has NO prompts to rect-match --
        unlike VersionScreen, whose value prompts DO exist blank.  This reads
        every text widget under the screen's PegWindow container(s) and returns
        it keyed by its live rect, for `_paint_fixed_fields` to draw where the
        panel drew it.  Pure: records outstanding blocks in `want` so the
        offline harness replays it against a saved heap."""
        base = self.by_id.get(sid)
        if sid not in FIXED_FIELD_SCREENS or not base:
            return {}, []
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr or raw(scr, THING_OBJ_BYTES) is None:
            return {}, want
        if struct.unpack("<H", raw(scr + SCREEN_OBJ_ID, 2))[0] != sid:
            return {}, []                      # panel is elsewhere
        out = self._attribute_panel_walk(scr, raw, ptr)
        return (out if out is not None else {}), want

    def _attribute_panel_walk(self, root, raw, ptr):
        """``{rect: (text, colour index)}`` for the label/value prompts under
        `root`'s info PegWindow(s), or None if a needed block is not banked yet.

        Each label/value pair sits under an AttributeControl under a PegWindow
        (PegWindow -> AttributeControl -> label prompt + value prompt).  Within
        one AttributeControl the LEFT prompt is the label and the RIGHT the
        value; the AttributeControl ctor colours them differently (label = index
        91 light-blue, value = 87 white), so each field is tagged with its
        colour index for the painter.  Shared by the fixed-field SCREEN
        (RadioModemInfoScreen) and the DeviceSummary DIALOG, whose bodies are the
        identical run-time structure -- `root` is the screen object for one and
        the dialog object for the other."""
        win_vt = WIDGET_VTABLE.get("PegWindow")
        text_vts = {WIDGET_VTABLE[c] for c in self.TEXT_CLASSES
                    if c in WIDGET_VTABLE}
        kids = self._peg_children(raw, ptr, root)
        if kids is None:
            return None
        out = {}
        for k in kids:
            if ptr(k + WIDGET_VTABLE_OFF) != win_vt:
                continue                       # only the info-panel PegWindow(s)
            groups = self._peg_children(raw, ptr, k)   # the AttributeControls
            if groups is None:
                return None
            for g in groups:
                # collect this group's text prompts (DFS a small depth)
                texts, stack = [], [(g, 0)]
                while stack:
                    o, depth = stack.pop()
                    if depth >= self.TEXT_WALK_DEPTH:
                        continue
                    fields = self._peg_children(raw, ptr, o)
                    if fields is None:
                        return None
                    for f in fields:
                        vt = ptr(f + WIDGET_VTABLE_OFF)
                        if vt is None:
                            return None
                        stack.append((f, depth + 1))
                        if vt not in text_vts:
                            continue
                        r = self._peg_rect(raw, f)
                        if r is None:
                            return None
                        t = self._peg_text(raw, ptr, f)
                        if t:
                            texts.append((tuple(r), t))
                # left-most is the label (colour 91), the rest are values (87)
                for j, (r, t) in enumerate(sorted(texts)):
                    out[r] = (t, FIXED_FIELD_LABEL_COLOR if j == 0
                              else FIXED_FIELD_VALUE_COLOR)
        return out

    def _dialog_fields_walk(self, mem=None):
        """``({rect: (text, colour)}, want)`` for a dialog whose BODY is a
        run-time AttributeControl list rather than fixed prompts.

        DeviceSummaryScreen is the case: `_dialog_text_walk` reads its TITLE
        (a design prompt) fine, but the summary lines (type / equipment code /
        serial number / ...) are the same PegWindow -> AttributeControl ->
        label/value structure RadioModemInfoScreen uses, hung off the dialog
        object in ``self._dialog[1]``.  Pure; records outstanding blocks in
        `want`."""
        dlg = getattr(self, "_dialog", None)
        if not dlg:
            return {}, []
        cls, obj = dlg[0], dlg[1]
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        if not obj or raw(obj, THING_OBJ_BYTES) is None:
            return {}, want
        if ptr(obj + WIDGET_VTABLE_OFF) != WIDGET_VTABLE.get(cls):
            return {}, []                      # stale/other object
        spec = PF.OTHER_SCREENS.get(cls)
        if spec and (spec.get("rows") or (0, 0, 0))[2] == "attribute":
            # The object points at its rows: read them top down, so each line
            # shows as soon as it is known.
            out, (first, count, _k) = {}, spec["rows"]
            if raw(obj + first, 4 * count) is None:
                return out, want
            for k in range(count):
                row = ptr(obj + first + 4 * k)
                if not row:
                    continue
                if raw(row + PF.ROW_PARTS[0], PF.ROW_PARTS[1]) is None:
                    return out, want
                line = {}
                for j, colour in ((0, FIXED_FIELD_LABEL_COLOR),
                                  (4, FIXED_FIELD_VALUE_COLOR)):
                    q = ptr(row + PF.ROW_PARTS[0] + j)
                    if not q:
                        continue
                    if raw(q, THING_OBJ_BYTES) is None:
                        return out, want
                    if ptr(q + WIDGET_VTABLE_OFF) != WIDGET_VTABLE.get(
                            "PegPrompt"):
                        continue
                    t = self._peg_text(raw, ptr, q, 0x40)
                    if want:
                        return out, want
                    if t:
                        line[tuple(self._peg_rect(raw, q))] = (t, colour)
                out.update(line)
            return out, want
        out = self._attribute_panel_walk(obj, raw, ptr)
        return (out if out is not None else {}), want

    def _dialog_fields_publish(self, obj, fields):
        """Adopt a dialog-body probe result, keyed to the object it came from."""
        self._dialog_fields = (obj, dict(fields or {}))
        self._render_cache = (None, None)

    @staticmethod
    def _button_label_sig(widgets, ix):
        """A stable identity for a function-key button: its label text, or None
        for an icon-only key.  Buttons that share a rect (the many bottom-row
        keys) are told apart by this; icon-only keys (arrows) have unique rects
        and so need no label.  Read the SAME way off design and live trees."""
        for c in (widgets[ix].get("children") or []):
            if not (isinstance(c, int) and 0 <= c < len(widgets)):
                continue
            for s in (widgets[c].get("strings") or []):
                t = (s.get("text") or "").strip()
                if t:
                    return t
        return None

    def _live_vis_walk(self, sid, mem=None):
        prog = self._prog_walk(sid, mem)
        if prog is not None:
            return prog[1], prog[2]
        return self._live_vis_tree_walk(sid, mem)

    def _live_vis_tree_walk(self, sid, mem=None):
        """``({(rect, label): visible_bool}, want)`` for a LIVE_VIS_SCREENS
        screen -- which buttons of a fixed layout the firmware is showing.

        The firmware shows a per-context SUBSET of a fixed button layout by
        flipping each widget's PEG visibility flag (object+0x44 bit 0x1), not by
        adding/removing it, so every button is present in both the design tree
        AND the live tree and only the flag differs.  This reads each live
        PegBitmapButton's rect, its flag, and its label child, and returns a map
        from ``(rect, label)`` to whether ANY live button with that signature is
        VISIBLE.  `_live_screen` hides a design button only on POSITIVE evidence
        -- its signature maps to False -- so a button whose label could not be
        read (its string sits outside a partial heap window) is left drawn
        rather than wrongly removed.  Pure; records outstanding blocks in
        `want`.  A None return (structure not yet banked) leaves the full set.

        Plain PegWindow CONTAINERS are read the same way, under the signature
        ``("PegWindow", rect)`` -- a rect alone identifies a window, and the
        distinct shape keeps it from colliding with an icon-only button at the
        same rect.  AddRemoveDevicesScreen is why: during Z-Wave discovery the
        panel hides its whole "Specify Type of Device to Add" panel and its
        added-counter window, and hiding only the buttons would leave the
        window frames, the "0" counter prompt and the "Specify ..." caption
        drawn (PEG clears the flag down the subtree, so the buttons INSIDE a
        hidden window read clear too, but the window's own frame and its
        non-button children need the window's flag).  `_live_screen` hides the
        window's whole design subtree, which is exactly what PEG does."""
        if sid not in LIVE_VIS_SCREENS or not self.by_id.get(sid):
            return None, []
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr or raw(scr, THING_OBJ_BYTES) is None:
            return None, want
        if struct.unpack("<H", raw(scr + SCREEN_OBJ_ID, 2))[0] != sid:
            return None, []                    # panel is elsewhere
        btn_vt = WIDGET_VTABLE.get("PegBitmapButton")
        win_vt = WIDGET_VTABLE.get("PegWindow")
        text_vts = {WIDGET_VTABLE[c] for c in self.TEXT_CLASSES
                    if c in WIDGET_VTABLE}
        seen, stack = {}, [(scr, 0)]
        while stack:
            o, depth = stack.pop()
            if depth >= 4:
                continue
            kids = self._peg_children(raw, ptr, o)
            if kids is None:
                return None, want
            for k in kids:
                vt = ptr(k + WIDGET_VTABLE_OFF)
                if vt is None:
                    return None, want
                stack.append((k, depth + 1))
                if vt not in (btn_vt, win_vt):
                    continue
                r = self._peg_rect(raw, k)
                if r is None:
                    return None, want
                flags = raw(k + WIDGET_STATUS_OFF, 4)
                if flags is None:
                    return None, want
                vis = bool(struct.unpack("<I", flags)[0] & PSF_VISIBLE)
                if vt == win_vt:
                    # a container: its rect is its identity (see docstring)
                    sig = ("PegWindow", tuple(r))
                    seen[sig] = seen.get(sig, False) or vis
                    continue
                # its label child (None for an icon-only arrow key, or a label
                # whose string is not in a partial heap window)
                label, bkids = None, self._peg_children(raw, ptr, k)
                if bkids is None:
                    return None, want
                for c in bkids:
                    if ptr(c + WIDGET_VTABLE_OFF) in text_vts:
                        t = self._peg_text(raw, ptr, c)
                        if t:
                            label = t.strip()
                            break
                sig = (tuple(r), label)
                seen[sig] = seen.get(sig, False) or vis   # any-visible wins
        return seen, want

    def _live_vis_publish(self, sid, seen):
        """Adopt a live-visibility probe result.  True when the render changes."""
        if seen is None:
            return False
        cur = self._live_vis.get(sid)
        if cur == seen:
            return False
        self._live_vis[sid] = seen
        self._render_cache = (None, None)
        return True

    def _live_fields_publish(self, sid, fields):
        """Adopt a fixed-field probe result.  True when the render must change."""
        cur = self._live_fields.get(sid)
        new = dict(fields or {})
        if cur == new:
            return False
        if new:
            self._live_fields[sid] = new
        else:
            self._live_fields.pop(sid, None)
        self._render_cache = (None, None)
        return True

    def _live_alltext_walk(self, sid, mem=None):
        """``({design-time widget index: live string}, want)`` for any screen.

        THE GENERAL CASE, and the reason it exists: `_live_text_walk` reaches a
        widget only by FIXED MEMBER hops off the screen object, so it needs a
        hand-written offset per widget and covers exactly the two on screen 58
        that were done by hand.  Every other screen's run-time text was
        therefore missing -- ToolboxScreen1 94's entry box did not update as the
        user typed, CodeScreen 24 kept showing the design-time prompt "Enter
        your code to disarm the system" where the panel had composed "...to
        access the Toolbox", and a dialog's title and body rendered empty
        because their strings are set after the constructor runs.

        This walks the live PEG child list instead, so it reaches anything the
        panel drew, and needs no table.

        **Live widgets are matched to design-time ones BY RECT.** That is the
        honest anchor, and the same rule `_live_rows_walk` uses: a live widget
        whose rect matches no design-time widget contributes nothing, rather
        than having its string dropped into whichever slot happened to be next.
        Positional matching would silently put the wrong text in the wrong box,
        which is worse than showing the design-time string.

        Pure -- issues no console traffic. `raw()` records what it still needs
        in `want` and the caller re-runs after banking it, which is what lets
        the offline harnesses replay this against a saved dump.

        Returns ({}, want) while anything is outstanding; an empty dict once
        resolved means the panel genuinely has no run-time text here."""
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        base = self.by_id.get(sid)
        if not base:
            return {}, []
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr:
            return {}, want
        if raw(scr, THING_OBJ_BYTES) is None:
            return {}, want
        # Confirm the panel is still on the screen we are resolving.  Without
        # this a walk started before a navigation would publish one screen's
        # strings onto another's widgets.
        idb = raw(scr + SCREEN_OBJ_ID, 2)
        if idb is None:
            return {}, want
        if struct.unpack("<H", idb)[0] != sid:
            return {}, []                      # panel moved: read nothing

        text_vts = {WIDGET_VTABLE[c] for c in self.TEXT_CLASSES
                    if c in WIDGET_VTABLE}
        # design-time rect -> widget index, for the rect match below
        by_rect = {}
        for i, w in enumerate(base["widgets"]):
            r = w.get("rect")
            if r:
                by_rect.setdefault(tuple(r), i)

        found, sites, stack = {}, {}, [(scr, 0)]
        while stack:
            obj, depth = stack.pop()
            if depth >= self.TEXT_WALK_DEPTH:
                continue
            kids = self._peg_children(raw, ptr, obj)
            if kids is None:
                return {}, want                # need more; caller re-runs
            for k in kids:
                vt = ptr(k + WIDGET_VTABLE_OFF)
                if vt is None:
                    return {}, want
                stack.append((k, depth + 1))
                if vt not in text_vts:
                    continue
                r = self._peg_rect(raw, k)
                if r is None:
                    return {}, want
                ix = by_rect.get(tuple(r))
                if ix is None:
                    continue                   # no design-time twin: skip it
                sites[ix] = k
                t = self._peg_text(raw, ptr, k)
                if t:
                    found[ix] = t
        if not want:
            # Structure resolved.  Remember WHERE each string lives so the
            # refresh below can skip the tree walk entirely.
            self._text_sites[sid] = dict(sites)
        return found, want

    def _live_alltext_refresh(self, sid, mem=None):
        """({widget index: string}, want) re-read from cached widget sites.

        THIS EXISTS BECAUSE OF COST.  The full walk reads one object per widget
        to learn its class and rect.  On InstallerKeypad 58 -- 83 widgets --
        that is about 120 blocks, and at the console's roughly 0.35 s per read
        it comes to some 40 seconds.  Useless as a per-keypress refresh, and
        the user's complaint was exactly that the box does not update *while
        typing*.

        The tree does not move while the panel stays on one screen: widgets
        keep their addresses and only the strings behind them change.  So the
        walk runs ONCE on arrival and records each widget's live address, and
        every refresh after that reads just those text pointers -- a handful of
        blocks instead of 120.

        Returns ({}, []) when nothing is cached for this screen, which sends
        the caller back to the full walk."""
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        sites = self._text_sites.get(sid)
        if not sites:
            return {}, []                      # nothing cached: caller re-walks
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr:
            return {}, want
        idb = raw(scr + SCREEN_OBJ_ID, 2)
        if idb is None:
            return {}, want
        if struct.unpack("<H", idb)[0] != sid:
            # Panel has navigated.  The cached addresses belong to objects the
            # panel is about to free, so drop them rather than read them.
            self._text_sites.pop(sid, None)
            return {}, []
        found = {}
        for ix, obj in sites.items():
            t = self._peg_text(raw, ptr, obj)
            if t:
                found[ix] = t
        return found, want

    def _live_rows_walk(self, sid, mem=None):
        """``(rows, want)`` for a screen whose rows live in the PEG tree.

        Returns rows as the event painter wants them -- ``[(date, time, text)]``
        with the whole stamp in `date` so the painter's ``date + "  " + time``
        join reproduces the panel's single-spaced `01-01-05 12:43 am` -- or
        None while anything is unresolved.  Pure: it issues no console traffic,
        so `build/rows88_offline.py` runs the identical code against
        `build/heap88.bin`.

        A row is only emitted when its three prompts land on the three boxes
        `_paint_event_rows` already draws (EVENT_LINE1 / EVENT_LINE2 /
        EVENT_NUMBER, offset from the container's own live rect).  That is the
        check that keeps this honest rather than positional: an EventControl
        laid out any other way matches nothing and contributes no row, instead
        of having its strings shuffled into columns they never occupied.  On
        `heap88.bin` all nine prompts match to the pixel.

        Anything short of a complete answer returns None and the screen paints
        no rows -- which is exactly what it does today, so a walk that fails
        costs nothing it was not already costing."""
        if sid in LIVE_COLLECTIONS:
            # the collection is the better source and takes precedence over a
            # PEG walk of the same screen -- see the LIVE_COLLECTIONS note
            rows, _count, _off, want = self._live_collection_walk(sid, mem)
            return rows, want
        if sid in LIVE_ROW_CONTROLS:
            return self._live_control_rows_walk(sid, mem)
        cls = LIVE_ROWS.get(sid)
        if not cls:
            return None, []
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr:
            return None, want
        if raw(scr, THING_OBJ_BYTES) is None:
            return None, want
        if struct.unpack("<H", raw(scr + SCREEN_OBJ_ID, 2))[0] != sid:
            return None, []                    # panel is elsewhere; read nothing
        want_vt = WIDGET_VTABLE.get(cls)
        prompt_vt = WIDGET_VTABLE.get("PegPrompt")
        kids = self._peg_children(raw, ptr, scr)
        if kids is None:
            return None, want
        boxes = (("text", EVENT_LINE1), ("stamp", EVENT_LINE2),
                 ("num", EVENT_NUMBER))
        rows = []
        for k in kids:
            if ptr(k + WIDGET_VTABLE_OFF) != want_vt:
                continue
            base = self._peg_rect(raw, k)
            if base is None:
                return None, want
            fields = self._peg_children(raw, ptr, k)
            if fields is None:
                return None, want
            got = {}
            for f in fields:
                if ptr(f + WIDGET_VTABLE_OFF) != prompt_vt:
                    continue
                fr = self._peg_rect(raw, f)
                if fr is None:
                    return None, want
                off = (fr[0] - base[0], fr[1] - base[1],
                       fr[2] - base[0], fr[3] - base[1])
                name = next((n for n, bx in boxes if bx == off), None)
                if name is None:
                    continue                   # not one of the three columns
                # None here is ambiguous until `want` is empty: it means either
                # "the string block is not banked yet" or "this prompt really
                # is blank".  The single `if want` below settles it for the
                # whole walk rather than guessing per field.
                got[name] = self._peg_text(raw, ptr, f)
            if got.get("text"):
                rows.append((got.get("stamp") or "", "", got["text"]))
        if want:
            return None, want
        return rows, []

    #: How far below a run-time row container to look for its text widgets.
    #: ChimeControl needs 2 (control -> plate button -> prompt); UsersScreen's
    #: UserControl is the same shape.  3 leaves one level of headroom without
    #: turning the search into a whole-subtree sweep.
    ROW_FIELD_DEPTH = 3

    def _control_row_slots(self, cls_name):
        """``{(dx1, dy1, dx2, dy2): child index}`` for the text-bearing children
        of one run-time row control, offset from the row's own origin.

        Recovered by re-running the control's constructor at (0, 0), so the
        offsets are the image's own and a second firmware yields its own.  This
        is what makes `_live_control_rows_walk` free of per-class geometry: the
        boxes are not a table to maintain, they are the constructor's output."""
        out = {}
        for i, w in enumerate(self._run_control(cls_name, 0, 0) or []):
            if w.get("kind") not in self.TEXT_CLASSES:
                continue
            r = w.get("rect")
            if not r or len(r) != 4:
                continue
            out[(int(r[0]), int(r[1]), int(r[2]), int(r[3]))] = i
        return out

    def _live_collection_walk(self, sid, mem=None):
        """``(rows, count, off, want)`` for a LIVE_COLLECTIONS screen.

        `off` is the panel's own scroll offset (the index of the first visible
        row), which `_pager_hide` needs to show the UP arrow on a scrolled page
        rather than always drawing page 1.  It is None whenever `count`/`rows`
        are (unresolved or unbuilt).

        Reads the screen's underlying COLLECTION instead of walking its widget
        tree: the constructed flag, the scroll offset, the count, and the one
        to three entry words the visible page needs.  Five words, in at most
        three rounds, against a tree walk's twenty-odd objects -- and, more
        importantly, against data that does not move while it is being read.
        See the LIVE_COLLECTIONS note for why that matters.

        The rows come back in the SAME shape `_live_control_rows_walk` returns,
        ``((child index, text), ...)`` keyed to the row control's own
        constructor children, so `_append_row_controls` draws them with no
        second code path.

        Unlike the PEG walk this does NOT require the panel to be displaying
        the screen: the collection is panel configuration, valid whatever is on
        the glass.  That is what lets the whole thing be replayed offline
        against any heap dump that covers the address -- which is how it is
        tested, on four dumps across both firmwares.

        `count` is the collection's TRUE total, not the page, so the pager rule
        can tell a list that fits from one that does not.  It is None while
        anything is unresolved, and None when the constructed flag is clear: an
        unbuilt collection reads as zero whether or not it holds anything, and
        calling that "no chimes" would be inventing a census out of
        uninitialised memory (the same trap `_live_count_walk` documents)."""
        spec = LIVE_COLLECTIONS.get(sid)
        if not spec:
            return None, None, None, []
        facts = COLLECTION_FACTS.get(spec.get("screen"))
        if not facts or not facts.get("collection"):
            return None, None, None, []    # shape not found in this image
        if mem is None:
            mem = self._mem
        raw, _ptr, want = self._mem_reader(mem)
        g = raw(facts["guard"], 4)
        if g is None:
            return None, None, None, want
        if not struct.unpack("<I", g)[0]:
            return None, None, None, []    # not constructed: unknown, not empty
        cb = raw(facts["collection"], 4)
        ob = raw(facts["scroll"], 4) if facts.get("scroll") else b"\0\0\0\0"
        if cb is None or ob is None:
            return None, None, None, want
        count = struct.unpack("<I", cb)[0]
        off = struct.unpack("<I", ob)[0]
        if count > COLLECTION_MAX:
            return None, None, None, []    # poison, not a census
        if off > count:
            off = 0                        # stale/poisoned offset: show page 1
        per = spec.get("per_page") or 1
        n = max(0, min(per, count - off))
        if n:
            blk = raw(facts["collection"] + 4 + 4 * off, 4 * n)
            if blk is None:
                return None, None, None, want
            entries = list(struct.unpack("<%dI" % n, blk))
        else:
            entries = []
        names = self._zone_name_map() if spec.get("entry") == "zone" else {}
        name_ix = spec.get("name_slot")
        num_ix = spec.get("number_slot")
        state_ix = spec.get("state_slot")
        # The per-zone chime SETTING comes from the saved `zone_info` dump, the
        # same source as the names -- NOT from a live read of the setting byte
        # in panel-data flash.  Both were tried; the flash read costs a console
        # round-trip AND cannot be replayed against a heap dump (the dumps are
        # SDRAM only), so the offline test could never converge.  See
        # `_zone_chime_map` for the cross-check that says they agree.
        settings = self._zone_chime_map() if state_ix is not None else {}
        rows = []
        for k, ent in enumerate(entries):
            fields = []
            if name_ix is not None:
                # A zone the saved `zone_info` decode does not name leaves the
                # constructor's own (blank) prompt rather than an invented one.
                nm = names.get(ent)
                if nm:
                    fields.append((name_ix, nm))
            if state_ix is not None:
                # An out-of-range setting leaves the constructor's own default
                # (`disabled`) rather than an invented label -- the same rule
                # the name field follows.
                st = settings.get(ent)
                if st is not None and st < len(CHIME_STATE_TEXTS):
                    fields.append((state_ix, CHIME_STATE_TEXTS[st]))
            if num_ix is not None:
                # the collection INDEX plus one, not the zone number: page 2 of
                # this unit shows `basement glass break` (zone 7) numbered 6,
                # which is what `021_ChimeScreen_p2_real.png` captures
                fields.append((num_ix, str(off + k + 1)))
            rows.append(tuple(fields))
        return rows, count, off, []

    def _live_prompt_walk(self, sid, mem=None):
        """``({widget index: text}, want)`` for a mode-selected prompt.

        ONE four-byte read.  The word says why the panel is asking for a code;
        the case -> string-id map derived from the image says which prompt that
        selects; the image's own string table says what it reads.  So the
        result is the panel's own sentence in the panel's own words, on either
        firmware, without modelling the navigation that led here.

        A mode value the switch does not map -- the two state-dependent Z-Wave
        cases, or a value out of range -- yields nothing, which leaves the
        design-time string exactly as it is today."""
        spec = LIVE_PROMPT.get(sid)
        if not spec:
            return {}, []
        facts = PROMPT_FACTS.get(spec.get("screen"))
        if not facts or not facts.get("ids"):
            return {}, []
        if mem is None:
            mem = self._mem
        raw, _ptr, want = self._mem_reader(mem)
        b = raw(facts["mode_addr"], 4)
        if b is None:
            return {}, want
        str_id = facts["ids"].get(struct.unpack("<I", b)[0])
        if str_id is None:
            return {}, []
        txt = S.string_text(self._fw_analysis(), str_id)
        if not txt:
            return {}, []
        ix = self._prompt_widget(sid, spec)
        return ({ix: txt} if ix is not None else {}), []

    def _prompt_widget(self, sid, spec):
        """The design-time widget index the mode-selected prompt writes to.

        Named by CONTAINER CLASS and widget kind rather than by index, because
        the index moves between builds (CodeScreen's title prompt is 39 on GC2
        and 38 on GC2E) while `the PegPrompt inside the ThinTitleControl` does
        not.  None when the image's tree has no such widget."""
        base = self.by_id.get(sid)
        if not base:
            return None
        ws = base["widgets"]
        for i, w in enumerate(ws):
            if w.get("kind") != spec["container"]:
                continue
            for j in sorted(self._subtree(ws, i)):
                if j != i and ws[j].get("kind") == spec["kind"]:
                    return j
        return None

    def _zone_name_map(self):
        """``{zone number: spoken name}`` for every named zone in the saved
        `zone_info` dump -- NOT just the walk-testable ones `_zone_names`
        returns.  The chime collection holds zone 4 (`garage glass break`),
        which passes that filter, but nothing guarantees a collection only ever
        holds walk-testable zones, so the lookup is over all of them."""
        self._zone_names()                 # fills the cache below as it parses
        return getattr(self, "_zone_all_cache", None) or {}

    def _live_control_rows_walk(self, sid, mem=None):
        """``(rows, want)`` for a screen whose rows are run-time CONTROL objects.

        A row comes back as ``((child index, text), ...)`` -- the control's own
        child indices, so `_append_row_controls` can drop each string straight
        into the widget the constructor built for it.  None while anything is
        unresolved, which paints no rows: exactly what the screen does today, so
        a walk that fails costs nothing it was not already costing.

        A live child is paired with a constructor child by the OFFSET of its
        rect from the row origin, the same honest anchor `_live_rows_walk` uses.
        A widget the constructor never placed matches nothing and contributes
        nothing, rather than having its string dropped into whichever slot came
        next.  Pure -- it issues no console traffic, so it replays offline
        against a heap dump.

        A row is placed by WHERE IT SITS ON THE GRID, not by its position in the
        child list.  The refresh routine builds row k at
        ``(x, y0 + pitch * k)`` -- literal constants in its own code -- so a
        container found at exactly that origin IS row k and one found anywhere
        else is not a row of this page at all.  Sorting the containers by y and
        taking the first few looked equivalent and is not: a container left over
        from an earlier population of the same screen still hangs off the child
        list, and the sort happily promoted one into a slot it does not occupy.
        That is how row 2 came back numbered `4`.  Where two containers do share
        a slot, the LAST in child order wins, because PEG's child list is draw
        order and the last one drawn is the one on the glass.

        THE FIELDS ARE NOT DIRECT CHILDREN.  A row control is typically a plate
        button with the text hung off THAT, so the prompts sit two levels below
        the container -- for ChimeControl the constructor Add()s all four
        children to the PegBitmapButton (`0x003AED54` etc.) and then Add()s the
        button to the control (`0x003AEF00`).  A single-level scan finds only
        the button, whose vtable is not a text class, and every row comes back
        with no strings at all: the plate, the icon and the constructor's
        default `disabled` all draw correctly while the zone name and the slot
        number are silently missing.  So the search descends, bounded by
        ROW_FIELD_DEPTH, and every candidate is still anchored by its offset
        from the ROW's origin, so depth buys reach without buying guesswork."""
        spec = LIVE_ROW_CONTROLS.get(sid)
        if not spec:
            return None, []
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr:
            return None, want
        if raw(scr, THING_OBJ_BYTES) is None:
            return None, want
        if struct.unpack("<H", raw(scr + SCREEN_OBJ_ID, 2))[0] != sid:
            return None, []                    # panel is elsewhere; read nothing
        want_vt = WIDGET_VTABLE.get(spec["control"])
        slots = self._control_row_slots(spec["control"])
        if not want_vt or not slots:
            return None, []
        text_vts = {WIDGET_VTABLE[k] for k in self.TEXT_CLASSES
                    if k in WIDGET_VTABLE}
        kids = self._peg_children(raw, ptr, scr)
        if kids is None:
            return None, want
        per = spec.get("per_page") or 1
        # the origin the refresh routine builds row k at -> k
        grid = {(spec["x"], spec["y0"] + spec["pitch"] * k): k
                for k in range(per)}
        found = {}
        for k in kids:
            if ptr(k + WIDGET_VTABLE_OFF) != want_vt:
                continue
            base = self._peg_rect(raw, k)
            if base is None:
                return None, want
            slot = grid.get((base[0], base[1]))
            if slot is None:
                continue                       # not on this page's grid
            fields, level = [], [k]
            for _ in range(self.ROW_FIELD_DEPTH):
                nxt = []
                for obj in level:
                    kids2 = self._peg_children(raw, ptr, obj)
                    if kids2 is None:
                        return None, want
                    nxt.extend(kids2)
                if not nxt:
                    break
                fields.extend(nxt)
                level = nxt
            got = {}
            for f in fields:
                if ptr(f + WIDGET_VTABLE_OFF) not in text_vts:
                    continue
                fr = self._peg_rect(raw, f)
                if fr is None:
                    return None, want
                ix = slots.get((fr[0] - base[0], fr[1] - base[1],
                                fr[2] - base[0], fr[3] - base[1]))
                if ix is None:
                    continue
                # None here is ambiguous until `want` is empty -- either the
                # string block is not banked yet or the prompt really is blank.
                # The single `if want` below settles it for the whole walk.
                t = self._peg_text(raw, ptr, f)
                if t:
                    got[ix] = t
            found[slot] = tuple(sorted(got.items()))   # last drawn wins
        if want:
            return None, want
        if not found:
            return [], []
        return self._coherent_page(found, per), []

    @staticmethod
    def _coherent_page(found, per):
        """`found` as an ordered page, or None if it cannot be trusted.

        A console walk is NOT atomic.  It costs many round-trips, and the panel
        keeps repopulating the screen underneath it: a row container is freed
        and its memory handed straight back to the replacement row, so a later
        round can read an object that is half old and half new.  Observed on
        ChimeScreen 21 -- row 1 came back as the single character `D` on one
        visit and `S` on the next, from a text pointer into recycled heap, while
        row 0 (read first, closest to the moment the tree was sampled) was right
        both times.  Non-repeatable, which is the signature.

        A partly-read page is the worst possible output: it looks like data.
        The operator drives this panel by clicking the render, and a zone name
        that is wrong in a way nothing flags is worse than a row that is plainly
        absent.  So the whole page is rejected unless it is internally
        consistent:

          * every slot the page should have is present -- a hole means the tree
            moved between the round that found row 0 and the round that looked
            for row 2;
          * every row carries the SAME set of run-time fields as row 0.  The
            constructor tells us which fields are run-time (it leaves them
            blank) and which are static, so this needs no per-screen table.

        An instantaneous read has none of this trouble, which is why the row
        DECODE for these screens is done against a JTAG heap dump taken with the
        CPU halted; this gate is about what the live path may publish.

        KNOWN COST, accepted deliberately: a genuinely SHORT page -- a list whose
        last page holds fewer rows than fit -- is indistinguishable from a page
        the race truncated, and is rejected too.  It renders as no rows, which is
        wrong but visibly wrong.  Distinguishing the two needs the list's real
        total, which means reading the collection rather than the widgets."""
        if any(k not in found for k in range(per)):
            return None
        want_fields = {ix for ix, _t in found[0]}
        if not want_fields:
            return None
        for k in range(per):
            if {ix for ix, _t in found[k]} != want_fields:
                return None
        return [found[k] for k in range(per)]

    def _live_tree_text_walk(self, sid, mem=None):
        """``({design-time widget index: text}, want)`` for run-time strings
        that live in a PEG child list rather than behind a fixed member.

        `LIVE_TEXT` cannot reach these: the screen keeps no named pointer to a
        title prompt.  This descends one level into the container named by
        LIVE_TREE_TEXT and pairs each live text widget with the design-time
        widget that shares its rect ORIGIN -- see the LIVE_TREE_TEXT note for
        why the origin and not the whole rect.

        Only a design-time widget the constructor left BLANK is filled in.  A
        widget whose static string is already right is left alone, so this can
        only add text where there is none, never overwrite recovered text with
        a misread.  An origin that matches nothing is skipped rather than
        assigned to the nearest candidate."""
        cls = LIVE_TREE_TEXT.get(sid)
        base = self.by_id.get(sid) if cls else None
        if not cls or not base:
            return {}, []
        if mem is None:
            mem = self._mem
        raw, ptr, want = self._mem_reader(mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr or raw(scr, THING_OBJ_BYTES) is None:
            return {}, want
        if struct.unpack("<H", raw(scr + SCREEN_OBJ_ID, 2))[0] != sid:
            return {}, []                      # panel is elsewhere
        # design-time widgets that carry a rect and NO string, by origin
        blank = {}
        for i, w in enumerate(base["widgets"]):
            r = w.get("rect")
            if not r or any(t.get("text") for t in (w.get("strings") or [])):
                continue
            if w.get("kind") not in ("PegPrompt", "PegTextBox"):
                continue
            blank.setdefault((int(r[0]), int(r[1])), i)
        if not blank:
            return {}, []
        text_vts = {WIDGET_VTABLE["PegPrompt"], WIDGET_VTABLE["PegTextBox"]}
        owner_vt = WIDGET_VTABLE.get(cls)
        # The container holding the run-time strings is EITHER a child of the
        # screen -- MessageScreen's PegWindow, 88's TitleControl, one level
        # down -- OR the screen object ITSELF, when the value widgets are
        # direct children of the screen (DateScreen / TimeScreen: the month
        # name and the date/time digits are Add()ed straight onto the screen,
        # parent -1 in the design tree).  The screen-as-container case is named
        # by giving the screen's OWN class as the container and is detected by
        # vtable, so both firmware images resolve it per image.
        if owner_vt is not None and owner_vt == ptr(scr + WIDGET_VTABLE_OFF):
            containers = [scr]
        else:
            kids = self._peg_children(raw, ptr, scr)
            if kids is None:
                return {}, want
            containers = []
            for k in kids:
                vt = ptr(k + WIDGET_VTABLE_OFF)
                if vt is None:
                    return {}, want
                if vt == owner_vt:
                    containers.append(k)
        out = {}
        for k in containers:
            fields = self._peg_children(raw, ptr, k)
            if fields is None:
                return {}, want
            for f in fields:
                if ptr(f + WIDGET_VTABLE_OFF) not in text_vts:
                    continue
                fr = self._peg_rect(raw, f)
                if fr is None:
                    return {}, want
                ix = blank.get((fr[0], fr[1]))
                if ix is None:
                    continue
                s = self._peg_text(raw, ptr, f)
                if s:
                    out[ix] = s
        if want:
            return {}, want
        return out, []

    @staticmethod
    def _message_text_decode(b):
        """The NUL-terminated UTF-16LE string in `b`, or None if implausible.

        The validation is the safety net for a FIXED-OFFSET read
        (MESSAGE_TEXT_*), verified on the GC2E image only.  On an image where
        the offset is wrong these bytes are arbitrary heap, and arbitrary heap
        is surprisingly good at looking like text: a pointer word such as
        0x016D6810 decodes to U+6810 U+016D, both of which PASS a bare
        `isprintable()` test.  So the rule is stricter: a terminator must
        exist inside the buffer, the decode must be clean, and every character
        must be printable LATIN (0x20..0x7E or 0xA0..0xFF) -- the range this
        en-US firmware's messages actually use.  Anything else returns None
        and the boxes render blank (today's behaviour on an unknown image)
        rather than filling with garbage."""
        end = None
        for k in range(0, len(b) - 1, 2):
            if b[k] == 0 and b[k + 1] == 0:
                end = k
                break
        if not end:                            # unterminated, or empty
            return None
        try:
            s = b[:end].decode("utf-16-le")
        except UnicodeDecodeError:
            return None
        if any(not (0x20 <= ord(c) <= 0x7E or 0xA0 <= ord(c) <= 0xFF)
               for c in s):
            return None
        s = s.strip()
        return s or None

    def _message_text_walk(self, sid, mem=None):
        """``({design widget index: string}, want)`` for MessageScreen's
        run-time title and body, read from their STATIC BUFFER.

        MessageScreen's message does not reliably live in its widget tree: the
        panel keeps it in a static buffer at manager+MESSAGE_TEXT_TITLE_OFF /
        +MESSAGE_TEXT_BODY_OFF (see the constants), and the strings OUTLIVE
        the screen -- `build/gc2e/heap_removed63.bin`, captured after the
        panel had already moved on to screen 6, still held 'Notification' /
        'A device has been removed from another network.' there while screen
        63's widget objects were freed.  Two consequences:

          * two fixed reads recover the message even when a tree walk over the
            widgets returns nothing -- and they are far cheaper than a
            multi-round tree walk at 19200 baud;
          * the buffer is STALE on every other screen, so this refuses to run
            unless the manager says MessageScreen is presented RIGHT NOW.

        The two strings are mapped onto the screen's two BLANK design-time
        text boxes ordered by rect TOP (title band above body paragraph) --
        never by hard-coded widget index, which differs per image.  Exactly
        two blank boxes are required: any other count means this image's
        MessageScreen is not the shape the mapping assumes, and guessing
        would put text in the wrong box.

        Same shape as the other walks (pure; outstanding blocks in `want`) so
        `PanelService._probe_run` and the offline harness drive it unchanged,
        via `_live_probe_walk`."""
        base = self.by_id.get(sid)
        if (not base or SCREEN_OBJ_PTR is None
                or self.id_by_name.get("MessageScreen") != sid):
            return {}, []
        boxes = []                             # the two blank design boxes
        for i, w in enumerate(base["widgets"]):
            r = w.get("rect")
            if (r and w.get("kind") in self.TEXT_CLASSES
                    and not any(t.get("text")
                                for t in (w.get("strings") or []))):
                boxes.append((int(r[1]), int(r[0]), i))
        if len(boxes) != 2:
            return {}, []
        boxes.sort()                           # title above body
        if mem is None:
            mem = self._mem
        raw, _ptr, want = self._mem_reader(mem)
        hdr = raw(SCREEN_OBJ_PTR, 0x10)
        if hdr is None:
            return {}, want
        cur = struct.unpack("<4I", hdr)[2]
        if cur != sid:
            return {}, []                      # panel is elsewhere: the
                                               # buffer holds an OLD message
        tb = raw(SCREEN_OBJ_PTR + MESSAGE_TEXT_TITLE_OFF, MESSAGE_TEXT_MAX)
        bb = raw(SCREEN_OBJ_PTR + MESSAGE_TEXT_BODY_OFF, MESSAGE_TEXT_MAX)
        if tb is None or bb is None:
            return {}, want
        out = {}
        title = self._message_text_decode(tb)
        body = self._message_text_decode(bb)
        if title:
            out[boxes[0][2]] = title
        if body:
            out[boxes[1][2]] = body
        return out, []

    def _live_rows_publish(self, sid, rows):
        """Adopt a probe's row list.  True when the render must change."""
        if self._live_rows.get(sid) == rows:
            return False
        if rows is None:
            self._live_rows.pop(sid, None)
        else:
            self._live_rows[sid] = rows
        return True

    def _live_offset_publish(self, sid, off):
        """Adopt a probe's scroll offset.  True when the render must change."""
        if self._live_offset.get(sid) == off:
            return False
        if off is None:
            self._live_offset.pop(sid, None)
        else:
            self._live_offset[sid] = off
        return True

    def _prog_image(self):
        """The programming-question decoder for this image, or None when the
        image is not one it knows (then the widget walks are used)."""
        im = getattr(self, "_prog_cache", 0)
        if im != 0:
            return im
        im = None
        try:
            fw = self._fw_analysis()
            data = bytes(fw.data)
            facts = next((f for f in PF.FACTS.values()
                          if f["nav"] == SCREEN_OBJ_PTR
                          and f["delta"] == fw.ram_delta), None)
            if facts and all(fw.classes[n].vtable == v
                             for n, v in facts["vt"].items()) and (
                    PF.find_question_table(data, facts["delta"])
                    == (facts["question_table"], facts["questions"])):
                st, bias = fw.strings, fw.string_bias
                im = PF.Image(data, facts, lambda i: (
                    st[i - bias] if 0 <= i - bias < len(st) else None))
                im.words = PF.voice_words(data)
        except Exception as e:
            self._log("programming questions: %s" % e)
            im = None
        self._prog_cache = im
        return im

    def _prog_walk(self, sid, mem=None):
        """``(texts, keys, want)`` for InstallerKeypadScreen, or None when `sid`
        is another screen or the memory is not as expected.

        The screen object names the question record and the answer's editor
        object.  Those give the whole title, the answer and which keys are
        shown, in two or three small reads where the widget walks take over a
        hundred.  See progfields.py.  `texts`/`keys` hold what is known so far;
        `keys` is in `_live_vis_walk`'s form."""
        if sid is None or sid != self.id_by_name.get("InstallerKeypadScreen"):
            return None
        im = self._prog_image()
        if im is None:
            return None
        raw, ptr, want = self._mem_reader(self._mem if mem is None else mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr:
            return {}, None, want
        idb = raw(scr + SCREEN_OBJ_ID, 2)
        if idb is None:
            return {}, None, want
        if struct.unpack("<H", idb)[0] != sid:
            return {}, None, []
        off, n = PF.KEYPAD_STATE
        b = raw(scr + off, n)
        if b is None:
            return {}, None, want
        if mem is None and self._prog_moving and b == self._prog_last:
            if time.monotonic() - self._last_touch < PROG_MOVE_S:
                for k in range(n):             # not yet: look again
                    self._mem.pop(scr + off + k, None)
                raw(scr + off, n)
                return {}, None, want
            return dict(self._live_text_for(sid)), None, []   # it did not move
        st = PF.keypad_state(b)
        if st is None:
            return None
        # The record is in the firmware file; the panel changes few fields of
        # few records.  Answer from the file first, then confirm from the panel.
        mm = self._mem if mem is None else mem
        a = st["record"]
        live = all(a + k in mm for k in range(PF.RECORD)) and bytes(
            mm[a + k] for k in range(PF.RECORD))
        a = st["record"] - im.delta
        rec = live or bytes(im.data[a:a + PF.RECORD])
        ids = PF.keypad_visible(im, st, rec)
        keys = None
        if ids is not None:
            keys, ws = {}, self.by_id[sid]["widgets"]
            for i, w in enumerate(ws):
                if (w.get("kind") == "PegBitmapButton" and w.get("rect")
                        and w.get("widget_id") in PF.KEYPAD_IDS):
                    sig = (tuple(w["rect"]), self._button_label_sig(ws, i))
                    keys[sig] = keys.get(sig, False) or w["widget_id"] in ids
        cache = self._prog_parent
        cache.pop(st["record"] + 0x34, None)   # being chosen right now
        ed = raw(st["editor"], PF.KEYPAD_EDITOR[1])
        if ed is None:
            # The title needs the editor only for its "(read-only)" ending, so
            # show it now; the editor is the very next read.
            ask = PF.record_reads(im, st, rec)
            t = None
            if all(m == 4 and q in cache for q, m in ask):
                t = PF.keypad_title(im, st, rec, bytes(PF.KEYPAD_EDITOR[1]),
                                    cache[ask[0][0]] if ask else None, None)
            return ({82: t} if t else {}), keys, want
        parent = opts = row = None
        for q, m in PF.record_reads(im, st, rec):
            v = raw(q, m)
            if v is None and m == 4:
                parent = cache.get(q)          # shown until it is re-read
            if v is not None:
                if m == 4:
                    parent = cache[q] = struct.unpack("<I", v)[0]
                else:
                    opts = v
        for q, m in PF.option_read(im, ed):
            row = raw(q, m)
        texts = {}
        t = PF.keypad_title(im, st, rec, ed, parent, opts)
        if t:
            texts[82] = t
        e = PF.keypad_entry(im, st, ed, im.words, row)
        if e is None:
            h = raw(st["field"] + PF.FIELD_HEADER[0], PF.FIELD_HEADER[1])
            h = h and PF.text_header(h, im.f["vt"]["PegEditField"])
            if h:
                e = PF.entry_from_field(im, st, ed,
                                        PF.field_text(raw(*h), h))
        if e:
            texts[40] = e
        if not want and not t:
            return None
        if not live and (mem is not None or self._settled()):
            raw(st["record"], PF.RECORD)
        if mem is None and not want:
            self._prog_last, self._prog_moving = b, False
        return texts, keys, want

    def _live_fixed_walk(self, sid, mem=None):
        """``(texts, want)`` for a LIVE_VALUES / LIVE_SLOTS screen, or None when
        `sid` is neither or its memory is not laid out as expected (the caller
        then does the general walk).  `texts` holds what is known so far."""
        vals, slots = LIVE_VALUES.get(sid), LIVE_SLOTS.get(sid)
        base = self.by_id.get(sid)
        if not (vals or slots) or not base:
            return None
        raw, ptr, want = self._mem_reader(self._mem if mem is None else mem)
        scr = ptr(SCREEN_OBJ_PTR)
        if not scr:
            return {}, want
        first = min(o for o, _t in vals or slots)
        end = max(o for o, _t in vals or slots) + 4
        head = raw(scr + SCREEN_OBJ_ID, 2)
        body = raw(scr + first, end - first)
        if head is None or body is None:
            return {}, want
        if struct.unpack_from("<H", head)[0] != sid:
            return {}, []                      # panel is elsewhere
        blank = {}
        for i, w in enumerate(base["widgets"]):
            r = w.get("rect")
            if (r and w.get("kind") in ("PegPrompt", "PegTextBox")
                    and not any(t.get("text") for t in w.get("strings") or [])):
                blank[(int(r[0]), int(r[1]))] = i
        if vals:
            if len(blank) != len(vals):
                return None
            out = {}
            for (_o, ix), (off, names) in zip(sorted(blank.items()), vals):
                v = struct.unpack_from("<I", body, off - first)[0]
                if v >= len(names) or names[v] is None:
                    return None
                out[ix] = names[v]
            return out, []
        out, good = {}, 0
        for off, origin in slots:
            ix = blank.get(origin)
            p = ptr(scr + off) if ix is not None else 0
            if not p:
                continue
            # one line at a time, so each shows as soon as it has been read
            vt = raw(p + WIDGET_VTABLE_OFF, 0x10)
            if vt is None:
                return out, want
            if (struct.unpack_from("<I", vt)[0]
                    != WIDGET_VTABLE.get("PegPrompt")):
                continue
            good += 1
            t = self._peg_text(raw, ptr, p, 0x20)
            if want:
                return out, want
            if t:
                out[ix] = t
        return (out, []) if good else None

    # ------------------------------------------------ screens with a read plan
    def _plan_env(self):
        """What listfields' plans need besides memory, or None when the image
        is not one they were written for."""
        if self._plan_env_cache is None:
            env = False
            try:
                data = bytes(S.analyze(self.img).data)
                tag = LF.image_tag(data)
                if tag:
                    ids = PLAN_WORD_IDS[tag]
                    ids = struct.unpack_from("<%dI" % 0x11D, data, ids)
                    words = PF.voice_words(data)
                    word = dict(zip(ids, words)) if words else {}

                    def zone(z):
                        n = self._zone_name_map().get(z)
                        if n is None:
                            n = self._plan_zones.get(z)
                        self._plan_asked.append((z, n))
                        return n

                    env = LF.Env(tag, data, zone_name=zone, word=word.get)
                    fw = S.analyze(self.img)
                    env.string = lambda i: S.string_text(fw, i)
                    env.vtables = WIDGET_VTABLE
            except Exception:
                env = False
            self._plan_env_cache = env
        return self._plan_env_cache or None

    def _has_plan(self, sid):
        name = self.name_by_id.get(sid)
        return (name in LF.PLANS or name in LF.WATCH) and (
            self._plan_env() is not None)

    def _plan_walk(self, sid, mem=None):
        """``(texts, rows, offset, count, want)`` for a screen listfields can
        read through its own object, or None for the general walks.

        The plan reads the numbers the screen was drawn from.  What it cannot
        know (a zone's spoken name, a user's label) is read once from the
        widgets on the glass and remembered for as long as the screen is up."""
        if not self._has_plan(sid):
            return None
        env, name = self._plan_env(), self.name_by_id[sid]
        raw, ptr, want = self._mem_reader(self._mem if mem is None else mem)
        scr = ptr(SCREEN_OBJ_PTR)
        idb = raw(scr + SCREEN_OBJ_ID, 2) if scr else None
        if idb is None:
            return {}, None, None, None, want
        if self.name_by_id.get(struct.unpack("<H", idb)[0]) != (
                LF.BUILT_AS.get(name, name)):
            return {}, None, None, None, []
        if name in LF.WATCH:
            old = self._object_state[1] if self._object_state[0] == sid else None
            st, done = LF.object_walk(name, scr, env.tag, WIDGET_VTABLE, raw,
                                      again=old is not None and self._quick)
            if old is not None and not done:
                st.keep(old)
            self._object_state = (sid, st)
        if name not in LF.PLANS:
            rows = None
            if st.rows is not None:
                at = {tuple(w["rect"][:2]): i for i, w in enumerate(
                    self._run_control(LF.ROW_ARRAYS[name][1], 0, 0) or [])
                    if w.get("rect") and w.get("kind") in (
                        self.TEXT_CLASSES + ("PegIcon",))}
                rows = [tuple((at[d], v) for d, v in sorted(r.items())
                              if d in at) for r in st.rows]
            return self._plan_texts(sid, st.text), rows, st.offset, None, want
        self._plan_asked = []
        env.partial = None
        res = LF.run(LF.PLANS[name](scr, env), raw)
        if res is None:
            return None
        if res is LF.PENDING:
            if env.partial is None:
                return {}, None, None, None, want
            res = env.partial
        if res.own:
            return self._plan_own(sid, name, res) + (want,)
        asked, text, seen = self._plan_asked, dict(res.text), self._plan_seen
        array = LF.ROW_ARRAYS.get(name)
        vts = WIDGET_VTABLE
        rows, slots, off = res.rows, {}, res.offset or 0
        if array:
            _m, control, x, y0, pitch = array
            slots = {(o[1][0], o[1][1]): o[0]
                     for o in LF.control_slots(control, env.tag)}
            fixed = name in ("UsersScreen", "PanelTestsScreen")
            for k in range(3 if rows is None else rows):
                for (dx, dy) in slots:
                    o = (x + dx, y0 + pitch * k + dy)
                    if text.get(o) is None and fixed:
                        text[o] = seen.get((off + k, dx, dy))
            missing = {slots[d] for k in range(3 if rows is None else rows)
                       for d in slots
                       if text.get((x + d[0], y0 + pitch * k + d[1])) is None}
        # title lines and boxes the plan left open
        miss = {o for _p, o, _k in LF.slots_for(name, env.tag)
                if text.get(o) is None}
        for o in list(miss):
            if o in seen:
                text[o] = seen[o]
                miss.discard(o)
        if array and missing:
            got = LF.run(LF.row_slot_plan(name, scr, env, vts, missing), raw)
            if got is LF.PENDING:
                return (self._plan_texts(sid, text), None, off, res.count,
                        want)
            if got is not None:
                rows = got.rows if rows is None else rows
                for o, t in got.text.items():
                    if text.get(o) is None:
                        text[o] = t
                if fixed:
                    for k in range(rows):
                        for (dx, dy) in slots:
                            t = text.get((x + dx, y0 + pitch * k + dy))
                            if t is not None:
                                seen[(off + k, dx, dy)] = t
                elif name != "UsersScreen" and len(asked) == rows:
                    # one zone per row: remember what it is called
                    dx, dy = min(slots, key=lambda d: (d[0] > 100, d[1]))
                    for k, (z, n) in enumerate(asked):
                        t = text.get((x + dx, y0 + pitch * k + dy))
                        if n is None and t:
                            if name in ("AlertsScreen", "AlarmsScreen"):
                                t = t.rsplit(": ", 1)[0]
                            self._plan_zones[z] = re.sub(
                                r" \([^()]*\)$", "", t)
        out_rows = None
        if array and rows is not None:
            out_rows = []
            kids = {b[:2]: i for b, i in self._control_row_slots(
                control).items()}
            layout = (LIVE_LISTS.get(sid) or {}).get("layout")
            for k in range(rows):
                at = {d: text.get((x + d[0], y0 + pitch * k + d[1]))
                      for d in slots}
                if layout == "zonetest":
                    out_rows.append((at.get((16, 3)) or "",
                                     at.get((16, 23)) or ""))
                elif layout == "event":
                    out_rows.append((at.get((14, 23)) or "", "",
                                     at.get((14, 3)) or ""))
                elif layout == "user":
                    lab, code = [at[d] or "" for d in sorted(slots)]
                    out_rows.append((lab, code))
                else:
                    out_rows.append(tuple((kids[d], t) for d, t in at.items()
                                          if t and d in kids))
        if name == "CodeScreen":
            self._code_panel_walk(scr, raw, ptr, want)
            if want:
                return self._plan_texts(sid, text), None, off, None, want
        if miss:
            got = LF.run(LF.slot_plan(name, scr, env, vts, miss), raw)
            if got is not LF.PENDING and got is not None:
                for o, t in got.text.items():
                    if t is not None:
                        text[o] = t
                        if o[1] in (4, 24) and name not in (
                                "CodeScreen", "NewCodeKeypadScreen"):
                            seen[o] = t        # a title, not something typed
        return self._plan_texts(sid, text), out_rows, off, res.count, want

    def _add_late_titles(self):
        """Give the LATE_TITLES screens the title bar of their neighbour."""
        named = {s.get("name"): s for s in self.by_id.values()}
        for name, like in LATE_TITLES.items():
            s, t = named.get(name), named.get(like)
            if not s or not t or any(w.get("kind") == "TitleControl"
                                     for w in s["widgets"]):
                continue
            ws = s["widgets"]
            i = next((i for i, w in enumerate(t["widgets"])
                      if w.get("kind") == "TitleControl"), None)
            if i is None:
                continue
            old = [i] + [k for k in t["widgets"][i].get("children") or ()]
            new = {o: len(ws) + n for n, o in enumerate(old)}
            for o in old:
                w = copy.deepcopy(t["widgets"][o])
                w.update(index=new[o], parent=new.get(w.get("parent"), -1),
                         strings=[], children=[
                             new[k] for k in w.get("children") or ()
                             if k in new])
                w.pop("at", None)
                ws.append(w)

    def _plan_own(self, sid, name, res):
        """``(texts, rows, offset, count)`` of a plan that reads everything
        itself, and note which buttons are there and what they look like.

        A row is the usual ((child, text), ...), plus ("look", pairs) for what
        else the panel changed on it.  A text not read yet is "": the row
        control's own text is a placeholder, not something the panel shows."""
        look = (tuple(sorted(res.shown.items(), key=str)),
                tuple(sorted(res.faces.items())),
                tuple(sorted(res.dead, key=str)))
        if any(look):
            self._plan_look[sid] = look
        rows = None
        if res.rows is not None:
            _m, _c, x, y0, pitch = LF.ROW_ARRAYS[name]
            rows = []
            for k, lk in enumerate(res.look[:res.rows]):
                row = [("look", tuple(sorted(
                    (a, tuple(sorted(b.items())) if isinstance(b, dict) else b)
                    for a, b in lk.items())))]
                for (dx, dy, _x2, _y2), i in self._control_row_slots(
                        lk["control"]).items():
                    o = (x + dx, y0 + pitch * k + dy)
                    if o in res.text:
                        row.append((i, res.text[o] or ""))
                rows.append(tuple(row))
        return self._plan_texts(sid, res.text), rows, res.offset, res.count

    def _plan_look_apply(self, sid, ws):
        """Give the buttons a plan spoke for the face they have on the glass.
        Returns the widgets that are not on it."""
        hide = set()
        name = self.name_by_id.get(sid)
        look = self._plan_look.get(sid)
        if not look:
            at = self._member_index(sid) if name in UNSURE_BUTTONS else {}
            for m in UNSURE_BUTTONS.get(name, ()):
                if m in at:
                    hide |= self._subtree(ws, at[m])
            return hide
        at = self._member_index(sid)
        for m, on in look[0]:
            if m in at and not on:
                hide |= self._subtree(ws, at[m])
        for m, face in look[1]:
            if m in at:
                self._set_face(ws[at[m]], face)
        for m in look[2]:
            if m in at:
                ws[at[m]]["dead"] = True
        return hide

    def _set_face(self, w, ui_id):
        """Draw button or icon `w` with the panel's own bitmap `ui_id`."""
        rid = S.bitmap_resource_id(self._fw_analysis(), ui_id)
        if rid and w.get("bitmaps") and w["bitmaps"][0] != rid:
            w["bitmaps"] = [rid] + list(w["bitmaps"][1:])
            w["bitmap_names"] = []             # force a re-lookup by id

    def _member_index(self, sid):
        """{offset in the screen object: widget index}, from the constructor:
        the `str r0,[r4,#offset]` that follows the call that built the widget.
        "shift" is 1.19.4's `shift controller`, which it does not keep."""
        got = self._member_cache.get(sid)
        if got is None:
            got = {}
            d = S.analyze(self.img).data
            ws = self.by_id[sid]["widgets"]
            own = [(w["at"], i) for i, w in enumerate(ws) if w.get("at")
                   and "string lookup" not in str(w.get("kind"))
                   and (ws[w["parent"]].get("kind") != "TitleControl"
                        if (w.get("parent") or 0) > 0 else True)]
            own.sort()
            for (at, i), nxt in zip(own, own[1:] + [(1 << 32, None)]):
                for a in range(at + 4, min(at + 0x44, nxt[0]), 4):
                    v = S.u32(d, a)
                    if v & 0xFFFF0000 == 0xE5840000 and v & 0xFFF >= 0x9C:
                        got.setdefault(v & 0xFFF, i)
                        break
            if self.name_by_id.get(sid) == "ZWaveAdvancedToolboxScreen":
                got["shift"] = next((i for i, w in enumerate(ws)
                                     if w.get("widget_id") == 7), None)
                if got["shift"] is None:
                    del got["shift"]
            self._member_cache[sid] = got
        return got

    def _code_panel_walk(self, scr, raw, ptr, want):
        """What CodeScreen has up beside its keypad: the alerts box with its
        lines, or the service-call box.  Settled when the screen opens."""
        if self._plan_seen.get("panel") is not None:
            return
        tag = self._plan_env().tag
        top = ptr(scr + 0xA8)
        service = ptr(scr + 0xBC)
        if want or not top or not service:
            return
        shown = []
        for q, origin in ((top, (12, 83)), (service, (5, 32))):
            b = raw(q, THING_OBJ_BYTES)
            if b is None:
                return
            if struct.unpack_from("<2h", b, 4) != origin:
                self._plan_seen["panel"] = False   # not the layout we know
                return
            shown.append(bool(b[0x44] & 1))
        lines = []
        if shown[0]:
            base = scr + {"E": 0x10C, "G": 0x100}[tag]
            if raw(base, 0x10) is None:
                return
            for k in range(4):
                q = ptr(base + 4 * k)
                if not q:
                    continue
                b = raw(q, 0xA4)
                if b is None:
                    return
                if struct.unpack_from("<I", b, WIDGET_VTABLE_OFF)[0] != (
                        WIDGET_VTABLE.get("SimpleEventControl")):
                    continue
                x, y = struct.unpack_from("<2h", b, 4)
                pair = []
                for m in (0x9C, 0xA0):
                    t = ptr(q + m)
                    if t and raw(t, THING_OBJ_BYTES) is None:
                        return
                    pair.append(self._peg_text(raw, ptr, t) if t else "")
                    if want:
                        return
                lines.append((x, y, tuple(pair)))
        self._plan_seen["panel"] = (shown[0], shown[1], tuple(lines))
        self._render_cache = (None, None)

    def _code_panel_hide(self, ws):
        """Widgets of the boxes that are not up, or None when not known."""
        panel = self._plan_seen.get("panel")
        if not panel:
            return None
        alerts, service, _lines = panel
        hide = set()
        timer = any(self._live_text.get((self.cur_sid, i))
                    for i, w in enumerate(ws)
                    if tuple((w.get("rect") or ())[:2]) == (64, 188))
        for i, w in enumerate(ws):
            o = tuple((w.get("rect") or ())[:2])
            top = not isinstance(w.get("parent"), int) or w["parent"] < 0
            if not top:
                continue
            if o == (12, 83) and alerts:
                w["rect"] = [12, 32] + list(w["rect"][2:])   # and its heading
            if (o in ((12, 83), (190, 40), (18, 32)) and not alerts
                    or o == (5, 32) and not service
                    or o == (64, 77) and (alerts or service or not timer)):
                hide |= self._subtree(ws, i)
        return hide

    def _plan_texts(self, sid, text):
        """{widget index: string} for the plan's texts, matched by origin."""
        at = {}
        for i, w in enumerate(self.by_id[sid]["widgets"]):
            if w.get("rect") and w.get("kind") in self.TEXT_CLASSES:
                at.setdefault(tuple(w["rect"][:2]), i)
        return {at[o]: t for o, t in text.items() if t is not None and o in at}

    def _plan_rows_spec(self, sid):
        """Where `sid`'s rows go, when they came from a plan and no painter or
        table of ours already draws them."""
        name = self.name_by_id.get(sid)
        if sid not in self._plan_info or name not in LF.ROW_ARRAYS or (
                LIVE_LISTS.get(sid) or {}).get("layout") in (
                    "event", "user", "zonetest"):
            return None
        _m, control, x, y0, pitch = LF.ROW_ARRAYS[name]
        return {"control": control, "x": x, "y0": y0, "pitch": pitch,
                "per_page": 3}

    _plan_env_cache = None
    _plan_asked = ()
    _object_state = (None, None)       # (screen, listfields.ObjectState)

    def _watched(self, sid):
        """The ObjectState of `sid` when that is what its picture is made of."""
        if self.name_by_id.get(sid) not in LF.WATCH or not self._has_plan(sid):
            return None
        at, st = self._object_state
        return st if at == sid else LF.ObjectState()

    def _state_key(self, sid):
        st = self._watched(sid)
        return st and (tuple(sorted(st.shown.items())),
                       tuple(sorted(st.face.items())))

    def _apply_object_state(self, sid, ws, hide):
        """Show, hide and re-face widgets the way the panel has them now, and
        leave a text empty that belongs to the panel but is not read yet.
        Returns the new hide set."""
        st = self._watched(sid)
        if st is None:
            return hide
        kinds = {v: k for k, v in LF._KIND.items()}
        seen, where = {}, {}
        for i, w in enumerate(self.by_id[sid]["widgets"]):
            k, r = kinds.get(w.get("kind")), ws[i].get("rect")
            if k and r:
                n = seen[k, r[0], r[1]] = seen.get((k, r[0], r[1]), -1) + 1
                where[k, r[0], r[1], n] = i
        if self.port and sid == self.cur_sid:
            # not known yet whether it is there: not drawn, not to be pressed
            for _off, k, x, y in LF.watch_for(self.name_by_id[sid],
                                              self._plan_env().tag):
                if (k, x, y, 0) in where and (k, x, y, 0) not in st.shown:
                    hide = hide | self._subtree(ws, where[k, x, y, 0])
        for key, on in st.shown.items():
            if key in where:
                part = self._subtree(ws, where[key])
                hide = hide - part if on else hide | part
        # a widget inside a hidden one is hidden too, whatever its own flag
        for key, on in st.shown.items():
            if not on and key in where:
                hide |= self._subtree(ws, where[key])
        for key, v in st.face.items():
            w = ws[where[key]] if key in where else None
            if w is None:
                continue
            if key[0] == "C":
                rid = CHECKBOX_ON if v else CHECKBOX_OFF
            elif key[0] == "I":
                rid = S.bitmap_resource_id(S.analyze(self.img), v)
            else:
                if where[key] not in hide:
                    self._append_dots(ws, where[key], v)
                continue
            if rid and w.get("bitmaps"):
                w["bitmaps"] = [rid] + list(w["bitmaps"][1:])
                w["bitmap_names"] = []
        text = {o for _p, o, _k in LF.slots_for(
            self.name_by_id[sid], self._plan_env().tag)
            if o not in st.text and o[1] != 24 and o != (20, 10)}
        for i, w in enumerate(ws[:len(self.by_id[sid]["widgets"])]):
            if w.get("kind") in self.TEXT_CLASSES and w.get("rect") and (
                    tuple(w["rect"][:2]) in text) and not (
                    self.name_by_id[sid] in LF.PLANS
                    and (sid, i) in self._live_text):      # its plan read it
                self._set_text(w, "")
        return hide

    def _append_dots(self, ws, parent, level):
        """The dimmer slider's twelve dots, 25 px apart: filled up to dot
        number `level`, which also has the ring and its number."""
        x0, y0 = ws[parent]["rect"][:2]
        for k in range(12):
            for proto in self._run_control("DotControl", 88 + 25 * k, y0) or []:
                if proto.get("kind") == "PegPrompt":
                    if k + 1 != level:
                        continue
                    proto = dict(proto, strings=[{"id": None,
                                                  "text": str(level)}])
                elif not proto.get("bitmaps") or (
                        k + 1 > level and proto["bitmaps"][0] != 8314) or (
                        k + 1 < level and proto["bitmaps"][0] == 8313):
                    continue
                w = copy.deepcopy(proto)
                w.update(index=len(ws), parent=parent, children=[])
                w["dot"] = k + 1
                ws.append(w)

    # ------------------------------------------ Z-Wave device screens (DS)
    def _is_device(self, sid):
        name = self.name_by_id.get(sid)       # the action editors: LF.WATCH
        return name in DS.SCREENS and name not in LF.WATCH and (
            self._plan_env() is not None)

    def _device_map(self, sid):
        """``(members in reading order, slider member, {title: prompts})``."""
        cache = self.__dict__.setdefault("_device_maps", {})
        if sid not in cache:
            fw, s = self._fw_analysis(), self.by_id[sid]
            ws, titles = s["widgets"], {}
            members = DS.member_map(fw, s["ctor"], ws)
            slider = DS.slider_member(fw, s["ctor"])
            members.pop(slider, None)

            def rank(item):
                w = ws[item[1]]
                plate = "texture" in str((w.get("bitmap_names") or [""])[0])
                return (2 if w["kind"] in DS.TITLES or plate else
                        1 if w["kind"] == "PegBitmapButton" else 0, item[0])

            for ix in members.values():
                if ws[ix]["kind"] in DS.TITLES:
                    titles[ix] = [k for k in ws[ix].get("children") or []
                                  if ws[k]["kind"] == "PegPrompt"]
            cache[sid] = sorted(members.items(), key=rank), slider, titles
        return cache[sid]

    def _device_walk(self, sid, mem=None):
        """Read a device screen through its own widget pointers: ``(texts,
        state, want)``.  `state` holds what has been read so far:

            {widget index: (visible, bitmap id or None)}
            "slider": dots lit (0..12), or None when it is not shown
            "rows":   [(control class, row, {child: (visible, bitmap, text)})]
            "typed":  (widget index, digits typed so far)

        Lock codes are only ever in "rows" and "typed", never in `texts`: the
        MCP service writes `texts` to its log.
        """
        raw, ptr, want = self._mem_reader(self._mem if mem is None else mem)
        texts, out = {}, {}
        scr = ptr(SCREEN_OBJ_PTR)
        idb = raw(scr + SCREEN_OBJ_ID, 2) if scr else None
        if idb is None or struct.unpack("<H", idb)[0] != sid:
            return texts, out, want
        ws, fw = self.by_id[sid]["widgets"], self._fw_analysis()
        members, slider, titles = self._device_map(sid)
        users = self.name_by_id[sid] == "DoorLockUsersScreen"
        # the pointers, all in one or two reads
        offs = sorted([o for o, _i in members] + [slider] * (slider is not None)
                      + ([0xAC, 0xCC] if users else []))
        at, first = {}, 0
        for k in range(1, len(offs) + 1):
            if k == len(offs) or offs[k] - offs[k - 1] > 0x80:
                lo, hi = offs[first], offs[k - 1] + 4
                b = raw(scr + lo, hi - lo)
                for o in range(lo, hi, 4) if b else ():
                    at[o] = struct.unpack_from("<I", b, o - lo)[0]
                first = k
        if want:
            return texts, out, want

        def look(p, kind):
            """(visible, bitmap id, text) of one widget; None: not read."""
            b = raw(p + DS.STATE_OFF, DS.STATE_LEN)
            if b is None:
                return None
            vt, vis, icon, tp, string_id = DS.state(b)
            if vt != WIDGET_VTABLE.get(kind):
                return None
            rid = S.bitmap_resource_id(fw, icon) if kind == "PegIcon" else None
            text = None
            if kind in DS.TEXT_KINDS:
                text = ("" if not tp else
                        S.string_text(fw, string_id) if string_id else
                        DS.flash_text(fw.data, tp) if tp < len(fw.data) else
                        self._peg_text(raw, ptr, p))
            return vis, rid, text

        for off, ix in members:
            p, kind = at[off], ws[ix]["kind"]
            if not p:
                out[ix] = (False, None)          # not built this time
            elif kind in DS.TITLES:
                for k, o in zip(titles[ix], DS.TITLES[kind]):
                    q = ptr(p + o)
                    got = look(q, "PegPrompt") if q else None
                    if got and got[2] is not None:
                        texts[k] = got[2]
            else:
                got = look(p, kind)
                if got:
                    out[ix] = got[:2]
                    if got[2] is None:
                        continue
                    if kind == "PegEditField":
                        out["typed"] = (ix, got[2])
                    else:
                        texts[ix] = got[2]
        if slider is not None:
            p = at[slider]
            b = raw(p + 0x44, 4) if p else b"\0"
            n = raw(p + DS.LEVEL_OFF, 4) if p else b"\0"
            if b and n:
                n = struct.unpack("<i", n)[0] if b[0] & 1 else None
                if n is None or 0 <= n <= DS.DOTS:
                    out["slider"] = n
        if users:
            rows = []
            for cls, (base, _x) in DS.USER_ROWS.items():
                kids = self._run_control(cls, 0, 0)
                held = DS.member_map(fw, fw.classes[cls].ctors[0], kids)
                for k in range(3):
                    p, seen = at[base + 4 * k], {}
                    if not p:
                        continue
                    b = raw(p + 0x9C, max(held) - 0x98) if held else None
                    for o, i in sorted(held.items()) if b else ():
                        q = struct.unpack_from("<I", b, o - 0x9C)[0]
                        got = look(q, kids[i]["kind"]) if q else None
                        if got:
                            seen[i] = got
                    rows.append((cls, k, seen))
            out["rows"] = rows
        return texts, out, want

    def _device_adopt(self, sid, state):
        """Keep what a walk has read.  A widget not read yet keeps what was
        last read of it on this visit.  A new dict each time: the MCP service
        walks on its own thread."""
        self._live_state[sid] = {**(self._live_state.get(sid) or {}), **state}

    def _device_waiting(self, sid):
        """Is the panel about to redraw `sid` by itself (a radio answer)?"""
        name = self.name_by_id.get(sid)
        since = time.monotonic() - self._last_touch
        if name in DS.DEVICE_SCREENS:
            ws, st = self.by_id[sid]["widgets"], self._live_state.get(sid) or {}
            sending = any(
                isinstance(ix, int) and v[0] and any(
                    str(t.get("text")).startswith("Sending")
                    for t in ws[ix].get("strings") or [])
                for ix, v in st.items())
            return since < (60 if sending else 8)
        if name in DS.WAITING_SCREENS and since < 60:
            st = self._live_state.get(sid) or {}
            return any(isinstance(ix, int) and not v[0] and
                       self.by_id[sid]["widgets"][ix].get("widget_id") == 1002
                       for ix, v in st.items())
        return False

    def _live_probe_walk(self, sid, mem=None):
        """Everything one probe reads for `sid`:
        ``(texts, count, rows, offset, want)``."""
        if self._is_device(sid):
            texts, state, want = self._device_walk(sid, mem)
            self._device_adopt(sid, state)
            return texts, None, None, None, want
        plan = self._plan_walk(sid, mem) if mem is None else None
        if plan is not None:
            if plan[1] is not None or plan[3] is not None:
                self._plan_info[sid] = (plan[2] or 0, plan[3])
            return plan[0], None, plan[1], plan[2], plan[4]
        prog = self._prog_walk(sid, mem)
        if prog is not None:
            return prog[0], None, None, None, prog[2]
        fixed = self._live_fixed_walk(sid, mem)
        if fixed is not None:
            return fixed[0], None, None, None, fixed[1]
        texts, want = self._live_text_walk(sid, mem)
        count, cwant = self._live_count_walk(sid, mem)
        rows, rwant = self._live_rows_walk(sid, mem)
        # the scroll offset, for a decoded-collection list only.  The reads it
        # needs are already banked by `_live_count_walk`/`_live_rows_walk` above
        # (same cached `mem`), so this costs no extra console round-trip.
        off = None
        if sid in LIVE_COLLECTIONS:
            _r, _c, off, _w = self._live_collection_walk(sid, mem)
        tree, twant = self._live_tree_text_walk(sid, mem)
        # The general walk costs one read per widget the first time, so it runs
        # only for the screens that need it, and only until its site cache is
        # warm -- after that `_live_alltext_refresh` re-reads just the string
        # pointers (measured: 44 blocks -> 6 on screen 88).
        if sid in LIVE_TREE_ANY:
            if self._text_sites.get(sid):
                anytxt, awant = self._live_alltext_refresh(sid, mem)
                if not anytxt and not awant:   # cache was dropped: re-walk
                    anytxt, awant = self._live_alltext_walk(sid, mem)
            else:
                anytxt, awant = self._live_alltext_walk(sid, mem)
        else:
            anytxt, awant = {}, []
        # every text walk feeds the ONE `_live_text` map, so they are merged
        # before publish -- `_live_text_publish` drops anything absent from
        # what it is handed, and separate publishes would each drop the
        # others' entries.  Precedence, least to most trusted: the general
        # walk pairs by geometry over the whole tree; the container walk is
        # scoped to a named parent; LIVE_TEXT names an exact member hop.
        prompt, pwant = self._live_prompt_walk(sid, mem)
        # MessageScreen's title/body live in a static buffer rather than in
        # the widget tree (see `_message_text_walk`); a no-op on every other
        # screen.  Merged LAST: the buffer is a verified fixed address, the
        # panel's own message store, so it outranks the geometric walks.
        msg, mwant = self._message_text_walk(sid, mem)
        merged = dict(anytxt)
        merged.update(prompt)              # a modelled, single-word selector
        merged.update(tree)
        merged.update(texts)
        merged.update(msg)
        return (merged, count, rows, off,
                want + cwant + rwant + twant + awant + pwant + mwant)

    def _live_count_publish(self, sid, count):
        """Adopt a probe's collection count.  True when the render changes."""
        if self._live_count.get(sid) == count:
            return False
        if count is None:
            self._live_count.pop(sid, None)
        else:
            self._live_count[sid] = count
        return True

    def _live_text_publish(self, sid, texts):
        """Adopt a finished probe's result.  True when the render must change.

        Called by BOTH transports -- the GUI's queue-driven `_live_text_step`
        and `mcpsvc`'s synchronous probe -- so the stale rule lives in one
        place: anything the walk could not resolve loses its old value.  A
        stale question on a programming screen is worse than a generic one."""
        changed = False
        for ix, s in texts.items():
            if self._live_text.get((sid, ix)) != s:
                self._live_text[(sid, ix)] = s
                changed = True
        for (s_id, ix) in [k for k in self._live_text if k[0] == sid]:
            if ix not in texts:
                del self._live_text[(s_id, ix)]
                changed = True
        return changed

    def _live_text_step(self):
        """Go on with the live read: fold in what has arrived, then ask for the
        next block or move to the next stage.  True: redraw.

        Stages, in order: "id" (which screen, and is a pop-up over it), then
        what the thing on the glass needs -- "text" and "keys" for a screen, or
        "dtext" and "dbody" for a pop-up."""
        changed = False
        while self._stages:
            stage = self._stages[0]
            res, want = self._stage_walk(stage)
            more = bool(want) and self._text_rounds < self._stage_budget(stage)
            moved = self._stage_publish(stage, res, want, more)
            changed = moved or changed
            self._quick_hit = self._quick_hit or bool(moved)
            if not self._text_probe:
                return changed                 # publishing ended this read
            if more:
                self._text_rounds += 1
                self._probe_ask(*self._probe_plan(want))
                return changed
            self._stages.pop(0)
            self._text_rounds = 0
            if self._quick and stage == "text" and (
                    self._settled() or not self._quick_hit
                    or self.cur_sid not in LIVE_VALUES):
                # The values are up, or the press did not touch them: see
                # whether it raised a pop-up instead.
                self._mem.pop(SCREEN_OBJ_PTR, None)
                self._stages.append("id")
        self._text_probe = False
        if self.name_by_id.get(self.cur_sid) == "ArmingScreen" and (
                self._has_plan(self.cur_sid)) and not self._dialog:
            self._probe_later(1000)            # the exit delay counts down
        elif self.name_by_id.get(self.cur_sid) in LF.CHANGING and (
                self._has_plan(self.cur_sid)) and not self._dialog:
            self._probe_later(2000)            # progress, results
        elif self._is_fast(self.cur_sid) and not self._dialog and (
                not self._settled()):
            # read too soon after a press to be sure it saw the new value
            self._probe_later(LIVE_TEXT_DELAY_MS)
        elif not self._dialog and self._device_waiting(self.cur_sid):
            self._probe_later(1000)
        return changed

    def _stage_walk(self, stage):
        sid = self.cur_sid
        if stage == "id":
            res = self._screen_id_walk()
        elif stage == "text":
            res = self._live_probe_walk(sid)
        elif stage == "keys":
            res = self._live_vis_walk(sid)
        elif stage == "dtext":
            res = self._dialog_text_walk()
        else:
            res = self._dialog_fields_walk()
        return res[:-1], res[-1]

    def _stage_budget(self, stage):
        """How many console reads one stage may spend."""
        if stage == "id":
            return 6
        if stage == "keys":
            return LIVE_VIS_MAX_ROUNDS
        if stage == "text":
            return (LIVE_ROWS_MAX_ROUNDS if self._has_plan(self.cur_sid)
                    else self._probe_budget(self.cur_sid))
        return LIVE_ROWS_MAX_ROUNDS

    _state_drawn = None                # the _state_key last published

    def _stage_publish(self, stage, res, want, more):
        """Adopt a stage's result.  `more`: it is still being read."""
        sid = self.cur_sid
        if stage == "text":
            texts = res[0]
            # a device screen's walk has already kept its widget states
            key = self._state_key(sid)
            keys_changed = key != self._state_drawn or (
                self._is_device(sid)
                and self._render_cache[0] != self._render_key(sid))
            self._state_drawn = key
            prog = self._prog_walk(sid)
            if prog is not None and prog[1] is not None:
                keys_changed = self._live_vis_publish(sid, prog[1])
            if more:                           # show each string as it lands
                changed = keys_changed
                for ix, t in texts.items():
                    if self._live_text.get((sid, ix)) != t:
                        self._live_text[(sid, ix)] = t
                        changed = True
                        if prog is not None and ix == 82:
                            # a new question: its answer is not the old one
                            self._live_text.pop((sid, 40), None)
                if prog is not None and 40 in texts:
                    self._live_text[(sid, 40)] = texts[40]
                if sid in self._plan_info and res[2] is not None and (
                        self._watched(sid) is None or any(res[2])):
                    rows = res[2]
                    if self._watched(sid) is None:     # else `keep` did it
                        rows = self._rows_so_far(sid, rows, res[3])
                    changed = self._live_offset_publish(sid, res[3]) or changed
                    changed = self._live_rows_publish(sid, rows) or changed
                return self._look_changed(sid) or changed
            changed = self._live_text_publish(sid, texts)
            changed = self._look_changed(sid) or changed
            changed = self._live_count_publish(sid, res[1]) or changed
            changed = self._live_offset_publish(sid, res[3]) or changed
            return (self._live_rows_publish(sid, res[2]) or changed
                    or keys_changed)
        dlg = self._dialog
        if stage == "dtext" and self._dialog_state != self._dialog_drawn:
            self._dialog_drawn = self._dialog_state
            self._render_cache = (None, None)
            if more:
                return True
        if more and stage == "dbody" and res[0]:
            old = getattr(self, "_dialog_fields", None)
            if not old or old[0] != dlg[1] or not set(res[0].items()) <= set(
                    old[1].items()):
                self._dialog_fields_publish(dlg[1], res[0])
                return True
        if more:
            return False
        if stage == "keys":
            old = self._live_vis.get(sid)
            self._live_vis_publish(sid, None if want else res[0])
            return self._live_vis.get(sid) != old
        if stage == "dtext":
            if want or (self._dialog_text or (None,))[0] == dlg[1] and (
                    self._dialog_text[1] == res[0]):
                return False
            self._dialog_text_publish(dlg[1], res[0])
            return True
        if stage == "dbody":
            old = getattr(self, "_dialog_fields", None)
            if want or old and old[0] == dlg[1] and old[1] == res[0]:
                return False
            self._dialog_fields_publish(dlg[1], res[0])
            return True
        # "id"
        if want or res[0] is None:
            self._stages = ["id"]              # unknown: change nothing
            return False
        if res[0] != sid:
            # The panel is between screens, or a SetScreen line was lost.  Give
            # the line a moment; then believe the panel.
            self._id_misses += 1
            if self._id_misses < 3:
                self._probe_later(400)
                return False
            self._id_misses = 0
            self._probe_cancel()
            self._arrive(res[0])
            return False
        self._id_misses = 0
        changed = (dlg or None) != (res[2] or None)
        self._dialog = res[2]
        if self._dialog:
            self._stages += ["dtext", "dbody"]
        elif not self._quick:
            if (sid in LIVE_PROBE_SCREENS or self._has_plan(sid)
                    or self._is_device(sid)):
                self._stages.append("text")
            if sid in LIVE_VIS_SCREENS and not self._has_plan(sid):
                self._stages.append("keys")
        return changed

    def _look_changed(self, sid):
        new = self._plan_look.get(sid)
        old, self._look_drawn = self._look_drawn, (sid, new)
        return new is not None and old != (sid, new)

    _look_drawn = None

    def _rows_so_far(self, sid, rows, off):
        """Rows still being read, with the texts we have from the last read of
        the same page standing in, so a refresh does not blank the list."""
        old = self._live_rows.get(sid) or ()
        if len(old) != len(rows) or self._live_offset.get(sid) != off:
            return rows
        out = []
        for a, b in zip(rows, old):
            was = dict(b)
            now = dict(a)
            if any(now[i] and was.get(i) and now[i] != was[i]
                   for i in now if i != "look"):
                return rows                    # another device there now
            out.append(tuple((i, t or was.get(i, t)) for i, t in a))
        return out

    @staticmethod
    def _probe_budget(sid):
        """How many console reads one probe of `sid` may spend.

        A LIVE_TEXT walk is a handful of fixed member hops and 12 covers it
        comfortably.  A LIVE_ROWS walk is not comparable: it reads the screen
        object, each of its children to find the row containers by vtable, each
        container's children, and then a string per column.  On `heap88.bin`
        that is 21 objects and 9 strings -- so the budget has to be roomier or
        the walk is cut off every time and 88 never draws a row.  It still
        terminates: the walk asks for strictly fewer blocks each round, and a
        probe that runs out simply publishes nothing.

        A LIVE_TREE_TEXT walk is the SAME SHAPE as a rows walk when its
        container is the screen itself (DateScreen / TimeScreen): it enumerates
        every direct child of the screen -- 21 objects on DateScreen -- to find
        the value PegPrompts by rect, and reading the real `heap_date26.bin`
        dump block by block takes 28 rounds.  The small LIVE_TEXT budget of 12
        cuts it off before it reaches the values, so the probe published
        nothing live even though the walk is correct (MessageScreen, seven
        widgets, fit inside 12 and hid this).  Give any tree-text screen the
        roomier rows budget."""
        if sid in LIVE_COLLECTIONS:
            # five words in at most three rounds -- it needs no more, and a
            # roomy budget would only let a mis-derived address spin
            return LIVE_TEXT_MAX_ROUNDS
        if sid in LIVE_VIS_SCREENS or sid in LIVE_DEVICES:
            # ~40 buttons + a label child each, some labels in a far SDRAM
            # region -- the roomiest walk (see LIVE_VIS_MAX_ROUNDS)
            return LIVE_VIS_MAX_ROUNDS
        if (sid in LIVE_ROWS or sid in LIVE_ROW_CONTROLS
                or sid in LIVE_TREE_TEXT or sid in FIXED_FIELD_SCREENS):
            # a FIXED_FIELD_SCREENS walk enumerates the info PegWindow's whole
            # child list (RadioModemInfoScreen: 14 label/value prompts) plus a
            # string each, the same shape as a rows walk -- it needs the room
            return LIVE_ROWS_MAX_ROUNDS
        return LIVE_TEXT_MAX_ROUNDS

    def _live_text_probe(self):
        """Start a read of what is on the glass: a pop-up if one is up, else the
        live strings and keys of the screen we are showing.

        Triggered by a press or a new screen, never by a timer, so a panel
        nobody is pressing sees no traffic at all.

        One read is outstanding at a time (`_probe_ask`), with a timeout, so a
        lost reply is asked for again rather than ending the probe."""
        self._probe_cancel()
        sid = self.cur_sid
        if not self.port or sid is None or SCREEN_OBJ_PTR is None:
            return
        # The heap moves between visits, so nothing is reused across screens.
        # While we stay on a screen its object does not move: on the screens we
        # can read directly, keep where it is and re-read only the values.
        keep = {}
        if self._is_fast(sid) and self._probe_sid == sid and self._mem:
            _raw, ptr, _w = self._mem_reader(self._mem)
            scr = ptr(SCREEN_OBJ_PTR)
            if scr:
                nav = SCREEN_OBJ_PTR & ~0xF
                idb = (scr + SCREEN_OBJ_ID) & ~0xF
                keep = {a: v for a, v in self._mem.items()
                        if nav <= a < nav + 0x20 or idb <= a < idb + 0x10}
        self._mem = keep
        self._quick = bool(keep) and not self._dialog
        self._quick_hit = False
        self._stages = ["text"] if self._quick else ["id"]
        self._probe_sid = sid
        self._text_rounds = 0
        self._probe_misses = 0
        self._probe_start = time.monotonic()
        self._text_probe = True
        if self._live_text_step():
            self._rerender()

    _probe_sid = None
    #: this read began with the values, and checks for a pop-up afterwards
    _quick = False
    _quick_hit = False                 # ... and has found something new
    _prog_last = None                  # the question state last shown in full
    _prog_moving = False               # a key meant to change it was pressed

    def _is_fast(self, sid):
        """Can `sid` be refreshed from one or two reads of its own object?"""
        return sid in LIVE_VALUES or self._has_plan(sid) or (
            self._is_device(sid)) or (sid is not None and sid == self.id_by_name.get(
                "InstallerKeypadScreen") and self._prog_image() is not None)

    def _settled(self):
        """Did this read start late enough to have seen the last press?"""
        return self._probe_start - self._last_touch >= LIVE_SETTLE_S

    def _probe_later(self, ms):
        """(Re)start the live read in `ms`, replacing any that is pending."""
        self._probe_cancel()
        self._probe_timer = self.after(ms, self._live_text_probe)

    def _probe_cancel(self):
        """Stop the live read, taking back its command if not yet sent."""
        if self._probe_timer is not None:
            self.after_cancel(self._probe_timer)
            self._probe_timer = None
        if self._probe_cmd in self._tx_q:
            self._tx_q.remove(self._probe_cmd)
        self._probe_rd = self._probe_cmd = None
        self._text_probe = False

    @staticmethod
    def _probe_plan(want):
        """(address, length) of one read: the first wanted block, plus others
        that follow it closely."""
        a, n = want[0]
        end = a + n
        for b, m in sorted(want[1:]):
            if a <= b <= end + PROBE_JOIN and b + m - a <= PROBE_MAX:
                end = max(end, b + m)
        end = max(end, a + PROBE_MIN)
        if a < SDRAM_HI:
            end = min(end, SDRAM_HI)
        return a, end - a

    def _probe_ask(self, a, n):
        self._probe_rd = (a, n)
        self._probe_cmd = "memory_dump %08X %X" % (a, n)
        if self._probe_timer is not None:
            self.after_cancel(self._probe_timer)
        # 16 bytes print as ~80 characters: ~2.6 ms a byte at 19200
        self._probe_timer = self.after(
            1200 + 4 * n + int(1000 * getattr(self.port, "slack", 0)),
            self._probe_timeout)
        self._send(self._probe_cmd)

    def _probe_timeout(self):
        self._probe_timer = None
        if self._over_ip and self._probe_cmd in self._tx_q:
            self._probe_timer = self.after(1000, self._probe_timeout)
            return                       # not even sent yet
        if self._probe_done(False):
            self._rerender()

    def _probe_done(self, complete):
        """The current read is over; go on, or give up after PROBE_MISSES
        reads in a row that came back short."""
        self._probe_rd = None
        self._probe_misses = 0 if complete else self._probe_misses + 1
        if self._probe_misses >= PROBE_MISSES:
            self._probe_cancel()
            self._log("live text: no usable reply for screen %s" % self.cur_sid)
            self._deaf_begin()
            return False
        if complete:
            self._deaf_end()
        return self._live_text_step()

    # ------------------------------------------------ a panel too busy to answer
    # A list with several names too long for their row keeps the panel's UI task
    # scrolling them, all the time, and the console task never gets a turn
    # (`switches & controls`; both firmwares have the code).  What is sent then
    # waits in the panel: a press would land on whatever screen comes next, and
    # the 65th waiting command is a fatal error.  So: nothing more is sent, but
    # for a read now and then to see whether it is back.
    _deaf = 0                          # reads tried since it stopped answering
    _deaf_timer = None
    _unanswered = 0                    # commands since the last reply

    def _deaf_begin(self):
        if self._deaf or not self.port:
            return
        self._deaf = 1
        self._log("the panel has stopped answering: it is probably busy "
                  "scrolling long names on this screen.  Press HOME on the "
                  "panel itself.  Until it answers, nothing is sent.")
        self._deaf_wait()

    def _deaf_wait(self):
        self._deaf_timer = self.after(DEAF_RETRY_MS, self._deaf_retry)

    def _deaf_retry(self):
        self._deaf_timer = None
        if not self._deaf or not self.port:
            return
        self._deaf += 1
        if SCREEN_OBJ_PTR:
            self._send("memory_dump %08X %X" % (SCREEN_OBJ_PTR, PROBE_MIN))
        if self._deaf <= DEAF_TRIES:
            self._deaf_wait()

    def _deaf_end(self):
        """It answered, or reported a new screen."""
        if self._deaf_timer is not None:
            self.after_cancel(self._deaf_timer)
            self._deaf_timer = None
        if not self._deaf:
            return
        self._deaf = self._probe_misses = 0
        self._log("the panel answers again")
        self._probe_later(LIVE_TEXT_DELAY_MS)

    def _deaf_refuses(self, what):
        if self._deaf:
            self._log("%s was not sent: the panel is not answering, and would "
                      "act on it later, on another screen.  Press HOME on the "
                      "panel itself." % what)
        return bool(self._deaf)

    def _probe_line(self, line):
        """Bank one reply row of the current read.  True: redraw."""
        row = self._mem_row(line)
        if row and self._deaf:
            self._deaf_end()
        if not row or self._probe_rd is None:
            return False
        a, n = self._probe_rd
        addr, vals = row
        if not a <= addr < a + n:
            return False                       # left over from another read
        for k, v in enumerate(vals):
            self._mem[addr + k] = v
        if addr + self.MEM_ROW_BYTES < a + n:
            return False                       # more rows to come
        return self._probe_done(all(k in self._mem for k in range(a, a + n)))

    def _live_text_for(self, sid):
        """[(widget_index, text)] read off the panel for `sid`."""
        return [(ix, s) for (s_id, ix), s in self._live_text.items()
                if s_id == sid]

    # ---------------------------------------------- history-filter enable mask
    def _take_filter_row(self, addr, vals):
        """If `(addr, vals)` is the `memory_dump` row covering the history-filter
        singleton's flag(+0) and mask(+8), update `self._filter_mask` and return
        True; otherwise return False and change nothing.

        The constructed-flag is honoured: a clear flag means the singleton does
        not exist yet, which is UNKNOWN (None) -- never "all filters off".  The
        singleton is built lazily on the first visit to SystemHistoryFilterScreen,
        which is why the read only succeeds once the panel has been there."""
        facts = FILTER_FACTS.get("SystemHistoryFilterScreen")
        if not facts:
            return False
        base = facts["flag_addr"]
        if not (addr <= base and base + 12 <= addr + len(vals)):
            return False
        o = base - addr
        flag = (vals[o] | (vals[o + 1] << 8)
                | (vals[o + 2] << 16) | (vals[o + 3] << 24))
        mask = (vals[o + 8] | (vals[o + 9] << 8)
                | (vals[o + 10] << 16) | (vals[o + 11] << 24))
        self._filter_mask = mask if flag else None
        return True

    def _parse_filter_reply(self, text):
        """Decode the enable mask from the reply to a `memory_dump` WE issued for
        the filter singleton, and return it (or None while UNKNOWN).

        Scoped to a reply we asked for, exactly like `_parse_users_reply`: the
        render path (`mcpsvc._ensure_filter_mask`) calls this synchronously so
        the very next compose sees the mask, rather than waiting for the async
        line stream to reach `_parse_live`.

        Handles BOTH `memory_dump` reply shapes.  A 16-byte read answers in the
        BARE form -- `      DIAG:  01 00 00 00 ...` with NO leading address --
        which `_mem_row` (address-anchored) never matches; the live filter read
        is exactly 0x10 bytes, so that is the form the panel actually sends.
        The address the reply omits is the one we asked for, so it is supplied
        from `flag_addr`."""
        facts = FILTER_FACTS.get("SystemHistoryFilterScreen")
        for line in text.splitlines():
            row = self._mem_row(line)
            if row and self._take_filter_row(*row):
                return self._filter_mask
            if facts and "DIAG:" in line:
                toks = line.split("DIAG:", 1)[1].split()
                vals = [int(t, 16) for t in toks
                        if len(t) == 2
                        and all(c in "0123456789abcdefABCDEF" for c in t)]
                if len(vals) >= 12 and self._take_filter_row(
                        facts["flag_addr"], vals):
                    return self._filter_mask
        return None

    def _toggle_state(self, sid, ix):
        """Live checked state for the toggle at (sid, ix), or None.

        None means one of two different things and both are reported rather
        than papered over: the widget is a toggle with no decoded firmware
        binding at all (not in TOGGLE_BINDS), or it has one but the panel has
        not answered the config read yet."""
        fixed = TOGGLE_FIXED.get((sid, ix))
        if fixed is not None:
            return fixed
        bit = HISTORY_FILTER_BINDS.get((sid, ix))
        if bit is not None:
            # history-filter checkbox: reflect one bit of the live enable mask.
            # None (mask not read, or singleton unconstructed) leaves the box
            # at its design-time bitmap, exactly like an unanswered config read.
            if self._filter_mask is None:
                return None
            return bool(self._filter_mask & (1 << bit))
        name = TOGGLE_BINDS.get((sid, ix))
        if name is None:
            return None
        return self._config_field(name)

    def _toggle_widgets(self, sid, ws):
        """Every widget on `sid` whose bitmap is one half of a toggle pair.

        Structural, not a hard-coded list: a PegIcon drawn with `checkbox_off`
        / `checkbox_on` / `radio_button_off` / `radio_button_on` IS a toggle,
        whatever screen it is on.  Yields (index, off_bitmap, on_bitmap)."""
        out = []
        for i, w in enumerate(ws):
            bms = w.get("bitmaps") or []
            if not bms:
                continue
            pair = TOGGLE_PAIR.get(bms[0])
            if pair:
                out.append((i, pair[0], pair[1]))
        return out

    def _apply_toggles(self, sid, ws):
        """Swap each bound toggle's bitmap for the one the live state selects.

        `SecurityMenuScreen`'s ctor picks resource index 0x62 (8283, checked)
        or 0x61 (8282, unchecked) straight from the config byte; this is the
        same decision made against the same byte.  A toggle with no live value
        keeps whatever the constructor built, because a checkbox drawn in the
        wrong state is a lie and a checkbox drawn in the design-time state is
        at least the template."""
        for ix, off_b, on_b in self._toggle_widgets(sid, ws):
            state = self._toggle_state(sid, ix)
            if state is None:
                continue
            want = on_b if state else off_b
            w = ws[ix]
            if (w.get("bitmaps") or [None])[0] == want:
                continue
            w["bitmaps"] = [want] + list((w.get("bitmaps") or [])[1:])
            w["bitmap_names"] = []             # force a re-lookup by id

    def _apply_selection(self, sid, ws):
        """Light the one radio-style button the live config selects.

        DisplayLitScreen 33 lights the backlight-timeout button matching the
        seconds value at config_info+0x7E by swapping its face from
        `button_deselect` to `button_selected` (the ctor's select helper at
        0x003A63F4).  Same decision, same source byte.  An unknown timeout, or
        one that maps to no visible button, leaves every button on its
        design-time face -- a highlight on the wrong option is worse than none,
        exactly as `_apply_toggles` leaves an unknown checkbox alone."""
        spec = DISPLAY_SELECT.get(sid)
        if not spec:
            return
        val = self._config_value(*spec["field"])
        if val is None:
            return
        ix = spec["map"].get(val)
        if ix is None or not (0 <= ix < len(ws)):
            # firmware would light `always` here, but it is the hidden option on
            # this build -- leave the template rather than highlight a phantom
            return
        w = ws[ix]
        bms = w.get("bitmaps") or []
        names = [(n or "").lower() for n in (w.get("bitmap_names") or [])]
        # the selected face is the button's `button_selected` bitmap; find it by
        # name and fall back to the middle (down) slot the pair convention uses
        sel = next((j for j, n in enumerate(names)
                    if "select" in n and "deselect" not in n), None)
        if sel is None and len(bms) >= 2:
            sel = 1
        if sel is None or sel >= len(bms) or bms[0] == bms[sel]:
            return
        w["bitmaps"] = [bms[sel]] + list(bms[1:])
        w["bitmap_names"] = []                 # force a re-lookup by id

    @staticmethod
    def _repair_icon_rects(ws):
        """Give a button's lone PegIcon child a rect when fwres recovered none,
        by copying the button-relative rect of a SAME-SIZED, SAME-NAMED icon on
        another button.

        InstallerKeypadScreen's LEFT arrow is the case fwres missed: its icon
        (`icon_status_men`) came out with rect None while the RIGHT arrow's did,
        so the LEFT button drew as a bare plate.  The two arrow buttons are the
        same size, so the RIGHT icon's offset inside its own button places the
        LEFT icon exactly -- verified against the live heap ([265,121,290,147]).
        Keyed by (button size, icon bitmap NAME) so only a like-for-like icon is
        ever used as the template."""
        def icon_child(i):
            for c in (ws[i].get("children") or []):
                if (isinstance(c, int) and 0 <= c < len(ws)
                        and ws[c].get("kind") == "PegIcon"):
                    return c
            return None

        templates, missing = {}, []
        for i, w in enumerate(ws):
            if w.get("kind") != "PegBitmapButton" or not w.get("rect"):
                continue
            ic = icon_child(i)
            if ic is None:
                continue
            name = (ws[ic].get("bitmap_names") or [None])[0]
            r = w["rect"]
            key = ((r[2] - r[0], r[3] - r[1]), name)
            ir = ws[ic].get("rect")
            if ir:
                templates.setdefault(key, [ir[0] - r[0], ir[1] - r[1],
                                           ir[2] - r[0], ir[3] - r[1]])
            else:
                missing.append((ic, r, key))
        for ic, r, key in missing:
            rel = templates.get(key)
            if rel:
                ws[ic]["rect"] = [r[0] + rel[0], r[1] + rel[1],
                                  r[0] + rel[2], r[1] + rel[3]]

    @staticmethod
    def _subtree(widgets, ix):
        """`ix` and every descendant -- PEG hides a window's children with it."""
        out, stack = set(), [ix]
        while stack:
            i = stack.pop()
            if i in out or not (0 <= i < len(widgets)):
                continue
            out.add(i)
            stack.extend(widgets[i].get("children") or [])
        return out

    @staticmethod
    def _blank(w):
        """Detach a widget the way SetChildVisible(…, false) does: it draws
        nothing at all, rather than drawing an empty box.

        `hidden_live` marks it as DELIBERATELY detached.  Without that flag a
        detached control class is indistinguishable from one whose geometry
        fwres failed to recover -- both end up with rect None -- and hiding a
        control would silently trade one audit finding for another."""
        w["rect"] = None
        w["bitmaps"] = []
        w["bitmap_names"] = []
        w["strings"] = []
        w["background_bitmap"] = None
        w["hidden_live"] = True

    @staticmethod
    def _set_text(w, text):
        w["strings"] = [{"id": None, "text": text}] if text else []

    def _badge_groups(self, widgets):
        """Structural badge detection (RENDER_GAP s5): a PegBitmapButton whose
        children hold a PegIcon and a PegPrompt whose only string is a decimal
        literal.  Matches exactly the four real badges in the image."""
        out = []
        for i, w in enumerate(widgets):
            if w.get("kind") != "PegBitmapButton":
                continue
            kids = [k for k in (w.get("children") or []) if 0 <= k < len(widgets)]
            icons = [k for k in kids if widgets[k].get("kind") == "PegIcon"]
            prompts = [k for k in kids if widgets[k].get("kind") == "PegPrompt"
                       and len(widgets[k].get("strings") or []) == 1
                       and (widgets[k]["strings"][0].get("text") or "").strip().isdigit()]
            if not (icons and prompts):
                continue
            names = " ".join((widgets[k].get("bitmap_names") or [""])[0] or ""
                             for k in icons).lower()
            if "alert" in names:
                role = "alerts"
            elif "alarm" in names:
                role = "alarms"
            elif "message" in names:
                role = "messages"
            else:
                continue
            out.append({"button": i, "prompt": prompts[0], "icons": icons, "role": role})
        return out

    def _badge_count(self, role):
        return {"alerts": self._alerts, "alarms": self._alarms,
                "messages": self._messages}.get(role)

    # ------------------------------------------------- extraction-fault repair
    def _duplicate_widgets(self, live, ws):
        """Widget indices fwres emitted a SECOND time for one constructor call.

        A widget's ``at`` is the call site that built it, so two records sharing
        an ``at`` are one object listed twice.  EnergyMonitorScreen (45) is the
        only screen in the image where this happens, and it accounts for 24 of
        the 58 overprints on its own -- every one of its widgets 0..23 is
        repeated as 28..51 with identical ctor/at/rect/bitmaps/strings.

        Root cause, for whoever fixes it upstream: ``fw.classes`` records
        ``EnergyMonitorScreen.ctors == [0x003404E4, 0x00341240]``.  Only the
        first is a constructor; 0x00341240 is an ordinary method the ctor
        tail-calls at 0x00341234.  That makes widget 27 come out with
        ``kind == 'EnergyMonitorScreen'`` -- a screen holding itself -- and
        ``screens._expand_child`` then re-runs ``ctors[0]``, i.e. the screen's
        own constructor, appending a duplicate of the whole widget list.

        The proper fix is a self-recursion guard in ``screens._expand_child``;
        that belongs in screens.py and would move every static render, so it is
        repaired here in the live tree instead.  Keeping the FIRST record keeps
        the one whose confidence is 1.0 (the duplicates carry 0.8)."""
        seen, dup = {}, set()
        for i, w in enumerate(ws):
            at = w.get("at")
            if at is None:
                continue
            if at in seen:
                dup |= self._subtree(ws, i)
            else:
                seen[at] = i
        # The self-kind container that triggered the bogus expansion (widget 27
        # on screen 45, ``kind == 'EnergyMonitorScreen'``) is deliberately LEFT
        # ALONE.  It has no bitmap and no string, so it puts no ink on the
        # screen and cannot overprint anything; detaching it would only strip
        # the rect and child list that mark it as an expanded control, and it
        # would then be reported as an unpainted control instead.  Removing the
        # duplicated descendants above is the whole fix.
        return dup

    # --------------------------------------------- mutually exclusive widgets
    #: `SecurityScreen::UpdateState` 0x00434EC8 drives the two tiles that share
    #: [401,128,465,191] from one flag, read at 0x004351C4..0x00435204:
    #:      w28 (member 0x0EC, installer-test tile)  visible <=> flag != 0
    #:      w30 (member 0x0F4, speaker tile)         visible <=> flag == 0 and
    #:                                                status_field(0) == 0
    #: The flag is the installer-test byte (`sensor_test_in_progress` on the
    #: console).  Strictly exclusive -- at most one, sometimes neither.  The
    #: real capture shows the SPEAKER tile with the unit out of installer test,
    #: which is what this resolves to.
    def _security_tile_keep(self, members):
        test = self._pstat.get("sensor_test_in_progress")
        if test is None:
            return None                       # unknown -> fall back
        return members[0] if test else members[-1]

    def _armed_evidence(self):
        """True once the panel has actually told us whether it is armed."""
        return bool(self._armed_known or self._alarm_state is not None)

    def _effective_alarm_state(self):
        """The alarm state to render, derived when it was never pushed.

        `_alarm_state` is only ever set by a PUSHED `alarm_set_state:` /
        `ALARM_STATE_CHANGE` line.  No console command reports it, so a session
        that attaches after boot never sees one and title line 1 rendered
        empty -- while the real panel was showing `System Ready, Not Armed`
        (caught by a live status-bar `compare` on screen 53).  That is the same
        fault as the empty alert list: state that only arrives by push is
        missing on a late attach, and the cure is the same -- derive it from
        what CAN be queried.

        Two facts are queryable and between them they pin the state the panel
        renders:

          * armed / disarmed -- `alarm_eeprom_info` prints `is_armed  N`, which
            is why `_armed_known` works on a mid-session attach at all;
          * ready / not ready -- `zones` prints every zone's OPEN/CLOSED, and
            READY is exactly "no zone open".  That equivalence is not new here:
            `_armed_state_hide` already uses `_ready_to_arm()` to choose the
            green arm button over the amber one, which is the same decision the
            firmware makes from the same state.

        Anything less than both facts returns None and line 1 stays empty,
        because a status line is the most-read text on the panel and a wrong
        one is worse than an absent one.  In particular the ARMED branch does
        not invent a mode: `status_text` renders a bare `System Armed` rather
        than guessing stay/away."""
        if self._alarm_state:
            return self._alarm_state
        if not self._armed_known:
            return None
        if self._is_armed:
            return "ARMED"
        ready = self._ready_to_arm()
        if ready is None:
            return None                       # zones never arrived
        return "READY" if ready else "NOT_READY"

    #: Texts owned by the arm/disarm state machine.  When that machine abstains
    #: for want of evidence the general selector must abstain too, or a panel
    #: that never reported its armed state would silently get a GUESS instead of
    #: the stacked design-time template it is supposed to degrade to.
    ARMED_TEXTS = ("arm", "disarm", "quick exit")

    def _member_held(self, sid, ws):
        """Widget indices the screen constructor stores into a ``this`` member.

        Read straight off the constructor: immediately after the ``bl`` that
        builds a widget (the widget's own ``at``) the ctor does
        ``str rD,[r4,#imm12]`` -- ARM encoding ``0xE584_D_imm``, r4 being
        ``this`` throughout these constructors.  A widget the screen keeps a
        handle to is one it can later show, hide or retarget; a widget with no
        member is static decoration that is only ever drawn once.

        That distinction is exactly the mutual-exclusion evidence we need, and
        it agrees with the much more expensive whole-image scan of the
        ``SetChildVisible`` helper at 0x003AEFC8: every stacked group the audit
        calls MATERIAL is fully member-held, and the InstallerKeypad (58) /
        InstallerToolbox (59) groups -- whose widgets live in an indexed array
        with no member stores at all -- are not.  Those two screens are the ones
        whose overlaps are cosmetic, so the gate declines exactly the cases a
        geometric heuristic would have got wrong."""
        cache = getattr(self, "_held_cache", None)
        if cache is None:
            cache = self._held_cache = {}
        if sid in cache:
            return cache[sid]
        held = set()
        try:
            d = S.analyze(self.img).data
            for i, w in enumerate(ws):
                at = w.get("at")
                if not at:
                    continue
                for a in range(at + 4, at + 0x44, 4):
                    v = S.u32(d, a)
                    if (v & 0xFFFF0000) == 0xE5840000:     # str rD,[r4,#imm12]
                        held.add(i)
                        break
        except Exception:
            held = set()
        cache[sid] = held
        return held

    def _exclusive_hide(self, sid, ws, already):
        """Collapse each stacked group of mutually exclusive widgets to one.

        Generalises what `_armed_state_hide` does for arm/disarm.  A group is
        the same thing the audit calls an `overprint`: two or more painting
        widgets whose rects coincide (IoU > 0.8), none of them an ancestor of
        another, with at least two competing INK SOURCES of the same sort.  The
        firmware shows one at a time; `compose()` draws the design-time template
        and so stacks them all.

        Only groups that pass the `_member_held` evidence gate are touched.
        Selection, in order:
          1. a decoded firmware condition for that screen, evaluated against
             live state (SecurityScreen's two tiles are the one such case);
          2. otherwise the LOWEST widget index -- the first the constructor
             built, which is the state the screen powers up in.  This is the
             deterministic rule for groups whose selector we cannot evaluate:
             `lock` before `unlock`, `accept` before `retry`, the first of the
             four garage-door states, the 12-hour axis before the 24-hour one.
        """
        hide = set()
        held = self._member_held(sid, ws)

        def rect(i):
            r = ws[i].get("rect")
            return r if (r and len(r) == 4) else None

        def paints(i):
            w = ws[i]
            return bool([s for s in (w.get("strings") or []) if s.get("text")]
                        or w.get("bitmaps") or w.get("background_bitmap"))

        def ancestor(anc, node):
            seen, i = set(), node
            while True:
                p = ws[i].get("parent", -1) if 0 <= i < len(ws) else -1
                if not isinstance(p, int) or not (0 <= p < len(ws)) or p in seen:
                    return False
                if p == anc:
                    return True
                seen.add(p)
                i = p

        def held_or_child(i):
            seen = set()
            while 0 <= i < len(ws) and i not in seen:
                if i in held:
                    return True
                seen.add(i)
                i = ws[i].get("parent", -1)
                if not isinstance(i, int) or i < 0:
                    return False
            return False

        cand = [i for i in range(len(ws))
                if i not in already and rect(i) and paints(i)]
        parent = {i: i for i in cand}

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for a in range(len(cand)):
            for b in range(a + 1, len(cand)):
                i, j = cand[a], cand[b]
                if self._iou_incl(rect(i), rect(j)) > 0.8:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj
        groups = {}
        for i in cand:
            groups.setdefault(find(i), set()).add(i)

        for members in groups.values():
            members = sorted(members)
            if len(members) < 2:
                continue
            # Reduce the group to its ROOTS -- the members whose ancestors are
            # all outside it.  A button and the label it owns land in the same
            # IoU group (the label fills the button), and the old code threw the
            # WHOLE group away the moment it saw that relationship.  That is why
            # two stacked buttons, each with its own label, were never collapsed:
            # InstallerToolbox 59 drew `installer test` and `end installer test`
            # on top of each other, and InstallerKeypad 58 drew four labels in
            # one key.  One root is genuinely container+own-label; two or more
            # roots are competing controls.
            roots = [i for i in members
                     if not any(ancestor(j, i) for j in members if j != i)]
            if len(roots) < 2:
                continue                       # container + its own label
            members = roots
            if not (all(held_or_child(i) for i in members)
                    or self._stacked_controls(ws, members)):
                continue                       # no firmware evidence -- leave it
            with_bmp = [i for i in members if ws[i].get("bitmaps")]
            with_txt = [i for i in members
                        if [s for s in (ws[i].get("strings") or []) if s.get("text")]]
            compete = with_bmp if len(with_bmp) >= 2 else with_txt
            if len(compete) < 2:
                continue
            if not self._armed_evidence():
                # the label lives on a CHILD of the button, so look at the
                # whole subtree of every member before disclaiming ownership
                owned = False
                for i in members:
                    for j in self._subtree(ws, i):
                        for s in (ws[j].get("strings") or []):
                            if (s.get("text") or "").strip().lower() in self.ARMED_TEXTS:
                                owned = True
                if owned:
                    continue                   # defer to _armed_state_hide
            keep = None
            if (sid == SCREEN_ID_OF.get("SecurityScreen")
                    and set(compete) == {28, 30}):
                keep = self._security_tile_keep(compete)
            if keep is None:
                keep = self._unshifted_key(ws, compete)
            if keep is None:
                keep = compete[0]              # first constructed = power-on state
            for i in compete:
                if i != keep:
                    hide |= self._subtree(ws, i)
        return hide

    def _stacked_controls(self, ws, members):
        """True when `members` are opaque control PLATES sharing one rect.

        The `_member_held` gate asks whether the screen keeps a handle it could
        later show or hide.  Screens that build their controls in an indexed
        ARRAY -- InstallerKeypad 58 and InstallerToolbox 59 -- keep no per-widget
        member at all, so the gate declined them, and the code assumed that made
        their overlaps cosmetic.  The real framebuffer captures
        `058_InstallerKeypadScreen_real.png` and `059_InstallerToolboxScreen_real.png`
        settle it: the panel draws ONE label per key, not four, and one button in
        the top-right toolbox slot, not two.  The array is retargeted at run time
        instead of being shown and hidden, which the member test cannot see.

        So a second, geometric form of evidence: two or more top-level widgets
        that each paint their own button bitmap over essentially the same rect.
        Two opaque plates cannot both be on screen -- whichever is drawn second
        covers the first completely -- so the panel is showing exactly one.
        """
        if len(members) < 2:
            return False
        for i in members:
            w = ws[i]
            p = w.get("parent", -1)
            if isinstance(p, int) and 0 <= p < len(ws):
                return False                   # not a top-level plate
            if not w.get("bitmaps"):
                return False                   # no plate of its own
        r0 = ws[members[0]].get("rect")
        return all(self._iou_incl(r0, ws[i].get("rect")) > 0.9
                   for i in members[1:])

    def _unshifted_key(self, ws, compete):
        """For a stack of single-character keypad keys, the DIGIT.

        InstallerKeypad 58 stacks the alpha layout on the numeric one -- `A` on
        `1`, `F` on `6` -- and the constructor order is not consistent between
        slots, so "first constructed" picks the letter on some keys and the
        digit on others (the real capture shows `1` and `6`).  The screen owns a
        `shift` key, which is what swaps the two sets, and a screen powers up
        unshifted; the digits are therefore the power-on state for the whole
        block.  Returns None when the stack is not an alpha/numeric key pair, so
        every other group keeps the plain first-constructed rule.
        """
        def label(i):
            for j in sorted(self._subtree(ws, i)):
                for s in (ws[j].get("strings") or []):
                    t = (s.get("text") or "").strip()
                    if t:
                        return t
            return ""
        labels = {i: label(i) for i in compete}
        if not all(len(t) == 1 for t in labels.values()):
            return None
        digits = [i for i in compete if labels[i].isdigit()]
        alphas = [i for i in compete if labels[i].isalpha()]
        if not digits or not alphas:
            return None
        return digits[0]

    @staticmethod
    def _iou_incl(a, b):
        """IoU over INCLUSIVE rects -- the audit's convention."""
        if not a or not b:
            return 0.0
        ix = max(0, min(a[2], b[2]) - max(a[0], b[0]) + 1)
        iy = max(0, min(a[3], b[3]) - max(a[1], b[1]) + 1)
        inter = ix * iy
        if inter <= 0:
            return 0.0
        aa = max(0, a[2] - a[0] + 1) * max(0, a[3] - a[1] + 1)
        bb = max(0, b[2] - b[0] + 1) * max(0, b[3] - b[1] + 1)
        u = aa + bb - inter
        return inter / u if u > 0 else 0.0

    def _run_control(self, cls_name, a1, a2):
        """Widget list for one scalar-argument control, recovered by re-running
        its constructor with the (x, y) the host screen actually passes --
        exactly what ``_env_pages`` does for EnvironmentControl.  Cached."""
        key = (cls_name, a1, a2)
        cache = getattr(self, "_ctl_cache", None)
        if cache is None:
            cache = self._ctl_cache = {}
        if key in cache:
            return cache[key]
        out = []
        try:
            fw = S.analyze(self.img)
            prop = S._Prop(fw.data, fw.code_lo, fw.code_hi)
            prop.child_fields = S._child_field_provider(fw, prop)
            resname = {}
            for e in fw.img.entries():
                r = getattr(e, "resource_id", None)
                if isinstance(r, int):
                    resname[r] = getattr(e, "name", "?")
            c = fw.classes.get(cls_name)
            if c and getattr(c, "ctors", None):
                ctor = c.ctors[0]
                tr = S._run_class(fw, prop, ctor, binds={"a1": a1, "a2": a2})
                sc = S._make_screen(fw, prop, c, ctor, tr, {}, resname,
                                    self.lcd_w, self.lcd_h)
                out = sc["widgets"]
        except Exception:
            out = []
        cache[key] = out
        return out

    def _splice_controls(self, sid, live, ws):
        """Give the scalar-argument controls their real geometry back.

        These classes take plain ``(x, y)`` ints rather than a ``PegRect*``, so
        fwres recovers no rect for them and ``compose()`` draws nothing in that
        region -- the ``unpainted_control`` class of defect, and the same one
        EnvironmentControl had.  The cure is the same: re-run the constructor
        with the arguments the host screen really passes.

        The binds are read off the host screen's own constructor:

          17 BrightnessVolumeScreen w12/w13  SliderControl(0,55) / (0,128)
                                             -- 0x003ED0D4 / 0x003ED114
          85 SwitchScreen         w27        ThinSliderControl(0,154) 0x003A53D8
          86 SwitchActionScreen   w24        ThinSliderControl(0,154) 0x0042E2B0
          34 DoorLockScreen       w31        BatteryControl(18,161)   0x003DD578
          85 SwitchScreen         w28        BatteryControl(26,56)    0x003A54D0
          90 ThermostatScreen     w44        BatteryControl(331,57)   0x003A369C

        The three BatteryControl call sites do not pass literals -- they read a
        sibling window's rect (``ldrsh r0,[r5,#4]`` / ``#6`` then ``+14`` or
        ``+7``) and then Add() the control to that same window, which fwres has
        already recorded as the widget's parent.  So the binds are derived from
        the parent rect rather than hard-coded, and the arithmetic is checked
        against it at run time.

        Only children that actually put ink down (a rect AND a bitmap) are
        spliced in.  BatteryControl's second icon is deliberately dropped: it is
        ``icon_unknown``, gated at run time through the same SetChildVisible
        helper, and it sits on top of the frame icon -- attaching it would swap
        one defect for an overprint."""
        table = CONTROL_BINDS.get(sid)
        if not table:
            return
        for ix, (cls_name, a1, a2, dx, dy) in table.items():
            if not (0 <= ix < len(ws)):
                continue
            w = ws[ix]
            if w.get("kind") != cls_name or w.get("rect"):
                continue                       # already recovered -- leave it
            if a1 is None:                     # derive from the parent window
                p = w.get("parent", -1)
                pr = ws[p].get("rect") if isinstance(p, int) and 0 <= p < len(ws) else None
                if not pr:
                    continue
                a1, a2 = pr[0] + dx, pr[1] + dy
            kids = self._run_control(cls_name, a1, a2)
            if not kids:
                continue
            drawn = [k for k in kids
                     if k.get("rect") and (k.get("bitmaps") or k.get("background_bitmap"))]
            if cls_name == "BatteryControl":
                drawn = drawn[:1]              # frame only; see the docstring
            if not drawn:
                continue
            xs = [k["rect"][0] for k in drawn] + [k["rect"][2] for k in drawn]
            ys = [k["rect"][1] for k in drawn] + [k["rect"][3] for k in drawn]
            w["rect"] = [min(xs), min(ys), max(xs), max(ys)]
            new = []
            for k in drawn:
                k = copy.deepcopy(k)
                k["parent"] = ix
                k["children"] = []
                k["own_handler"] = True
                k["note"] = ("spliced from %s ctor re-run with a1=%d a2=%d"
                             % (cls_name, a1, a2))
                swap = ICON_SWAP.get((sid, ix))
                if swap and k.get("bitmaps"):
                    b0 = k["bitmaps"][0]
                    if b0 in swap:
                        k["bitmaps"] = [swap[b0]] + list(k["bitmaps"][1:])
                        k["bitmap_names"] = []
                new.append(len(ws))
                ws.append(k)
            w["children"] = list(w.get("children") or []) + new

    def _append_row_controls(self, sid, live, ws):
        """Draw the run-time row list by re-running its control's constructor.

        The rows of a LIVE_ROW_CONTROLS screen are objects the refresh routine
        NEWs as it populates; nothing in the design-time tree stands in for
        them, so `compose()` leaves that whole band as bare page background --
        the `empty panel` class of defect StatusScreen 84, SystemHistoryScreen
        88 and UsersScreen each had, and which each fixed with its own painter.

        This needs no painter.  The constructor is re-run at the (x, y) the
        refresh routine passes for row k, exactly as `_splice_controls` does for
        the scalar-argument controls, and its widgets are APPENDED to the
        screen -- so the plate bitmap, the framed prompts, the icon, the fonts
        and every colour come from the loaded image rather than from values
        sampled out of a capture.  That is also what makes it dual-firmware
        safe: the class name resolves per image and each image draws its own
        artwork.

        Only a string the panel actually produced is written in.  A row slot the
        walk could not read keeps the constructor's own text, which for
        ChimeControl's state line is string 350 `disabled` -- the panel's own
        default -- rather than a blank."""
        panel = self._plan_seen.get("panel")
        if panel and self.name_by_id.get(sid) == "CodeScreen" and (
                sid == self.cur_sid):
            for x, y, pair in panel[2]:
                for proto, t in zip(self._run_control(
                        "SimpleEventControl", x, y) or [], pair):
                    w = copy.deepcopy(proto)
                    w.update(index=len(ws), parent=-1, children=[],
                             strings=[{"id": None, "text": t or ""}])
                    ws.append(w)
            return
        watched = self._watched(sid) is not None
        spec = (watched and self._plan_rows_spec(sid)
                or LIVE_COLLECTIONS.get(sid) or LIVE_ROW_CONTROLS.get(sid)
                or self._plan_rows_spec(sid))
        if not spec:
            return
        rows = self._live_rows.get(sid)
        if not rows:
            return                             # probe has not landed: as today
        cls, x0 = spec["control"], spec["x"]
        per = spec.get("per_page") or len(rows)
        # The chime/mute icon is shown ONLY on rows whose chime state is the
        # default (`disabled`); the firmware hides it with SetChildVisible when
        # the zone's chime is enabled -- see `021_ChimeScreen_p2_real.png`, where
        # the `voice only` row carries no icon while the two `disabled` rows do.
        # The default state is CHIME_STATE_TEXTS[0]; empty (unrecognised image)
        # means we cannot tell, so nothing is hidden.
        state_slot = spec.get("state_slot")
        default_state = CHIME_STATE_TEXTS[0] if CHIME_STATE_TEXTS else None
        # StatusBypassScreen's lone PegIcon is a BYPASS indicator, shown only on
        # a bypassed sensor (opposite polarity to ChimeControl's mute icon).  The
        # row walk reads TEXT only, so a per-row bypass flag is not decodable --
        # but the bypass census is (the same LIVE_COUNTS count the subtitle uses).
        # When it is zero NO sensor is bypassed, so no row can carry the icon,
        # which is what `085_StatusBypassScreen_real.png` shows.  A non-zero count
        # leaves the icons alone: which of the listed sensors are bypassed is not
        # knowable from the walk (it would need the `zones` BYPASSED state), and
        # guessing is worse than the current all-on -- documented, left.
        bypass_none = (spec.get("state_icon") == "bypass" and (
            self._live_count.get(sid) == 0 or any(
                k[0] == sid and t == BYPASS_LINE2_PLURAL % 0
                for k, t in self._live_text.items())))
        for k, row in enumerate(rows[:per]):
            y = spec["y0"] + spec["pitch"] * k
            texts = dict(row)
            look = dict(texts.pop("look", ()))
            cls = look.get("control", spec["control"])
            kids = self._run_control(cls, x0, y)
            if not kids:
                return
            if look:
                self._row_background(ws, cls, x0, y, look.get("back"))
            first = len(ws)

            def _remap(v):
                return first + v if isinstance(v, int) and v >= 0 else -1

            for i, proto in enumerate(kids):
                w = copy.deepcopy(proto)
                w["index"] = first + i
                w["parent"] = _remap(w.get("parent", -1))
                w["children"] = [_remap(c) for c in (w.get("children") or [])]
                w["own_handler"] = True
                if w["kind"] == "PegBitmapButton":
                    w["row"] = k + 1
                t = texts.get(i)
                if isinstance(t, int):
                    rid = S.bitmap_resource_id(S.analyze(self.img), t)
                    if rid:
                        w["bitmaps"], w["bitmap_names"] = [rid], []
                elif t:
                    w["strings"] = [{"id": None, "text": t}]
                elif t is not None and look:
                    w["strings"] = []          # not read (yet)
                # A run-time row control's name/label sits in a PegTextBox, and
                # `_justify` centres EVERY PegTextBox because its ctor ORs 0x80
                # (centre) at run time -- which the ctor-replay cannot see.  But a
                # LIST ROW left-aligns its name: `085_StatusBypassScreen_real.png`
                # shows `front door` hard against the plate's left edge, and the
                # UsersScreen painter reached the same conclusion for its label.
                # So a row control that clears that centre bit for its label is
                # honoured here with an explicit left override, scoped to the
                # appended row widgets rather than changing `_justify` for the
                # ~400 standalone boxes that genuinely are centred.
                if proto.get("kind") == "PegTextBox":
                    w["justify"] = "left"
                w["note"] = ("row %d, from a %s ctor re-run at (%d, %d)"
                             % (k + 1, cls, x0, y))
                if w["kind"] == "PegBitmapButton" and look:
                    w["row"] = k + 1
                w["box"] = bool(look) and w["kind"] == "PegPrompt"
                ws.append(w)
            if look:
                self._row_look(ws, first, x0, y, look)

            # This row's decoded state selects whether its state icon is drawn.
            # The icon is identified STRUCTURALLY -- the lone PegIcon child of
            # the row control -- so no child index or bitmap id is hard-coded and
            # the rule stays dual-firmware safe.  A row with no decoded state
            # (icon should stay), or a control with no `state_slot` (UserControl
            # / EventControl rows), is left exactly as before.  Two polarities:
            #   * ChimeControl -- icon shown on the DEFAULT (`disabled`) state,
            #     hidden when the zone's chime is enabled (state != default);
            #   * StatusBypassControl -- icon shown only when bypassed, so hidden
            #     on every row when the bypass census is zero (`bypass_none`).
            state = texts.get(state_slot) if state_slot is not None else None
            hide_icon = bypass_none or (
                state is not None and default_state is not None
                and state != default_state)
            if hide_icon:
                icons = [i for i, proto in enumerate(kids)
                         if proto.get("kind") == "PegIcon"]
                if len(icons) == 1:            # the lone state icon
                    self._blank(ws[first + icons[0]])

    def _row_background(self, ws, cls, x, y, ui_id):
        """The plate of a row that is not a button: its own background."""
        if cls not in ("AddDeviceControl", "RemoveDeviceControl",
                       "DeviceDiscoveredControl"):
            return
        rid = S.bitmap_resource_id(self._fw_analysis(), ui_id or 0xD4)
        ws.append({"index": len(ws), "kind": "PegIcon", "parent": -1,
                   "children": [], "strings": [], "bitmaps": [rid],
                   "bitmap_names": [], "widget_id": None,
                   "rect": [x, y, x + 376, y + 45],
                   "note": "background of a %s" % cls})

    def _row_look(self, ws, first, x, y, look):
        """What the panel changed on a row after building it."""
        hide = look.get("hide", ())
        move, widen = dict(look.get("move", ())), dict(look.get("widen", ()))
        for w in ws[first:]:
            r = w.get("rect")
            if not r:
                continue
            o = (r[0] - x, r[1] - y)
            if o in hide:
                self._blank(w)
            elif w["kind"] == "PegIcon" and "icon" in look:
                self._set_face(w, look["icon"])
            elif w.get("row") and look.get("plate"):
                self._set_face(w, look["plate"])
            d = move.get(o, 0)
            if d or o in widen:
                w["rect"] = [r[0] + d, r[1], r[2] + d + widen.get(o, 0), r[3]]

    def _device_apply(self, sid, live, ws):
        """Put what `_device_walk` read into `ws`.  Returns ``(hide, shown)``:
        widgets the panel hides, and widgets it is known to show.

        Until a widget of the screen the panel is on has been read, a button
        the panel may be hiding is not drawn (so it cannot be pressed), and the
        constructor's filler values and state icons are taken off."""
        name = self.name_by_id.get(sid)
        env = self._plan_env()
        if not self._is_device(sid):
            return set(), set()
        members, slider, _titles = self._device_map(sid)
        own = {ix for _off, ix in members}
        st = self._live_state.get(sid) or {}
        unread = sid == self.cur_sid and self._link_up()
        hide, shown = set(), set()
        labels = DS.labels(name, env.tag)
        for w in ws:
            if w.get("kind") == "PegBitmapButton" and (
                    w.get("widget_id") in labels):
                w["label"] = labels[w["widget_id"]]
        for _off, ix in members:
            w = ws[ix]
            if ix in st:
                vis, rid = st[ix]
                if not vis:
                    hide |= self._subtree(ws, ix)
                    continue
                shown |= {ix} | (self._subtree(ws, ix) - own)
                if rid and [rid] != list(w.get("bitmaps") or [])[:1]:
                    w["bitmaps"], w["bitmap_names"] = [rid], []
            elif unread or name in DS.DEVICE_SCREENS:
                bmp = str((w.get("bitmap_names") or [""])[0])
                if w["kind"] == "PegBitmapButton":
                    if unread:
                        hide |= self._subtree(ws, ix)
                elif (w["kind"] == "PegIcon"
                        and (unread or not bmp.startswith("checkbox"))
                        and bmp.startswith(DS.STATE_ICONS)):
                    hide |= self._subtree(ws, ix)
                elif w["kind"] in DS.TEXT_KINDS and any(
                        t.get("text") in DS.FILLER or
                        str(t.get("text")).startswith("Sending")
                        for t in w.get("strings") or []):
                    self._set_text(w, "")
        if "typed" in st:
            self._set_text(ws[st["typed"][0]], st["typed"][1])
        self._device_slider(st, slider, unread, ws, hide, shown)
        self._device_battery(name, live, ws, hide)
        self._device_rows(st, ws)
        # the multi-channel switch leaves "on" under "100%"
        keys = [i for i in own if i in shown - hide
                and ws[i]["kind"] == "PegBitmapButton"]
        for i in keys:
            if any(k > i and all(abs(a - b) <= 1 for a, b in zip(
                    ws[i]["rect"], ws[k]["rect"])) for k in keys):
                hide |= self._subtree(ws, i)
        return hide, shown - hide

    def _append_control(self, ws, cls, x, y, parent=-1):
        """Add a control the panel builds at run time; ``(index of its first
        widget, how many)``."""
        first, kids = len(ws), [k for k in self._run_control(cls, x, y) or []
                                if k.get("rect")]
        for i, proto in enumerate(kids):
            w = copy.deepcopy(proto)
            up = w.get("parent", -1)
            w["index"] = first + i
            w["parent"] = first + up if isinstance(up, int) and up >= 0 \
                else parent
            w["children"] = [first + c for c in w.get("children") or []
                             if c < len(kids)]
            w["at"] = None                     # not a doubled design widget
            w["note"] = "from a %s ctor re-run at (%d, %d)" % (cls, x, y)
            ws.append(w)
        return first, len(kids)

    def _device_slider(self, st, member, unread, ws, hide, shown):
        """The dimmer slider.  The panel builds it only for a dimmer."""
        if member is None:
            return
        level = st.get("slider")
        at = next((i for i, w in enumerate(ws)
                   if w.get("kind") == DS.SLIDER), None)
        if level is None and ("slider" in st or unread):
            if at is not None:
                hide |= self._subtree(ws, at)
            return
        first, n = self._append_control(ws, DS.SLIDER, 0, DS.SLIDER_Y)
        for w in ws[first:first + n]:
            if w.get("kind") == "PegBitmapButton":
                w["label"] = ("dimmer up" if w.get("widget_id") == 1
                              else "dimmer down")
        for k in range(1, DS.DOTS + 1):
            first, n = self._append_control(
                ws, "DotControl", DS.DOT_X + DS.DOT_PITCH * (k - 1),
                DS.SLIDER_Y)
            if n != 4:
                continue
            off = set()                        # 0 off, 1 halo, 2 lit, 3 number
            if level is None or k > level:
                off.add(first + 2)
            if k != level:
                off |= {first + 1, first + 3}
            hide |= off
            self._set_text(ws[first + 3], str(k))
            shown |= {first + i for i in range(4)} - off

    def _device_battery(self, name, live, ws, hide):
        """The battery beside the word "battery", filled as the percentage
        under that word says."""
        word = next((i for i, w in enumerate(ws) if any(
            t.get("text") == "battery" for t in w.get("strings") or [])), None)
        box = ws[word].get("parent", -1) if word is not None else -1
        if not isinstance(box, int) or box < 0 or not ws[box].get("rect"):
            return
        r = ws[box]["rect"]
        x, y = r[0] + (7 if name.startswith("DoorLock") else 14), r[1] + 6
        first, n = self._append_control(ws, "BatteryControl", x, y, box)
        if n > 1:
            hide.add(first + 1)                # "?": charge never reported
        if n and box in hide:
            hide.add(first)
        text = next((t for k in ws[box].get("children") or [] if k != word
                     for t in [self._live_text.get((live.get("screen_id"), k))]
                     if t), "")
        m = re.match(r"(\d+)", text)
        low = S.string_text(self._fw_analysis(),
                            DS.BATTERY_LOW[self._plan_env().tag])
        level = int(m.group(1)) if m else 0 if low and text == low else None
        if level is not None and level <= 100 and box not in hide:
            live["battery"] = (x, y, level)

    def _device_rows(self, st, ws):
        """DoorLockUsersScreen's rows, each with its refresh or remove key."""
        for cls, k, seen in st.get("rows") or ():
            first, n = self._append_control(
                ws, cls, DS.USER_ROWS[cls][1],
                DS.USER_ROW_Y + DS.USER_ROW_PITCH * k)
            if not n:
                continue
            ws[first]["label"] = DS.ROW_LABELS[cls] % (k + 1)
            for i in range(n):
                w, got = ws[first + i], seen.get(i)
                if w["kind"] == "PegTextBox":
                    self._set_text(w, (got or (0, 0, ""))[2] or "")
                if got and not got[0]:
                    self._blank(w)

    def _paint_battery(self, buf, W, H, s):
        """BatteryControl::Draw: the charge inside the battery outline."""
        if not s.get("battery"):
            return
        x, y, level = s["battery"]
        rgba, _how = S._color_rgba(self._fw_analysis(), DS.BATTERY_GREEN)
        if level < 60:
            rgba = DS.BATTERY_YELLOW if level >= 20 else DS.BATTERY_RED
        level = max(level, 20)
        if rgba:
            for row in range(y + 9 + (100 - level) // 5, min(H, y + 28)):
                a = 4 * (row * W + x + 4)
                buf[a:a + 4 * 13] = bytes(rgba) * 13

    def _clamp_rects(self, ws):
        """Pull rects back inside the panel.

        SwitchActionScreen (86) widget 20 is built as ``[285,100,480,147]``:
        x2 = 480 on a 0..479 panel, one column off the right edge.  The panel
        clips to its own bounds, so a rect that overhangs by a pixel simply
        loses that pixel rather than drawing anywhere illegal."""
        W, H = self.lcd_w - 1, self.lcd_h - 1
        for w in ws:
            r = w.get("rect")
            if not r or len(r) != 4:
                continue
            fixed = [max(0, min(int(r[0]), W)), max(0, min(int(r[1]), H)),
                     max(0, min(int(r[2]), W)), max(0, min(int(r[3]), H))]
            if fixed != list(r):
                w["rect"] = fixed

    def _live_screen(self, sid):
        """A deep copy of the static screen dict with live panel state applied.
        Any failure degrades to the untouched static dict."""
        base = self.by_id.get(sid)
        if base is None or not self._live_on():
            return base
        try:
            live = copy.deepcopy(base)
            ws = live["widgets"]
            hide, filled = set(), set()

            # 0'. a Z-Wave device screen: every widget's own state as read
            #     off the panel.  First, while `ws` still has the screen's own
            #     numbering; what it says is shown or hidden is final.
            dev_hide, dev_shown = self._device_apply(sid, live, ws)

            # 0. widgets fwres emitted twice for one constructor call, and
            #    rects that fall off the panel.  Both are extraction faults
            #    rather than panel behaviour (see the two helpers).
            hide |= self._duplicate_widgets(live, ws)
            self._clamp_rects(ws)
            self._repair_icon_rects(ws)

            # 0b. controls whose geometry fwres could not recover, spliced back
            #     in from a constructor re-run.
            self._splice_controls(sid, live, ws)

            # 0c. rows the panel builds at run time, drawn by re-running their
            #     control's constructor (see `_append_row_controls`).
            self._append_row_controls(sid, live, ws)

            # 1. feature-gated widgets the unit has turned off
            for (ix, query, idx) in FEATURE_GATES.get(sid, ()):
                if self._feature_show(query, idx) is False:
                    hide |= self._subtree(ws, ix)

            # 1b. controls the constructor built and then took straight back
            #     out again (see RUNTIME_HIDES) -- the phantom-button class
            for (ix, key) in RUNTIME_HIDES.get(sid, ()):
                if 0 <= ix < len(ws) and self._runtime_show(key) is False:
                    hide |= self._subtree(ws, ix)

            # 1b'. per-widget live visibility (LIVE_VIS_SCREENS): the firmware
            #      shows a per-context SUBSET of a fixed layout by flipping
            #      each widget's PEG visibility flag.  Hide every design
            #      button whose (rect, label) -- and every plain PegWindow
            #      container whose ("PegWindow", rect) -- is live-clear.
            #      Unread (probe not run / offline audit) -> hide nothing.
            vis = self._live_vis.get(sid) if sid in LIVE_VIS_SCREENS else None
            if vis:
                for i, w in enumerate(ws):
                    if not w.get("rect"):
                        continue
                    kind = w.get("kind")
                    if kind == "PegBitmapButton":
                        sig = (tuple(w["rect"]), self._button_label_sig(ws, i))
                    elif kind == "PegWindow":
                        sig = ("PegWindow", tuple(w["rect"]))
                    else:
                        continue
                    # hide ONLY on positive evidence the widget is not shown --
                    # an unmatched signature (label unreadable) stays drawn
                    if vis.get(sig) is False:
                        hide |= self._subtree(ws, i)

            # 1b''. buttons whose presence and face the screen's plan read
            hide |= self._plan_look_apply(sid, ws)

            # 1c. row slots the screen only fills as far as its collection
            #     reaches (see LIVE_COUNTS).  Unknown count -> leave all three.
            n = self._live_count.get(sid)
            if n is not None and sid in LIVE_COUNTS:
                for k, ix in enumerate(LIVE_COUNTS[sid]["rows"]):
                    if n <= k and 0 <= ix < len(ws):
                        hide |= self._subtree(ws, ix)

            # 2. count badges: the whole parent subtree detaches at zero
            for grp in self._badge_groups(ws):
                if self.name_by_id.get(sid) == "ServicesScreen":
                    # counts failed Z-Wave devices; `services_plan` has it
                    self._set_text(ws[grp["prompt"]], "")
                    continue
                n = self._badge_count(grp["role"])
                if n is None:
                    continue                       # no live value: leave the template
                if n == 0:
                    hide |= self._subtree(ws, grp["button"])
                else:
                    self._set_text(ws[grp["prompt"]], str(n))
                    filled.add(grp["prompt"])
                    if grp["role"] == "messages" and not self._unread:
                        for k in grp["icons"]:     # the small "unread" dot
                            if "small_u" in ((ws[k].get("bitmap_names") or [""])[0] or ""):
                                hide.add(k)

            # 3. mutually exclusive widgets sharing one rect: arm/disarm first
            #    (it has its own decoded state machine), then the general
            #    firmware-evidence selector for every other stacked group.
            hide |= self._armed_state_hide(ws)
            hide |= self._exclusive_hide(sid, ws, hide)

            # 3b. stacked ALTERNATIVE PANELS -- whole container groups the
            #     screen shows one of, which the IoU>0.8 widget test misses
            hide |= self._panel_group_hide(sid, ws, hide)

            # 3c. list pagers, which only exist while there is another page
            hide |= self._pager_hide(sid, ws)

            # 4. the two TitleControl prompts (RENDER_GAP s6)
            self._fill_title(live, ws)

            # 4a. strings the panel composed at run time, read out of its own
            #     heap.  After `_fill_title` so it wins over the design-time
            #     title, before `_clip_title_text` so the clip measures the
            #     string that is actually going to be drawn.
            for ix, txt in self._live_text_for(sid):
                if 0 <= ix < len(ws):
                    self._set_text(ws[ix], txt)
                    filled.add(ix)

            # 4b. pull any status-bar text back off the icon strip.  Has to be
            #     after _fill_title, because the string it clips is the one
            #     that step just wrote.
            self._clip_title_text(sid, ws)

            # 4c. stateful toggle buttons -> the bitmap the live state selects
            self._apply_toggles(sid, ws)

            # 4d. radio-style selection grids (DisplayLit backlight timeout):
            #     swap the selected button's face to `button_selected`
            self._apply_selection(sid, ws)

            hide = (hide - dev_shown) | dev_hide


            # 5. a screen read through its own object: what that says wins
            hide = self._apply_object_state(sid, ws, hide)

            for ix in sorted(hide):
                self._blank(ws[ix])
            self._note_placeholders(sid, ws, hide | filled)
            return live
        except Exception:
            return base

    #: the two list-pager arrow bitmaps.  The UP one always sits above the DOWN
    #: one in every screen that builds the pair, which is how the two ids were
    #: told apart (33 screens, no exception).
    PAGER_UP, PAGER_DOWN = 8225, 8224
    PAGER_ICONS = (PAGER_DOWN, PAGER_UP)

    def _pager_buttons(self, ws, icons):
        """Subtrees of the pager BUTTONS whose icon child is one of `icons`."""
        out = set()
        for i, w in enumerate(ws):
            bms = w.get("bitmaps") or []
            if bms and bms[0] in icons:
                p = w.get("parent", -1)
                out |= self._subtree(ws, p if isinstance(p, int) and 0 <= p < len(ws)
                                     else i)
        return out

    def _pager_hide(self, sid, ws):
        """Detach the pager buttons the panel is not showing.

        Two separate rules, both read off the list refresh functions.

        1.  THE UP ARROW IS NEVER ON THE FIRST PAGE.  Every list refresh in the
            image ends with the same pair of calls -- 39 up sites and 41 down
            sites, e.g. SensorsTestScreen 81 at 0x003AD068:

                ldr r0, [r5, #0x58c]      ; first visible row
                cmp r0, #0
                movgt r2, #1 / movle r2, #0
                ldr r1, [r5, #0xa0]       ; the UP button
                bl  0x003AEFC8            ; SetVisible
                ...
                sub r0, <total>, #3       ; rows per page
                cmp <first visible>, r0
                movlt r2, #1 / movge r2, #0
                ldr r1, [r5, #0x9c]       ; the DOWN button
                bl  0x003AEFC8

            i.e. up <=> scrolled, down <=> more below.  Every one of the 39 up
            sites compares the scroll offset against 0 (0x003D84E0 against 1).
            fwres holds no scroll state and always renders the list from row 0,
            so the up arrow is never part of the picture it is drawing.
            `081_SensorsTestScreen_real.png` is the capture: three sensor rows,
            the DOWN arrow drawn, the UP arrow absent, while we drew both.

        2.  NEITHER ARROW EXISTS WHEN THE WHOLE LIST FITS.  Falls out of the
            same two tests with first_visible = 0 and total <= per page.
            `real_084_StatusScreen.png` shows the four alerts with no arrows at
            all.  This one needs a known live row count: with no live source
            the count is unknown, and hiding on an unknown is a guess.

        Both rules are confined to screens DECLARED as lists -- `LIVE_LISTS`
        plus `FIXED_FIELD_SCREENS`.  The same two icons are reused as plain
        spinner and navigation keys elsewhere and those are not pagers at all:
        DateScreen 26 and TimeScreen 92 build five pairs of them as digit
        spinners, ThermostatScreen 90 two, and InstallerKeypad 58's single pair
        is the keypad's own up/down keys, which `058_InstallerKeypadScreen_real
        .png` shows BOTH of.  Declaring the screen is what separates them; no
        geometric guess is made."""
        if sid in self._plan_info and self.name_by_id.get(sid) in (
                LF.ROW_ARRAYS):
            off, n = self._plan_info[sid]
            if self.name_by_id[sid] == "UsersScreen":
                return set()               # goes round and round: always both
            if n is not None:
                return ((set() if off > 0 else
                         self._pager_buttons(ws, (self.PAGER_UP,)))
                        | (set() if off + 3 < n else
                           self._pager_buttons(ws, (self.PAGER_DOWN,))))
        name = self.name_by_id.get(sid)
        if name in LF.ROW_ARRAYS and name in LF.OWN_PLANS and (
                self._has_plan(sid)):
            return self._pager_buttons(ws, self.PAGER_ICONS)   # not read yet
        if sid in LIVE_LISTS or sid in FIXED_FIELD_SCREENS:
            hide = self._pager_buttons(ws, (self.PAGER_UP,))
        else:
            return set()
        if sid in FIXED_FIELD_SCREENS:
            # not a list at all: a fixed set of labelled fields in a window that
            # is sized for all of them, so there is never a second page.  The
            # arrows the design-time tree builds are never shown -- confirmed by
            # `049_RadioModemInfoScreen_real.png`, which draws all eight radio
            # fields and no arrow.
            rows, per_page, used = [], 1, 0
            spec = None
        else:
            spec = LIVE_LISTS.get(sid)
            if sid in LIVE_COLLECTIONS:
                # A decoded collection knows BOTH the list's true total AND the
                # panel's own scroll offset, so the two firmware tests above can
                # be reproduced exactly rather than approximated by rule 1:
                #     UP    shown  iff  offset > 0        (the list is scrolled)
                #     DOWN  shown  iff  offset + per < n  (more rows below)
                # `021_ChimeScreen_real.png` (page 1, offset 0) shows DOWN only;
                # `021_ChimeScreen_p2_real.png` (page 2, offset 3 of 6) shows UP
                # only.  Without the offset the render always drew from row 0 and
                # so always showed the page-1 DOWN arrow on the scrolled page.
                n = self._live_count.get(sid)
                if n is None:
                    return hide                # rule 1 only: total unknown
                per = LIVE_COLLECTIONS[sid].get("per_page") or 1
                # offset unknown -> arrival state, which is page 1 (offset 0);
                # that degrades to exactly the old rule-1 behaviour.
                off = self._live_offset.get(sid) or 0
                keep = set()
                if off > 0:
                    keep |= self._pager_buttons(ws, (self.PAGER_UP,))
                if off + per < n:
                    keep |= self._pager_buttons(ws, (self.PAGER_DOWN,))
                return self._pager_buttons(ws, self.PAGER_ICONS) - keep
            if spec.get("source") == "zwave_devices":
                # Same offset-aware tests as a decoded collection, but the total
                # is the console census length (not a walked count) and the
                # offset is read live off the screen object at +0xb8 -- exactly
                # the firmware's `cmp offset,0` / `cmp offset,total-3` (refresh
                # 0x003D593C).  Census absent -> rule 1 only.
                rows = self._list_rows(sid)
                if rows is None:
                    return hide
                n = len(rows)
                per = spec.get("per_page") or 3
                off = self._live_offset.get(sid) or 0
                keep = set()
                if off > 0:
                    keep |= self._pager_buttons(ws, (self.PAGER_UP,))
                if off + per < n:
                    keep |= self._pager_buttons(ws, (self.PAGER_DOWN,))
                return self._pager_buttons(ws, self.PAGER_ICONS) - keep
            rows = self._list_rows(sid)
            if rows is None:
                return hide                    # rule 1 only: count unknown
            if spec.get("per_page"):
                # a screen whose page size is decoded even though its rows are
                # not painted here (ScenesScreen 78)
                used, per_page = len(rows), spec["per_page"]
            elif not spec.get("layout"):
                # no decoded row layout, so we cannot say how many rows fit --
                # but an EMPTY list needs no pager on any layout, and that is
                # the case the arrows were wrongly surviving (MsgsScreen 63 with
                # zero messages draws no arrows on the panel).
                if rows:
                    return hide
                used, per_page = 0, 1
            elif spec["layout"] == "status":
                # rows 0..2 are the two headings and the summary line
                used, per_page = len(rows) + 3, STATUS_ROWS_PER_PAGE
            elif spec["layout"] == "zonetest":
                used, per_page = len(rows), ZONETEST_ROWS_PER_PAGE
            else:
                used, per_page = len(rows), EVENT_ROWS_PER_PAGE
        if used > per_page:
            return hide                        # rule 1 only: there IS a page 2
        return hide | self._pager_buttons(ws, self.PAGER_ICONS)

    def _clip_title_text(self, sid, ws):
        """Shorten any text rect that runs into the status-icon strip.

        The rect is what everything downstream measures against -- compose(),
        the overflow test, the marquee strip width -- so clipping it here fixes
        the render, the scroll trigger and the overlay in one move, and leaves
        the live tree telling the truth about how much room the string has.

        Only widgets INSIDE the TitleControl subtree are touched.  A body
        widget that happens to reach y<=42 is not competing with the strip for
        the same pixels in the way the two title prompts are, and moving it
        would be a guess."""
        title = next((i for i, w in enumerate(ws)
                      if w.get("kind") == "TitleControl"), None)
        if title is None:
            return
        for ix in sorted(self._subtree(ws, title)):
            w = ws[ix]
            if w.get("kind") not in ("PegPrompt", "PegTextBox"):
                continue
            r = w.get("rect")
            x2 = self._text_clip_x2(sid, r)
            if x2 is not None and x2 < r[2]:
                w["rect"] = [r[0], r[1], x2, r[3]]
                w["note"] = ((w.get("note") or "") +
                             "; clipped to x2=%d, short of the status icon at "
                             "x=%d" % (x2, x2 + STATUS_TEXT_ICON_GAP)).lstrip("; ")

    #: Containers a screen shows one of at a time.  `_exclusive_hide` only sees
    #: pairs whose rects nearly coincide (IoU > 0.8); alternative PANELS are
    #: different sizes stacked in the same corner, so they slip through it and
    #: their contents pile up as text-over-text.  CodeScreen 24 is the case the
    #: user reported: three left-hand panels (w25 the plain box, w27 the alerts
    #: box, w30 the dealer/service box) plus a TimerControl, all built, all
    #: drawn, so "Please enter master code to request service." and "request a
    #: service call from your service provider" land on top of each other.
    #:
    #: The test is CONTAINMENT rather than IoU: two top-level containers where
    #: one covers >=60% of the other are alternatives, not siblings.  The same
    #: `_member_held` evidence gate as `_exclusive_hide` applies -- a screen
    #: that does not keep handles to them cannot be switching between them --
    #: and the same lowest-index rule picks the power-on state.
    PANEL_KINDS = ("PegWindow", "TimerControl", "EnvironmentControl")

    def _panel_group_hide(self, sid, ws, already):
        if self.name_by_id.get(sid) == "CodeScreen" and sid == self.cur_sid:
            hide = self._code_panel_hide(ws)
            if hide is not None:
                return hide
        held = self._member_held(sid, ws)

        def top_level(i):
            p = ws[i].get("parent", -1)
            return not isinstance(p, int) or p < 0 or p >= len(ws)

        cand = []
        for i, w in enumerate(ws):
            if i in already or not top_level(i) or w.get("kind") not in self.PANEL_KINDS:
                continue
            r = w.get("rect")
            if not r or len(r) != 4 or r[2] <= r[0] or r[3] <= r[1]:
                continue
            if i not in held:
                continue                      # no firmware evidence -- leave it
            # a container that puts nothing on the screen cannot be an
            # alternative to anything; it is layout scaffolding.  "Puts
            # something on the screen" includes filling its own interior: the
            # navy plate under CodeScreen 24's alert list is a bare PegWindow
            # whose only child is an empty PegTextBox, so an ink-only test
            # called it scaffolding and left the plate painted on top of the
            # member the group had chosen.
            if not (any(self._paints(ws[j]) for j in self._subtree(ws, i))
                    or self._fills(ws[i])):
                continue
            cand.append(i)

        def cover(a, b):
            ra, rb = ws[a]["rect"], ws[b]["rect"]
            ix = max(0, min(ra[2], rb[2]) - max(ra[0], rb[0]) + 1)
            iy = max(0, min(ra[3], rb[3]) - max(ra[1], rb[1]) + 1)
            inter = ix * iy
            aa = (ra[2] - ra[0] + 1) * (ra[3] - ra[1] + 1)
            bb = (rb[2] - rb[0] + 1) * (rb[3] - rb[1] + 1)
            return inter / max(1, min(aa, bb))

        parent = {i: i for i in cand}

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for a in range(len(cand)):
            for b in range(a + 1, len(cand)):
                i, j = cand[a], cand[b]
                if cover(i, j) >= 0.6:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj
        groups = {}
        for i in cand:
            groups.setdefault(find(i), set()).add(i)

        hide = set()
        for members in groups.values():
            members = sorted(members)
            if len(members) < 2:
                continue
            if sid in PANEL_GROUP_NONE:
                keep = None                    # see PANEL_GROUP_NONE
            else:
                keep = members[0]              # first constructed = power-on
            for i in members:
                if i != keep:
                    hide |= self._subtree(ws, i)
            if keep is None:
                hide |= self._orphans_inside(ws, members, hide)
        return hide

    def _orphans_inside(self, ws, members, hide):
        """Leaf widgets with NO recovered parent that sit inside a panel group
        whose every member is being hidden.

        This exists because of a real extraction gap, and only GC2E shows it.
        CodeScreen's alerts panel is the container `[12,32,227,82]` holding the
        `Alerts` text box and the warning triangle.  fwres recovers that
        container on the GC2 image (w27, children 28 and 29) and NOT on the
        GC2E one, where the same two children come back as w27/w28 with
        ``parent = -1`` and the container itself is missing from the tree
        entirely.  They therefore belong to no group, survive the group hide,
        and get drawn -- which is the `Alerts` label and triangle the real
        `024_CodeScreen_real.png` does not have, on the GC2E build only.

        The rule is deliberately narrow, because a parentless widget is
        normally just a top-level one:

          * only when the group's keep is None, i.e. EVERY alternative is off.
            Then anything geometrically inside the stack belongs to something
            that is off, and there is no kept member it could belong to
            instead.  With a kept member this inference is not available and
            nothing is hidden.
          * only leaves (no children of their own) with no parent, which is the
            signature of a child whose Add() call was not recovered rather than
            of a genuine top-level container.
          * only when the rect is WHOLLY inside a member's rect.

        On the GC2 image the same screen has no parentless leaves at all, so
        this changes nothing there -- the fix is general but the fault is not.
        """
        out = set()
        boxes = [ws[i]["rect"] for i in members]
        for i, w in enumerate(ws):
            if i in hide or i in members:
                continue
            p = w.get("parent", -1)
            if isinstance(p, int) and 0 <= p < len(ws):
                continue                       # has a parent: not an orphan
            if w.get("children"):
                continue                       # a container, not a lost child
            r = w.get("rect")
            if not r or len(r) != 4:
                continue
            for b in boxes:
                if b[0] <= r[0] and b[1] <= r[1] and r[2] <= b[2] and r[3] <= b[3]:
                    out.add(i)
                    break
        return out

    @staticmethod
    def _paints(w):
        return bool([s for s in (w.get("strings") or []) if s.get("text")]
                    or w.get("bitmaps") or w.get("background_bitmap"))

    def _fills(self, w):
        """True when this container paints its own interior.

        Same test `screens._paint_containers` makes: PegWindow::Draw calls
        ``DrawFrame(!(mStyle & 0x40000000))`` and DrawFrame floods the rect with
        ``Color_Table[mColors[PCI_NORMAL]]``.  A widget with a background
        texture covers its rect too.
        """
        if w.get("background_bitmap"):
            return True
        style = w.get("style")
        if isinstance(style, int) and (style & S._STYLE_NOFILL_BIT):
            return False
        try:
            idx, _how = S._fill_index(self._fw_analysis(), w)
            return idx is not None and bool(S._color_rgba(self._fw_analysis(), idx)[0])
        except Exception:
            return False

    def _note_placeholders(self, sid, ws, hidden):
        """Design-time literals a run-time SetText overwrites (RENDER_GAP Table
        B) that we have NO live source for.  They are still drawn -- omitting
        them would not match the panel either -- but the tab says so rather than
        presenting them as truth."""
        try:
            left = []
            for ix in sorted(PLACEHOLDERS.get(sid, ())):
                if ix in hidden or not (0 <= ix < len(ws)):
                    continue
                txt = next((s.get("text") for s in (ws[ix].get("strings") or [])
                            if s.get("text")), None)
                if txt:
                    left.append("%d=%r" % (ix, txt))
            self.phstat.set(("placeholder literals with no live source: "
                             + ", ".join(left)) if left else "")
        except Exception:
            pass

    def _button_hue(self, bid):
        """'green' / 'amber' / 'red' / None for a button bitmap, from the mean
        colour of the decoded resource.  Used to tell the three states of the
        SecurityScreen arm button apart without hard-coding resource ids:
        8258 is green (ready to arm), 8326 amber (a zone is open), 8257 red
        (armed -> 'disarm')."""
        if bid in self._hue_cache:
            return self._hue_cache[bid]
        hue = None
        try:
            got = S._default_bitmap_decoder(S.analyze(self.img))(bid)
            if got:
                w, h, rgba = got
                n = max(1, w * h)
                r = sum(rgba[0::4]) / n
                g = sum(rgba[1::4]) / n
                b = sum(rgba[2::4]) / n
                if g > r and g > b:
                    hue = "green"
                elif r > 120 and g < 60 and b < 60:
                    hue = "red"
                elif r > 120 and g > 80 and b < 90:
                    hue = "amber"
        except Exception:
            hue = None
        self._hue_cache[bid] = hue
        return hue

    def _ready_to_arm(self):
        """No zone OPEN => the arm button lights green; any zone open => amber
        (REF_SCREENS s2.5, printed p.11-12).  None when `zones` never arrived."""
        if not self._zones:
            return None
        return not any(v == "OPEN" for v in self._zones.values())

    def _armed_state_hide(self, ws):
        """Attach exactly one of the three arm/disarm buttons, and hide
        `quick exit` unless the panel is armed.

        `SecurityScreen::UpdateState` (0x00434EC8) is the authority.  It holds
        the three states in three separate members and drives them through the
        same `SetChildVisible` helper (0x003AEFC8) the EnvironmentControl pages
        use, so `compose()`'s design-time template stacks all three:

            member 0x9C -> widget  3   green  `arm`     (bitmap 8258)
            member 0xD4 -> widget 19   red    `disarm`  (bitmap 8257)
            member 0xE4 -> widget 25   amber  `arm`     (bitmap 8326)
            member 0xDC -> widget 22          `quick exit`

        Its logic, verbatim from the disassembly:

            all three -> hidden
            if armed:                 0xD4 = 1            (disarm)
            elif state == 2:          0xE4 = 1            (amber arm)
            elif state == 3:          0xE4 or 0x9C        (amber / green arm)
            else:                     all three stay hidden
            SetChildVisible(0xDC, quick_exit)             (0x004351B4)

        `quick_exit` is initialised to 0 at 0x00434FB4 and is only ever set in
        the ARMED branch (0x00435020), where it additionally requires the
        config byte at flash 0x007F116C to be non-zero.  So **quick exit is
        hidden whenever the panel is not armed, unconditionally** -- which is
        why the real panel never shows it here.  (Read live off this unit,
        `memory_dump 007F1160 20`: 0x007F116C = 0x01, i.e. the feature IS
        configured on; it is the disarmed state alone that hides it.)

        Selection within a stacked group is by creation order, which the
        constructor fixes: of the two `arm` buttons the FIRST is member 0x9C
        (green / ready) and the SECOND is member 0xE4 (amber / zone open).
        The mean-bitmap-hue test is kept only as a cross-check for images
        whose widget order differs.

        Nothing is hidden until the panel has actually reported its armed
        state, so a failed or absent live feed still degrades to the stacked
        static template rather than to a guess."""
        hide = set()
        if not self._armed_evidence():
            return hide                      # no evidence -> leave the template
        armed = bool(self._is_armed)
        ready = self._ready_to_arm()

        def owner(i):
            p = ws[i].get("parent", -1)
            return p if isinstance(p, int) and 0 <= p < len(ws) else i

        groups = {}
        for i, w in enumerate(ws):
            txt = next((s.get("text") for s in (w.get("strings") or [])
                        if s.get("text")), None)
            if not txt or not w.get("rect"):
                continue
            t = txt.strip().lower()
            if t in ("arm", "disarm"):
                groups.setdefault(tuple(w["rect"]), []).append((i, t))
            elif t == "quick exit" and not armed:
                hide |= self._subtree(ws, owner(i))

        for _rect, members in sorted(groups.items()):
            members = sorted(members)                  # creation order
            disarms = [i for i, t in members if t == "disarm"]
            arms = [i for i, t in members if t == "arm"]
            if armed:
                cand = disarms
                want_hue = "red"
            else:
                # first `arm` = green/ready (0x9C), second = amber (0xE4)
                if ready is False and len(arms) > 1:
                    cand, want_hue = arms[1:], "amber"
                else:
                    cand, want_hue = arms[:1] or arms, "green"
            keep = cand[0] if cand else None
            for i in cand:                             # hue cross-check
                bms = ws[owner(i)].get("bitmaps") or []
                if bms and self._button_hue(bms[0]) == want_hue:
                    keep = i
                    break
            for i, _t in members:
                if i != keep:
                    hide |= self._subtree(ws, owner(i))
        return hide

    def _fill_title(self, live, ws):
        title = next((i for i, w in enumerate(ws) if w.get("kind") == "TitleControl"), None)
        if title is None:
            return
        kids = [k for k in (ws[title].get("children") or [])
                if 0 <= k < len(ws) and ws[k].get("kind") == "PegPrompt"]
        if not kids:
            return
        line1 = ws[kids[0]]
        line2 = ws[kids[1]] if len(kids) > 1 else None
        if line2 is not None and ws[title].get("kind") == "TitleControl":
            # TitleControl's constructor: SetColor(PCI_NTEXT, 0x56), grey
            line2.setdefault("colors", {})
            line2["colors"] = dict(line2["colors"] or {}, **{"2": 0x56})
        fdec = self._font_decoder()
        if live.get("name") in PLAN_TITLES and self._has_plan(
                live.get("screen_id")):
            for w in (line1, line2):
                if w is not None:
                    self._set_text(w, "")
            return
        # line 1: prefer the constructor's own string (52 screens have one);
        # only the 13 run-time-filled bars get the live status text.
        if not [s for s in (line1.get("strings") or []) if s.get("text")]:
            txt = status_text(self._effective_alarm_state(), self._is_armed)
            if txt:
                self._set_text(line1, self._fit(fdec, line1, txt))
        else:
            line1["strings"][0]["text"] = self._fit(fdec, line1,
                                                    line1["strings"][0]["text"])
        # line 2: a PER-SCREEN source (see the TITLE_LINE2 note).  A screen with
        # no proven run-time writer, or a proven writer whose source this unit
        # does not expose, stays empty -- which is what the firmware draws.
        #
        # Nothing on line 2 is shortened.  The panel SCROLLS text that overflows
        # its rect (confirmed on the bench); the mid-word cut visible in
        # real_079_SecurityScreen_idle.png is one frame of that marquee, not a
        # clip, and REF_SCREENS' "truncates with an ellipsis" is wrong.  We store
        # the full string and let it render from the start.
        if line2 is not None:
            cur = [s for s in (line2.get("strings") or []) if s.get("text")]
            if not cur:
                txt = self._title_line2_text(live.get("screen_id"))
                if txt:
                    self._set_text(line2, txt)

    def _title_line2_text(self, sid):
        """The live second status line for `sid`, or None to leave it blank."""
        src = TITLE_LINE2.get(sid)
        if src == "troubles":
            return self._trouble_ticker()
        if src == "alerts":
            return self._ack_summary(self._alerts, "alerts")
        if src == "alarms":
            return self._ack_summary(self._alarms, "alarms")
        if src == "messages":
            # string id 1608, formatted by MsgsScreen::UpdateStatus 0x003BA158.
            if self._messages is None:
                return None
            unread = self._unread or 0
            # `user_messages` exposes no emergency/urgent flag; with no message
            # in any slot both are necessarily zero, so this is a read rather
            # than a guess only while _messages == 0.
            if self._messages:
                return None
            return "0 message(s), 0 unread, 0 emergency, 0 urgent"
        if src == "scenes":
            n = self._live_count.get(sid)
            if n is None:
                return None
            return S.string_text(self._fw_analysis(),
                                 SCENES_LINE2_EMPTY if not n
                                 else SCENES_LINE2_SOME)
        if src == "bypass":
            # StatusBypassScreen's live count is the bypassed-sensor count from
            # the same bypass collection ReadyToArmScreen reads (LIVE_COUNTS).
            # None means the census has not landed -> leave the line blank, which
            # is what the firmware draws until it has one.
            n = self._live_count.get(sid)
            if n is None:
                return None
            return (BYPASS_LINE2_SINGULAR if n == 1
                    else BYPASS_LINE2_PLURAL % n)
        return None

    @staticmethod
    def _ack_summary(n_new, kind):
        """AlertsScreen 0x00358EE8 / AlarmsScreen 0x003F81B0 build line 2 the
        same way, from four fixed strings plus a bracketed count::

            <new phrase>[ (n)], <acknowledged phrase>[ (n)]

        with ' ' and '(%d)' as the separator/format literals (0x00453D6C /
        0x00453D78) and ', ' joining the halves (0x00453D70).  The panel
        distinguishes new from acknowledged troubles; `trouble_memory` reports
        every entry on this unit as `unack'd`, so the acknowledged half is 0."""
        if n_new is None:
            return None
        if kind == "alerts":
            new_txt, ack_txt = "The system has new alerts", "acknowledged alerts"
            no_new, no_ack = ("The system has no new alerts",
                              "no acknowledged alerts")
        else:
            new_txt, ack_txt = "The system has new alarms", "acknowledged alarms"
            no_new, no_ack = ("The system has no new alarms",
                              "no acknowledged alarms")
        head = no_new if not n_new else "%s (%d)" % (new_txt, n_new)
        return "%s, %s" % (head, no_ack)

    def _trouble_display(self, desc):
        """The panel's own wording for a `trouble_memory` description."""
        return TROUBLE_DISPLAY.get(desc.strip().lower(), desc.strip())

    def _trouble_ticker(self):
        """`Console: <trouble>, Console: <trouble>, ...` -- what the builder at
        0x003A5F40 produces.  None when the trouble list never arrived (leave
        the template alone); "" is never returned as a string because an empty
        line 2 and an absent one render identically."""
        if not self._troubles:
            return None
        act = [d for d, a in self._troubles.items() if a]     # insertion order
        if not act:
            return None
        return ", ".join("%s: %s" % (TROUBLE_SOURCE, self._trouble_display(d))
                         for d in act)

    def _fit(self, fdec, w, text):
        """Text as-is.  Kept as the single place overflow is considered, so the
        no-truncation rule is stated once: the panel scrolls overflow, it does
        not clip or ellipsise it (see ``_overflows``).  Overflow is recorded for
        the render notes rather than acted on."""
        try:
            fnt = fdec(w.get("font_resource")) if (fdec and w.get("font_resource")) else None
            r = w.get("rect")
            if fnt and r and _overflows(fnt, text, r[2] - r[0] + 1):
                self._marquee.add(text)
        except Exception:
            pass
        return text

    # ---------------------------------------------------- EnvironmentControl
    def _env_pages(self):
        """Widget lists for CalendarControl / WeatherControl / EnergyControl,
        recovered by re-running each constructor with the (x, y) HomeScreen and
        ServicesScreen actually pass -- a1=0, a2=45 (RENDER_GAP s4)."""
        if self._env_cache is not None:
            return self._env_cache
        out = {}
        try:
            fw = S.analyze(self.img)
            prop = S._Prop(fw.data, fw.code_lo, fw.code_hi)
            prop.child_fields = S._child_field_provider(fw, prop)
            resname = {}
            for e in fw.img.entries():
                r = getattr(e, "resource_id", None)
                if isinstance(r, int):
                    resname[r] = getattr(e, "name", "?")
            for nm in ("WeatherControl", "CalendarControl", "EnergyControl"):
                c = fw.classes.get(nm)
                if not c or not getattr(c, "ctors", None):
                    continue
                ctor = c.ctors[0]
                tr = S._run_class(fw, prop, ctor, binds={"a1": 0, "a2": 45})
                sc = S._make_screen(fw, prop, c, ctor, tr, {}, resname,
                                    self.lcd_w, self.lcd_h)
                ws = sc["widgets"]
                if nm == "CalendarControl":
                    # patch in the one rect _run_class cannot recover (see
                    # CAL_WEEKDAY_RECT).  Only ever fills a hole -- if a
                    # future fwres learns to emulate `ldmib`, the recovered
                    # rect is left alone.
                    for w in ws:
                        if (w.get("kind") == "PegPrompt" and not w.get("rect")
                                and w.get("font_resource")):
                            w["rect"] = list(CAL_WEEKDAY_RECT)
                            break
                out[nm] = ws
        except Exception:
            out = {}
        self._env_cache = out
        return out

    def _weather_stale(self):
        """The forecast is stale when its day-of-month is not today's.  This
        unit has no radio modem, so it can never refresh -- LIVE_DATA s6."""
        if not self._weather:
            return None
        now = self._current_clock()
        if now is None:
            return None
        return self._weather["dom"] != now.day

    def _env_texts(self, page):
        """{rect_tuple: (text, rgba)} for the selected left-panel page.  Rect
        keys are the ones rg_env.py recovers; assignment is by geometry."""
        if page == "weather":
            if not self._weather:
                return {}
            wx, stale = self._weather, self._weather_stale()
            now = self._current_clock()
            if now is not None and not stale:
                head = "Today's Forecast"
            elif now is not None and wx["dom"] == (now.day % 31) + 1:
                head = "Tomorrow's Forecast"
            else:
                head = "Forecast (day %d)" % wx["dom"]
            # The condition string behind `weather id N` is NOT recovered (the
            # id->icon mapping lives in WeatherControl::Refresh 0x00395C0C and
            # was not decoded), so the bottom line carries the staleness fact
            # rather than an invented condition.
            note = ("no update since day %d" % wx["dom"]) if stale else ""
            return {
                (14, 124, 173, 163): (head, WHITE),
                (14, 165, 93, 186): ("Lo: %d\xb0F" % wx["low"], STEEL),
                (94, 165, 173, 186): ("Hi: %d\xb0F" % wx["high"], RED),
                (14, 187, 173, 244): (note, STEEL),
            }
        if page == "calendar":
            now = self._current_clock()
            if now is None:
                return {}
            hh = now.hour % 12 or 12
            clock = "%d:%02d %s" % (hh, now.minute, "am" if now.hour < 12 else "pm")
            return {
                (36, 73, 151, 94): (MONTHS[now.month - 1], WHITE),
                (36, 101, 151, 137): ("%d" % now.day, WHITE),
                tuple(CAL_WEEKDAY_RECT): (self._weekday_name(now), WHITE),
                (14, 190, 173, 226): (clock, WHITE),
            }
        return {}

    def _weekday_name(self, now):
        """Weekday name for the line under the day number.  Prefers the
        panel's own `rtc ... DOW n` (0 = Sunday) and only falls back to
        computing it from the date, so a panel whose RTC disagrees with the
        calendar still renders what the panel itself shows."""
        try:
            if self._rtc_dow is not None:
                return DOWS[int(self._rtc_dow) % 7]
            return DOWS[(now.weekday() + 1) % 7]      # Python: Monday == 0
        except Exception:
            return ""

    def _paint_environment(self, buf, W, H, sid, page):
        """Paint the EnvironmentControl region straight into the composed RGBA
        buffer.  compose() cannot: the control's constructor takes scalars, so
        fwres recovers no rect for it and never expands its three pages."""
        base = self.by_id.get(sid)
        if not base or page == "off":
            return []
        if not any(w.get("kind") == "EnvironmentControl" for w in base["widgets"]):
            return []
        cls = {"weather": "WeatherControl", "calendar": "CalendarControl",
               "energy": "EnergyControl"}.get(page)
        widgets = self._env_pages().get(cls) or []
        if not widgets:
            return []
        texts = self._env_texts(page)
        if page == "energy":          # no live energy source on this unit
            texts = {}
        painted = []
        try:
            fw = S.analyze(self.img)
            bdec = S._default_bitmap_decoder(fw)
            fdec = S._default_font_decoder(fw)
        except Exception:
            return []
        for w in widgets:
            r = w.get("rect")
            if not r or w.get("kind") != "PegIcon" or not w.get("bitmaps"):
                continue
            try:
                got = bdec(w["bitmaps"][0])
            except Exception:
                got = None
            if got:
                S._blit_rgba(buf, W, H, r[0], r[1], got[0], got[1], got[2])
                painted.append("icon %d at %s" % (w["bitmaps"][0], r))
        for w in widgets:
            r = w.get("rect")
            if not r or w.get("kind") not in ("PegPrompt", "PegTextBox"):
                continue
            item = texts.get(tuple(r))
            if not item or not item[0]:
                continue
            txt, col = item
            fnt = fdec(w.get("font_resource")) if (fdec and w.get("font_resource")) else None
            if fnt is None:
                continue
            just, _ = S._justify(w["kind"], w.get("style"))
            # PegTextBox wraps (its rect is several lines tall); PegPrompt is a
            # single line and has to be cut instead.
            if w["kind"] == "PegPrompt" and _overflows(fnt, txt, r[2] - r[0] + 1):
                self._marquee.add(txt)      # scrolls on the panel; never cut
            S._draw_text(buf, W, H, fnt, txt, r, col, justify=just,
                         vjustify="center")
            painted.append("%r at %s" % (txt, r))
        return painted

    # ----------------------------------------------------------- live lists
    def _boot_clock(self):
        """Wall-clock time the panel booted, or None.

        The alert list stamps each row with the time the trouble was RAISED,
        and `trouble_memory` gives that as an uptime tick in hundredths of a
        second, not a date.  Uptime + RTC pins the two together:

            boot_wall = rtc_now - uptime_now

        Both real captures agree with it.  On the boot that produced
        `real_084_StatusScreen.png` the four troubles are stamped 0.27 s,
        0.28 s, 3.43 s and 7.19 s after boot (ticks 0x1B/0x1C/0x157/0x2CF,
        matching the panel's own event log to the centisecond), and the screen
        prints 1:55, 1:55, 1:56, 1:56 -- a minute boundary between the 0.28 s
        and 3.43 s entries, which places boot at 1:55:57.x and nowhere else.

        None whenever either half is missing; the rows then print no
        timestamp rather than a fabricated one."""
        now = self._current_clock()
        if now is None or self._uptime is None or self._uptime_mono is None:
            return None
        up = self._uptime + (time.monotonic() - self._uptime_mono)
        return now - datetime.timedelta(seconds=up)

    def _tick_clock(self, tick):
        """Wall-clock datetime for a `trouble_memory` raise tick, or None."""
        boot = self._boot_clock()
        if boot is None or tick is None:
            return None
        return boot + datetime.timedelta(seconds=tick / 100.0)

    @staticmethod
    def _fmt_date(dt):
        return "" if dt is None else "%02d-%02d-%02d" % (dt.month, dt.day,
                                                         dt.year % 100)

    @staticmethod
    def _fmt_time(dt):
        if dt is None:
            return ""
        h = dt.hour % 12 or 12
        return "%d:%02d %s" % (h, dt.minute, "am" if dt.hour < 12 else "pm")

    def _alert_row_texts(self):
        """[(date, time, description)] for the active troubles, in
        `trouble_memory` order -- the order both real captures show."""
        rows = []
        for _slot, desc, active, tick in self._trouble_rows:
            if not active:
                continue
            dt = self._tick_clock(tick)
            rows.append((self._fmt_date(dt), self._fmt_time(dt),
                         "%s: %s" % (TROUBLE_SOURCE, self._trouble_display(desc))))
        return rows

    # ------------------------------------------------------- zone names
    def _voice_words(self):
        """`{word index: word}` for the panel's speech vocabulary, or {}.

        The table is found by STRUCTURE, not at a fixed offset: a run of
        32-byte records whose first word is ``VOICE_ID_BASE | index`` with the
        index stepping by one, and whose 16-byte tail is a NUL-padded lower-case
        token.  Four such records in a row is enough to lock on; the run is then
        walked out in both directions.  See the VOICE_* notes."""
        cached = getattr(self, "_voice_cache", None)
        if cached is not None:
            return cached
        out = {}
        try:
            raw = getattr(self.img, "data", None)
            if raw is None:
                raw = self.img
            raw = bytes(raw)

            def rec(p):
                """(index, word) if a valid record starts at p, else None."""
                if p < 0 or p + VOICE_REC_SIZE > len(raw):
                    return None
                h = struct.unpack_from("<I", raw, p)[0]
                if (h & 0xFFFFF000) != VOICE_ID_BASE:
                    return None
                nm = raw[p + 16:p + VOICE_REC_SIZE]
                z = nm.find(b"\0")
                body, pad = (nm, b"") if z < 0 else (nm[:z], nm[z:])
                if not body or pad.strip(b"\0"):
                    return None
                if not all(0x61 <= c <= 0x7A or 0x30 <= c <= 0x39 or c == 0x5F
                           for c in body):
                    return None
                return h & 0xFFF, body.decode("ascii")

            def run_at(p, n):
                """True when n consecutive records from p have +1 indices."""
                first = rec(p)
                if not first:
                    return False
                for k in range(1, n):
                    nxt = rec(p + k * VOICE_REC_SIZE)
                    if not nxt or nxt[0] != first[0] + k:
                        return False
                return True

            start = None
            # the resource area sits at the front of the image; bound the scan
            # rather than sweeping all 8 MiB looking for a 10 KiB table
            for p in range(0, min(len(raw), 0x200000), 4):
                if run_at(p, 4):
                    start = p
                    break
            if start is not None:
                while run_at(start - VOICE_REC_SIZE, 2):
                    start -= VOICE_REC_SIZE
                p = start
                while True:
                    r = rec(p)
                    if not r or (out and r[0] != max(out) + 1):
                        break
                    out[r[0]] = r[1]
                    p += VOICE_REC_SIZE
        except Exception:
            out = {}
        self._voice_cache = out
        return out

    def _voice_name(self, desc):
        """`VoiceDesc` hex string -> the spoken name, or ''.

        Five packed 12-bit word indices, most significant first; a zero index
        is the end of the phrase.  `_` joins a two-part vocabulary word and
        prints as a space."""
        words = self._voice_words()
        if not words or not desc:
            return ""
        try:
            n = int(desc, 16) << (4 * (16 - len(desc)))
        except ValueError:
            return ""
        parts = []
        for k in range(VOICE_DESC_WORDS):
            ix = (n >> (64 - VOICE_DESC_BITS * (k + 1))) & 0xFFF
            if not ix:
                break
            w = words.get(ix)
            if w:
                parts.append(w.replace("_", " "))
        return " ".join(parts)

    def _zone_names(self):
        """The walk-testable sensors, in slot order, from the saved
        `zone_info 1` dump.  `[]` when the file is absent or unreadable --
        never an exception, and never an invented row.

        A row is a sensor when the panel has it ENABLED (`En`) and it has an
        input loop (`In`).  That is the filter that separates the seven real
        sensors from the four other enabled slots this unit carries: zone 00 is
        the panel pseudo-zone (`In` 0, and its VoiceDesc decodes to plain
        `panel`), 51/52 are keyfobs and 59 is the touchscreen keypad -- none of
        them something you can walk to and trigger.  It needs no hard-coded
        slot numbers, and it reproduces the capture: rows 1..3 are zones 01, 02
        and 03, `front door` / `back door` / `garage door`.

        The decode is mirrored to ZONE_NAMES_PATH on the way past."""
        cached = getattr(self, "_zone_name_cache", None)
        if cached is not None:
            return cached
        rows = []
        try:
            with open(ZONE_INFO_PATH, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except Exception:
            lines = []
        every = []
        for line in lines:
            m = _RE_ZONE_INFO.match(line)
            if not m:
                continue                       # header and any console noise
            num, ztype, desc = int(m.group(1)), m.group(2).strip(), m.group(5)
            en, inp = int(m.group(7)), int(m.group(8))
            chime = int(m.group(10))       # the `Ch` column
            name = self._voice_name(desc)
            every.append({"zone": num, "type": ztype, "voice_desc": desc,
                          "name": name, "enabled": en, "input": inp,
                          "chime": chime})
            if en and inp and name:
                rows.append((num, name))
        if every:
            self._write_zone_names(every, rows)
        # every NAMED zone, unfiltered -- what `_zone_name_map` serves to the
        # collection reader, which needs zones the walk-test filter drops
        self._zone_all_cache = {e["zone"]: e["name"] for e in every if e["name"]}
        self._zone_chime_cache = {e["zone"]: e["chime"] for e in every}
        self._zone_name_cache = rows
        return rows

    def _zone_chime_map(self):
        """``{zone number: chime setting}`` from the saved `zone_info` dump.

        The `Ch` column IS the setting byte the panel stores at
        ``ZONE_REC_BASE + ZONE_REC_SIZE*zone + ZONE_CHIME_OFF``, which is why
        this needs no console read: same data, already on disk, and it replays
        offline like the names beside it.

        Cross-checked against the panel 2026-08-09 -- a `memory_dump 007F2004`
        gave setting 1 for zone 4 and 0 for every other zone, which is exactly
        what the `Ch` column says."""
        self._zone_names()                 # fills the cache below as it parses
        return getattr(self, "_zone_chime_cache", None) or {}

    @staticmethod
    def _write_zone_names(every, rows):
        """Mirror the decode to disk.  Best effort: a read-only tree or a
        missing directory must not stop a render."""
        try:
            blob = {
                "source": os.path.basename(ZONE_INFO_PATH),
                "note": "VoiceDesc = five packed 12-bit indices into the "
                        "panel speech vocabulary; see screenctl VOICE_* notes",
                "sensors": [{"zone": z, "name": n} for z, n in rows],
                "zones": every,
            }
            with open(ZONE_NAMES_PATH, "w", encoding="utf-8") as fh:
                json.dump(blob, fh, indent=1)
        except Exception:
            pass

    def _parse_users_reply(self, text):
        """Fill the user census from the reply to a `users` command.

        Scoped to that reply on purpose -- see the `_RE_USER_ROW` note.  A slot
        line is ` 1  1111` or `12  NOT USED`; anything else in the reply (echo,
        prompt, banner) is ignored.  Returns how many slots were read."""
        slots = {}
        for line in (text or "").splitlines():
            m = _RE_USER_ROW.match(line)
            if m:
                code = m.group(2)
                slots[int(m.group(1))] = None if code == "NOT USED" else code
        if slots:
            self._user_slots = slots
        return len(slots)

    def _parse_zwave_reply(self, text):
        """Fill the Z-Wave device census from a `zwave_node_table 1` reply.

        Scoped to that reply, the same discipline as `_parse_users_reply`: the
        reply is a sequence of `Node 0xNN` blocks, each with a device-class
        line, an optional `Mfr` line and, for a node whose inclusion never
        completed, one of the `_ZW_FAIL_MARKERS`.  Stores
        `[(node, generic, specific, mfr_id, prodtype, prodid, complete)]` in
        node order -- the order the panel lists them, which is the row order.
        Returns the device count."""
        devs = []
        cur = None

        def flush():
            if cur is not None:
                devs.append(cur)

        for line in (text or "").splitlines():
            m = _RE_ZW_NODE.match(line)
            if m:
                flush()
                cur = {"node": int(m.group(1), 16), "generic": None,
                       "specific": None, "mfr": None, "prodtype": None,
                       "prodid": None, "complete": True}
                continue
            if cur is None:
                continue
            if cur["specific"] is None:
                mc = _RE_ZW_CLASS.search(line)
                if mc:
                    cur["generic"] = mc.group(1).strip()
                    cur["specific"] = mc.group(2).strip()
            mm = _RE_ZW_MFR.match(line)
            if mm:
                cur["mfr"] = int(mm.group(1), 16)
                cur["prodtype"] = int(mm.group(2), 16)
                cur["prodid"] = int(mm.group(3), 16)
            if any(mk in line for mk in _ZW_FAIL_MARKERS):
                cur["complete"] = False
        flush()
        if devs:
            self._zwave_devices = devs
        return len(devs)

    #: Z-Wave specific-device-class -> the label the panel draws on the row.
    #: A door-lock class whose inclusion failed reads "..., inclusion failed";
    #: an unknown class falls back to the specific-class text the node table
    #: printed.  Matched by substring so the exact console spelling need not be
    #: reproduced.
    _ZW_LABELS = (
        ("static controller", "static controller"),
        ("entry control", "Keypad door lock"),
        ("binary switch", "Binary Switch"),
    )

    def _zwave_label(self, dev):
        spec = (dev.get("specific") or "").lower()
        base = None
        for key, label in self._ZW_LABELS:
            if key in spec:
                base = label
                break
        if base is None:
            base = dev.get("specific") or "Z-Wave device"
        if not dev.get("complete") and "control" in spec and "static" not in spec:
            return base + ", inclusion failed"
        return base

    def _zwave_device_rows(self):
        """ZWaveDevicesScreen's device list as the painter payload: one dict per
        device, keyed by the ctor's prompt child index (1 label, 2 manufacturer,
        3 index number, 4 product-id line) plus ``node_text`` (`node: N`, the
        line-1 field the ctor-replay does not recover) and ``failed`` (True for
        an inclusion failure -> the amber plate).

        The census comes from `zwave_node_table 1` (`_parse_zwave_reply`); None
        means it has not been read, which draws no rows -- never a guess.  A
        device whose node info never completed shows `unknown manufacturer` /
        `ID: unknown` because the panel never received its NIF, exactly what the
        real capture's two amber rows read.

        `node_text` and key 4 are the COMBINED strings (`node: 11`,
        `ID: 16 1`); `node_no` and `id_value` are the same data split at the
        caption, which is how the panel itself lays them out -- the caption and
        the value are separate `ZWaveBasicDeviceButton` prompts in separate
        columns (see `_paint_zwave_device_rows`).  Both forms are kept: the
        painter uses the split pair, and the combined pair is what a caller
        reading the census as text wants."""
        devs = self._zwave_devices
        if not devs:
            return None
        rows = []
        for i, dev in enumerate(devs):
            complete = dev.get("complete")
            label = self._zwave_label(dev)
            if complete:
                mfr = _ZW_MFR_NAMES.get(dev.get("mfr"))
                if mfr is None:
                    mfr = ("Mfr 0x%04X" % dev["mfr"]) if dev.get("mfr") else ""
                idv = ""
                if dev.get("prodtype") is not None:
                    idv = "%d %d" % (dev["prodtype"] & 0xFF,
                                     dev["prodid"] & 0xFF)
            else:
                mfr = "unknown manufacturer"
                idv = "unknown"
            pid = ("ID: " + idv) if idv else ""
            rows.append({
                1: label,                      # line 1 label (left)
                2: mfr,                         # line 2 manufacturer (left)
                3: str(i + 1),                  # line 1 index number (right)
                4: pid,                         # line 2 product ids (right)
                "node_text": "node: %d" % dev["node"],
                "node_no": str(dev["node"]),    # the value column alone
                "id_value": idv,                # ... and the same for `ID:`
                "failed": not complete,
            })
        return rows

    def _user_string(self, key):
        """A UsersScreen title/label string for the loaded image.

        Resolved BY CONTENT per image (USER_STRING_ID, filled by
        resolve_firmware_facts) because the numeric string ids are renumbered
        between the GC2 and GC2E-derived builds.  Falls back to the en-US
        literal when the image's table has no such string."""
        sid = USER_STRING_ID.get(key)
        if sid is not None:
            t = S.string_text(self._fw_analysis(), sid)
            if t:
                return t
        return USER_STRING_TEXT[key]

    def _user_rows(self):
        """UsersScreen 100's slots as ``[(label, code)]``, one per user slot.

        The panel labels a slot three different ways and the census says which
        applies.  Slot 1 is the master (string 1171); an EMPTY slot reads
        `add user N` (string 194 + the number); an occupied slot reads
        `user N` (string 1618 + the number).

        The first two are confirmed against `heap100.bin`, which had slot 1 as
        `master user` with code `1111` and slots 2 and 3 as `add user 2` /
        `add user 3` with empty code boxes.  The third is INFERRED from string
        1618 and cannot be confirmed on this unit: only slot 1 is occupied, so
        no second occupied row exists to read.  Adding one would write user
        configuration to the panel, which is not something a renderer should
        do to answer a cosmetic question."""
        if not self._user_slots:
            # No census yet -> no rows.  It is fetched once at connect by
            # `t_connect` (mcpsvc), which parses its own reply via
            # `_parse_users_reply`.  Nothing is queued from here: the reply
            # would come back through the general line stream, and parsing the
            # census from that stream is exactly the bug this file used to have.
            return []
        master = self._user_string("master")
        add = self._user_string("add")
        user = self._user_string("user")
        rows = []
        for n in range(1, max(self._user_slots) + 1):
            if n not in self._user_slots:
                return []                  # census still arriving; draw nothing
            code = self._user_slots[n]
            if n == 1:
                label = master
            elif code is None:
                label = "%s %d" % (add, n)
            else:
                label = "%s %d" % (user, n)
            rows.append((label, code or ""))
        return rows

    def _list_rows(self, sid):
        """The rows `sid` should be showing, or None when there is no live
        source for it on this unit.  None and [] are different answers: [] is
        "the panel is showing an empty list", None is "we cannot know"."""
        spec = LIVE_LISTS.get(sid)
        if not spec:
            return None
        if sid in self._plan_info:
            return self._live_rows.get(sid)
        # A CONSOLE SOURCE THAT HAS ANSWERED WINS.  The order matters, and
        # getting it wrong is not obvious: `[]` from a console query means "the
        # panel is showing an empty list" and hides BOTH pagers, while the
        # walk's absent result means "we cannot know" and hides only the up
        # arrow.  When MsgsScreen was added to LIVE_ROW_CONTROLS the walk branch
        # sat ahead of `src == "messages"`, so a screen we KNEW was empty went
        # back to unknown and grew a phantom down arrow -- 0.1% -> 1.0% against
        # `065_MsgsScreen_real.png`.  The tree walk is the FALLBACK, for screens
        # with no console feed at all.
        src = spec.get("source")
        rows = None
        if src == "sensors":
            # static configuration read off disk, so this is knowable with or
            # without a panel on the wire
            rows = self._zone_names() or None
        elif src == "scenes":
            # the rows themselves are design-time widgets (LIVE_COUNTS handles
            # those); what the pager needs from here is only how many there are
            n = self._live_count.get(sid)
            rows = None if n is None else [None] * n
        elif src == "users":
            rows = self._user_rows() or None
        elif src == "zwave_devices":
            # the `zwave_node_table 1` census, complete in one command, so the
            # pager total is the real device count -- not capped at the page
            rows = self._zwave_device_rows()
        elif src == "status" or src == "alerts":
            rows = self._alert_row_texts() if self._trouble_rows else None
        elif src == "alarms":
            # alarm memory is clear -> no rows, and that is a real census
            rows = None if self._alarms is None else []
        elif src == "messages":
            # NOTE this reports empty unconditionally once the count has been
            # seen; on a unit that HAS messages the walk below would do better,
            # and this branch would be the thing to revisit.
            rows = None if self._messages is None else []
        if rows is not None:
            return rows
        if sid in LIVE_ROWS or sid in LIVE_ROW_CONTROLS or sid in LIVE_COLLECTIONS:
            # read out of the panel's own PEG tree or its backing collection
            # rather than a console query -- there is no command that dumps
            # these.  Absent means the probe has not completed, which paints
            # nothing.
            #
            # For a LIVE_ROW_CONTROLS screen these are the rows CURRENTLY ON
            # SCREEN, capped at a page, not the whole collection.  A
            # LIVE_COLLECTIONS screen knows the real total and `_pager_hide`
            # uses it.
            return self._live_rows.get(sid) or None
        return None

    def _paint_live_list(self, buf, W, H, sid):
        """Paint the run-time row list for `sid` into the composed buffer.

        The rows are objects the screen NEWs as it populates, so they are not
        in the widget tree and compose() draws nothing -- the whole reason
        StatusScreen 84 came out as an empty panel.  Geometry and colours are
        the ones decoded from the row builders and the row classes' own
        constructors (see the STATUS_ROW_* / EVENT_ROW_* notes); nothing here
        is placed by eye.

        A row whose text does not fit its column is registered as a marquee
        rather than cut, and drawn clipped to its column so the frozen frame in
        a saved PNG matches what the panel shows at phase zero."""
        spec = LIVE_LISTS.get(sid)
        if not spec or not spec.get("layout"):
            return []
        planned = sid in self._plan_info and spec["layout"]
        if planned and planned not in ("event", "user", "zonetest"):
            return []                      # drawn by `_append_row_controls`
        rows = self._list_rows(sid)
        if planned == "user" and self._live_rows.get(sid):
            fdec = self._font_decoder()
            return fdec and self._paint_user_rows(
                buf, W, H, sid, [("", "")] * (self._live_offset.get(sid) or 0)
                + list(self._live_rows[sid]), fdec) or []
        if not rows:
            return []
        fdec = self._font_decoder()
        if fdec is None:
            return []
        self._painted_marquees = [sp for sp in self._painted_marquees
                                  if sp.get("sid") != sid]
        if spec["layout"] == "status":
            return self._paint_status_rows(buf, W, H, sid, rows, fdec)
        if spec["layout"] == "zonetest":
            return self._paint_zone_test_rows(buf, W, H, sid, rows, fdec)
        if spec["layout"] == "user":
            # the title comes from the same census, so it is painted here
            # rather than needing a second hook
            return (self._paint_user_title(buf, W, H, sid, fdec)
                    + self._paint_user_rows(buf, W, H, sid, rows, fdec))
        if spec["layout"] == "zwavedevice":
            return self._paint_zwave_device_rows(buf, W, H, sid, rows, fdec)
        return self._paint_event_rows(buf, W, H, sid, rows, fdec)

    #: The row's plate carries a recessed NAVY inset across its middle -- the
    #: wide-button bitmap shows on the left and right thirds and a navy panel
    #: between, over which the `node:`/`ID:` text is drawn.  Measured off
    #: `s117_devices_real.png` (both the blue and amber rows read the panel navy
    #: at x212..303 while the ends read the plate face), and its colour is the
    #: title-band navy the image installs (Color_Table index 89).
    #:
    #: THAT MEASUREMENT IS ALSO WHAT IDENTIFIES THE ROW CLASS.  The 374x43 plate
    #: bitmap 8304 is fully opaque across its whole width (checked on the decoded
    #: alpha), so the navy cannot come from the artwork -- it is the recessed
    #: background of two prompts.  `ZWaveBasicDeviceButton`'s constructor puts
    #: its `node:` and `ID:` label prompts at row-relative (198,3,291,20) and
    #: (198,23,291,40), i.e. absolute x 211..304 at row origin x=13 -- the
    #: measured band to the pixel.  `ZWaveDeviceButton` has nothing there (its
    #: `node:` box is row-relative 251..336).  See ZDEV_ROW_CLASS.
    ZDEV_GAP = (211, 305)
    ZDEV_GAP_NAVY = (24, 69, 99, 255)

    #: The class ZWaveDevicesScreen's refresh routine NEWs for each row.
    #:
    #: It is `ZWaveBasicDeviceButton`, NOT `ZWaveDeviceButton` -- which is the
    #: opposite of what this painter assumed until the two were told apart.
    #: Three independent pieces of evidence, all reproducible offline:
    #:
    #:  1. THE CALL SITE.  `ZWaveBasicDeviceButton::ctor` has exactly ONE `bl`
    #:     in the whole image on all three builds, and its enclosing function is
    #:     the row loop that lays rows out at x=13 (`mov r1,#0xd`), y0=55
    #:     (`mov r7,#0x37`), pitch 48 (`add r7,r7,#0x30`), three to a page
    #:     (`cmplt r5,#3`), storing the three row pointers at screen+0xA4/A8/AC
    #:     and ending with the usual pager pair (up = screen+0xA0 iff offset>0,
    #:     down = screen+0x9C iff offset < total-3):
    #:         T180 / GC2E V1.24  refresh 0x003DC50C  ctor 0x003E0270
    #:         GC2  V1.19.3.1     refresh 0x00416648  ctor 0x00419EE0
    #:  2. THE NAVY BAND, above -- 211..304 is this class's label column and
    #:     nothing in `ZWaveDeviceButton` sits there.
    #:  3. THE SCORE.  Rendering 117 through this class instead of the other,
    #:     against the real JTAG capture `build/gc2e/s117_devices_real.png`,
    #:     moves the body error from 11.6% bad / mean 16.9 to 10.3% / 15.2.
    #:
    #: `ZWaveDeviceButton` is the row class of the two OTHER Z-Wave lists --
    #: `ZWaveUserDevicesScreen` and (GC2E only) `ZWaveUserDevicesChildrenScreen`;
    #: see LIVE_ROW_CONTROLS_BY_NAME.  Named here rather than in LIVE_LISTS so
    #: the painter and the row-slot recovery cannot drift apart.
    ZDEV_ROW_CLASS = "ZWaveBasicDeviceButton"

    def _paint_zwave_device_rows(self, buf, W, H, sid, rows, fdec):
        """ZWaveDevicesScreen 117: the "view all devices" list.

        Each row is a `ZWaveBasicDeviceButton` (see ZDEV_ROW_CLASS for the three
        pieces of evidence).  The plate face is one of the image's own
        wide-button bitmaps -- `button_up_wides` 8304 (blue) for a device whose
        node info is complete, 8402 (amber) for an inclusion failure -- chosen
        from the console census, not sampled: exactly the face the ctor selects
        from `[node_record+0x174]` and the state the installer manual calls "the
        inclusion failure in yellow".  The prompt rects come from the control's
        own constructor re-run (`_run_control`), so the field geometry and the
        pitch are the image's, not measured, and resolve on both builds.
        The page drawn honours the panel's live scroll offset."""
        fnt = fdec(12289)
        num_fnt = fdec(12291) or fnt
        if fnt is None:
            return []
        spec = LIVE_LISTS.get(sid) or {}
        x0, y0 = spec.get("x", 13), spec.get("y0", 55)
        pitch = spec.get("pitch", 48)
        per = spec.get("per_page", 3)
        ok_id, fail_id = spec.get("plate_ok", 8304), spec.get("plate_fail", 8402)
        bdec = self._bitmap_decoder()
        plate_ok = plate_fail = None
        try:
            if bdec:
                plate_ok = bdec(ok_id)
                plate_fail = bdec(fail_id)
        except Exception:
            plate_ok = plate_fail = None
        off = self._live_offset.get(sid) or 0
        gx0, gx1 = self.ZDEV_GAP
        painted = []
        for k, dev in enumerate(rows[off:off + per]):
            y = y0 + pitch * k
            kids = self._run_control(self.ZDEV_ROW_CLASS, x0, y) or []
            # plate: blit the status bitmap, leaving the central navy notch as
            # the already-composed page background
            plate = plate_fail if dev.get("failed") else plate_ok
            if plate:
                bw, bh, bpix = plate
                for yy in range(bh):
                    ty = y + yy
                    if not (0 <= ty < H):
                        continue
                    for xx in range(bw):
                        tx = x0 + xx
                        if not (0 <= tx < W):
                            continue
                        o = (yy * bw + xx) * 4
                        if bpix[o + 3] == 0:
                            continue
                        d = (ty * W + tx) * 4
                        buf[d:d + 4] = bytes((bpix[o], bpix[o + 1],
                                              bpix[o + 2], 255))
                # the recessed navy inset between the plate's two ends
                S._fill_rect(buf, W, H, [gx0, y, gx1, y + bh - 1],
                             self.ZDEV_GAP_NAVY)

            def kid_rect(i, default):
                if 0 <= i < len(kids) and kids[i].get("rect"):
                    return list(kids[i]["rect"])
                return [default[0], y + default[1], default[2], y + default[3]]

            # The SEVEN text children `ZWaveBasicDeviceButton`'s constructor
            # builds, in its own order -- so the columns are the image's, not a
            # table to maintain (`_control_row_slots` reads the same list):
            #
            #   1 device label      row-relative (  4, 3, 194, 20)
            #   2 manufacturer                   (  4,23, 194, 40)
            #   3 `node:`  caption               (198, 3, 291, 20)
            #   4 node number                    (295, 3, 339, 20)
            #   5 row index number               (343, 3, 368, 20)
            #   6 `ID:`    caption               (198,23, 291, 40)
            #   7 product-id value               (295,23, 368, 40)
            #
            # Children 3 and 6 carry the ctor's OWN strings (`node:` / `ID:`),
            # so those two captions are read out of the replay rather than
            # written here; a build that spells them differently follows
            # automatically.  Both are right-justified against the inset's right
            # edge, which is what puts `node:` at x~249 in the capture.
            label_r = kid_rect(1, (20, 4, 348, 21))
            # the panel clips the device label to the plate's LEFT segment, so a
            # long name loses its tail (and its leading glyph) at the navy inset
            # rather than running across the gap -- `s117_devices_real.png` shows
            # "eypad door lock, inclusion" for "Keypad door lock, inclusion
            # failed".  Reproduce that by ending the label box at the inset.
            label_r[2] = min(label_r[2], gx0 - 2)
            mfr_r = kid_rect(2, (20, 21, 205, 38))
            node_lbl_r = kid_rect(3, (211, 4, 304, 21))
            node_no_r = kid_rect(4, (308, 4, 352, 21))
            num_r = kid_rect(5, (356, 4, 381, 21))
            id_lbl_r = kid_rect(6, (211, 21, 304, 38))
            id_val_r = kid_rect(7, (308, 21, 381, 38))

            def kid_text(i):
                if 0 <= i < len(kids):
                    for s in (kids[i].get("strings") or []):
                        if s.get("text"):
                            return s["text"]
                return None

            self._draw_row_field(buf, W, H, sid, fnt, dev.get(1), label_r, WHITE)
            self._draw_row_field(buf, W, H, sid, fnt, dev.get(2), mfr_r, WHITE)
            self._draw_row_field(buf, W, H, sid, fnt, kid_text(3) or "node:",
                                 node_lbl_r, WHITE, justify="right")
            self._draw_row_field(buf, W, H, sid, fnt, dev.get("node_no"),
                                 node_no_r, WHITE)
            self._draw_row_field(buf, W, H, sid, num_fnt, dev.get(3), num_r,
                                 WHITE, justify="center")
            self._draw_row_field(buf, W, H, sid, fnt, kid_text(6) or "ID:",
                                 id_lbl_r, WHITE, justify="right")
            self._draw_row_field(buf, W, H, sid, fnt, dev.get("id_value"),
                                 id_val_r, WHITE)
            painted.append("zwave row %d %r node %r" %
                           (k + 1, dev.get(1), dev.get("node_text")))
        return painted

    def _draw_row_field(self, buf, W, H, sid, fnt, text, rect, color,
                        justify="left"):
        """One field of one row, clipped to its own box, marquee-registered if
        it overflows."""
        if not text:
            return
        box = list(rect)
        if _overflows(fnt, text, rect[2] - rect[0] + 1):
            self._marquee.add(text)
            # Sample the background NOW, before this field's glyphs go down.
            # The scrolling overlay is built from the composed buffer, which by
            # then has the frame-zero text baked into it; guessing the
            # background back out of that is what produced the white bar
            # through the 84 rows.  Reading it a moment earlier is exact.
            bg = []
            for y in range(rect[1], rect[3] + 1):
                if 0 <= y < H and 0 <= rect[0] < W:
                    o = (y * W + rect[0]) * 4
                    bg.append(bytes(buf[o:o + 4]))
                else:
                    bg.append(b"\0\0\0\xff")
            self._painted_marquees.append(
                {"sid": sid, "widget": None, "rect": list(rect),
                 "text": text, "font": fnt, "fg": color, "bg": bg})
            # A row is ONE line.  `_draw_text` word-wraps to the box width, so
            # handing it the real box would spill the tail into the next row's
            # band.  Widen the layout box past the string and let `clip` do the
            # cutting instead: that reproduces the panel, which cuts mid-glyph
            # at the column edge (`real_084_StatusScreen.png` row 2 ends inside
            # "Transceiv").
            try:
                box[2] = rect[0] + S._text_width(fnt, text) + 1
            except Exception:
                pass
        S._draw_text(buf, W, H, fnt, text, box, color, justify=justify,
                     vjustify="center", clip=rect)

    def _paint_status_rows(self, buf, W, H, sid, rows, fdec):
        """StatusScreen 84.  Row 0 is the system-status heading, row 1 the
        `alerts (n)` summary, row 2 the `Alerts` heading, then one row per
        alert -- the exact sequence the builder at 0x00430E60..0x00431308
        emits, and the sequence `real_084_StatusScreen.png` shows."""
        fnt = fdec(12289)
        if fnt is None:
            return []
        painted = []

        def row_rect(n):
            y = STATUS_ROW_Y0 + STATUS_ROW_PITCH * n
            return [STATUS_ROW_X, y,
                    STATUS_ROW_X + STATUS_ROW_W - 1, y + STATUS_ROW_H - 1]

        def field(n, col):
            r = row_rect(n)
            dx = STATUS_COL_DX
            return [r[0] + col[0] + dx, r[1] + col[1],
                    r[0] + col[2] + dx, r[1] + col[3]]

        n = 0
        head = status_text(self._effective_alarm_state(), self._is_armed)
        if head:
            r = row_rect(n)
            S._draw_text(buf, W, H, fnt, head, r, LIST_HEADING_COLOR,
                         justify="center", vjustify="center", clip=r)
            painted.append("heading %r at %s" % (head, r))
        n += 1
        if self._alerts is not None:
            summary = "alerts (%d)" % self._alerts
            r = row_rect(n)
            self._draw_row_field(buf, W, H, sid, fnt, summary, r, WHITE)
            painted.append("summary %r at %s" % (summary, r))
        n += 1
        r = row_rect(n)
        S._draw_text(buf, W, H, fnt, "Alerts", r, LIST_HEADING_COLOR,
                     justify="center", vjustify="center", clip=r)
        painted.append("heading 'Alerts' at %s" % r)
        n += 1
        for (date, tm, text) in rows[:STATUS_ROWS_PER_PAGE - n]:
            self._draw_row_field(buf, W, H, sid, fnt, date,
                                 field(n, STATUS_COL_DATE), WHITE)
            self._draw_row_field(buf, W, H, sid, fnt, tm,
                                 field(n, STATUS_COL_TIME), WHITE)
            self._draw_row_field(buf, W, H, sid, fnt, text,
                                 field(n, STATUS_COL_TEXT), WHITE)
            painted.append("row %d %r" % (n, text))
            n += 1
        return painted

    def _paint_event_rows(self, buf, W, H, sid, rows, fdec):
        """AlertsScreen 9 / AlarmsScreen 8.  `EventControl` rows: description
        on line 1 in white, timestamp on line 2 in grey, 1-based row number
        right-aligned, three rows to a page."""
        fnt = fdec(12289)
        num_fnt = fdec(12291) or fnt
        if fnt is None:
            return []
        painted = []
        for k, (date, tm, text) in enumerate(rows[:EVENT_ROWS_PER_PAGE]):
            x = EVENT_ROW_X
            y = EVENT_ROW_Y0 + EVENT_ROW_PITCH * k

            def box(col):
                return [x + col[0], y + col[1], x + col[2], y + col[3]]

            # Plate first, then the gold tab over its left edge, then text.
            # Order matters: `_draw_row_field` samples the background out of
            # the buffer to build a marquee's scroll backdrop, so the plate has
            # to be down before any text goes on top of it -- otherwise an
            # overflowing row scrolls against the page background and leaves a
            # pale band across the navy.
            S._fill_rect(buf, W, H, box(EVENT_PLATE), EVENT_PLATE_COLOR)
            S._fill_rect(buf, W, H, box(EVENT_STRIPE), EVENT_STRIPE_COLOR)

            self._draw_row_field(buf, W, H, sid, fnt, text,
                                 box(EVENT_LINE1), WHITE)
            stamp = (date + "  " + tm).strip()
            self._draw_row_field(buf, W, H, sid, fnt, stamp,
                                 box(EVENT_LINE2), EVENT_LINE2_COLOR)
            r = box(EVENT_NUMBER)
            # 1px black outline around the number, as the panel draws it.
            S._fill_rect(buf, W, H, [r[0], r[1], r[2], r[1]],
                         EVENT_NUMBER_BOX_COLOR)
            S._fill_rect(buf, W, H, [r[0], r[3], r[2], r[3]],
                         EVENT_NUMBER_BOX_COLOR)
            S._fill_rect(buf, W, H, [r[0], r[1], r[0], r[3]],
                         EVENT_NUMBER_BOX_COLOR)
            S._fill_rect(buf, W, H, [r[2], r[1], r[2], r[3]],
                         EVENT_NUMBER_BOX_COLOR)
            inner = [r[0] + 2, r[1] + 1, r[2] - 3, r[3] - 1]
            S._draw_text(buf, W, H, num_fnt, str(k + 1 + (
                self._live_offset.get(sid) or 0)), inner, WHITE,
                         justify="center", vjustify="center", clip=inner)
            painted.append("event row %d %r / %r" % (k + 1, text, stamp))
        return painted

    def _paint_user_rows(self, buf, W, H, sid, rows, fdec):
        """UsersScreen 100.  `UserControl` slots: the label left of centre and
        the four-digit code right, on the glossy row plate, three to a page.

        The plate is drawn scanline by scanline from `USER_PLATE_COLUMN` -- a
        column measured off the real framebuffer -- rather than as a flat
        rectangle, because the row artwork has a light band across its top and
        a bright lip at the bottom that a single colour cannot express.

        The page shown honours the panel's own scroll offset
        (`self._live_offset[sid]`): row `off` is the first drawn, so a scrolled
        list paints slots off+1..off+3 rather than always page one.  Offset 0
        (unknown, or arrival) degrades to exactly the old page-one behaviour.
        NOTE: no console query or decoded collection reports the UsersScreen
        scroll offset yet, so `_live_offset[sid]` stays 0 in practice -- reading
        that variable (the `UserControl` scroll word in the refresh routine)
        still needs a heap captured on page 2; see the task report.  Wiring it
        here means the render is already correct the moment the offset lands."""
        fnt = fdec(12289)
        if fnt is None:
            return []
        painted = []
        icons = self._user_row_icons()
        bdec = self._bitmap_decoder()
        off = self._live_offset.get(sid) or 0
        for k, (label, code) in enumerate(rows[off:off + USER_ROWS_PER_PAGE]):
            x = USER_ROW_X
            y = USER_ROW_Y0 + USER_ROW_PITCH * k

            for dy, rgb in enumerate(USER_PLATE_COLUMN[:USER_ROW_H + 1]):
                S._fill_rect(buf, W, H,
                             [x, y + dy, x + USER_ROW_W, y + dy],
                             (rgb[0], rgb[1], rgb[2], 255))

            # row icons, over the plate: an occupied slot shows person + PIN, an
            # empty 'add user' slot shows the add-user icon (row TYPE decides
            # visibility, as the firmware's per-icon SetChildVisible does --
            # see `_user_row_icons`)
            if bdec:
                want_icons = (["person", "pin"] if code else ["add"])
                for role in want_icons:
                    spec = icons.get(role)
                    if not spec:
                        continue
                    bid, rr = spec
                    try:
                        got = bdec(bid)
                    except Exception:
                        got = None
                    if got:
                        S._blit_rgba(buf, W, H, x + rr[0], y + rr[1],
                                     got[0], got[1], got[2])
                        painted.append("row %d icon %d at [%d,%d]"
                                       % (k + 1, bid, x + rr[0], y + rr[1]))

            def box(col):
                return [x + col[0], y + col[1], x + col[2], y + col[3]]

            self._draw_row_field(buf, W, H, sid, fnt, label,
                                 box(USER_LABEL), WHITE)
            if code:
                self._draw_row_field(buf, W, H, sid, fnt, code,
                                     box(USER_CODE), WHITE)
            painted.append("user row %d %r / %r" % (k + 1, label, code))
        return painted

    def _user_row_icons(self):
        """``{role: (bitmap id, row-relative rect)}`` for the UsersScreen row
        icons, from the UserControl constructor.

        The census painter draws the plate / label / code; the person,
        add-user and PIN icons are the UserControl's own PegIcons, recovered by
        re-running its constructor (the same recovery `_paint_environment` and
        the dialogs use), so the bitmap ids come from the loaded image and
        resolve per build.  Which icons a row shows follows the row TYPE,
        exactly as the panel's per-icon SetChildVisible does -- verified
        against build/gc2e/heap_users105.bin: an OCCUPIED slot shows
        person(icon_ui_user) + PIN(icon_status_pin), an EMPTY 'add user' slot
        shows add-user(icon_ui_add_user); the schedule and red-cross icons are
        hidden on every row of this unit."""
        cache = getattr(self, "_user_icon_cache", "unset")
        if cache != "unset":
            return cache
        out = {}
        try:
            for w in (self._run_control("UserControl", 0, 0) or []):
                if w.get("kind") != "PegIcon" or not w.get("bitmaps"):
                    continue
                name = ((w.get("bitmap_names") or [""])[0] or "").lower()
                r = w.get("rect")
                if not r:
                    continue
                bid = w["bitmaps"][0]
                if "add_use" in name:
                    out["add"] = (bid, list(r))
                elif "user" in name:
                    out["person"] = (bid, list(r))
                elif "pin" in name:
                    out["pin"] = (bid, list(r))
        except Exception:
            out = {}
        self._user_icon_cache = out
        return out

    def _paint_user_title(self, buf, W, H, sid, fdec):
        """The two title prompts UsersScreen 100 builds empty and fills at run
        time: the screen name, and `%d of %d in use` over the census."""
        base = self.by_id.get(sid)
        rows = self._user_slots
        if not base or not rows:
            return []
        fnt = fdec(12289)
        if fnt is None:
            return []
        used = sum(1 for v in rows.values() if v is not None)
        count_fmt = self._user_string("count")
        try:
            count_line = count_fmt % (used, len(rows))
        except (TypeError, ValueError):
            # a build whose resolved string lacks the two %d specifiers must
            # never crash the paint (it would drop the whole live layer)
            count_line = "%d of %d in use" % (used, len(rows))
        lines = [self._user_string("line1"), count_line]
        # the two blank prompts of the TitleControl, in tree order
        slots = [w.get("rect") for w in base["widgets"]
                 if w.get("kind") == "PegPrompt" and w.get("rect")
                 and not any(t.get("text") for t in (w.get("strings") or []))]
        painted = []
        for r, text in zip(slots[:2], lines):
            S._draw_text(buf, W, H, fnt, text, list(r), WHITE,
                         justify="left", vjustify="center", clip=list(r))
            painted.append("user title %r at %s" % (text, r))
        return painted

    def _paint_title_band(self, buf, W, H, sid):
        """Draw the navy title band + caption for a screen whose title the
        firmware renders in Draw() rather than as a TitleControl widget.

        VersionScreen 107 is the only such screen: fwres extracts ctor-built
        widgets, its ctor builds no title, so without this the top 44 px come
        out as bare page background.  The fill colour is the SAME navy the
        TitleControl installs (index 89), read out of the loaded image's own
        palette so it can never drift from a real band."""
        caption = PROC_TITLE.get(sid)
        if not caption:
            return []
        try:
            fw = self._fw_analysis()
            navy = S._color_rgba(fw, TITLE_BAND_COLOR_INDEX)[0]
        except Exception:
            return []
        S._fill_rect(buf, W, H, [0, 0, W - 1, TITLE_BAND_H - 1], navy)
        fdec = self._font_decoder()
        fnt = fdec(12289) if fdec else None
        if fnt is not None:
            # the caption sits where every TitleControl's line 1 does: x=12, in
            # the top ~24 px of the band, left-aligned white (matches
            # 107_VersionScreen_real.png and DisplayLit's own 'Display Backlight')
            r = [12, 4, W - 13, 26]
            S._draw_text(buf, W, H, fnt, caption, r, WHITE,
                         justify="left", vjustify="center", clip=r)
        return ["title band %r" % caption]

    def _paint_fixed_fields(self, buf, W, H, sid):
        """Draw the run-time label/value text of a FIXED_FIELD_SCREENS info
        panel (RadioModemInfoScreen) at the rects the panel itself used.

        The rounded frame is the design-time PegWindow compose() already draws;
        only the text -- every line of it built at run time -- is added here,
        from `_live_fields` (read by `_fixed_fields_walk`).  White, left-aligned,
        clipped to each prompt's own rect, which is exactly how
        050_RadioModemInfoScreen_real.png inks the eight `label: value` lines."""
        fields = self._live_fields.get(sid)
        if not fields:
            return []
        fdec = self._font_decoder()
        fnt = fdec(12289) if fdec else None
        if fnt is None:
            return []
        fw = self._fw_analysis()
        painted = []
        for r, val in sorted(fields.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            text, cidx = val if isinstance(val, tuple) else (val, FIXED_FIELD_VALUE_COLOR)
            try:
                color = S._color_rgba(fw, cidx)[0]
            except Exception:
                color = WHITE
            self._draw_row_field(buf, W, H, sid, fnt, text, list(r), color)
            painted.append("field %r at %s" % (text, r))
        return painted

    @staticmethod
    def _outline(buf, W, H, r, color):
        """1 px frame on the rect, the way the panel draws a framed prompt."""
        S._fill_rect(buf, W, H, [r[0], r[1], r[2], r[1]], color)
        S._fill_rect(buf, W, H, [r[0], r[3], r[2], r[3]], color)
        S._fill_rect(buf, W, H, [r[0], r[1], r[0], r[3]], color)
        S._fill_rect(buf, W, H, [r[2], r[1], r[2], r[3]], color)

    def _paint_zone_test_rows(self, buf, W, H, sid, rows, fdec):
        """SensorsTestScreen 81.  `ZoneTestControl` rows: the sensor's spoken
        name on line 1, its trigger state on line 2, 1-based row number right,
        three rows to a page.  Geometry and colours: see the ZONETEST_* notes.

        The row number is the POSITION in the list, not the zone number --
        0x003ACFC8 passes `r6 + 1` where r6 is the loop index.  On this unit the
        two happen to agree for the first page because zone 01 is the first
        sensor, but they are not the same thing."""
        fnt = fdec(12289)
        num_fnt = fdec(12291) or fnt
        if fnt is None:
            return []
        # line-2 status: the untriggered string, resolved by content per image
        # (the numeric id renumbers -- see ZONETEST_STATUS_TEXT)
        sid_status = ZONETEST_STATUS_ID.get("untriggered")
        state = ((S.string_text(self._fw_analysis(), sid_status)
                  if sid_status is not None else None)
                 or ZONETEST_STATUS_TEXT["untriggered"])
        painted = []
        planned, first = sid in self._plan_info, 0
        if planned:
            first = self._live_offset.get(sid) or 0
        idle_state = state
        for k, (zone, name) in enumerate(rows[:ZONETEST_ROWS_PER_PAGE]):
            if planned:
                zone, name, state = first + k, zone, name or idle_state
            x = ZONETEST_ROW_X
            y = ZONETEST_ROW_Y0 + ZONETEST_ROW_PITCH * k

            def box(col):
                return [x + col[0], y + col[1], x + col[2], y + col[3]]

            # Plate, then the tab over its left edge, then each framed field,
            # then the text.  Same ordering constraint as the event rows: the
            # marquee backdrop is sampled out of the buffer, so everything
            # underneath a string has to be down before the string is.
            S._fill_rect(buf, W, H, box(ZONETEST_PLATE), EVENT_PLATE_COLOR)
            S._fill_rect(buf, W, H, box(ZONETEST_STRIPE), ZONETEST_STRIPE_COLOR)
            for col in (ZONETEST_LINE1, ZONETEST_LINE2, ZONETEST_NUMBER):
                r = box(col)
                S._fill_rect(buf, W, H, r, ZONETEST_FIELD_COLOR)
                self._outline(buf, W, H, r, EVENT_NUMBER_BOX_COLOR)

            l1 = box(ZONETEST_LINE1)
            self._draw_row_field(buf, W, H, sid, fnt, name,
                                 [l1[0] + 2, l1[1] + 1, l1[2] - 2, l1[3] - 1],
                                 WHITE)
            l2 = box(ZONETEST_LINE2)
            self._draw_row_field(buf, W, H, sid, fnt, state,
                                 [l2[0] + 2, l2[1] + 1, l2[2] - 2, l2[3] - 1],
                                 GREY)
            r = box(ZONETEST_NUMBER)
            inner = [r[0] + 2, r[1] + 1, r[2] - 3, r[3] - 1]
            S._draw_text(buf, W, H, num_fnt, str(first + k + 1), inner, WHITE,
                         justify="center", vjustify="center", clip=inner)
            if planned and state == LF.ZONETEST_STATE[2]:
                got = self._bitmap_decoder()
                for w in self._run_control("ZoneTestControl", x, y) or []:
                    if w.get("kind") == "PegIcon" and got and (
                            w.get("bitmaps")):
                        img = got(w["bitmaps"][0])     # the tick comes first
                        if img:
                            S._blit_rgba(buf, W, H, w["rect"][0],
                                         w["rect"][1], *img[:3])
                        break
            painted.append("zone test row %d zone %02d %r" % (k + 1, zone, name))
        return painted

    # ------------------------------------------------------ status icon strip
    def _title_icons(self):
        """`{bitmap_id: rect}` for the 11 icons inside `TitleControl`'s
        `IconStatusControl`, recovered by re-running the TitleControl
        constructor -- the same splice `_env_pages` does for the left panel.
        compose() cannot reach them because they belong to TitleControl's own
        widget list rather than the host screen's."""
        if getattr(self, "_icon_cache", None) is not None:
            return self._icon_cache
        out = {}
        try:
            fw = S.analyze(self.img)
            prop = S._Prop(fw.data, fw.code_lo, fw.code_hi)
            prop.child_fields = S._child_field_provider(fw, prop)
            resname = {}
            for e in fw.img.entries():
                r = getattr(e, "resource_id", None)
                if isinstance(r, int):
                    resname[r] = getattr(e, "name", "?")
            c = fw.classes.get("TitleControl")
            if c and getattr(c, "ctors", None):
                ctor = c.ctors[0]
                tr = S._run_class(fw, prop, ctor)
                sc = S._make_screen(fw, prop, c, ctor, tr, {}, resname,
                                    self.lcd_w, self.lcd_h)
                for w in sc["widgets"]:
                    if w.get("kind") == "PegIcon" and w.get("rect") and w.get("bitmaps"):
                        out[w["bitmaps"][0]] = list(w["rect"])
        except Exception:
            out = {}
        self._icon_cache = out
        return out

    def _active_status_icons(self):
        """Bitmap ids the real panel would be showing right now, in
        design-time left-to-right order.  Only conditions with a live source
        are ever asserted -- an icon we cannot evaluate is simply not drawn,
        which keeps the strip a subset of the truth rather than a guess.

        On this unit: AC present, no backup battery fitted (`Panel Low
        Battery` trouble active and the charger reporting `No Battery`), no
        radio modem, panel tamper set -- there is no tamper glyph in the
        strip, so it contributes nothing."""
        act = []
        try:
            ps = self._pstat
            ac_loss = ps.get("AC_loss_filtered")
            if ac_loss is None:
                ac_loss = ps.get("AC_loss_instantaneous")
            if ac_loss is not None:
                act.append(ICON_AC_LOSS if ac_loss else ICON_AC_OK)
            if ps.get("phone_line_failure"):
                act.append(ICON_PHONE_FAIL)
            if ps.get("sensor_test_in_progress"):
                act.append(ICON_INSTALLER)
            # battery: the trouble list is authoritative, the charger line is
            # the fallback for a panel that has not been asked for troubles.
            low = any(a for d, a in self._troubles.items()
                      if re.search(r"low battery", d, re.I))
            if not low and self._battery:
                low = bool(re.search(r"no battery|low", self._battery, re.I))
            if low:
                act.append(ICON_LOW_BATTERY)
        except Exception:
            return []
        rects = self._title_icons()
        act = [b for b in act if b in rects]
        # Order, left to right, is DESCENDING design-time x: the panel packs
        # against the right edge and each further icon goes to the LEFT of the
        # ones already placed, so design order runs outwards from the right.
        # real_079_SecurityScreen_idle.png shows battery (design x 248) left of
        # plug (design x 223) -- the reverse of the design-time ordering this
        # used to apply, which is why our strip was mirrored.
        act.sort(key=lambda b: rects[b][0], reverse=True)
        return act

    def _strip_icons_placed(self, sid):
        """[(bitmap_id, x, y, decoded)] for the icons the strip actually draws,
        already reflowed to their run-time x.  One place computes the packing,
        so the painter and the text-clip boundary can never disagree."""
        base = self.by_id.get(sid)
        if not base:
            return []
        if not any(w.get("kind") == "TitleControl" for w in base["widgets"]):
            return []
        act = self._active_status_icons()
        if not act:
            return []
        rects = self._title_icons()
        try:
            bdec = S._default_bitmap_decoder(S.analyze(self.img))
        except Exception:
            return []
        got = []
        for bid in act:
            try:
                d = bdec(bid)
            except Exception:
                d = None
            if d:
                got.append((bid, d))
        if not got:
            return []
        gap = ICON_STRIP_GAP
        total = sum(d[0] for _b, d in got) + gap * (len(got) - 1)
        x = ICON_STRIP_RIGHT - total + 1
        if x < ICON_STRIP_RECT[0]:
            x = ICON_STRIP_RECT[0]
        out = []
        for bid, d in got:
            y = rects.get(bid, [0, ICON_STRIP_RECT[1]])[1]
            out.append((bid, x, y, d))
            x += d[0] + gap
        return out

    def _strip_left_edge(self, sid):
        """x of the LEFTMOST icon the strip is currently drawing, or None.

        This is the run-time value, not the design-time rect: the strip packs
        right and carries only the conditions that are true, so the boundary
        moves with panel state.  Everything that has to stop short of the icons
        asks this rather than assuming ICON_STRIP_RECT."""
        placed = self._strip_icons_placed(sid)
        return min((x for _b, x, _y, _d in placed), default=None)

    def _text_clip_x2(self, sid, rect):
        """The right-hand limit a status-bar text widget may draw to.

        `TitleControl`'s prompts are built full-width and so run straight under
        the icon strip.  The panel stops them short; we take the leftmost icon
        actually drawn and back off STATUS_TEXT_ICON_GAP, which is where
        real_079_SecurityScreen_idle.png cuts its line 2 (icons ink from 419,
        the text ends at 414).  A widget that does not reach the strip, or a
        strip with nothing in it, keeps the widget's own x2."""
        return text_clip_x2(rect, self._strip_left_edge(sid))

    def _paint_status_icons(self, buf, W, H, sid):
        """Draw the active strip icons right-aligned inside ICON_STRIP_RECT,
        which is how the panel lays them out (see the ICON_STRIP_RECT note).
        Each icon keeps its own design-time y and size; only x is reflowed."""
        painted = []
        for bid, x, y, (bw, bh, rgba) in self._strip_icons_placed(sid):
            S._blit_rgba(buf, W, H, x, y, bw, bh, rgba)
            painted.append("icon %d at [%d,%d]" % (bid, x, y))
        return painted

    def _paint_dialog(self, buf, W, H):
        """Draw the modal that is up, over everything already composed.

        A pop-up is not a catalogued screen, so nothing in `by_id` describes it
        and `compose` never sees it -- the render kept showing the screen
        underneath while the panel showed a dialog the operator could not see.
        That is worse than any percentage: the buttons that ARE clickable were
        invisible, so navigation silently dead-ended.

        The modal is composed as a screen in its own right off its ctor re-run
        (`_dialog_screen`), then copied into `buf` over `self_rect` ONLY.  The
        clip matters: `compose` opens by filling the whole buffer with the
        desktop colour and tiling the background texture across all of it, so
        copying the full frame would erase the screen underneath whether or not
        the dialog actually covers it.  Clipping to `self_rect` means a modal
        that covers the panel erases it (which is what MessageDialog and
        ProgrammingSummaryScreen really do) and a modal that does not, does
        not.

        Returns a note describing what was drawn, or None.

        WHAT THIS DOES NOT KNOW, left alone deliberately:

        * WHICH of a MessageDialog's five buttons are actually up.  The ctor
          builds ok / cancel / yes / no / retry and the caller keeps the pair
          it wants, so the re-run draws all five and two rects carry two labels
          each -- `yes` overprints `ok` at [345,218,465,263] and `retry`
          overprints `no` at [215,218,335,263], where `build/now59.png` has no
          middle button at all.  Which pair survives is a run-time choice held
          in the live object's PEG child list, not in the constructor, so
          nothing here guesses; the wrong buttons are drawn rather than the
          right ones invented.  Same overprint caveat `compose` already carries
          for mutually exclusive states.
        * The title and body text.  `MessageDialog`'s two boxes are filled by
          SetText after construction -- "Disable Sounder?" is nowhere in the
          ctor -- so the boxes render empty.  That is the live-text mechanism
          (LIVE_TEXT), which needs the object address; `self._dialog[1]` has it
          when the day comes.
        * `ProgrammingSummaryScreen`'s save-changes tick, which `summary.png`
          shows set and the ctor builds clear."""
        dlg = getattr(self, "_dialog", None)
        if not dlg:
            return None
        sc = self._dialog_screen(dlg[0])
        if not sc or not sc.get("widgets"):
            return None
        # write in the live title/body the modal SetText'd after construction
        sc = self._apply_dialog_text(dlg, sc)
        di = S.compose(self.img, sc)
        src = di.rgba
        if di.width != W or di.height != H:
            return None
        r = sc.get("self_rect") or [0, 0, W - 1, H - 1]
        x1 = max(0, min(int(r[0]), W - 1))
        y1 = max(0, min(int(r[1]), H - 1))
        x2 = max(0, min(int(r[2]), W - 1))
        y2 = max(0, min(int(r[3]), H - 1))
        if x2 < x1 or y2 < y1:
            return None
        row = (x2 - x1 + 1) * 4
        for y in range(y1, y2 + 1):
            off = (y * W + x1) * 4
            buf[off:off + row] = src[off:off + row]
        # a dialog whose body is a run-time AttributeControl list (DeviceSummary)
        # -- its summary lines are not in the ctor tree, so they go on over the
        # frame, exactly as `_paint_fixed_fields` does for RadioModemInfoScreen
        self._paint_dialog_fields(buf, W, H, dlg)
        return ("%s drawn over [%d,%d,%d,%d]" % (dlg[0], x1, y1, x2, y2))

    def _paint_dialog_fields(self, buf, W, H, dlg):
        """Draw a dialog's run-time AttributeControl label/value lines over its
        composed frame (DeviceSummaryScreen), from `_dialog_fields`."""
        df = getattr(self, "_dialog_fields", None)
        if not df or not dlg or df[0] != dlg[1] or not df[1]:
            return []
        fdec = self._font_decoder()
        fnt = fdec(12289) if fdec else None
        if fnt is None:
            return []
        fw = self._fw_analysis()
        painted = []
        for r, val in sorted(df[1].items(), key=lambda kv: (kv[0][1], kv[0][0])):
            text, cidx = val if isinstance(val, tuple) else (val, FIXED_FIELD_VALUE_COLOR)
            try:
                color = S._color_rgba(fw, cidx)[0]
            except Exception:
                color = WHITE
            self._draw_row_field(buf, W, H, None, fnt, text, list(r), color)
            painted.append("dialog field %r at %s" % (text, r))
        return painted

    #: PegPrompt and the classes that derive from it.  These inherit
    #: PegWindow::Draw exactly the way PegTextBox and PegWindow do -- the same
    #: `DrawFrame(!(mStyle & 0x40000000))` -- but they are absent from
    #: `fw.frame_classes`, so `screens._paint_containers` skips them and their
    #: interior is never filled.
    ENTRY_KINDS = ("PegEditField", "PegPrompt", "PegMenuButton", "PegCheckBox")

    def _paint_entry_fields(self, buf, W, H, s):
        """Fill the interior of a PegPrompt-derived widget that asks to be filled.

        The data-entry boxes are the visible case: the code echo on CodeScreen 24
        (PegPrompt, style 0x10000081 -- bit 30 CLEAR -- PCI_NORMAL 15) and the
        answer field on InstallerKeypadScreen 58 (PegEditField, SetColor
        PCI_NORMAL 87).  Both resolve to white, and both are white in the real
        framebuffer over EXACTLY the widget rect -- 24 fills x248..469 y32..53
        against a rect of [248,32,469,53], 58 fills x13..466 y33..50 against
        [13,33,466,50].  Nothing here is placed or coloured by eye; the rect,
        the style bit and the palette entry all come out of the constructor.

        An ordinary label is not touched: those carry bit 30 SET (0x40000081)
        and so ask for no fill, which is the firmware's own discriminator.

        Restriction: only a widget with NO text of its own is filled.  This runs
        AFTER compose(), so filling a widget that had a label would erase the
        label; a filled-and-labelled prompt keeps today's behaviour instead.

        The one exception is a field holding LIVE text (see LIVE_TEXT).  There
        the fill has to happen anyway -- 58's answer box is white, and compose()
        cannot draw into it correctly because fwres recovers no style word for
        that widget, so compose centres the string in the default colour when
        the panel left-justifies it in Color_Table[89].  So the fill goes down
        over compose's attempt and the string is redrawn properly on top.  Both
        colours come from the widget's own `mColors`, read out of the live
        object in `build/heap58.bin` at base+0x1C as 87/89/89/87
        (PCI_NORMAL / PCI_SELECTED / PCI_NTEXT / PCI_STEXT): 87 is
        Color_Table[87] white, which is the fill fwres already recovered as
        `colors {'0': 87}`, and 89 is Color_Table[89] (24,68,98), which is the
        (24,69,99) the capture inks the answer text in.
        """
        try:
            fw = self._fw_analysis()
        except Exception:
            return []
        live = dict(self._live_text_for(s.get("screen_id")))
        fdec = self._font_decoder()
        painted = []
        for ix, w in enumerate(s.get("widgets") or []):
            if w.get("kind") not in self.ENTRY_KINDS or w.get("hidden_live"):
                continue
            r = w.get("rect")
            if not r or len(r) != 4 or r[2] <= r[0] or r[3] <= r[1]:
                continue
            txt = live.get(ix)
            if txt is None and [t for t in (w.get("strings") or []) if t.get("text")]:
                continue                       # would erase its own label
            style = w.get("style")
            if isinstance(style, int) and (style & S._STYLE_NOFILL_BIT):
                continue                       # the widget asks for no fill
            idx, _how = S._fill_index(fw, w)
            if idx is None:
                continue
            rgba, _csrc = S._color_rgba(fw, idx)
            if not rgba:
                continue
            S._fill_rect(buf, W, H, r, rgba)
            painted.append("entry field %s %s filled %s"
                           % (w.get("kind"), list(r), tuple(rgba[:3])))
            if not txt:
                continue
            fnt = fdec(w.get("font_resource") or ENTRY_TEXT_FONT) if fdec else None
            trgba, _ = S._color_rgba(fw, ENTRY_TEXT_COLOR)
            if not fnt or not trgba:
                continue
            box = [r[0] + 1, r[1], r[2] - 1, r[3]]
            S._draw_text(buf, W, H, fnt, txt, box, trgba,
                         justify="left", vjustify="center", clip=box)
            painted.append("entry field %s live text %r" % (w.get("kind"), txt))
        return painted

    def _fw_analysis(self):
        fw = getattr(self, "_fw_cache", None)
        if fw is None:
            fw = self._fw_cache = S.analyze(self.img)
        return fw

    # ---------------------------------------------------------- render cache
    def _render_key(self, sid):
        """Everything that can change the composed image.  The clock only
        reaches minute resolution on screen, so this ticks once a minute rather
        than once a second."""
        now = self._current_clock()
        # the modal is part of the image now (`_paint_dialog`), so a pop-up
        # appearing or being dismissed has to invalidate the cache -- without
        # this the dialog would be drawn once and then stick, or never appear
        # because the screen underneath was already cached.
        dlg = getattr(self, "_dialog", None)
        return (sid, self._live_on(), self._env_page(),
                None if not dlg else dlg[0], self._state_key(sid),
                self._effective_alarm_state(), self._is_armed, self._armed_known,
                self._ready_to_arm(),
                self._alerts, self._alarms, self._messages, self._unread,
                bytes(self._feat_bytes or b""),
                tuple(sorted(self._feat_named.items())),
                tuple(self._active_status_icons()),
                self._pstat.get("radio_modem_type"),
                tuple(sorted(self._live_text_for(sid))),
                self._live_count.get(sid), self._plan_look.get(sid),
                tuple(self._live_rows.get(sid) or ()),
                # the scroll offset, so a scrolled list repaints its pager
                self._live_offset.get(sid),
                repr(self._live_state.get(sid)), self._link_up(),
                # the user census, so screen 100 repaints when it lands
                tuple(sorted(self._user_slots.items())),
                tuple(sorted(self._cfg.items())),
                self._filter_mask,
                tuple(self._trouble_rows),
                self._rtc_dow,
                None if not self._weather else tuple(sorted(self._weather.items())),
                None if now is None else now.strftime("%Y-%m-%d %H:%M"))

    def _env_page(self):
        try:
            return self.env_var.get()
        except Exception:
            return "calendar"

    def _marquee_specs(self, sid, s=None):
        """Every text widget on `sid` whose string is wider than the space it
        actually has.

        These are the ones the panel scrolls.  Only SINGLE-LINE boxes qualify:
        a PegTextBox tall enough for two or more lines is a paragraph and
        genuinely wraps, so it is left alone.  The measurement uses the panel's
        own font, and the drawing colour is the one compose() would pick, so the
        overlay is indistinguishable from the baked-in text it replaces.

        The width measured against is the CLIPPED width, not the rect width.
        `TitleControl`'s prompts are built full-panel-width and overlap the
        icon strip, so a string that fits the rect can still not fit the space
        left of the icons -- which is exactly why AlertsScreen 9's line 2 was
        measured as fitting and never scrolled, while the panel scrolls it.
        The clipped rect is what the spec carries, so the strip that gets built
        is the right width too and the moving copy can no longer reach the
        icons.

        Rows painted by `_paint_live_list` are not widgets and cannot be found
        here, so the painter contributes its own specs through
        `_painted_marquees`."""
        out = []
        if s is None:
            s = self._live_screen(sid)
        if s is None or not self._live_on():
            return out
        try:
            fw = S.analyze(self.img)
            fdec = self._font_decoder()
            for i, w in enumerate(s["widgets"]):
                if w.get("kind") not in ("PegPrompt", "PegTextBox"):
                    continue
                r = w.get("rect")
                txt = next((t.get("text") for t in (w.get("strings") or [])
                            if t.get("text")), None)
                if not (r and txt and w.get("font_resource")):
                    continue
                fnt = fdec(w["font_resource"]) if fdec else None
                if fnt is None:
                    continue
                cell = max(1, getattr(fnt, "cell_height", 1))
                if (r[3] - r[1] + 1) >= 2 * cell:
                    continue                   # a real multi-line paragraph
                x2 = self._text_clip_x2(sid, r)
                if x2 is None:
                    x2 = r[2]
                if not _overflows(fnt, txt, x2 - r[0] + 1):
                    continue
                try:
                    fg = S._text_colors(fw, w)[0]
                except Exception:
                    fg = WHITE
                out.append({"widget": i, "rect": [r[0], r[1], x2, r[3]],
                            "text": txt, "font": fnt, "fg": fg})
        except Exception:
            return []
        out.extend(sp for sp in (self._painted_marquees or [])
                   if sp.get("sid") == sid)
        return out

    def _render_screen(self, sid):
        """`_live_screen` with every scrolling string taken OUT of the picture.

        The live dict keeps the whole string -- that is the panel's data, and
        the audit reads it there.  The composed base image must not contain it,
        because the moving copy is drawn on top by `_build_marquees`; leaving it
        baked in would show two overlapping texts.  It also cannot simply be
        left to compose(), which word-WRAPS an overlong string and then
        vertically centres the block, so a three-line wrap in a one-line box
        renders the MIDDLE line and the start of the message vanishes.

        What goes into the base instead is FRAME ZERO: the head of the string,
        broken at a word, left-justified (style bit 0x40, PegPrompt::Draw
        0x0036E2F4) so it starts hard against the left margin the way the
        marquee does.  The scrolling overlay covers exactly that rect, so in the
        GUI the baked frame is never seen; if the overlay cannot be built the
        render still degrades to a readable first frame rather than a blank.

        NOTE for anyone reading a saved PNG: the animation is canvas-only, so a
        snapshot is one frame of a moving line, not the panel truncating.  That
        is precisely the trap the real framebuffer captures set."""
        s = self._live_screen(sid)
        if s is None or not self._live_on():
            return s
        specs = self._marquee_specs(sid, s)
        if not specs:
            return s
        s = copy.deepcopy(s)
        for sp in specs:
            ix = sp.get("widget")
            if ix is None or not (0 <= ix < len(s["widgets"])):
                # A painter-contributed spec (`_painted_marquees`): a live list
                # ROW, which is not a widget at all and so has nothing to take
                # out of the tree -- the painter draws it clipped itself.
                #
                # This guard is the fix for `render error: list indices must be
                # integers or slices, not NoneType` on StatusScreen 84.  It only
                # bit on the SECOND compose of a live-list screen: the first
                # populates `_painted_marquees`, and the next render then fed
                # `widget=None` straight into `s["widgets"][...]`.  A single
                # headless render per screen never reaches it, which is exactly
                # why the audit missed it and the GUI's clock tick found it.
                continue
            w = s["widgets"][ix]
            r = sp["rect"]
            head = (S._wrap_text(sp["font"], sp["text"], r[2] - r[0] + 1)
                    or [sp["text"]])[0]
            if S._text_width(sp["font"], head) > r[2] - r[0] + 1:
                # one long word: as much of it as fits, rather than nothing
                while head and S._text_width(sp["font"], head) > (
                        r[2] - r[0] + 1):
                    head = head[:-1]
            self._set_text(w, head)
            w["style"] = (w.get("style") or 0) | 0x40
        return s

    # ------------------------------------------------------------- marquee
    def _marquee_strip(self, spec, base, W, H):
        """A PhotoImage of the full string on the panel's own background.

        The background is taken per ROW from the composed base and tiled
        across the strip: these backgrounds are vertical gradients, so one
        value per row reproduces them exactly.

        Getting that value right is the whole of the "white line through the
        text" the user reported on StatusScreen 84.  The old code sampled ONE
        pixel, at `rect.x + 1`, and tiled it across the entire strip.  On a
        painted live-list row that lands squarely on the first glyph of
        "Console: ...", so a white ink pixel became a full-width white bar --
        a strikethrough straight through the scrolling line.

        Two defences, because the base image genuinely does have text baked
        into it (compose() draws frame zero so a saved PNG is readable):

        * `spec["bg"]` -- the painter samples each row BEFORE it draws, so for
          live-list rows the background is exact rather than inferred;
        * otherwise the row's modal colour EXCLUDING the text colour.  A plain
          mode is not enough on its own: across a 200 px column of dense text
          the crossbar rows really are majority-ink, which is why rows 5, 8 and
          11 of the 84 strip came out solid white when this was first tried.
          Ignoring pixels at (or blended towards) `spec["fg"]` leaves only
          background to take the mode of."""
        r = spec["rect"]
        h = r[3] - r[1] + 1
        tw = S._text_width(spec["font"], spec["text"])
        sw = max(1, tw + MARQUEE_GAP_PX)
        buf = bytearray(sw * h * 4)
        x0 = min(W - 1, max(0, r[0]))
        x1 = min(W - 1, max(x0, r[2]))
        bg_rows = spec.get("bg")
        fg = spec.get("fg") or WHITE
        for y in range(h):
            if bg_rows and y < len(bg_rows):
                px = bg_rows[y]
            else:
                yy = min(H - 1, max(0, r[1] + y))
                row = yy * W
                counts = {}
                for xx in range(x0, x1 + 1):
                    o = (row + xx) * 4
                    p = bytes(base[o:o + 4])
                    # skip the glyph ink and its anti-aliased fringe
                    if (abs(p[0] - fg[0]) + abs(p[1] - fg[1])
                            + abs(p[2] - fg[2])) < 150:
                        continue
                    counts[p] = counts.get(p, 0) + 1
                px = (max(counts.items(), key=lambda kv: kv[1])[0] if counts
                      else b"\0\0\0\xff")
            buf[y * sw * 4:(y + 1) * sw * 4] = px * sw
        S._draw_text(buf, sw, h, spec["font"], spec["text"],
                     [0, 0, sw - 1, h - 1], spec["fg"],
                     justify="left", vjustify="center")
        from fwres.types import DecodedImage
        png = S.to_png(DecodedImage(width=sw, height=h, rgba=bytes(buf), meta={}))
        img = tk.PhotoImage(data=base64.b64encode(png).decode("ascii"))
        if self.scale != 1:
            img = img.zoom(self.scale)
        return img, sw

    def _clear_marquees(self):
        for m in getattr(self, "_marquees", ()):
            try:
                m["canvas"].destroy()
            except Exception:
                pass
        self._marquees = []

    def _build_marquees(self, sid):
        """One clipping child canvas per scrolling string, each holding two
        copies of the strip so the wrap is seamless."""
        self._clear_marquees()
        specs = self._marquee_specs(sid)
        if not specs:
            return
        got = getattr(self, "_last_buf", None)
        if not got or got[0] != sid:
            return
        _s, W, H, base = got
        sc = self.scale
        for spec in specs:
            try:
                img, sw = self._marquee_strip(spec, base, W, H)
                r = spec["rect"]
                cw, ch = (r[2] - r[0] + 1) * sc, (r[3] - r[1] + 1) * sc
                sub = tk.Canvas(self.canvas, width=cw, height=ch,
                                highlightthickness=0, borderwidth=0,
                                bg="#000000")
                win = self.canvas.create_window(r[0] * sc, r[1] * sc,
                                                anchor="nw", window=sub,
                                                width=cw, height=ch)
                a = sub.create_image(0, 0, anchor="nw", image=img)
                b = sub.create_image(sw * sc, 0, anchor="nw", image=img)
                self._marquees.append({"canvas": sub, "win": win, "img": img,
                                       "items": (a, b), "sw": sw * sc, "x": 0.0})
            except Exception:
                continue

    def _marquee_tick(self):
        """Advance every scrolling string.  Costs two `coords` calls each and
        does nothing at all when nothing overflows or the tab is hidden."""
        try:
            ms = getattr(self, "_marquees", None)
            if ms and self.canvas.winfo_ismapped():
                step = MARQUEE_PX_PER_S * self.scale * MARQUEE_TICK_MS / 1000.0
                for m in ms:
                    m["x"] -= step
                    if m["x"] <= -m["sw"]:
                        m["x"] += m["sw"]
                    a, b = m["items"]
                    m["canvas"].coords(a, m["x"], 0)
                    m["canvas"].coords(b, m["x"] + m["sw"], 0)
        except Exception:
            pass
        self.after(MARQUEE_TICK_MS, self._marquee_tick)

    def compose_live_png(self, sid):
        """Composed PNG bytes for `sid` with live state applied.  Cached."""
        key = self._render_key(sid)
        if self._render_cache[0] == key and self._render_cache[1] is not None:
            return self._render_cache[1]
        s = self._render_screen(sid)
        if s is None:
            # No screen to draw -- but if a modal is up it covers the panel
            # anyway, so draw that alone rather than nothing.  Showing the
            # buttons that can actually be pressed beats a blank pane.
            dlg = getattr(self, "_dialog", None)
            sc = self._dialog_screen(dlg[0]) if dlg else None
            if not sc:
                return None
            di = S.compose(self.img, sc)
            png = S.to_png(di)
            self._last_buf = (sid, di.width, di.height, bytes(di.rgba))
            self._render_cache = (key, png)
            return png
        di = S.compose(self.img, s)
        buf = bytearray(di.rgba)
        if self._live_on():
            try:
                self._paint_environment(buf, di.width, di.height, sid, self._env_page())
            except Exception:
                pass
            try:
                # rows FIRST: the strip is painted over everything, exactly as
                # the panel's own z-order does it
                self._paint_live_list(buf, di.width, di.height, sid)
            except Exception:
                pass
            try:
                self._paint_entry_fields(buf, di.width, di.height, s)
            except Exception:
                pass
            try:
                self._paint_battery(buf, di.width, di.height, s)
            except Exception:
                pass
            try:
                # the procedural title band (VersionScreen) -- chrome behind the
                # status strip, so before the icons and after the field panel
                self._paint_title_band(buf, di.width, di.height, sid)
            except Exception:
                pass
            try:
                # the run-time label/value text of a fixed-field info panel
                # (RadioModemInfoScreen) -- the frame is design-time, the text
                # is not
                self._paint_fixed_fields(buf, di.width, di.height, sid)
            except Exception:
                pass
            try:
                self._paint_status_icons(buf, di.width, di.height, sid)
            except Exception:
                pass
        # LAST, and outside the live gate: a modal covers everything the screen
        # underneath drew, including the status strip, and the panel shows one
        # whether or not we are in live mode.  `_dialog` is only ever set from a
        # live read, so an offline render still reaches this and does nothing.
        try:
            self._paint_dialog(buf, di.width, di.height)
        except Exception:
            pass
        try:
            from fwres.types import DecodedImage
            out = DecodedImage(width=di.width, height=di.height,
                               rgba=bytes(buf), meta=di.meta)
        except Exception:
            out = (di.width, di.height, bytes(buf), {})
        png = S.to_png(out)
        # keep the composed pixels: `_marquee_strip` samples the panel's own
        # background out of them so the scrolling copy sits on the right gradient
        self._last_buf = (sid, di.width, di.height, bytes(buf))
        self._render_cache = (key, png)
        return png

    def _rerender(self):
        """Redraw only if the live state that feeds the image actually moved."""
        if self.cur_sid is None:
            return
        try:
            if self._render_cache[0] == self._render_key(self.cur_sid):
                return
            self._show_screen(self.cur_sid, force=True)
        except Exception:
            pass

    _finger_only = frozenset()         # the btn_rects `touch` cannot reach

    def _touch(self, wid, scr=None, spot=None):
        """Press button `wid`; `spot` = which of `btn_rects`, for the ones
        that share an id."""
        # No backlight command here: `_backlight_keepalive` keeps the screen
        # awake, and sending one with every press doubled the traffic.
        # Target the dialog's own screen id when a modal is up (set by
        # `_show_screen` off the live dialog detection), else `touch 0` = the
        # base screen.  A caller can pass `scr` explicitly (the button list
        # carries the screen id it was built with).
        same = [i for i, r in enumerate(self.btn_rects) if r[4] == wid]
        rows = not self._dialog and any(
            self.btn_rects[i][5].startswith("row ") for i in same)
        if spot is None and not self._dialog and (rows or (
                len(same) > 1 and self._finger_only & set(same))):
            self._log("not sent: button %d is also a row or slider button "
                      "here -- click the one you mean" % wid)
            return
        if spot is None and same and (len(same) == 1 or self._dialog):
            spot = same[0]
        r = None if spot is None else self.btn_rects[spot]
        at = r and ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2)
        if at and self._finger_down(at[0] / self.scale, at[1] / self.scale, wid):
            self._finger_up()
            return
        if rows or (r and not self._dialog and spot in self._finger_only):
            # `touch` goes by id alone: it could press a row nobody meant,
            # and on `Remove Failed Devices` that starts removing a device.
            # It cannot reach a check box or a slider button at all.
            self._log("not sent: `touch` cannot press the row, slider button "
                      "or check box meant (number %d), and a finger press is "
                      "not possible (yet) -- press it on the panel itself"
                      % wid)
            return
        if self._dialog and wid in PP.POPUP_ENDS:
            self._log("not sent: `touch` on this pop-up button hangs the panel"
                      + ("" if self._pen else
                         ", and this firmware has no finger-press support")
                      + " -- press it on the panel itself")
            return
        if len(same) > 1 and [i for i in same
                              if i not in self._finger_only] != [spot]:
            self._log("not sent: %d buttons on this screen have the number %d, "
                      "and `touch` cannot say which -- click the one you mean, "
                      "or press it on the panel itself" % (len(same), wid))
            return
        if self._deaf_refuses("the press"):
            return
        if scr is None:
            scr = getattr(self, "_touch_screen", 0) or 0
        self._probe_cancel()             # a press goes ahead of our reads
        self._last_touch = time.monotonic()
        self._prog_moving = wid not in PROG_EDIT_KEYS
        self._send("touch %d %d" % (scr, wid))
        self._after_press()

    def _finger_down(self, x, y, wid=None):
        """Put a finger on LCD point x, y.  False when that is not possible."""
        raw = self._pen_raw(x, y)
        if self._deaf_refuses("the press"):
            return True
        if raw is None or self._pen_down:
            return False
        if (self._over_ip and wid is None
                and self.name_by_id.get(self.cur_sid) == "EmergencyScreen"):
            # Holding one of its alarm keys for 2 s raises a REAL alarm, and
            # the bridge can take longer than that to pass on the release.
            self._log("not pressed: over IP a tap here could be held long "
                      "enough to raise a real alarm.  Use the panel itself, or "
                      "a serial connection.")
            return True
        self._probe_cancel()             # a press goes ahead of our reads
        self._last_touch = time.monotonic()
        self._prog_moving = wid not in PROG_EDIT_KEYS
        self._pen_down = True
        self._send(PP.commands(self._pen, *raw)[0])
        return True

    def _finger_up(self):
        if not self._pen_down:
            return                       # the press was refused
        self._pen_down = False
        self._send(PP.commands(self._pen, 0, 0)[1])
        self._after_press()

    def _after_press(self):
        # the press may have edited a run-time string or raised a pop-up; look
        # once it has landed
        ms = (LIVE_TEXT_DELAY_MS if self._is_fast(self.cur_sid)
              else LIVE_PRESS_DELAY_MS)
        if self.name_by_id.get(self.cur_sid) in LF.OWN_PLANS:
            # a list takes many reads: wait until one round is sure to do
            ms = max(ms, int(1000 * LIVE_SETTLE_S) + 50)
        self._probe_later(ms)

    def _arrive(self, sid):
        """The panel is showing `sid`: draw it, then read what is on it."""
        if self.name_by_id.get(self.cur_sid) == "CalibrationScreen" != \
                self.name_by_id.get(sid):
            self._pen_read()                 # it may have been recalibrated
        self._probe_cancel()
        self._dim(sid)
        self._probe_sid = None
        self._dialog = None
        self._prog_last = None
        self._plan_seen.clear()
        self._plan_look.pop(sid, None)
        if self._plan_info.pop(sid, None):   # last visit's rows and page
            self._live_rows.pop(sid, None)
            self._live_offset.pop(sid, None)
        self._live_vis.pop(sid, None)        # keys differ from visit to visit
        self._live_state.pop(sid, None)
        self._object_state = (None, None)
        if (sid in LIVE_VALUES or self._is_device(sid)
                or self._watched(sid) is not None
                or self.name_by_id.get(sid) in LF.OWN_PLANS):
            # never show an old date or code, last visit's scene, or the
            # title of another list
            self._live_text_publish(sid, {})
        self._show_screen(sid, force=True)
        self._probe_later(LIVE_TEXT_DELAY_MS)

    # -------------------------------------------------------------- queue pump
    def _pump(self):
        try:
            while True:
                kind, val = self.rx_q.get_nowait()
                if kind == "screen":
                    # A pushed SetScreen is the authority: it settles the
                    # question for good and outranks any later reply to the
                    # startup read (which may have been answered before this).
                    self._screen_known = True
                    self._deaf_end()
                    if val != self.cur_sid or self._dialog:
                        self._arrive(val)
                elif kind == "dialed":
                    self._dialed(*val)
                elif kind == "lost":
                    if val[0] is self.port:
                        val[0].close()
                        self._link_lost(val[1])
                elif kind == "note":
                    self._log("bridge: " + val)
                elif kind == "rx":
                    self._console_append(val)
                    self._parse_live(val)
        except queue.Empty:
            pass
        self.after(PUMP_MS, self._pump)

    # -------------------------------------------------------------- render
    def _show_unknown(self, note=None):
        """The explicit "we do not know what is on the glass" state.

        Deliberately NOT a render of some plausible screen.  Guessing here is
        not a cosmetic problem: the overlay this module draws is not a picture,
        it is a set of live click targets that send `touch 0 <widget_id>` to a
        real alarm panel, and widget ids mean different things on different
        screens.  Rendering HomeScreen (53) while the panel actually sits on
        SecurityScreen (79) puts 79's `arm` (widget 2) and `quick exit`
        (widget 8) underneath targets drawn and labelled from 53.  So the
        button overlay and the button list are emptied too, and nothing is
        clickable until the screen is confirmed.

        Visually distinct from a confirmed render on purpose -- amber on a dark
        field, no LCD image at all -- so it can never be mistaken for one."""
        self.cur_sid = None
        self.status_screen = None
        self._clear_marquees()
        self.canvas.delete("all")
        self.btn_rects = []
        self.btn_list.delete(0, "end")
        self.photo = None
        self._render_cache = (None, None)
        w, h = self.lcd_w * self.scale, self.lcd_h * self.scale
        self.canvas.create_rectangle(0, 0, w, h, fill="#1a1206", outline="")
        self.canvas.create_rectangle(2, 2, w - 2, h - 2, outline="#ffb020",
                                     dash=(6, 4), width=2)
        self.canvas.create_text(w // 2, h // 2 - 16, fill="#ffb020",
                                font=("Segoe UI", 14, "bold"),
                                text="screen unknown -- waiting for panel")
        self.canvas.create_text(
            w // 2, h // 2 + 16, fill="#c08a30", font=("Segoe UI", 9),
            text=note or "no render, and no buttons, until the panel says "
                         "which screen it is on")
        self.btn_list.insert("end", "(screen unknown -- buttons disabled)")
        if self._link_up():
            self.status.set("connected  |  screen unknown")

    def _link_up(self):
        """True when a panel link is live -- ours, or an attached MCP service's.

        `self.port` is None whenever the MCP service owns the serial port, so
        testing it alone leaves the window reading "disconnected" while the
        panel is plainly responding.  A service sets `external_link` to a
        predicate so the header tells the truth about the link rather than
        about who happens to hold the handle.
        """
        if self.port:
            return True
        ext = getattr(self, "external_link", None)
        try:
            return bool(ext()) if callable(ext) else bool(ext)
        except Exception:
            return False

    def _show_screen(self, sid, force=False):
        s = self.by_id.get(sid)
        if sid == self.cur_sid and not force and self.photo is not None:
            return
        self.cur_sid = sid
        self.status_screen = sid
        title = "screen %s  %s" % (sid, self.name_by_id.get(sid, "?"))
        if self._link_up():
            self.status.set("connected  |  " + title)
        self._clear_marquees()
        self.canvas.delete("all")
        self.btn_rects = []
        self._finger_only = set()
        self.btn_list.delete(0, "end")
        if not s:
            self.canvas.create_text(10, 10, anchor="nw", fill="white",
                                    text="(no render for screen %s)" % sid)
            return
        live = self._live_screen(sid) or s
        try:
            png = self.compose_live_png(sid)
            self.photo = tk.PhotoImage(data=base64.b64encode(png).decode("ascii"))
            if self.scale != 1:
                self.photo = self.photo.zoom(self.scale)
            self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        except Exception as e:
            self.canvas.create_text(10, 10, anchor="nw", fill="red",
                                    text="render error: %s" % e)
        sc = self.scale
        dlg = getattr(self, "_dialog", None)
        if dlg:
            # A MODAL is on the glass (the S2 DSK keypad, a MessageDialog, ...).
            # Its buttons -- NOT the base screen's -- are the live click targets,
            # and a touch has to name the DIALOG's own screen id or it drives the
            # screen underneath (AddRemoveDevicesScreen 6, whose widget ids are a
            # different keypad-less set).  Source the hit map straight from the
            # dialog's widget table via `dialog_buttons()` -- the exact list
            # current_screen and `press` use -- so a click on the rendered keypad
            # lands where `press <that id>` lands.  This is the fix for "the
            # touch areas are screen 6's widgets projected onto the keypad".
            self._touch_screen = self.id_by_name.get(dlg[0], 0)
            for wid, lab, r in self.dialog_buttons():
                if not r or r[2] <= r[0] or r[3] <= r[1]:
                    continue
                x0, y0, x1, y1 = r[0] * sc, r[1] * sc, r[2] * sc, r[3] * sc
                self.canvas.create_rectangle(
                    x0, y0, x1, y1, outline="#00ff88", width=1,
                    tags=("btn", "btn%d" % wid,
                          "spot%d" % len(self.btn_rects)))
                self.canvas.create_text(x0 + 2, y0 + 1, anchor="nw",
                                        fill="#00ff88", font=("Segoe UI", 7),
                                        text=str(wid))
                self.btn_rects.append((x0, y0, x1, y1, wid, lab))
                self.btn_list.insert("end", "touch %d %-4s  %s"
                                     % (self._touch_screen, wid, lab))
            try:
                self._build_marquees(sid)
            except Exception:
                pass
            return

        # No modal: the base screen's own widgets are the click targets, and a
        # touch is `touch 0 <id>` (0 == the screen on the glass).
        self._touch_screen = 0
        # overlay buttons -- only ones compose actually draws (rect + bitmap),
        # then de-dup overlapping rects keeping the topmost (last in the widget
        # list = drawn last = the one you see).  This drops hidden/underneath
        # widgets like the keypad's hex layer sitting under the digits.  Widgets
        # the panel hides are gone from `live`, so they get no hit target either.
        cand = []
        for w in live["widgets"]:
            if w.get("kind") not in ("PegBitmapButton", "PegCheckBox"):
                continue
            wid = w.get("widget_id")
            r = w.get("rect")
            if wid is None or not r or not w.get("bitmaps"):
                continue
            if r[2] <= r[0] or r[3] <= r[1]:          # degenerate
                continue
            if r[2] <= 0 or r[3] <= 0 or r[0] >= self.lcd_w or r[1] >= self.lcd_h:
                continue                               # off-screen
            if w.get("dead"):
                continue                               # greyed out
            cand.append((wid, r, w.get("label")
                         or self._button_name(sid, w, live["widgets"]),
                         bool(w.get("own_handler"))
                         or w["kind"] == "PegCheckBox"))

        kept = []                                      # de-dup, topmost wins
        for c in cand:
            for i, k in enumerate(kept):
                if self._iou(c[1], k[1]) > 0.55:
                    kept[i] = c                        # later widget is on top
                    break
            else:
                kept.append(c)

        for wid, r, lab, own in kept:
            x0, y0, x1, y1 = r[0] * sc, r[1] * sc, r[2] * sc, r[3] * sc
            self.canvas.create_rectangle(
                x0, y0, x1, y1, outline="#00ff88", width=1,
                tags=("btn", "btn%d" % wid, "spot%d" % len(self.btn_rects)))
            self.canvas.create_text(x0 + 2, y0 + 1, anchor="nw", fill="#00ff88",
                                    font=("Segoe UI", 7), text=str(wid))
            if own:
                self._finger_only.add(len(self.btn_rects))
            self.btn_rects.append((x0, y0, x1, y1, wid, lab))
            self.btn_list.insert("end", "touch 0 %-4s  %s" % (wid, lab))

        # scrolling text last, so it sits above the base image; the child
        # canvases cover only the status-bar band, where there are no buttons,
        # so click hit-testing on `btn_rects` is untouched.
        try:
            self._build_marquees(sid)
        except Exception:
            pass

    #: what a button that carries only this picture is for
    ICON_WORDS = {8222: "left", 8223: "right", 8224: "down", 8225: "up",
                  8309: "brighter", 8311: "dimmer", 8377: "delete",
                  8388: "rename"}

    def _button_name(self, sid, w, ws):
        """What the button list calls button `w`."""
        named = BUTTON_LABELS.get(self.name_by_id.get(sid), {})
        if w.get("widget_id") in named and not w.get("row"):
            return named[w["widget_id"]]
        kids = [ws[k] for k in w.get("children") or () if 0 <= k < len(ws)]
        said = [k["strings"][0]["text"] for k in kids if k.get("strings")
                and k["strings"][0].get("text")]
        if w.get("row"):
            return "row %d: %s" % (w["row"], next(
                (t for t in said if not t.isdigit()), "?"))
        if not said:
            x0, y0, x1, y1 = w["rect"]
            for k in kids or [      # a control's parts are not linked up
                    k for k in ws if k.get("rect") and x0 <= k["rect"][0]
                    and k["rect"][2] <= x1 and y0 <= k["rect"][1]
                    and k["rect"][3] <= y1]:
                word = self.ICON_WORDS.get((k.get("bitmaps") or [None])[0])
                if word and k.get("kind") == "PegIcon":
                    return word
        return self._label_for(w["rect"], ws) or ""

    def _font_decoder(self):
        try:
            if getattr(self, "_fdec", None) is None:
                self._fdec = S._default_font_decoder(S.analyze(self.img))
            return self._fdec
        except Exception:
            return None

    def _bitmap_decoder(self):
        try:
            if getattr(self, "_bdec", None) is None:
                self._bdec = S._default_bitmap_decoder(self._fw_analysis())
            return self._bdec
        except Exception:
            return None

    @staticmethod
    def _iou(a, b):
        if not a or not b:
            return 0.0
        ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
        iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
        inter = ix * iy
        if inter <= 0:
            return 0.0
        ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
        return inter / ua if ua > 0 else 0.0

    #: Bitmap-name stems that say nothing about what a button does.  Stripping
    #: these is what turns `button_up_secur` into `secur`.
    _BMP_NOISE = ("button_up_", "button_down_", "button_", "btn_up_",
                  "btn_down_", "btn_", "icon_ui_", "icon_", "ui_",
                  "_up", "_down", "_press", "_pressed", "_sel", "_selected")

    @classmethod
    def _label_from_bitmap(cls, names):
        """Best-effort control name out of a bitmap resource name.

        Icon-only buttons -- volume, brightness, the logo -- carry no text at
        all, so the text search returns nothing and the button list shows a
        bare id.  The artwork is named after the function, so use that.  The
        firmware truncates these names to 15 characters, hence `secur` rather
        than `security`; it is still far more use than a blank.
        """
        for raw in names or ():
            if not raw:
                continue
            s = str(raw).strip().lower()
            for pre in cls._BMP_NOISE:
                if pre.startswith("_"):
                    if s.endswith(pre):
                        s = s[: -len(pre)]
                elif s.startswith(pre):
                    s = s[len(pre):]
            s = s.strip("_ ").replace("_", " ").strip()
            if s and not s.isdigit():
                return s
        return None

    @classmethod
    def _label_for(cls, rect, widgets):
        def ov(a, b):
            if not a or not b:
                return 0
            ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
            iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
            return ix * iy
        best, bo = None, 0
        for w in widgets:
            strs = w.get("strings")
            if not strs:
                continue
            o = ov(rect, w.get("rect"))
            if o > bo:
                bo, best = o, strs[0].get("text")
        if best:
            return best

        # No text anywhere in the button: fall back to the artwork's name,
        # preferring a child icon (names the function -- `icon_ui_securit`)
        # over the button plate (often just a shape or a colour).
        icon_names, plate_names = [], []
        for w in widgets:
            if not ov(rect, w.get("rect")):
                continue
            names = w.get("bitmap_names") or []
            if w.get("kind") == "PegIcon":
                icon_names.extend(names)
            else:
                plate_names.extend(names)
        return cls._label_from_bitmap(icon_names) or \
            cls._label_from_bitmap(plate_names)

    # -------------------------------------------------------------- input
    def _hit(self, x, y):
        i = self._spot(x, y)
        return (None, None) if i is None else self.btn_rects[i][4:]

    def _spot(self, x, y):
        return next((i for i, r in enumerate(self.btn_rects)
                     if r[0] <= x <= r[2] and r[1] <= y <= r[3]), None)

    def _on_click(self, ev):
        # A real finger press on that spot of the glass, held for as long as
        # the mouse button is; `touch` only when that is not available.
        spot = self._spot(ev.x, ev.y)
        wid = None if spot is None else self.btn_rects[spot][4]
        if wid is not None:
            self._flash(spot)
        if self._finger_down(ev.x / self.scale, ev.y / self.scale, wid):
            return
        if wid is not None and not self._pen_down:
            self._touch(wid, spot=spot)

    def _panel_key(self, name, pressed):
        """Press or let go of the panel's own home / emergency key."""
        if not self._panel_keys or (self._key_down != name if not pressed
                                    else self._key_down or self._pen_down):
            return
        if not self.port:
            self._log("not connected -- the %s key was not sent" % name)
            return
        if pressed and self._deaf_refuses("the %s key" % name):
            return
        self._probe_cancel()             # a press goes ahead of our reads
        self._last_touch = time.monotonic()
        self._key_down = name if pressed else None
        self._send(PP.key_command(self._panel_keys[name], pressed))
        if not pressed:
            self._after_press()

    def _on_release(self, ev):
        if self._pen_down:
            self._finger_up()

    def _on_motion(self, ev):
        wid, _ = self._hit(ev.x, ev.y)
        self.canvas.configure(cursor="hand2" if wid is not None else "")

    def _flash(self, spot):
        tag = "spot%d" % spot
        try:
            self.canvas.itemconfigure(tag, outline="#ffff00", width=3)
            self.after(180, lambda: self.canvas.itemconfigure(tag, outline="#00ff88", width=1))
        except Exception:
            pass

    def _on_list_press(self, ev):
        sel = self.btn_list.curselection()
        if not sel:
            return
        line = self.btn_list.get(sel[0])
        m = re.search(r"touch (\d+) (\d+)", line)
        if m:
            scr, wid = int(m.group(1)), int(m.group(2))
            if sel[0] < len(self.btn_rects):   # one line per button
                self._flash(sel[0]); self._touch(wid, scr, sel[0])

    def _on_jump(self, ev):
        m = re.match(r"(\d+)", self.jump_var.get())
        if m:
            self._show_screen(int(m.group(1)), force=True)   # preview only


def build(nb, app=None, firmware=None):
    """Embed as a notebook tab: screenctl.build(notebook, app)."""
    frame = ScreenController(nb, app=app, firmware=firmware)
    try:
        nb.add(frame, text="Controller")
    except Exception:
        pass
    return frame


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    fw = argv[0] if argv else DEFAULT_FW
    port = argv[1] if len(argv) > 1 else None
    root = tk.Tk()
    root.title("GC2 Screen Controller")
    ctl = ScreenController(root, firmware=fw)
    ctl.pack(fill="both", expand=True)
    if port:
        ctl.port_var.set(port)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
