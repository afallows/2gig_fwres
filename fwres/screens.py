"""fwres/screens.py -- UI screen enumeration and static layout recovery (2GIG GC2 / GC2e).

Pure standard library.  Every offset below is a flash offset into the .bin unless it
is written as "RAM".  Nothing in this module is hardcoded per image: every address,
bias and vtable slot number is located by pattern at analysis time and re-derived
for each firmware, and the self-test prints them so a mismatch is visible.

================================================================================
COVERAGE  (run `python fwres/screens.py` to reproduce every number below)
================================================================================
                                  GC2 1.19.4   GC2e 1.24   GC2 1.19.3.1
  classes recovered from RTTI            354         366            354
  PegWindow-derived window classes       197         207            197
  navigable screen ids resolved      122/122     131/131        122/122
  widgets on navigable screens          2284        2494           2284
    with a known argument layout        2267        2481           2267   (99%)
    with a screen-coordinate rect       2172        2390           2172   (96%)
  widgets nested under another widget     980        1049            980
  static string references / unresolved 823/0       898/0          823/0
  navigable screens with a background   118/122     127/131      118/122
  navigable screens that select a font  117/122     126/131      117/122
  mean / median per-screen confidence  0.97/1.00  0.97/1.00     0.97/1.00
  navigable screens >= 0.80 confidence  119/122     128/131      119/122
  navigable screens with no widget at all    3           3              3

The three screens with nothing on them are BlackTestScreen, ColorTestScreen and
WhiteTestScreen; their constructors really do nothing but set their own rect to
(0,0,479,271) and return (GC2 0x3EEAFC), because they are LCD test patterns that
the Draw() override fills with a flat colour.  That is a correct result, not a
failure.  1.19.3.1 reproduces 1.19.4 exactly, which is the regression check.

The ~1570 (GC2) / ~1394 (GC2e) "unresolved calls" are BLs from a window
constructor to something that is not a class constructor.  Sampling the top
targets by frequency: 0x3A84E4 is a deleting destructor, 0x3ADA50 a one-line
setter (``str r1,[r0,#0x10]``), 0x3AD598 a lazy-singleton guard, 0x3A8858 and
0x3A83D4 std::string plumbing.  They are counted, not invented as widgets.

================================================================================
WHAT IS PROVEN
================================================================================

1.  The UI is C++ built with the old GNU C++ 2.x ABI on top of **PEG** (Portable
    Embedded Graphics, Swell Software).  The RTTI table yields the literal PEG
    class set -- ``PegThing``, ``PegWindow``, ``PegTextThing``, ``PegTextBox``,
    ``PegIcon``, ``PegBitmapButton``, ``PegPresentationManager``, ``PegMenu``,
    ``Peg2DPolygon`` -- and the vtable entry is the g++ 2.x
    ``{short delta; short index; void *pfn;}`` 8-byte record (delta/index always 0).

2.  UI_EXTENSION (resource 0x0013) is the UI task's **.data image**.  The UI
    container header's first .data descriptor is ``dst=0161B000-0163A7FC
    src=00467070-0048686C`` (GC2 1.19.4), so ``ram = flash + (0x161B000-0x467070)``.
    Code is XIP from the UI record's own flash range.

3.  Class descriptor (type_info), 16 bytes, one shared vptr for all of them::

        +0x00 u32  vptr of the shared type_info class (GC2 0x163A0F8, GC2e 0x1667BE0)
        +0x04 u32  -> NUL-terminated ASCII class name in UI rodata
        +0x08 u32  -> a unique single byte in .bss, one per class      [unk_08]
        +0x0C u32  -> base_info array {u32 base_type_info_ram, u32 0x00160000}
                      exactly one entry in every image (single inheritance)
                                                                  [unk_base_flags]
    Vtable: ``{u32 0, u32 &type_info}`` then N x ``{u32 0, u32 pfn}``; the object's
    vptr points at the first word, so ``ldr ip,[vptr,#K]`` selects slot (K-0xC)/8.

4.  Object layout (PegThing), all confirmed from code that reads/writes them::

        +0x04 s16 x1  +0x06 s16 y1  +0x08 s16 x2  +0x0A s16 y2   (PegRect mReal)
        +0x1C u32[4]  colour indices  (PegTextBox ctor writes 0x19,0x18,0x15,0x16)
        +0x30 u32 next sibling   +0x34 u32 parent   +0x38 u32 prev  (PegThing::Add)
        +0x40 u32 style word     +0x44 u32 status word (RemoveStatus clears bits)
        +0x50 u32 vptr
        +0x54 PegFont*           +0x5C u32 font index      (PegTextThing::SetFont)
        +0x8C u32 background bitmap id  +0x97 u8 flag (SetBackgroundTexture)
      PegBitmapButton adds +0x130/0x134/0x138/0x13C bitmap ids, sizeof 0x140.

5.  **Panel geometry 480 x 272, 16 bpp, framebuffer RAM 0x17B7000**, derived from
    the LCD task (resource 6) rather than assumed -- see ``screen_geometry()``.
    Origin top-left, +x right, +y down, PegRect inclusive of both corners, so the
    full screen is (0,0,479,271), exactly what every screen ctor writes to mReal.

6.  **Layout is code-driven.**  There is no widget table.  Every screen ctor emits
    ``strh x1,[sp,#K] / strh y1,[sp,#K+2] / strh x2,[sp,#K+4] / strh y2,[sp,#K+6]``
    then ``add r1,sp,#K`` and ``bl <widget ctor>``, with arguments 4..N in a
    ``stm sp,{...}``.  Recovering that call sequence *is* recovering the layout.

7.  **Virtual calls are decoded, not skipped.**  ``ldr rX,[obj,#0x50] ;
    ldr ip,[rX,#K] ; mov lr,pc ; bx ip`` is resolved to (object, slot).  The slot
    numbers are found per image, never hardcoded:

      * **Add**  -- PegThing slot 1.  Found empirically as the slot most often
        invoked with two tracked objects in r0/r1; cross-checked against
        PegThing's own vtable.  This gives the **widget parent/child tree**.
      * **SetFont(index)** -- PegTextThing slot 29.  Found by locating the one
        function in the image that does ``str rI,[this,#0x5C] ; str rF,[this,#0x54]``
        (store font index, store PegFont*) and looking that function up in
        PegTextThing's vtable.  29 in all three images.
      * **SetBackgroundTexture(bitmapId, u8)** -- PegWindow slot 44.  Found by
        matching the body ``strb r2,[r0,#0x97] ; str r1,[r0,#0x8C] ; add r1,r0,#4 ;
        bl Invalidate``.  g++ 2.x emitted ~200 identical out-of-line copies of this
        inline member, one per translation unit, so the *slot* is what identifies
        it.  44 in all three images.
      * **RemoveStatus(mask)** -- PegThing slot 20 (``mStatus &= ~mask`` at +0x44).
      * **Draw** -- slot 9, and **DrawFrame(BOOL bFill)** -- PegWindow slot 35.
        DrawFrame is found by its frame-flag switch (``ldr rX,[this,#0x40] ;
        and rY,rX,#0x1F ; subs #2 ; ... cmp #0xE``), Draw by being the member that
        tests ``mStyle & 0x40000000`` and then calls the DrawFrame slot.  See
        _paint_containers for what those two actually paint.

8.  **Bitmap id -> resource id is piecewise and is read out of the loader**, not
    fitted.  The UI resource loader splits ``resource_id`` into class = bits 12-15
    and index = bits 0-11 and, for class 2 (bitmaps), does (GC2 0x36C78C)::

        ldrh r0,[sp,#0x2e]      ; index = resource_id & 0xFFF
        cmp  r0,#0x19
        bhs  .+8
        mov  r0,#1              ; bias 1 for index  < 0x19
        b    .+4
        mov  r0,#7              ; bias 7 for index >= 0x19
        ldrh r1,[sp,#0x2e]
        add  r0,r0,r1           ; uiBitmapId = bias + index
        bl   register_bitmap

    so ``uiId <= 0x19  ->  rid = 0x2000 + uiId - 1`` and
    ``uiId >  0x19  ->  rid = 0x2000 + uiId - 7``; uiId 0 means "no bitmap" and
    uiId 0x1A..0x1F are holes.  The first pass of this module fitted a single bias
    of 7 and scored 97.8%; the missing 2.2% are exactly the low ids.  The scan
    finds the same idiom at GC2 0x36C790, GC2e 0x31EA08, 1.19.3.1 0x36C790.

9.  **Font id -> resource id is read out of the same loader**: the class-3 branch
    ends ``add r0,ip,#0x20 ; bl register_font`` with ip = resource_id & 0xFFF, so
    ``rid = 0x3000 + (uiFontId - 0x20)``.  The four indices the UI actually uses,
    0x21/0x22/0x23/0x24, are helvetica_12_bold / 14_bold / 10_bold / 24_bold.
    The runtime array is a {ptr,count} descriptor pair in UI .bss (GC2 ptr
    0x163BD00, count 0x163BD14) filled by ``register_font`` at 0x36C024.
    **This answers the "PER-SCREEN FONT" item the first pass left unanswered.**

10. **String id bias is read out of the loader too.**  The class-4 / index-0
    (String_Table) branch builds a range node and registers it (GC2 0x36D208)::

        mov r2,#0x64            ; lo = 100
        mov r3,#0x700 ; add r3,r3,#0x79   ; hi = 1913
        mov r4,#1                          ; language count
        stm r0,{r2,r3,r4,r5,r7}            ; {lo, hi, n_lang, tables, next}
        bl  register_string_range

    and the resolver (GC2 0x36D698) walks that list: ``if lo<=id<=hi:
    return tables[lang][id-lo]``.  The module finds the pair (lo, hi) by requiring
    ``hi-lo+1 == len(String_Table)``, which is self-validating; it lands on
    (100, 1913) for GC2/1.19.3.1 and (100, 2055) for GC2e, uniquely, and the
    numbers agree with the inflated table.  Only String_Table registers a range,
    so ids outside it resolve to NULL at run time as well -- Vocabulary_Table,
    Phrase_Table and Dealer feed the speech path, not PegTextThing.

11. **Colour table decoded.**  Resource 0x5000 "Color_Table" is an array of
    ``{u32 rgb565, u32 colour_index}`` terminated by index 0; the class-5 loader
    branch (GC2 0x36D5B8) reads it as ``ldrh r1,[r4],#8`` (colour) with the index
    at ``[r4+4]``.  GC2 carries 91 entries, indices 0x10..0x6A.  PegTextBox's ctor
    writes colour indices {0x19, 0x18, 0x15, 0x16} into the object's four-entry
    colour array at +0x1C, i.e. background 0x19 = 0x2945 = rgb(41,40,41) and text
    0x15/0x16 = 0xFFFF = white -- which is what the panel actually looks like.

12. **Screen dispatch table**: ``cmp r0,#N / add rX,pc,#imm / ldrh rX,[table+id*2] /
    add pc,pc,rX,lsl#2``.  GC2 table 0x3AE880, 123 slots, ids 1..122; GC2e table
    0x3701A0, 132 slots, ids 1..131.  The module scores every such jump table by
    how many case bodies tail-call a PegWindow-derived ctor; the screen dispatcher
    wins by a huge margin.

================================================================================
WHAT IS STILL NOT KNOWN  (do not mistake these for solved)
================================================================================
 a. **Style words** are still reported raw (0x80000080, 0xC0000080, 0x40000401,
    0x50000401, 0xC0400001 ...).  New evidence only: PegWindow's ctor OR-masks
    0x10000180 into the style before storing it at object +0x40 when the object is
    a PegTextBox.  No individual flag was named.                        [unk_style]
 b. **PegTextBox argument 3** (r3, usually 0) is stored as a u16 at +0x48.  [unk_a3]
 c. **PegTextBox argument 5** (0x32, 0x50, always < 200) is stored at +0xCC with
    {0, -1} written to +0xD0/+0xD4.  The "colour index" guess is NOT confirmed:
    the object's real colour array is at +0x1C and is filled with constants.
                                                                          [unk_a5]
 d. **type_info +0x08** -- a pointer to a unique single byte in .bss per class,
    consecutive in class order.  Purpose unknown.                         [unk_08]
 e. **base_info second word 0x00160000** -- invariant for all 354/366 classes; the
    field split was not determined.                              [unk_base_flags]
 f. Text that the panel supplies at run time (zone names, times, statuses) is not
    here; only statically-supplied string ids are.
 g. ``compose()`` is a reconstruction, not a screenshot.  Draw order is
    construction order and alpha is honoured, but no widget's ``Draw()`` override
    runs, so custom-drawn content (charts, slider thumbs) is missing, and
    *state-dependent labels are all drawn at once* -- SecurityMenuScreen shows
    "arm" and "disarm" superimposed on the same button because the constructor
    creates both and the panel picks one at run time.  The two PEG window Draws
    that every container inherits *are* reproduced (see _paint_containers), but
    PegWindow::DrawFrame's multi-line 3D bevel (mStyle & 0x1C) is not; a
    container that asks for one says so in ``meta["containers"]``.
 h. Text justification is now decoded for the two kinds that carry 817 of the 903
    strings.  PegPrompt::Draw at 0x0036E2F4 tests the style word directly: 0x40
    left (at client.x1 + inset), else 0x20 right (client.x2 - width - 1), else
    horizontally centred; and at 0x0036E2BC it centres the line vertically in the
    client rect.  PegTextBox's virtual-origin helper at 0x00362188 uses 0x20 for
    right and 0x80 for centre, and its constructor at 0x00361CAC unconditionally
    ORs 0x80 in, so a PegTextBox is always centred.  Every *other* widget kind is
    still drawn left-aligned and vertically centred, and each such string says so
    in ``compose()``'s ``meta["text"][i]["justify_source"]``.       [unk_style]
 i. 31 of 2945 widgets (GC2) still have no argument layout at all: chart and
    slider controls (ChartBarsControl, SliderControl, ThinSliderControl,
    EnvironmentControl, ...) whose constructors take neither a PegRect nor an
    argument that reaches a known role.  They are listed with their class name
    and construction address and nothing more.
 j. The parent/child tree is only as good as the object tracking: an ``Add``
    whose child object came back from a call the propagator could not attribute
    is dropped rather than guessed, so a widget with ``parent == -1`` means
    "child of the screen, or unknown", not "definitely a direct child".

================================================================================
HOW EACH FAILURE THE FIRST PASS REPORTED WAS FIXED
================================================================================
 * "11 navigable screens end with zero placed widgets" -> 3, all genuine.
   - DoorLockActionScreen / SwitchActionScreen / ThermostatActionScreen have
     frames larger than the 12-bit store immediate, so gcc compiles their rect
     writes as ``mov r0,#0x45C ; strh r9,[r0, sp]`` -- a *register-offset* store
     with the frame pointer as the offset register.  The first pass modelled only
     ``[sp,#imm]``.  They now recover 44/26/23 widgets.
   - ZWaveRemoveLockCodeConfirmationScreen is not loop-driven either: it is a
     dialog whose constructor takes (x, y) in r1/r2 and lays everything out
     relative to them.  The propagator now carries unknown arguments as linear
     symbols ``a1 + k`` and solves a1/a2 from the window's own rectangle, which is
     accepted only if it comes out exactly 480x272 (_solve_origin).
   - PhoneTestScreen / GSMTestScreen / EBTestScreen / ImageSensorAuthorization-
     Screen construct nothing themselves: their base class ADCDialog builds the
     whole dialog on the same object.  Base-class widgets are now inherited.
 * "most *Control classes return widgets with no rects" -- a child window's
   constructor is now re-run with its PegRect argument bound to the rectangle the
   parent actually passed (_expand_child), and classes that hardcode their own
   rectangle (TitleControl = (0,0,479,44)) use that.
 * "588 calls hit functions that are not class constructors" -- the virtual-call
   forms are now decoded (Add / SetFont / SetBackgroundTexture / RemoveStatus),
   direct calls to the string resolver are decoded, and the remainder are
   classified rather than merely counted.  The first pass also walked past the end
   of every constructor (it used the next BL target as the end); the end is now
   the next function prologue, which removed four invented widgets from
   ZWaveToolboxScreen alone.
 * "~25 of 1129 bitmap samples do not match their rect at any bias" -- the bias is
   no longer fitted at all; it is read out of the loader and is piecewise.  The
   residual 2.3% are genuinely stretched textures (a widget drawn larger or
   smaller than its bitmap), which the single-bias fit cannot separate either.

Public API (unchanged from the first pass; new keys were added to the dicts)
===========================================================================
    analyze(x)                   -> Firmware
    screen_by_id(x, screen_id)   -> ScreenInfo | None
    list_classes(x)              -> list[ClassInfo]
    list_screens(x)              -> list[ScreenInfo]
    describe(screen)             -> dict
    referenced_bitmaps(screen)   -> list[int]
    referenced_strings(screen)   -> list[(id, text)]
    referenced_fonts(screen)     -> list[int]          (new)
    widget_tree(screen)          -> list[dict]         (new)
    screen_geometry(x)           -> dict
    compose(x, screen)           -> DecodedImage
    to_png(image)                -> bytes
    dump_json(x, path)           -> path
    bitmap_resource_id(fw, id) / font_resource_id(fw, id) / string_text(fw, id)

New keys on each ScreenInfo: background_bitmap, background_name, fonts,
self_rect_expr, origin_solved, inherited_from, n_base_calls.
New keys on each Widget: rect_expr, rect_source, font_id, font_resource, parent,
children, depth, typed, sig_source.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# sys.path guard.  `fwres/types.py` is mandated by the brief and shadows the
# stdlib `types` module whenever fwres/ lands on sys.path[0] (i.e. whenever this
# file is run as `python fwres/screens.py`).  Rewrite sys.path[0] first.
# ---------------------------------------------------------------------------
import sys as _sys

_here = __file__.replace("\\", "/").rsplit("/", 1)[0]
if _sys.path and _sys.path[0].replace("\\", "/").rstrip("/") == _here:
    _sys.path[0] = _here.rsplit("/", 1)[0] or "."
    _sys.modules.pop("types", None)

import bisect      # noqa: E402
import copy        # noqa: E402
import json        # noqa: E402
import os          # noqa: E402
import struct      # noqa: E402
import sys         # noqa: E402
import zlib        # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from s2build.container import Image, MAGIC, IMAGE_SIZE  # noqa: E402

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

RID_UI = 0x000E
RID_UI_EXTENSION = 0x0013
RID_LCD = 0x0006
RID_STRING_TABLE = 0x4000
RID_COLOR_TABLE = 0x5000

BITMAP_RID_BASE = 0x2000
FONT_RID_BASE = 0x3000

#: Fallback bitmap id map, used only if the loader scan fails (see docstring 8).
BITMAP_ID_BIAS = 7
BITMAP_ID_SPLIT = 0x19
BITMAP_ID_BIAS_LOW = 1
#: Fallback font id bias (see docstring 9).
FONT_ID_BIAS = 0x20
#: Fallback String_Table id bias (see docstring 10).
STRING_ID_BIAS = 100

VPTR_OBJECT_OFFSET = 0x50      # PegThing stores its vptr here
VTABLE_HEADER = 8              # {u32 0, u32 &type_info} before virtual slot 0

#: Hard caps so a corrupt image can never make analysis hang or explode.
MAX_FN_BYTES = 0x4000          # longest constructor we will walk
MAX_CALLS_PER_FN = 512
MAX_WIDGETS_PER_SCREEN = 1024
MAX_EXPAND_DEPTH = 1           # inline expansion of child *Control constructors
MAX_SUBOBJECTS = 256           # synthetic objects reached through a child's members
MAX_DIM = 4096                 # absurd-dimension guard for compose()

# Seed widget constructor signatures.  Index 0 is r0 (== `this`), so the roles
# below start at argument 1.  Read out of each callee; every other class's
# signature is *inferred* from these by _infer_signatures().
WIDGET_SIGS_SEED = {
    "PegBitmapButton": ("rect", "bitmap", "bitmap", "bitmap", "id", "style"),
    "PegIcon":         ("rect", "bitmap", "id", "style"),
    "PegTextBox":      ("rect", "string", "unk_a3", "style", "unk_a5"),
    "PegPrompt":       ("rect", "string", "id", "style"),
    "PegCheckBox":     ("rect", "string", "id", "style"),
    # PegWindow(this, PegRect *r1, WORD style r2) -- read off the rect-taking
    # constructor at 0x0035BF44, which stashes r2 and later tests it with
    # `tst r5,#0x10` / `tst r5,#0x40000000` before folding it into mStatus.
    "PegWindow":       ("rect", "style"),
}
#: PegCheckBox::SetBitmap in its vtable (GC2E 0x328E88 fills member +0x130 + 4n).
CHECKBOX_SETBITMAP_SLOT = 40

#: Kept as a module-level name because the first pass exported it.
WIDGET_SIGS = dict(WIDGET_SIGS_SEED)

#: Classes whose constructors are plumbing, not widgets.
_BASE_CLASSES = {"PegThing", "PegTextThing", "PegWindow", "PegButton"}


def u16(d, o):
    return struct.unpack_from("<H", d, o)[0]


def u32(d, o):
    return struct.unpack_from("<I", d, o)[0]


def s16(v):
    return v - 0x10000 if v >= 0x8000 else v


def _rot(imm12):
    v = imm12 & 0xFF
    r = ((imm12 >> 8) & 0xF) * 2
    return ((v >> r) | (v << (32 - r))) & 0xFFFFFFFF if r else v


def _cstr(d, o, limit=96):
    if not (0 < o < len(d)):
        return None
    e = d.find(b"\0", o, o + limit)
    if e < 0:
        return None
    s = d[o:e]
    if len(s) < 2 or not all(32 <= c < 127 for c in s):
        return None
    return s.decode("latin1")


# ---------------------------------------------------------------------------
# data model
# ---------------------------------------------------------------------------


class _Rec(dict):
    """A dict that also answers to attribute access.

    ``list_screens()`` must return objects with attribute access *and* be directly
    JSON-serialisable for the Tk GUI.  Being both satisfies both with no adapter.
    """

    __slots__ = ()

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k) from None

    def __setattr__(self, k, v):
        self[k] = v

    def __repr__(self):
        return "%s(%s)" % (type(self).__name__,
                           ", ".join("%s=%r" % kv for kv in self.items()))


class ClassInfo(_Rec):
    """name, type_info, vtable, vtable_flash, n_slots, base_name, base_type_info,
    slots, ctors, unk_08, chain."""


class Widget(_Rec):
    """index, kind, ctor, at, rect, rect_sane, rect_expr, size, args, roles,
    bitmaps, bitmap_names, strings, widget_id, style, font_id, font_resource,
    parent, children, depth, confidence, note."""


class ScreenInfo(_Rec):
    """name, screen_id, ctor, type_info, vtable, base_chain, self_rect, sizeof,
    widgets, bitmaps, strings, background_bitmap, fonts, colors, confidence,
    n_ctor_calls, n_unresolved_calls, layout_source."""


class Firmware(_Rec):
    """img, data, code_lo/hi, data_lo/hi, ram_base, ram_delta, classes,
    class_by_ti, class_list, fn2class, fn_starts, screen_table, screen_ctors,
    strings, string_bias, string_hi, colors, bitmap_dims, bitmap_id_bias,
    bitmap_id_split, bitmap_id_bias_low, bitmap_bias_fit, font_id_bias,
    slot_add, slot_setfont, slot_texture, string_resolver, sigs, geometry,
    screens, notes."""


# ---------------------------------------------------------------------------
# symbolic values used by the propagator
#
#   int                     a known constant
#   ("sp", off)             a stack address
#   ("obj", n)              object #n (0 == `this`)
#   ("vptr", n)             the vptr loaded out of object #n
#   ("vslot", n, k)         object #n's virtual slot k, ready to be called
#   ("lin", sym, k)         the unknown quantity `sym` plus the constant k
#   ("ret", addr)           the return value of the call at `addr`
#   None                    unknown
# ---------------------------------------------------------------------------


def _is_lin(v):
    return isinstance(v, tuple) and v and v[0] == "lin"


def _lin_add(v, k):
    """`v + k` where v may be an int or a linear symbol."""
    if isinstance(v, int):
        return (v + k) & 0xFFFFFFFF
    if _is_lin(v):
        return ("lin", v[1], v[2] + k)
    return None


def _subst(v, binds):
    """Resolve a linear value against a {symbol: int} map."""
    if isinstance(v, int):
        return v
    if _is_lin(v) and v[1] in binds:
        return (binds[v[1]] + v[2]) & 0xFFFFFFFF
    return None


def _expr(v):
    if isinstance(v, int):
        return v if v < 0x8000 else v - 0x10000
    if _is_lin(v):
        return "%s%+d" % (v[1], v[2]) if v[2] else v[1]
    return None


class _Trace(_Rec):
    """calls, vcalls, self_rect, self_rect_expr, alloc, end, fields, subobj."""


class _Prop:
    """Straight-line constant/linear propagation over one function.

    Deliberately linear (no CFG).  Screen constructors are straight-line widget
    emission; the few that are not are handled by the `binds` mechanism, which
    turns the constructor's own unknown arguments into symbols and then solves
    them from the object's own rectangle (see _solve_origin).  Anything not
    provably constant stays symbolic or becomes None; it is never guessed.
    """

    def __init__(self, data, code_lo, code_hi):
        self.d = data
        self.lo = code_lo
        self.hi = code_hi
        #: optional ``ctor_address -> {member_offset: child_object_index}``.
        #: Lets a caller reach *through* a freshly built control into the widgets
        #: that control parked in its own members, which is how PEG screens set
        #: their title text (``ldr r5,[title,#0x9c] ; ... ; r5->SetText(s)``).
        self.child_fields = None

    # -- helpers -----------------------------------------------------------
    def _pc_literal(self, a, w):
        if (w & 0x0F7F0000) not in (0x051F0000, 0x059F0000):
            return None
        up = (w >> 23) & 1
        imm = w & 0xFFF
        return a + 8 + (imm if up else -imm)

    def frame_size(self, start):
        """Bytes between the entry sp and the sp the body uses.

        ``mov ip,sp ; push {..} ; sub fp,ip,#4 [; sub sp,sp,#N]``.  Incoming stack
        arguments therefore live at stack key >= frame_size.
        """
        d = self.d
        if start + 16 > len(d):
            return None
        if u32(d, start) != 0xE1A0C00D:
            return None
        w = u32(d, start + 4)
        if (w & 0x0FFF0000) != 0x092D0000:
            return None
        n = bin(w & 0xFFFF).count("1")
        size = 4 * n
        for k in (2, 3, 4):
            x = u32(d, start + 4 * k)
            if (x & 0x0FEFF000) == 0x024DD000:      # sub sp,sp,#imm
                size += _rot(x & 0xFFF)
                break
        return size

    def function_end(self, start, hard_limit):
        """First byte past the function: the next standard prologue, else the
        caller's hard limit.  The first pass used the next BL target, which
        overran ZWaveToolboxScreen by 0x3E4 bytes and invented four widgets."""
        d = self.d
        hi = min(hard_limit, start + MAX_FN_BYTES, self.hi)
        a = start + 8
        while a + 8 <= hi:
            if u32(d, a) == 0xE1A0C00D and (u32(d, a + 4) & 0x0FFF0000) == 0x092D0000:
                return a
            a += 4
        return hi

    # -- the interpreter ---------------------------------------------------
    def run(self, start, end, binds=None, symbolic_args=True):
        d = self.d
        binds = binds or {}
        frame = self.frame_size(start)
        R = [None] * 16
        R[13] = ("sp", 0)
        R[0] = ("obj", 0)
        if symbolic_args:
            for i in (1, 2, 3):
                sym = "a%d" % i
                R[i] = binds[sym] if isinstance(binds.get(sym), int) else ("lin", sym, 0)
        stk, age = {}, {}
        # Object-field memory: (object index, byte offset) -> value.  g++ 2.x
        # parks every freshly constructed child in a member of `this`
        # (``str r0,[r4,#0xa0]``) and then *reloads* it for the follow-up
        # SetFont/SetColor/Add calls.  Without modelling that store/load pair the
        # trace loses those calls entirely -- which is exactly why SecurityScreen's
        # "arm"/"menu" text boxes came back with neither a font nor a parent.
        mem = {}
        #: synthetic object index -> (owning object index, that owner's own
        #: object index for the child), filled in from ``child_fields``.
        subobj = {}
        calls, vcalls = [], []
        self_rect = {}
        alloc = None
        nobj = 0
        last_call = start
        # Literal pools the code jumps over: constants, not instructions.
        pool = {self._pc_literal(q, u32(d, q)) for q in range(start, end - 3, 4)}
        a = start
        while a + 4 <= end and len(calls) + len(vcalls) < MAX_CALLS_PER_FN:
            if a in pool:
                a += 4
                continue
            w = u32(d, a)
            if a in pool:
                a += 4
                continue
            cond = w >> 28
            rn, rd = (w >> 16) & 0xF, (w >> 12) & 0xF
            uncond = cond == 0xE

            # ---- BL ------------------------------------------------------
            if (w & 0x0F000000) == 0x0B000000 and uncond:
                off = w & 0xFFFFFF
                if off & 0x800000:
                    off -= 0x1000000
                tgt = a + 8 + off * 4
                rect, rect_age = self._rect(R[1], stk, age)
                args = [R[0], R[1], R[2], R[3]] + self._stack_args(stk, frame)
                is_alloc = (alloc is None and isinstance(R[0], int)
                            and 0x20 <= R[0] <= 0x8000 and not calls)
                calls.append(dict(at=a, target=tgt, args=args, rect=rect,
                                  is_self=(R[0] == ("obj", 0)),
                                  rect_fresh=(rect_age is not None and rect_age >= last_call)))
                if is_alloc:
                    # `mov r0,#sizeof ; bl operator new ; movs r4,r0` prologue
                    alloc = R[0]
                    R[0] = ("obj", 0)
                    calls.pop()
                else:
                    nobj += 1
                    R[0] = ("obj", nobj)
                    calls[-1]["obj"] = nobj
                    fields = None
                    if self.child_fields is not None and len(subobj) < MAX_SUBOBJECTS:
                        try:
                            fields = self.child_fields(tgt)
                        except Exception:
                            fields = None
                    for off, key in sorted((fields or {}).items()):
                        nobj += 1
                        mem[(R[0][1], off)] = ("obj", nobj)
                        subobj[nobj] = (R[0][1], key)
                R[1] = R[2] = R[3] = R[12] = None
                R[14] = a + 4
                if tgt >= self.lo:           # a plain C query leaves a rect being
                    last_call = a            # built on the stack as it was
                a += 4
                continue

            # ---- indirect virtual call: `mov lr,pc ; bx rM` ---------------
            if w == 0xE1A0E00F and a + 4 < end:
                x = u32(d, a + 4)
                if (x & 0x0FFFFFF0) == 0x012FFF10:
                    rm = x & 0xF
                    v = R[rm]
                    if isinstance(v, tuple) and v and v[0] == "vslot":
                        vcalls.append(dict(at=a + 4, obj=v[1], slot=v[2],
                                           args=[R[0], R[1], R[2], R[3]]))
                    R[0] = ("ret", a)
                    R[1] = R[2] = R[3] = R[12] = None
                    R[14] = a + 8
                    last_call = a + 4
                    a += 8
                    continue

            if not uncond:
                if (w & 0x0C000000) in (0x00000000, 0x04000000) and rd not in (13, 15):
                    R[rd] = None
                a += 4
                continue

            handled = False
            if (w & 0x0FE00000) == 0x03A00000:                  # MOV rd,#imm
                R[rd] = _rot(w & 0xFFF); handled = True
            elif (w & 0x0FE00000) == 0x03E00000:                # MVN rd,#imm
                R[rd] = (~_rot(w & 0xFFF)) & 0xFFFFFFFF; handled = True
            elif (w & 0x0FE00000) == 0x02800000:                # ADD rd,rn,#imm
                if rd == 13:
                    a += 4; continue
                imm = _rot(w & 0xFFF)
                base = a + 8 if rn == 15 else R[rn]
                if isinstance(base, tuple) and base and base[0] == "sp":
                    R[rd] = ("sp", base[1] + imm)
                else:
                    R[rd] = _lin_add(base, imm)
                handled = True
            elif (w & 0x0FE00000) == 0x02400000:                # SUB rd,rn,#imm
                if rd != 13:
                    base = a + 8 if rn == 15 else R[rn]
                    R[rd] = _lin_add(base, -_rot(w & 0xFFF))
                handled = True
            elif (w & 0x0FE00000) == 0x03800000:                # ORR rd,rn,#imm
                base = R[rn]
                R[rd] = (base | _rot(w & 0xFFF)) & 0xFFFFFFFF if isinstance(base, int) else None
                handled = True
            elif (w & 0x0FEF0FF0) == 0x01A00000:                # MOV/MOVS rd,rm
                R[rd] = R[w & 0xF]; handled = True
            elif (w & 0x0FE00FF0) == 0x00800000:                # ADD rd,rn,rm
                x, y = R[rn], R[w & 0xF]
                if isinstance(x, int) and isinstance(y, int):
                    R[rd] = (x + y) & 0xFFFFFFFF
                elif isinstance(x, int) and _is_lin(y):
                    R[rd] = _lin_add(y, x)
                elif _is_lin(x) and isinstance(y, int):
                    R[rd] = _lin_add(x, y)
                elif self._sp_key(x, y, 1) is not None:
                    # `mov r1,#0x400 ; add r1,r1,sp`: a rect beyond the 12-bit
                    # range (ThermostatActionScreen on 1.19.4)
                    R[rd] = ("sp", self._sp_key(x, y, 1))
                else:
                    R[rd] = None
                handled = True
            elif (w & 0x0F7F0000) in (0x051F0000, 0x059F0000):  # LDR rd,[pc,#imm]
                la = self._pc_literal(a, w)
                R[rd] = u32(d, la) if la is not None and 0 <= la < len(d) - 4 else None
                handled = True
            elif (w & 0x0C000000) == 0x04000000:                # LDR/STR word/byte
                I, L, U, B = (w >> 25) & 1, (w >> 20) & 1, (w >> 23) & 1, (w >> 22) & 1
                if I:
                    off = R[w & 0xF] if (w & 0xFF0) == 0 else None
                else:
                    off = w & 0xFFF
                base = R[rn]
                key = self._sp_key(base, off, U)
                if key is not None:
                    if L:
                        R[rd] = None if B else self._stk_load(stk, key, frame, binds)
                    else:
                        for k in range(key, key + 4):
                            stk.pop(k, None); age.pop(k, None)
                        stk[key] = R[rd]; age[key] = a
                elif isinstance(off, int) and isinstance(base, tuple) and base \
                        and base[0] == "obj" and not B:
                    imm = off if U else -off
                    if L:
                        R[rd] = (("vptr", base[1]) if imm == VPTR_OBJECT_OFFSET
                                 else mem.get((base[1], imm)))
                    else:
                        mem[(base[1], imm)] = R[rd]
                elif L and isinstance(off, int) and isinstance(base, tuple) and base:
                    imm = off if U else -off
                    if base[0] == "vptr" and imm >= 0xC and (imm - 0xC) % 8 == 0:
                        R[rd] = ("vslot", base[1], (imm - 0xC) // 8)
                    else:
                        R[rd] = None
                elif L:
                    R[rd] = None
                handled = True
            elif (w & 0x0E000090) == 0x00000090 and (w & 0x60) != 0:   # LDRH/STRH/LDRSH
                L, U, I2 = (w >> 20) & 1, (w >> 23) & 1, (w >> 22) & 1
                if I2:
                    off = ((w >> 4) & 0xF0) | (w & 0xF)
                else:
                    off = R[w & 0xF]
                base = R[rn]
                key = self._sp_key(base, off, U)
                if key is not None:
                    if L:
                        R[rd] = self._stk_load(stk, key, frame, binds)
                    else:
                        for k in range(key, key + 2):
                            stk.pop(k, None); age.pop(k, None)
                        v = R[rd]
                        stk[key] = (v & 0xFFFF) if isinstance(v, int) else v
                        age[key] = a
                elif not L and base == ("obj", 0) and isinstance(off, int) and U \
                        and off in (4, 6, 8, 0x0A):
                    self_rect[off] = R[rd]
                elif L and isinstance(off, int) and U and _is_lin(base) and base[2] == 0 \
                        and 0 <= off <= 0x20:
                    # dereference of an unknown pointer argument (a PegRect*)
                    sym = "%s[%d]" % (base[1], off)
                    R[rd] = binds[sym] if isinstance(binds.get(sym), int) else ("lin", sym, 0)
                elif L:
                    R[rd] = None
                handled = True
            elif (w & 0x0E000000) == 0x08000000:                 # LDM / STM
                P, U, Sb, W2, L = ((w >> 24) & 1, (w >> 23) & 1, (w >> 22) & 1,
                                   (w >> 21) & 1, (w >> 20) & 1)
                base = R[rn]
                off = None
                if rn == 13 and base is None:
                    off = 0
                elif isinstance(base, tuple) and base and base[0] == "sp":
                    off = base[1]
                if off is not None and U and not P and not Sb:   # IA, the only form used
                    k = off
                    for r in range(16):
                        if (w >> r) & 1:
                            if L:
                                if r not in (13, 15):
                                    R[r] = self._stk_load(stk, k, frame, binds)
                            else:
                                for b in range(k, k + 4):
                                    stk.pop(b, None); age.pop(b, None)
                                stk[k] = R[r]; age[k] = a
                            k += 4
                    if W2 and rn not in (13, 15):
                        R[rn] = ("sp", k)
                elif L:
                    for r in range(16):
                        if (w >> r) & 1 and r not in (13, 15):
                            R[r] = None
                handled = True

            if not handled:
                if (w & 0x0C000000) in (0x00000000, 0x04000000) and rd not in (13, 15):
                    R[rd] = None
            a += 4

        own = None
        if len(self_rect) == 4:
            own = tuple(self_rect[k] for k in (4, 6, 8, 0x0A))
        return _Trace(calls=calls, vcalls=vcalls, self_rect=own,
                      alloc=alloc, frame=frame, end=a,
                      fields={o: v for (n, o), v in mem.items() if n == 0},
                      subobj=subobj)

    # -- stack helpers -----------------------------------------------------
    @staticmethod
    def _sp_key(base, off, up):
        """Frame offset addressed by (base, off), or None if it is not the frame.

        Both operand orders occur.  Constructors whose frame exceeds the 12-bit
        immediate -- ThermostatActionScreen, DoorLockActionScreen,
        SwitchActionScreen -- are compiled as ``mov r0,#0x45C ; strh r9,[r0, sp]``,
        i.e. the *frame pointer is the offset register*.  The first pass modelled
        only ``[sp,#imm]`` and so recovered no rectangle at all for them.
        """
        sign = 1 if up else -1
        if isinstance(base, tuple) and base and base[0] == "sp" and isinstance(off, int):
            return base[1] + sign * off
        if isinstance(base, int) and isinstance(off, tuple) and off and off[0] == "sp":
            return off[1] + sign * base
        return None

    @staticmethod
    def _stk_load(stk, key, frame, binds):
        if key in stk:
            return stk[key]
        if frame is not None and key >= frame and (key - frame) % 4 == 0:
            idx = 4 + (key - frame) // 4
            if idx <= 12:
                sym = "a%d" % idx
                return binds[sym] if isinstance(binds.get(sym), int) else ("lin", sym, 0)
        return None

    @staticmethod
    def _stack_args(stk, frame):
        return [stk.get(k) for k in (0, 4, 8, 12, 16, 20, 24, 28)]

    @staticmethod
    def _rect(r1, stk, age):
        if isinstance(r1, tuple) and r1 and r1[0] == "sp":
            o = r1[1]
            v = [stk.get(o), stk.get(o + 2), stk.get(o + 4), stk.get(o + 6)]
            if all(isinstance(x, int) or _is_lin(x) for x in v):
                ages = [age.get(o + 2 * i) for i in range(4)]
                youngest = min(x for x in ages if x is not None) if any(ages) else None
                return tuple(v), youngest
        return None, None


def _rect_ints(rect):
    """(x1,y1,x2,y2) as signed ints, or None if any component is still symbolic."""
    if not rect:
        return None
    out = []
    for v in rect:
        if not isinstance(v, int):
            return None
        out.append(s16(v & 0xFFFF))
    return tuple(out)


def _rect_expr(rect):
    if not rect:
        return None
    return [_expr(v) for v in rect]


def _solve_origin(self_rect, W, H):
    """A window whose own rect is (a1+c1, a2+c2, a1+c3, a2+c4) is a full-screen
    window positioned by its caller.  Solve a1/a2 so the window sits at (0,0) --
    the only position a 480x272 window can occupy on a 480x272 panel -- and only
    accept the solution if the resulting size really is W x H."""
    if not self_rect or len(self_rect) != 4:
        return None
    x1, y1, x2, y2 = self_rect
    binds = {}
    for lo, hi, span in ((x1, x2, W), (y1, y2, H)):
        if isinstance(lo, int) and isinstance(hi, int):
            continue
        if not (_is_lin(lo) and _is_lin(hi) and lo[1] == hi[1]):
            return None
        if hi[2] - lo[2] + 1 != span:
            return None
        binds[lo[1]] = -lo[2]
    return binds or None


# ---------------------------------------------------------------------------
# input adapter: Image | bytes | path | list[Resource]
# ---------------------------------------------------------------------------


class _View:
    """Uniform read-only view over a firmware image, whatever we were handed."""

    def __init__(self, data, entries):
        self.data = data
        self._entries = entries

    def entries(self):
        return self._entries

    def task_header(self, at):
        """The 0x70 task container header (only the fields this module needs)."""
        d = self.data
        if at + 0x70 > len(d):
            return dict(flash_start=0, flash_end=0, ram_start=0, ram_end=0, data_descs=[])
        n = u16(d, at + 0x5C)
        descs = []
        for i in range(min(n, 8)):
            o = at + 0x60 + 16 * i
            if o + 16 > len(d):
                break
            descs.append((u32(d, o), u32(d, o + 4), u32(d, o + 8), u32(d, o + 12)))
        return dict(flash_start=u32(d, at + 0x4C), flash_end=u32(d, at + 0x50),
                    ram_start=u32(d, at + 0x54), ram_end=u32(d, at + 0x58),
                    data_descs=descs)


def _coerce(src) -> _View:
    """Accept an Image, raw image bytes, a path, or a list of fwres.types.Resource."""
    if isinstance(src, _View):
        return src
    if isinstance(src, str):
        with open(src, "rb") as fh:
            src = fh.read()
    if isinstance(src, (bytes, bytearray)) and len(src) == IMAGE_SIZE:
        src = Image(bytes(src))
    if hasattr(src, "entries") and hasattr(src, "data"):
        return _View(bytes(src.data), list(src.entries()))
    # Anything else that carries the whole image: fwres.inventory.Inventory, this
    # module's own Firmware (a dict subclass), s2build.container.Image. Without this
    # analyze()'s output cannot be fed back into screen_geometry()/list_screens(),
    # and the GUI cannot pass the object it already has.
    raw = getattr(src, "data", None)
    if isinstance(raw, (bytes, bytearray)) and len(raw) == IMAGE_SIZE:
        return _coerce(bytes(raw))
    if isinstance(src, (list, tuple)):
        # list[Resource]: rebuild a sparse image so flash addressing still works
        buf = bytearray(IMAGE_SIZE)
        ents = []
        for r in src:
            raw = getattr(r, "raw", b"") or b""
            payload = getattr(r, "payload", b"") or b""
            start = int(getattr(r, "flash_start", 0) or 0)
            size = int(getattr(r, "size", 0) or 0)
            if not (0 <= start < IMAGE_SIZE):
                continue
            if raw:
                buf[start:start + len(raw)] = raw[:IMAGE_SIZE - start]
            else:
                if start + 0x40 > IMAGE_SIZE:
                    continue
                struct.pack_into("<I", buf, start, MAGIC)
                struct.pack_into("<I", buf, start + 4, size & 0xFFFFFFFF)
                struct.pack_into("<H", buf, start + 0x0E, r.resource_id & 0xFFFF)
                buf[start + 0x40:start + 0x40 + len(payload)] = payload[:IMAGE_SIZE - start - 0x40]
            ents.append(r)
        return _View(bytes(buf), ents)
    raise TypeError("cannot interpret %r as a firmware image" % (type(src),))


def _record(view, rid):
    for e in view.entries():
        if e.resource_id == rid:
            return e
    return None


def _bl_targets(d, lo, hi):
    t = {}
    for a in range(lo, hi - 4, 4):
        w = u32(d, a)
        if (w >> 28) != 0xE:
            continue
        if (w & 0x0F000000) == 0x0B000000:
            off = w & 0xFFFFFF
            if off & 0x800000:
                off -= 0x1000000
            tg = a + 8 + off * 4
            if lo <= tg < hi:
                t.setdefault(tg, []).append(a)
    return t


# ---------------------------------------------------------------------------
# RTTI walk
# ---------------------------------------------------------------------------


def _find_typeinfo_vptr(d, dlo, dhi, rlo, rhi):
    from collections import Counter
    cand = Counter()
    for o in range(dlo, dhi - 8, 4):
        w = u32(d, o)
        if rlo <= w < rhi and _cstr(d, u32(d, o + 4)):
            cand[w] += 1
    return cand.most_common(1)[0][0] if cand else None


def _enumerate_classes(fw):
    d = fw.data
    dlo, dhi = fw.data_lo, fw.data_hi
    rlo, rhi = fw.ram_base, fw.ram_base + (dhi - dlo)
    ti_vptr = _find_typeinfo_vptr(d, dlo, dhi, rlo, rhi)
    if ti_vptr is None:
        return [], {}
    tis = [o for o in range(dlo, dhi, 4) if u32(d, o) == ti_vptr]
    ti_ram = {o + fw.ram_delta: o for o in tis}

    vt_of = {}
    for o in range(dlo, dhi - 8, 4):
        if u32(d, o) == 0 and u32(d, o + 4) in ti_ram:
            vt_of.setdefault(u32(d, o + 4), o)
    vstarts = sorted(vt_of.values())

    out = []
    for tr in sorted(ti_ram):
        tf = ti_ram[tr]
        vf = vt_of.get(tr)
        if vf is None:
            continue
        i = bisect.bisect_right(vstarts, vf)
        limit = vstarts[i] if i < len(vstarts) else dhi
        n = 0
        while vf + VTABLE_HEADER + 8 * n + 8 <= limit:
            if u32(d, vf + VTABLE_HEADER + 8 * n) != 0:
                break
            pfn = u32(d, vf + VTABLE_HEADER + 8 * n + 4)
            if not (fw.code_lo <= pfn < fw.code_hi):
                break
            n += 1
        # +0x04 (name) and +0x0C (base_info) are *flash* pointers -- UI rodata is
        # XIP -- while +0x00 (vptr) and +0x08 are RAM pointers.
        bases = u32(d, tf + 0x0C)
        base_ti = u32(d, bases) if 0 < bases <= len(d) - 8 else 0
        out.append(ClassInfo(
            name=_cstr(d, u32(d, tf + 4)) or "<unnamed@%08X>" % tr,
            type_info=tr, vtable=vf + fw.ram_delta, vtable_flash=vf, n_slots=n,
            base_name=None, base_type_info=base_ti,
            slots=[u32(d, vf + VTABLE_HEADER + 8 * k + 4) for k in range(n)],
            ctors=[], unk_08=u32(d, tf + 8)))

    by_ti = {c.type_info: c for c in out}
    for c in out:
        b = by_ti.get(c.base_type_info)
        c.base_name = b.name if b else None
        chain, cur, seen = [], c, set()
        while cur and cur.type_info not in seen:
            seen.add(cur.type_info)
            chain.append(cur.name)
            cur = by_ti.get(cur.base_type_info)
        c.chain = chain
    return out, by_ti


def _find_ctors(fw):
    """A constructor is the function that stores a class's vtable into an object."""
    d = fw.data
    by_vt = {c.vtable: c for c in fw.class_list}
    starts = fw.fn_starts
    prop = _Prop(d, fw.code_lo, fw.code_hi)
    fn2class = {}
    for a in range(fw.code_lo, fw.code_hi - 4, 4):
        w = u32(d, a)
        la = prop._pc_literal(a, w)
        if la is None or not (fw.code_lo <= la < fw.code_hi):
            continue
        c = by_vt.get(u32(d, la))
        if c is None:
            continue
        i = bisect.bisect_right(starts, a) - 1
        if i < 0:
            continue
        fn2class.setdefault(starts[i], set()).add(c.name)
        c.ctors.append(starts[i])
    for c in fw.class_list:
        c.ctors = sorted(set(c.ctors))
    return {k: sorted(v) for k, v in fn2class.items()}


def _find_screen_table(fw):
    """Score every ``add pc,pc,rN,lsl #2`` halfword jump table by how many case
    bodies tail-call a PegWindow-derived constructor."""
    d = fw.data
    best = None
    for a in range(fw.code_lo, fw.code_hi - 4, 4):
        if (u32(d, a) & 0x0FFFFFF0) != 0x008FF100:
            continue
        base = a + 8
        bound, table = None, None
        for k in range(1, 12):
            if a - 4 * k < fw.code_lo:
                break
            p = u32(d, a - 4 * k)
            if table is None and (p & 0x0FEF0000) == 0x028F0000:   # add rX,pc,#imm
                table = a - 4 * k + 8 + _rot(p & 0xFFF)
            if bound is None and (p & 0x0FF0F000) == 0x03500000:   # cmp rX,#imm
                bound = _rot(p & 0xFFF)
        if bound is None or bound < 8 or bound > 0x400:
            continue
        if table is None:
            table = base
        n = bound + 1
        if table + 2 * n > fw.code_hi:
            continue
        hits, ctors = 0, {}
        for i in range(n):
            body = base + u16(d, table + 2 * i) * 4
            if not (fw.code_lo <= body < fw.code_hi - 32):
                continue
            for k in range(8):
                x = u32(d, body + 4 * k)
                if (x & 0x0F000000) == 0x0B000000:
                    off = x & 0xFFFFFF
                    if off & 0x800000:
                        off -= 0x1000000
                    tgt = body + 4 * k + 8 + off * 4
                    names = fw.fn2class.get(tgt)
                    if names:
                        cls = fw.classes.get(names[0])
                        if cls and "PegWindow" in cls.chain:
                            hits += 1
                            ctors[i] = tgt
                    break
        if best is None or hits > best[0]:
            best = (hits, a, table, n, ctors)
    if best is None or best[0] < 10:
        return None, {}
    return (best[1], best[2], best[3]), best[4]


# ---------------------------------------------------------------------------
# the UI resource loader: bitmap / font / string id maps, read out of the code
# ---------------------------------------------------------------------------


def _ldrh_sp_imm(w):
    """`ldrh rD,[sp,#imm]` -> imm, else None."""
    if (w & 0x0FFF00F0) != 0x01DD00B0:
        return None
    return ((w >> 4) & 0xF0) | (w & 0xF)


def _scan_loader_ids(fw):
    """Recover the resource-id -> ui-id maps from the UI resource loader.

    Returns (bitmap_split, bitmap_bias_low, bitmap_bias_high, font_bias, evidence).
    Falls back to the module defaults, with `evidence` saying so, if the idiom is
    not found (a firmware built by a different compiler, say).
    """
    d = fw.data
    lo, hi = fw.code_lo, fw.code_hi
    for a in range(lo, hi - 0x30, 4):
        w0 = u32(d, a)
        if (w0 & 0x0FF0F000) != 0x03500000:            # cmp rX,#imm
            continue
        if u32(d, a + 4) != 0x2A000001:                # bhs .+2
            continue
        w2, w3, w4 = u32(d, a + 8), u32(d, a + 12), u32(d, a + 16)
        if (w2 & 0x0FEF0000) != 0x03A00000 or w3 != 0xEA000000:
            continue
        if (w4 & 0x0FEF0000) != 0x03A00000:
            continue
        if ((w2 >> 12) & 0xF) != ((w4 >> 12) & 0xF):
            continue
        split, blo, bhi = _rot(w0 & 0xFFF), _rot(w2 & 0xFFF), _rot(w4 & 0xFFF)
        if not (0 < split < 0x1000 and blo < 0x40 and bhi < 0x40 and blo != bhi):
            continue
        idslot = None
        for k in range(5, 12):
            s = _ldrh_sp_imm(u32(d, a + 4 * k))
            if s is not None:
                idslot = s
                break
        if idslot is None:
            continue
        # the font branch reads the same stack slot and adds its own bias
        fbias, fat = None, None
        for b in range(lo, hi - 0x10, 4):
            if _ldrh_sp_imm(u32(d, b)) != idslot:
                continue
            rc = (u32(d, b) >> 12) & 0xF
            for k in range(1, 5):
                y = u32(d, b + 4 * k)
                if (y & 0x0FE00000) == 0x02800000 and ((y >> 16) & 0xF) == rc \
                        and ((y >> 12) & 0xF) != rc:
                    if (u32(d, b + 4 * (k + 1)) & 0x0F000000) == 0x0B000000:
                        v = _rot(y & 0xFFF)
                        if 0 < v < 0x200 and (fbias is None or fbias == v):
                            fbias, fat = v, b + 4 * k
                    break
        ev = ("UI resource loader %08X: index<0x%X -> bias %d, else bias %d"
              % (a, split, blo, bhi))
        if fbias is not None:
            ev += "; font bias 0x%X at %08X" % (fbias, fat)
        return split, blo, bhi, (fbias or FONT_ID_BIAS), ev
    return (BITMAP_ID_SPLIT, BITMAP_ID_BIAS_LOW, BITMAP_ID_BIAS, FONT_ID_BIAS,
            "loader idiom not found; using module defaults")


def _scan_string_range(fw, n_strings):
    """Recover the String_Table id range {lo, hi} the boot code registers.

    Self-validating: only a pair with ``hi - lo + 1 == n_strings`` is accepted.
    """
    if n_strings <= 0:
        return STRING_ID_BIAS, STRING_ID_BIAS + n_strings - 1, "no string table"
    d = fw.data
    lo_c, hi_c = fw.code_lo, fw.code_hi
    R = [None] * 16
    for a in range(lo_c, hi_c - 4, 4):
        w = u32(d, a)
        rd, rn = (w >> 12) & 0xF, (w >> 16) & 0xF
        if (w & 0x0FEF0000) == 0x03A00000:
            R[rd] = _rot(w & 0xFFF)
        elif (w & 0x0FE00000) == 0x02800000 and rd != 13 and rn != 15:
            R[rd] = (R[rn] + _rot(w & 0xFFF)) & 0xFFFFFFFF if isinstance(R[rn], int) else None
        elif (w & 0x0C000000) in (0, 0x04000000) and rd not in (13, 15):
            R[rd] = None
        elif (w & 0x0F000000) == 0x0B000000:
            R = [None] * 16
            continue
        for i in range(16):
            x = R[i]
            if not isinstance(x, int) or not (0 < x < 5000):
                continue
            for j in range(16):
                y = R[j]
                if isinstance(y, int) and y - x + 1 == n_strings:
                    return x, y, ("boot registers String_Table ids %d..%d at %08X"
                                  % (x, y, a))
    return (STRING_ID_BIAS, STRING_ID_BIAS + n_strings - 1,
            "range idiom not found; using the module default bias %d" % STRING_ID_BIAS)


def _find_string_resolver(fw):
    """The `id -> const PegChar*` lookup.  Screen constructors call it directly
    with a literal id (e.g. GC2 0x410860 `mov r0,#0x765 ; bl 0x36D698` for the
    ZWaveToolboxScreen title), which is a source of strings the first pass missed.

    Two independent filters, both required, so `operator new` (also called as
    `mov r0,#size ; bl`) cannot win:
      * shape -- the function must contain the range-relative index
        ``sub r0,r0,rX ; ldr r0,[rY,r0,lsl #2]`` that the resolver ends with;
      * scoring -- most `mov r0,#imm ; bl F` immediates must be inside the
        registered String_Table id range.
    """
    d = fw.data
    lo, hi = fw.code_lo, fw.code_hi
    slo, shi = fw.string_bias, fw.string_hi
    from collections import Counter
    shaped = set()
    for a in range(lo, hi - 8, 4):
        w, x = u32(d, a), u32(d, a + 4)
        if (w & 0x0FFF0FF0) != 0x00400000:            # sub r0,r0,rX
            continue
        if (x & 0x0FF00FF0) != 0x07900100 or ((x >> 12) & 0xF) != 0 or (x & 0xF) != 0:
            continue                                   # ldr r0,[rY,r0,lsl #2]
        i = bisect.bisect_right(fw.fn_starts, a) - 1
        if i >= 0:
            shaped.add(fw.fn_starts[i])
    if not shaped:
        return None, 0
    good, bad = Counter(), Counter()
    for a in range(lo, hi - 4, 4):
        w = u32(d, a)
        if (w & 0x0F000000) != 0x0B000000 or (w >> 28) != 0xE:
            continue
        p = u32(d, a - 4)
        if (p & 0x0FFFF000) != 0x03A00000:            # mov r0,#imm
            continue
        v = _rot(p & 0xFFF)
        off = w & 0xFFFFFF
        if off & 0x800000:
            off -= 0x1000000
        tgt = a + 8 + off * 4
        if tgt not in shaped:
            continue
        if slo <= v <= shi:
            good[tgt] += 1
        elif v > 8:
            bad[tgt] += 1
    best, score = None, 0
    for t, n in good.most_common(8):
        if n >= 20 and n > 4 * bad.get(t, 0) and n > score:
            best, score = t, n
    return best, score


# ---------------------------------------------------------------------------
# vtable slot discovery
# ---------------------------------------------------------------------------


def _find_slot_setfont(fw):
    """PegTextThing::SetFont(index): the one function that stores the index at
    +0x5C and the resolved PegFont* at +0x54."""
    d = fw.data
    impls = set()
    for a in range(fw.code_lo, fw.code_hi - 8, 4):
        w, x = u32(d, a), u32(d, a + 4)
        if (w & 0x0FF00FFF) == 0x0580005C and (x & 0x0FF00FFF) == 0x05800054 \
                and ((w >> 16) & 0xF) == ((x >> 16) & 0xF):
            i = bisect.bisect_right(fw.fn_starts, a) - 1
            if i >= 0:
                impls.add(fw.fn_starts[i])
    if not impls:
        return None, None
    for nm in ("PegTextThing", "PegWindow", "PegTextBox"):
        c = fw.classes.get(nm)
        if not c:
            continue
        for k, pf in enumerate(c.slots):
            if pf in impls:
                return k, sorted(impls)[0]
    return None, sorted(impls)[0]


def _find_slot_setcolor(fw):
    """PegThing::SetColor(index, colour).

    Body (0x00360B2C in the 1.19.4 image)::

        cmp r1,#4 ; bhs out ; add r0,r4,r1,lsl #2 ; str r2,[r0,#0x1c]

    i.e. a four-entry colour-index array at ``this+0x1C``.  PEG's indices are
    0 PCI_NORMAL, 1 PCI_SELECTED, 2 PCI_NTEXT, 3 PCI_STEXT -- the third is the
    one that decides whether a label is legible.
    Returns ``(slot, impl, array_offset)``.
    """
    d = fw.data
    for nm in ("PegThing", "PegTextThing", "PegWindow"):
        c = fw.classes.get(nm)
        if not c:
            continue
        for k, pf in enumerate(c.slots):
            if not (fw.code_lo <= pf < fw.code_hi - 0x30):
                continue
            for off in range(0xC, 0x28, 4):
                w0, w1, w2 = u32(d, pf + off), u32(d, pf + off + 4), u32(d, pf + off + 8)
                # cmp rX,#4 ; b?? ; add rD,rB,rX,lsl #2 ; str rV,[rD,#imm]
                if (w0 & 0x0FF00FFF) != 0x03500004:
                    continue
                if (w1 & 0x0FE00FF0) != 0x00800100:
                    w1, w2 = w2, u32(d, pf + off + 12)
                if (w1 & 0x0FE00FF0) != 0x00800100:
                    continue
                if (w2 & 0x0FF00000) == 0x05800000:
                    return k, pf, w2 & 0xFFF
    return None, None, None


def _find_slot_settext(fw):
    """PegTextThing::SetText: the slot PegPrompt overrides whose body first zeroes
    ``this+0x6C`` and then reads the existing text pointer at ``this+0x68``."""
    d = fw.data
    c = fw.classes.get("PegTextThing")
    if not c:
        return None, None
    for k, pf in enumerate(c.slots):
        if not (fw.code_lo <= pf < fw.code_hi - 0x20):
            continue
        body = [u32(d, pf + 0xC + 4 * i) for i in range(6)]
        if any((w & 0x0FF00FFF) == 0x0580006C for w in body) and \
           any((w & 0x0FF00FFF) == 0x05900068 for w in body):
            return k, pf
    return None, None


def _find_slot_settext_id(fw):
    """PegTextThing::SetText(int stringId) -- the id-taking overload.

    Body at 0x0035EC70 in the 1.19.4 image::

        mov r5,r1 ; mov r0,r5 ; bl <string resolver>
        ldr ip,[vptr,#0xE4] ; call SetText(const char*) ; str r5,[this,#0x6C]

    Matched on "calls the string resolver and then stores its integer argument at
    this+0x6C", which is unique to this method.
    """
    d = fw.data
    if not fw.string_resolver:
        return None, None
    c = fw.classes.get("PegTextThing")
    if not c:
        return None, None
    for k, pf in enumerate(c.slots):
        if not (fw.code_lo <= pf < fw.code_hi - 0x40):
            continue
        hit_bl = hit_st = False
        for a in range(pf, min(pf + 0x40, fw.code_hi - 4), 4):
            w = u32(d, a)
            if (w & 0x0F000000) == 0x0B000000:
                off = w & 0xFFFFFF
                if off & 0x800000:
                    off -= 0x1000000
                if a + 8 + off * 4 == fw.string_resolver:
                    hit_bl = True
            elif (w & 0x0FF00FFF) == 0x0580006C:
                hit_st = True
        if hit_bl and hit_st:
            return k, pf
    return None, None


def _default_text_colors(fw, color_off):
    """The colour indices PegTextBox/PegPrompt install in their own constructors.

    PegTextBox's initialiser at 0x00361CEC does
    ``mov r1,#0x19 ; mov r5,#0x18 ; mov r8,#0x15 ; mov ip,#0x16 ;
    add r0,r4,#0x1c ; stm r0,{r1,r5,r8,ip}`` -- so a text widget that never gets an
    explicit SetColor still has PCI_NORMAL=25, PCI_SELECTED=24, PCI_NTEXT=21,
    PCI_STEXT=22.  Recovered here rather than assumed, per class where possible.
    """
    if not color_off:
        return {}
    d = fw.data
    out = {}
    for name in ("PegTextBox", "PegPrompt", "PegTextThing", "PegThing", "PegWindow"):
        c = fw.classes.get(name)
        if c is None:
            continue
        seen = None
        part = None
        for ctor in c.ctors:
            lo = ctor
            hi = min(lo + 0x600, fw.code_hi - 8)
            imms, a = {}, lo
            # scan the constructor *and* the helpers it tail-calls for the
            # `add rX,this,#color_off ; stm rX,{a,b,c,d}` idiom
            fns = [lo] + [t for t in _bl_targets(d, lo, min(lo + 0x200, hi))
                          if fw.code_lo <= t < fw.code_hi]
            for f in sorted(set(fns))[:16]:
                imms, a, cbase = {}, f, None
                stop = min(f + 0x400, fw.code_hi - 8)
                while a < stop:
                    w = u32(d, a)
                    if (w & 0x0FE00000) == 0x03A00000:                 # mov rd,#imm
                        imms[(w >> 12) & 0xF] = _rot(w & 0xFFF)
                    elif (w & 0x0FE00000) == 0x02800000 and (w & 0xFFF) == color_off:
                        cbase = (w >> 12) & 0xF                         # add rD,this,#off
                    elif cbase is not None and \
                            (w & 0x0FFF0000) == (0x08800000 | (cbase << 16)):
                        regs = [r for r in range(16) if (w >> r) & 1]
                        vals = [imms.get(r) for r in regs]
                        if len(vals) == 4 and all(isinstance(v, int) for v in vals):
                            seen = vals
                            break
                        cbase = None
                    elif (w & 0x0FFF0000) in (0x05840000, 0x05800000) \
                            and ((w & 0xFFF) - color_off) in (0, 4, 8, 12):
                        # `mov rV,#imm ; str rV,[this,#color_off + 4*i]` -- how
                        # PegWindow's own constructor (0x0035BF44) installs
                        # PCI_NORMAL and PCI_SELECTED, one word at a time.  Kept
                        # separately and only used when the four-at-once idiom
                        # found nothing, so it can never overwrite a full read.
                        v = imms.get((w >> 12) & 0xF)
                        if isinstance(v, int) and v < 256:
                            part = part if isinstance(part, list) else [None] * 4
                            part[((w & 0xFFF) - color_off) // 4] = v
                    a += 4
                if seen:
                    break
            if seen:
                break
        if seen is None and part is not None:
            seen = part
        if seen:
            out[name] = seen
    return out


def _find_slot_texture(fw):
    """PegWindow::SetBackgroundTexture(bitmapId, u8): body is
    ``strb r2,[r0,#0x97] ; str r1,[r0,#0x8C] ; add r1,r0,#4 ; bl Invalidate``.
    g++ 2.x emitted ~200 identical copies, so we match on the *shape* and then
    ask PegWindow's vtable which slot it is."""
    d = fw.data
    for nm in ("PegWindow", "PegTextThing", "PegThing"):
        c = fw.classes.get(nm)
        if not c:
            continue
        for k, pf in enumerate(c.slots):
            if not (fw.code_lo <= pf < fw.code_hi - 0x18):
                continue
            if (u32(d, pf + 0xC) & 0x0FF00FFF) == 0x05C00097 and \
               (u32(d, pf + 0x10) & 0x0FF00FFF) == 0x0580008C:
                return k, pf
    return None, None


#: `tst rN,#0x40000000` -- the one style bit PegWindow::Draw and PegTextBox::Draw
#: both test to decide whether DrawFrame gets to fill the interior.
_STYLE_NOFILL_BIT = 0x40000000


def _find_slot_drawframe(fw):
    """PegWindow::DrawFrame(BOOL bFill) -- 0x0035CA38 in the 1.19.4 image.

    Identified by the frame-flag switch no other member has::

        and  r1,r0,#0x1f        ; r0 = mStyle, loaded from this+0x40
        subs r1,r1,#2           ; == FF_THIN?
        ...
        cmp  r1,#0xe            ; (style & 0x1f) == 0x10, FF_THICK?

    Returns ``(slot, impl)``.
    """
    d = fw.data
    c = fw.classes.get("PegWindow")
    if not c:
        return None, None
    for k, pf in enumerate(c.slots):
        if not (fw.code_lo <= pf < fw.code_hi - 0x120):
            continue
        style_ld = mask = thick = False
        for off in range(0, 0x100, 4):
            w = u32(d, pf + off)
            if (w & 0x0FF00FFF) == 0x05900040:                 # ldr rD,[rN,#0x40]
                style_ld = True
            elif (w & 0x0FE00FFF) == 0x0200001F:               # and rD,rN,#0x1f
                mask = True
            elif (w & 0x0FE00FFF) == 0x0340000E:               # cmp rN,#0xe
                thick = True
        if style_ld and mask and thick:
            return k, pf
    return None, None


def _find_slot_draw(fw, df_slot):
    """The Draw slot: the PegWindow member that tests ``mStyle & 0x40000000`` and
    then calls the DrawFrame slot through its own vtable.

    PegWindow::Draw 0x0035C714::

        ldr r0,[r4,#0x40] ; tst r0,#0x40000000 ; beq ...
        ldr r0,[r4,#0x50] ; mov r1,#0 ; ldr ip,[r0,#0x124] ; bx ip

    and PegTextBox::Draw 0x00362004 does the same with the boolean inverted into
    r1.  Returns ``(slot, {impl address: class name})`` for every class whose Draw
    is one of those two, i.e. every widget that paints a PEG window frame.
    """
    if df_slot is None:
        return None, set()
    d = fw.data
    want = 0xC + 8 * df_slot

    def calls_drawframe_on_style(pf):
        if not (fw.code_lo <= pf < fw.code_hi - 0x40):
            return False
        seen_tst = seen_ldr = False
        for off in range(0, 0x300, 4):
            a = pf + off
            if a >= fw.code_hi - 4:
                break
            w = u32(d, a)
            if (w & 0x0FF00FFF) == 0x03100440:                    # tst rN,#0x40000000
                seen_tst = True
            elif (w & 0x0FF00FFF) == (0x05900000 | want):         # ldr rD,[rN,#want]
                seen_ldr = True
            elif w in (0xE91BABF0, 0xE91BAFF0, 0xE91BAB30, 0xE91BABB0):
                break                                             # function epilogue
            if seen_tst and seen_ldr:
                return True
        return False

    c = fw.classes.get("PegWindow")
    if not c:
        return None, set()
    for k, pf in enumerate(c.slots):
        if not calls_drawframe_on_style(pf):
            continue
        impls = set()
        for cc in fw.class_list:
            if k < cc.n_slots and cc.slots[k] not in impls \
                    and calls_drawframe_on_style(cc.slots[k]):
                impls.add(cc.slots[k])
        return k, impls
    return None, set()


# ---------------------------------------------------------------------------
# resource-side helpers (bitmaps, strings, colours)
# ---------------------------------------------------------------------------


def _payload_zlib_start(d, off, size):
    z = d.find(b"\x78\x9c", off + 0x30, min(off + 0x90, off + max(size, 0x90)))
    return z if z > 0 else None


def _inflate_chain(buf, cap=1 << 22):
    """Records may carry a chain of concatenated zlib streams."""
    blob = b""
    while buf[:2] == b"\x78\x9c" and len(blob) < cap:
        try:
            dc = zlib.decompressobj()
            blob += dc.decompress(buf, cap - len(blob))
            buf = dc.unused_data
        except zlib.error:
            break
    return blob


def _bitmap_dims(view):
    """resource id -> (width, height) from the PegBitmap header
    {u8 flags, u8 bpp, u16 w, u16 h, u16 pad, u32 total, u32 pStart}."""
    d = view.data
    out = {}
    for e in view.entries():
        rid = getattr(e, "resource_id", -1)
        if not (BITMAP_RID_BASE <= rid < FONT_RID_BASE):
            continue
        start, size = getattr(e, "flash_start", 0), getattr(e, "size", 0)
        if not (0 < start < len(d)) or size <= 0x40 or start + size > len(d):
            continue
        z = _payload_zlib_start(d, start, size)
        if z is None:
            continue
        raw = _inflate_chain(bytes(d[z:start + size]))
        if len(raw) < 8:
            continue
        w, h = u16(raw, 2), u16(raw, 4)
        if 0 < w <= MAX_DIM and 0 < h <= MAX_DIM:
            out[rid] = (w, h)
    return out


def _string_table(view):
    """Inflate resource 0x4000 -> N u32 offsets followed by UTF-16LE text at 4*N."""
    e = _record(view, RID_STRING_TABLE)
    if e is None:
        return []
    d = view.data
    start, size = e.flash_start, e.size
    if not (0 < start < len(d)) or size <= 0x40 or start + size > len(d):
        return []
    z = _payload_zlib_start(d, start, size)
    if z is None:
        return []
    blob = _inflate_chain(bytes(d[z:start + size]))
    if len(blob) < 8:
        return []
    n, prev = 0, -1
    while 4 * n + 4 <= len(blob):
        v = u32(blob, 4 * n)
        if v < prev or v > len(blob):
            break
        prev = v
        n += 1
    base = 4 * n
    out = []
    for i in range(n):
        o = base + u32(blob, 4 * i)
        if o >= len(blob):
            out.append("")
            continue
        end = blob.find(b"\x00\x00", o)
        while end >= 0 and (end - o) % 2:
            end = blob.find(b"\x00\x00", end + 1)
        if end < 0:
            end = len(blob)
        out.append(blob[o:end].decode("utf-16le", "replace"))
    return out


def _color_table(view):
    """Resource 0x5000: array of {u32 rgb565, u32 index}, index 0 terminates."""
    e = _record(view, RID_COLOR_TABLE)
    if e is None:
        return {}
    d = view.data
    start, size = e.flash_start, e.size
    if not (0 < start < len(d)) or size <= 0x40 or start + size > len(d):
        return {}
    body = bytes(d[start + 0x40:start + size])
    out = {}
    for i in range(len(body) // 8):
        col, idx = struct.unpack_from("<II", body, 8 * i)
        if idx == 0:
            break
        out[idx] = col & 0xFFFF
    return out


def rgb565(v):
    r = ((v >> 11) & 0x1F)
    g = ((v >> 5) & 0x3F)
    b = v & 0x1F
    return (r * 255 // 31, g * 255 // 63, b * 255 // 31, 255)


def _lcd_geometry(view):
    """Re-derive the panel geometry from the LCD task rather than assuming it."""
    e = _record(view, RID_LCD)
    if e is None:
        return {}
    h = view.task_header(e.flash_start)
    lo, hi = h["flash_start"], h["flash_end"]
    if not (0 < lo < hi <= len(view.data)):
        return {}
    prop = _Prop(view.data, lo, hi)
    tr = prop.run(lo, min(hi, lo + 0x40000), symbolic_args=False)
    for c in tr.calls:
        r = c["args"]
        if (all(isinstance(x, int) for x in r[:3]) and r[0] == r[2]
                and 200 <= r[0] <= 1024 and 100 <= r[1] <= 768):
            return dict(width=r[0], height=r[1], stride_px=r[2],
                        framebuffer=r[3] if isinstance(r[3], int) else None,
                        bits_per_pixel=16,
                        origin="top-left", units="pixels",
                        rect_convention="inclusive (x1..x2, y1..y2)",
                        evidence="LCD task %08X: bl %08X(w,h,stride,fb)" % (c["at"], c["target"]))
    return {}


# ---------------------------------------------------------------------------
# id maps
# ---------------------------------------------------------------------------


def bitmap_resource_id(fw, ui_id):
    """uiBitmapId -> resource id, or None.  Piecewise; see docstring item 8."""
    if not isinstance(ui_id, int) or ui_id <= 0:
        return None
    bias = fw.bitmap_id_bias_low if ui_id <= fw.bitmap_id_split else fw.bitmap_id_bias
    rid = BITMAP_RID_BASE + ui_id - bias
    return rid if BITMAP_RID_BASE <= rid < FONT_RID_BASE else None


def font_resource_id(fw, ui_id):
    """uiFontId -> resource id, or None.  See docstring item 9."""
    if not isinstance(ui_id, int) or ui_id <= 0:
        return None
    rid = FONT_RID_BASE + ui_id - fw.font_id_bias
    return rid if FONT_RID_BASE <= rid < 0x4000 else None


def string_text(fw, string_id):
    """String_Table lookup applying the registered id range (docstring item 10)."""
    if not isinstance(string_id, int):
        return None
    i = string_id - fw.string_bias
    if 0 <= i < len(fw.strings):
        return fw.strings[i]
    return None


def _fit_bitmap_bias(fw, samples):
    """Cross-check only: how well does 'widget rect == bitmap size' agree with the
    map the loader gave us, and with the single-bias model the first pass used."""
    ok_piecewise = ok_flat = 0
    for b, r in samples:
        want = (r[2] - r[0] + 1, r[3] - r[1] + 1)
        rid = bitmap_resource_id(fw, b)
        if rid is not None and fw.bitmap_dims.get(rid) == want:
            ok_piecewise += 1
        rid2 = BITMAP_RID_BASE + b - fw.bitmap_id_bias
        if fw.bitmap_dims.get(rid2) == want:
            ok_flat += 1
    return ok_piecewise, ok_flat, len(samples)


# ---------------------------------------------------------------------------
# constructor-signature inference
# ---------------------------------------------------------------------------


def _arg_of(v):
    """If `v` is exactly an incoming argument (aN + 0), return N."""
    if _is_lin(v) and v[2] == 0 and v[1].startswith("a") and v[1][1:].isdigit():
        return int(v[1][1:])
    return None


def _infer_signatures(fw, prop):
    """Grow WIDGET_SIGS from the four seed classes by propagating argument roles
    through constructors that forward their own arguments to a known ctor.

    Example: ``ZWaveDeviceButton(this, rect, bmpUp, bmpDown, id)`` forwards
    arguments 2 and 3 into PegBitmapButton's bitmap slots, so those two arguments
    are bitmaps.  Nothing is invented: a role is only assigned when an incoming
    argument reaches a *known* role slot unchanged.
    """
    sigs = {k: v for k, v in WIDGET_SIGS_SEED.items() if k in fw.classes}
    own = {}
    own_style = {}
    own_colors = {}
    win_ctors = set((fw.classes.get("PegWindow") or _Rec(ctors=[])).get("ctors") or [])
    ctor_of = {}
    for c in fw.class_list:
        if c.ctors:
            ctor_of[c.name] = c.ctors[0]
    for _round in range(4):
        grew = False
        for c in fw.class_list:
            if "PegThing" not in c.chain:
                continue
            ctor = ctor_of.get(c.name)
            if ctor is None:
                continue
            try:
                tr = prop.run(ctor, _fn_end(fw, prop, ctor))
            except Exception:
                continue
            if c.name not in own:
                r = _rect_ints(tr.self_rect)
                # a class that hardcodes its own rectangle -- TitleControl is
                # (0,0,479,44), the title bar -- needs none from its caller
                if r and 0 <= r[0] <= r[2] and 0 <= r[1] <= r[3]:
                    own[c.name] = list(r)
            if c.name not in own_style:
                # A control that hardcodes its own look does it by handing a style
                # to its PegWindow base and calling SetColor on itself, both
                # inside its own constructor -- so neither reaches the screen that
                # instantiates it.  TitleControl (0x0039E560) is exactly this:
                # `PegWindow(this, 1)` then `SetColor(PCI_NORMAL, 0x59)`, which is
                # the navy title band the reference screenshots show at y=0..44.
                for call in tr.calls:
                    if not call.get("is_self") or call["target"] not in win_ctors:
                        continue
                    # PegWindow(this, style) vs PegWindow(this, PegRect*, style)
                    v = call["args"][2] if call.get("rect") is not None \
                        else call["args"][1]
                    if isinstance(v, int):
                        own_style[c.name] = v
                    break
            if c.name not in own_colors and fw.slot_setcolor is not None:
                cols = {}
                for v in tr.vcalls:
                    if v["slot"] == fw.slot_setcolor and v["obj"] == 0 \
                            and isinstance(v["args"][1], int) \
                            and isinstance(v["args"][2], int) and v["args"][1] < 4:
                        cols["%d" % v["args"][1]] = v["args"][2]
                if cols:
                    own_colors[c.name] = cols
            if c.name in sigs:
                continue
            roles = {}
            for call in tr.calls:
                names = fw.fn2class.get(call["target"])
                if not names:
                    continue
                sig = sigs.get(names[0])
                if not sig:
                    continue
                # the rect pointer: the callee's rect argument is our argument 1
                if call["rect"] is None and _arg_of(call["args"][1]) == 1:
                    roles.setdefault(1, "rect")
                for i, role in enumerate(sig, start=1):
                    if i >= len(call["args"]):
                        break
                    n = _arg_of(call["args"][i])
                    if n is not None and role in ("bitmap", "string", "id", "style"):
                        roles.setdefault(n, role)
            if roles:
                top = max(roles)
                sigs[c.name] = tuple(roles.get(i, "") for i in range(1, top + 1))
                grew = True
        if not grew:
            break
    return sigs, own, own_style, own_colors


# ---------------------------------------------------------------------------
# top level
# ---------------------------------------------------------------------------


_CACHE = {}


def analyze(src) -> Firmware:
    """Full static analysis of one image.  Accepts an Image, raw image bytes, a
    path, or a list of fwres.types.Resource.  Cached per input object."""
    key = id(src)
    cached = _CACHE.get(key)
    if cached is not None and cached[0] is src:
        return cached[1]

    view = _coerce(src)
    d = view.data
    ui = _record(view, RID_UI)
    ux = _record(view, RID_UI_EXTENSION)
    if ui is None or ux is None:
        raise ValueError("image has no UI (0x000E) / UI_EXTENSION (0x0013) record")
    uih = view.task_header(ui.flash_start)
    if not uih["data_descs"]:
        raise ValueError("UI record has no .data descriptor; cannot map UI_EXTENSION to RAM")
    dst, dst_end, s_lo, s_hi = uih["data_descs"][0]
    if not (0 < s_lo < s_hi <= len(d)):
        raise ValueError("UI .data descriptor is out of range: %08X-%08X" % (s_lo, s_hi))
    c_lo, c_hi = uih["flash_start"], uih["flash_end"]
    if not (0 < c_lo < c_hi <= len(d)):
        raise ValueError("UI code range is out of range: %08X-%08X" % (c_lo, c_hi))

    fw = Firmware(
        img=view, data=d,
        code_lo=c_lo, code_hi=c_hi,
        data_lo=s_lo, data_hi=s_hi,
        ram_base=dst, ram_delta=dst - s_lo,
        classes={}, class_by_ti={}, class_list=[], fn2class={}, fn_starts=[],
        screen_table=None, screen_ctors={},
        strings=[], string_bias=STRING_ID_BIAS, string_hi=0, string_evidence="",
        string_resolver=None, colors={},
        bitmap_dims={}, bitmap_id_bias=BITMAP_ID_BIAS,
        bitmap_id_split=BITMAP_ID_SPLIT, bitmap_id_bias_low=BITMAP_ID_BIAS_LOW,
        bitmap_bias_fit=(0, 0, 0), bitmap_evidence="",
        font_id_bias=FONT_ID_BIAS,
        slot_add=None, slot_setfont=None, slot_texture=None, slot_setcolor=None,
        slot_settext=None, slot_settext_id=None, default_colors=None, slot_evidence={},
        slot_draw=None, slot_drawframe=None, frame_draw_impls=set(), frame_classes=set(),
        sigs={}, class_rect={}, class_style={}, class_colors={},
        geometry={}, screens=[], notes=[],
    )

    fw.class_list, fw.class_by_ti = _enumerate_classes(fw)
    for c in fw.class_list:
        fw.classes.setdefault(c.name, c)
    fw.fn_starts = sorted(_bl_targets(d, fw.code_lo, fw.code_hi))
    fw.fn2class = _find_ctors(fw)
    fw.screen_table, fw.screen_ctors = _find_screen_table(fw)

    fw.strings = _string_table(view)
    fw.string_bias, fw.string_hi, fw.string_evidence = _scan_string_range(fw, len(fw.strings))
    fw.colors = _color_table(view)
    fw.bitmap_dims = _bitmap_dims(view)
    (fw.bitmap_id_split, fw.bitmap_id_bias_low, fw.bitmap_id_bias,
     fw.font_id_bias, fw.bitmap_evidence) = _scan_loader_ids(fw)
    fw.geometry = _lcd_geometry(view)

    sf_slot, sf_fn = _find_slot_setfont(fw)
    tx_slot, tx_fn = _find_slot_texture(fw)
    sc_slot, sc_fn, sc_off = _find_slot_setcolor(fw)
    st_slot, st_fn = _find_slot_settext(fw)
    fw.slot_setfont, fw.slot_texture = sf_slot, tx_slot
    fw.slot_setcolor, fw.slot_settext = sc_slot, st_slot
    fw.color_array_offset = sc_off
    fw.slot_evidence = {
        "setfont": "impl %s" % ("%08X" % sf_fn if sf_fn else "?"),
        "texture": "impl %s" % ("%08X" % tx_fn if tx_fn else "?"),
        "setcolor": "impl %s (colour array at this+0x%02X)" % (
            "%08X" % sc_fn if sc_fn else "?", sc_off or 0),
        "settext": "impl %s" % ("%08X" % st_fn if st_fn else "?"),
    }
    fw.default_colors = _default_text_colors(fw, sc_off)
    df_slot, df_fn = _find_slot_drawframe(fw)
    dr_slot, dr_impls = _find_slot_draw(fw, df_slot)
    fw.slot_drawframe, fw.slot_draw = df_slot, dr_slot
    fw.frame_draw_impls = dr_impls
    fw.frame_classes = {c.name for c in fw.class_list
                        if dr_slot is not None and dr_slot < c.n_slots
                        and c.slots[dr_slot] in dr_impls}
    fw.slot_evidence["drawframe"] = "impl %s" % ("%08X" % df_fn if df_fn else "?")
    fw.slot_evidence["draw"] = "slot %s, %d frame-painting implementation(s), %d classes" % (
        dr_slot, len(dr_impls), len(fw.frame_classes))
    res, nres = _find_string_resolver(fw)
    fw.string_resolver = res
    if res:
        fw.slot_evidence["string_resolver"] = "%08X (%d literal call sites)" % (res, nres)
    sti_slot, sti_fn = _find_slot_settext_id(fw)
    fw.slot_settext_id = sti_slot
    fw.slot_evidence["settext_by_id"] = "impl %s" % ("%08X" % sti_fn if sti_fn else "?")

    fw.screens = _build_screens(fw)
    _CACHE[key] = (src, fw)
    return fw


def _screen_classes(fw):
    return [c for c in fw.class_list
            if "PegWindow" in c.chain and c.name != "PegWindow"]


# ---------------------------------------------------------------------------
# screen construction
# ---------------------------------------------------------------------------


def _pick_ctor(c, ctor2sid):
    for cand in c.ctors:
        if cand in ctor2sid:
            return cand
    return c.ctors[0] if c.ctors else None


def _class_of_call(fw, target):
    names = fw.fn2class.get(target)
    return names[0] if names else None


def _effective_sig(fw, kind, ev):
    """(signature, rect_was_inferred).

    A class with no recovered signature still gets ``("rect",)`` when the call
    site is unambiguous: the caller wrote four consecutive halfwords into its own
    frame since the previous call and passed that address in r1, and the callee is
    a PegThing-derived constructor.  That is the PegRect idiom and nothing else
    produces it, so the *position* is safe even when the remaining arguments'
    meanings are not.
    """
    sig = fw.sigs.get(kind)
    if sig:
        return sig, False
    if not ev.get("rect_fresh") or ev.get("rect") is None:
        return None, False
    c = fw.classes.get(kind)
    if c is None or "PegThing" not in c.chain:
        return None, False
    return ("rect",), True


def _is_standalone(ev):
    """True when a constructor call whose class *name* looks like a base class is
    in fact building a separate object on the heap.

    g++ 2.x compiles every one of these constructors as
    ``if (this == 0) this = operator new(sizeof)``, so a base-subobject call
    passes the tracked object in r0 (``is_self``) while a fresh construction
    passes a literal 0.  That single distinction is what recovers the plain
    ``PegWindow`` panels a screen builds for itself -- DeleteUserScreen's two are
    ``PegWindow(0, {13,68,468,196}, 0x40000001)`` and
    ``PegWindow(0, {13,10,468,60}, 0x40000001)``, each followed by a
    SetBackgroundTexture, and they are the dark panels in the user-guide
    screenshot.  Before this they were counted as base construction and dropped.

    A fresh rect written by the caller is required as well, so an untyped or
    rectless call can never be promoted into a bogus widget.
    """
    return (not ev.get("is_self")
            and ev.get("obj") is not None
            and ev["args"][0] == 0
            and ev.get("rect_fresh")
            and _rect_ints(ev.get("rect")) is not None)


def _bl_bound(fw, addr):
    """Upper bound on a function's extent: the next address that is the target of
    some BL, i.e. the next known function start."""
    i = bisect.bisect_right(fw.fn_starts, addr)
    return fw.fn_starts[i] if i < len(fw.fn_starts) else fw.code_hi


def _fn_end(fw, prop, ctor):
    """Tightest defensible end: the next standard prologue, capped by the next
    known function start.  The first pass used only the latter, which overran
    ZWaveToolboxScreen's constructor by 0x3E4 bytes and invented four widgets."""
    return prop.function_end(ctor, _bl_bound(fw, ctor))


def _run_class(fw, prop, ctor, binds=None):
    return prop.run(ctor, _fn_end(fw, prop, ctor), binds=binds)


def _make_screen(fw, prop, c, ctor, tr, ctor2sid, resname, W, H, depth=0):
    widgets = []
    unresolved = 0
    base_calls = 0
    inherited = []
    obj2widget = {}          # propagator object id -> widget index
    subobj = dict(tr.get("subobj") or {}) if tr else {}
    expanded = {}            # (host widget index, child ctor object id) -> widget
    background = None
    fonts = {}
    screen_colors = {}       # PegThing::SetColor calls made on the window itself
    calls = list(tr.calls) if tr else []
    vcalls = list(tr.vcalls) if tr else []
    events = sorted([("c", x["at"], x) for x in calls] + [("v", x["at"], x) for x in vcalls],
                    key=lambda e: e[1])

    def resolve_obj(n):
        """Object id -> widget index, following one level of member indirection."""
        if n in obj2widget:
            return obj2widget[n]
        owner_key = subobj.get(n)
        if owner_key is None:
            return None
        host = obj2widget.get(owner_key[0])
        if host is None:
            return None
        return expanded.get((host, owner_key[1]))

    for what, at, ev in events:
        if len(widgets) >= MAX_WIDGETS_PER_SCREEN:
            break
        if what == "v":
            _apply_vcall(fw, ev, resolve_obj, widgets, fonts, screen_colors)
            if ev["slot"] == fw.slot_texture and ev["obj"] == 0:
                b = ev["args"][1]
                rid = bitmap_resource_id(fw, b) if isinstance(b, int) else None
                if rid is not None:
                    background = rid
            continue

        kind = _class_of_call(fw, ev["target"])
        if kind is None:
            if fw.string_resolver and ev["target"] == fw.string_resolver \
                    and isinstance(ev["args"][0], int):
                sid = ev["args"][0]
                txt = string_text(fw, sid)
                if txt is not None:
                    widgets.append(_string_only_widget(len(widgets), ev, sid, txt))
                    if ev.get("obj") is not None:
                        obj2widget[ev["obj"]] = widgets[-1]["index"]
                    continue
            unresolved += 1
            continue
        if (ev.get("is_self") or kind in _BASE_CLASSES or kind in c.chain[1:]) \
                and not _is_standalone(ev):
            # base-subobject construction, not a widget of its own.  If the base
            # is itself a concrete window class it builds widgets on the *same*
            # object, so those are this screen's widgets too (ADCDialog gives its
            # seven subclasses their entire chrome this way).
            base_calls += 1
            if kind not in _BASE_CLASSES and kind in c.chain[1:]:
                inherited.append(kind)
            continue

        kc = fw.classes.get(kind)
        if kc is not None and "PegThing" not in kc.chain:
            # a real class construction, but not a widget (std::exception, the
            # std::string helpers, ...).  Do not put it on the screen.
            unresolved += 1
            continue
        sig, inferred_rect = _effective_sig(fw, kind, ev)
        args = ev["args"]
        rect = ev["rect"] if (sig and sig[0] == "rect" and ev["rect_fresh"]) else None
        ints = _rect_ints(rect)
        sane = bool(ints and 0 <= ints[0] <= ints[2] < W * 2 and 0 <= ints[1] <= ints[3] < H * 2)
        if not sane:
            ints = None
        rect_src = "caller" if ints else None
        if ints is None:
            cr = fw.class_rect.get(kind)
            if cr and cr[2] < W * 2 and cr[3] < H * 2:
                ints = tuple(cr)
                rect_src = "class default"
                if sig is None:
                    sig, inferred_rect = ("rect",), True
        roles = [""] * max(len(args), 1)
        bitmaps, strings, wid, style = [], [], None, None
        if sig:
            for i, role in enumerate(sig, start=1):
                if i >= len(args):
                    break
                roles[i] = role
                v = args[i]
                if not isinstance(v, int):
                    continue
                if role == "bitmap" and v:
                    rid = bitmap_resource_id(fw, v)
                    if rid is not None and rid in fw.bitmap_dims:
                        bitmaps.append(rid)
                elif role == "string" and v:
                    strings.append((v, string_text(fw, v)))
                elif role == "id":
                    wid = v
                elif role == "style":
                    style = v
        conf = 0.5 if sig else 0.25
        if sig:
            if ints:
                conf += 0.3
            if bitmaps or strings:
                conf += 0.2
            if inferred_rect:
                conf -= 0.1
        w = Widget(
            index=len(widgets), kind=kind, ctor=ev["target"], at=ev["at"],
            rect=list(ints) if ints else None, rect_sane=bool(ints),
            rect_expr=_rect_expr(rect),
            size=([ints[2] - ints[0] + 1, ints[3] - ints[1] + 1] if ints else None),
            rect_source=rect_src,
            args=[a if isinstance(a, int) else _expr(a) for a in args],
            roles=roles, bitmaps=bitmaps,
            bitmap_names=[resname.get(b, "?") for b in bitmaps],
            strings=[{"id": s, "text": t} for s, t in strings],
            widget_id=wid, style=style, font_id=None, font_resource=None,
            parent=None, children=[], depth=0, sizeof=None,
            typed=bool(sig), sig_source=("inferred-rect" if inferred_rect
                                         else ("signature" if sig else "none")),
            confidence=round(min(conf, 1.0), 2),
            note=("argument 1 is a PegRect* (the caller built one on the stack); "
                  "the remaining argument roles are not known for this class"
                  if inferred_rect else
                  ("" if sig else "argument roles not inferred for this class")))
        obj = ev.get("obj")
        if obj is not None:
            obj2widget[obj] = w.index
        widgets.append(w)

        # ---- inline expansion of a child window/control ---------------------
        if depth < MAX_EXPAND_DEPTH and ints and "PegWindow" in (
                fw.classes.get(kind).chain if fw.classes.get(kind) else []):
            for child_obj, wi in _expand_child(
                    fw, prop, kind, w, widgets, obj2widget, resname, W, H).items():
                expanded[(w["index"], child_obj)] = wi

    _link_tree(widgets)
    placed = [x for x in widgets if x.rect]
    known = [x for x in widgets if x.typed]
    total = len(widgets)
    conf = 0.0
    if total:
        conf = 0.25 + 0.45 * (len(known) / total) + 0.30 * (len(placed) / max(1, len(known)))
    elif ctor:
        conf = 0.25
    bm, seen = [], set()
    if background is not None:
        bm.append(background); seen.add(background)
    for x in widgets:
        for b in ([x["background_bitmap"]] if x.get("background_bitmap") else []) \
                + list(x.bitmaps):
            if b not in seen:
                seen.add(b); bm.append(b)
    st, sseen = [], set()
    for x in widgets:
        for s in x.strings:
            if s["id"] not in sseen:
                sseen.add(s["id"]); st.append(s)
    own = _rect_ints(tr.self_rect) if tr else None
    return ScreenInfo(
        name=c.name, screen_id=ctor2sid.get(ctor),
        self_rect=list(own) if own else None,
        self_rect_expr=_rect_expr(tr.self_rect) if tr else None,
        origin_solved=bool(tr and tr.get("origin_binds")),
        sizeof=tr.alloc if tr else None,
        ctor=ctor or 0, type_info=c.type_info, vtable=c.vtable,
        base_chain=c.chain[1:], inherited_from=inherited,
        layout_source="code-driven (constructor call sequence)",
        background_bitmap=background,
        background_name=resname.get(background, None) if background else None,
        fonts=fonts, colors=screen_colors,
        widgets=widgets, bitmaps=bm,
        bitmap_names=[resname.get(b, "?") for b in bm], strings=st,
        confidence=round(min(conf, 1.0), 2),
        n_ctor_calls=len(calls) + len(vcalls),
        n_base_calls=base_calls,
        n_unresolved_calls=unresolved)


def _string_only_widget(index, ev, sid, txt):
    """A direct `mov r0,#id ; bl string_resolver` in a constructor: real on-screen
    text whose widget was created elsewhere (usually the title bar)."""
    return Widget(index=index, kind="<string lookup>", ctor=ev["target"], at=ev["at"],
                  rect=None, rect_sane=False, rect_expr=None, size=None,
                  rect_source=None, args=[], roles=[], bitmaps=[], bitmap_names=[],
                  strings=[{"id": sid, "text": txt}],
                  widget_id=None, style=None, font_id=None, font_resource=None,
                  parent=None, children=[], depth=0, sizeof=None,
                  typed=True, sig_source="string-resolver",
                  confidence=0.6, note="string resolved directly by the constructor")


def _holds_text(fw, widgets, index):
    """True when widget ``index`` is a PegTextThing and can therefore be the
    receiver of a SetText call.

    Slot numbers are only comparable within a vtable that shares a prefix with
    PegTextThing's.  PegIcon derives straight from PegThing, so *its* slot 26 is
    a different function entirely -- without this guard EnergyHistoryScreen
    stamped "Bolt ID:" and "battery low" onto two icons.
    """
    if not (0 <= index < len(widgets)):
        return False
    c = fw.classes.get(widgets[index]["kind"])
    return bool(c and "PegTextThing" in c.chain)


def _apply_vcall(fw, ev, resolve, widgets, fonts, screen_colors):
    """Apply one virtual call to the widget list.

    ``resolve`` maps a propagator object id to a widget index (following member
    indirection into an already-expanded child control).
    """
    slot, obj, args = ev["slot"], ev["obj"], ev["args"]
    if slot == CHECKBOX_SETBITMAP_SLOT and isinstance(args[2], int):
        # PegCheckBox::SetBitmap(state, bitmap): 0 = checked, 1 = unchecked.
        # Drawn unchecked, as built; `bitmaps` = [unchecked, checked].
        i = resolve(obj)
        rid = bitmap_resource_id(fw, args[2])
        if (i is not None and 0 <= i < len(widgets) and rid is not None
                and widgets[i]["kind"] == "PegCheckBox" and args[1] in (0, 1)):
            if args[1]:
                widgets[i]["bitmaps"].insert(0, rid)
            else:
                widgets[i]["bitmaps"].append(rid)
            return
    if slot == fw.slot_texture and isinstance(args[1], int) and obj != 0:
        # PegWindow::SetBackgroundTexture on a *child* window.  PegWindow::Draw
        # (0x0035C714) tiles this bitmap into the window's client rect, which is
        # how the dark panels behind dialog text are painted -- they are not a
        # fill colour at all.  Only the obj==0 case (the screen itself) was kept
        # before, so every panel came back empty.
        rid = bitmap_resource_id(fw, args[1])
        i = resolve(obj)
        if rid is not None and i is not None and 0 <= i < len(widgets):
            widgets[i]["background_bitmap"] = rid
            if rid not in widgets[i]["bitmaps"]:
                widgets[i]["note"] = (
                    (widgets[i]["note"] + "; " if widgets[i]["note"] else "")
                    + "background texture %04X set by SetBackgroundTexture "
                      "(vtable slot %d) at 0x%08X" % (rid, slot, ev["at"]))
        return
    if slot == fw.slot_setfont and isinstance(args[1], int):
        rid = font_resource_id(fw, args[1])
        if obj == 0:
            fonts.setdefault("screen", {"font_id": args[1], "resource": rid})
        else:
            i = resolve(obj)
            if i is not None and i < len(widgets):
                widgets[i]["font_id"] = args[1]
                widgets[i]["font_resource"] = rid
        return
    if slot == fw.slot_add:
        p, ch = obj, args[1]
        if isinstance(ch, tuple) and ch and ch[0] == "obj":
            ci = resolve(ch[1])
            if ci is not None and ci < len(widgets):
                widgets[ci]["parent"] = resolve(p) if p else -1
        return
    if slot == fw.slot_setcolor and isinstance(args[1], int) and isinstance(args[2], int):
        if obj == 0:
            screen_colors["%d" % args[1]] = args[2]
            return
        i = resolve(obj)
        if i is not None and 0 <= i < len(widgets):
            widgets[i].setdefault("colors", {})["%d" % args[1]] = args[2]
        return
    if slot == fw.slot_settext_id and isinstance(args[1], int):
        # PegTextThing::SetText(int) -- resolves the id itself and forwards to
        # SetText(const char*).  This is how most screens fill their title bar,
        # so without it 81 of the 103 titled screens came back with a blank title.
        di = resolve(obj)
        txt = string_text(fw, args[1])
        if (di is not None and _holds_text(fw, widgets, di) and txt
                and not [s for s in widgets[di]["strings"] if s["text"]]):
            widgets[di]["strings"] = [{"id": args[1], "text": txt}]
            widgets[di]["note"] = (
                (widgets[di]["note"] + "; " if widgets[di]["note"] else "")
                + "text assigned by SetText(string id %d) (vtable slot %d) at 0x%08X"
                % (args[1], slot, ev["at"]))
        return
    # SetText-shaped: the single pointer argument is the value a string-resolver
    # call returned earlier, so its text belongs to *this* receiver.
    ch = args[1]
    if isinstance(ch, tuple) and ch and ch[0] == "obj":
        si = resolve(ch[1])
        di = resolve(obj)
        if (si is not None and di is not None and si != di
                and 0 <= si < len(widgets) and _holds_text(fw, widgets, di)
                and widgets[si]["kind"] == "<string lookup>"
                and not [s for s in widgets[di]["strings"] if s["text"]]):
            widgets[di]["strings"] = list(widgets[si]["strings"])
            widgets[di]["note"] = (
                (widgets[di]["note"] + "; " if widgets[di]["note"] else "")
                + "text assigned by SetText (vtable slot %d) at 0x%08X" % (slot, ev["at"]))
            widgets[si]["note"] = "text delivered to widget %d by SetText at 0x%08X" % (
                di, ev["at"])
            widgets[si]["assigned_to"] = di


def _link_tree(widgets):
    for w in widgets:
        p = w.get("parent")
        if p is None:
            w["parent"] = -1 if w["index"] else -1
    for w in widgets:
        p = w["parent"]
        if isinstance(p, int) and 0 <= p < len(widgets) and p != w["index"]:
            widgets[p]["children"].append(w["index"])
        else:
            w["parent"] = -1
    # depth
    for w in widgets:
        d, cur, guard = 0, w, 0
        while cur["parent"] >= 0 and guard < 32:
            cur = widgets[cur["parent"]]
            d += 1
            guard += 1
        w["depth"] = d


def _expand_child(fw, prop, kind, host, widgets, obj2widget, resname, W, H):
    """Re-run a child window/control constructor with its rect bound to the rect
    the parent actually passed, so its own widgets come back with real screen
    coordinates instead of `p.x1+12`.

    This is what recovers the *Control classes the first pass reported as
    "widgets but no rects": they size themselves from the PegRect their caller
    hands them, which is unknowable until you know the caller.
    """
    out = {}
    cls = fw.classes.get(kind)
    if cls is None or not cls.ctors:
        return out
    ctor = cls.ctors[0]
    x1, y1, x2, y2 = host["rect"]
    binds = {"a1[0]": x1 & 0xFFFF, "a1[2]": y1 & 0xFFFF,
             "a1[4]": x2 & 0xFFFF, "a1[6]": y2 & 0xFFFF,
             "a1": x1 & 0xFFFF, "a2": y1 & 0xFFFF}
    try:
        tr = prop.run(ctor, _fn_end(fw, prop, ctor), binds=binds)
    except Exception:
        return out
    child_font = {}
    for v in tr.vcalls:
        if v["slot"] == fw.slot_setfont and isinstance(v["args"][1], int):
            child_font[v["obj"]] = v["args"][1]
    for call in tr.calls:
        if len(widgets) >= MAX_WIDGETS_PER_SCREEN:
            return out
        k = _class_of_call(fw, call["target"])
        if k is None or call.get("is_self"):
            continue
        if (k in _BASE_CLASSES or k in (cls.chain[1:] if cls.chain else [])) \
                and not _is_standalone(call):
            continue
        sig, inferred_rect = _effective_sig(fw, k, call)
        if not sig or sig[0] != "rect" or not call["rect_fresh"]:
            continue
        ints = _rect_ints(call["rect"])
        if not ints:
            continue
        if not (0 <= ints[0] <= ints[2] < W * 2 and 0 <= ints[1] <= ints[3] < H * 2):
            continue
        args = call["args"]
        bitmaps, strings, wid, style = [], [], None, None
        roles = [""] * max(len(args), 1)
        for i, role in enumerate(sig, start=1):
            if i >= len(args):
                break
            roles[i] = role
            v = args[i]
            if not isinstance(v, int):
                continue
            if role == "bitmap" and v:
                rid = bitmap_resource_id(fw, v)
                if rid is not None and rid in fw.bitmap_dims:
                    bitmaps.append(rid)
            elif role == "string" and v:
                strings.append((v, string_text(fw, v)))
            elif role == "id":
                wid = v
            elif role == "style":
                style = v
        fid = child_font.get(call.get("obj"), host.get("font_id"))
        widgets.append(Widget(
            index=len(widgets), kind=k, ctor=call["target"], at=call["at"],
            rect=list(ints), rect_sane=True, rect_expr=_rect_expr(call["rect"]),
            size=[ints[2] - ints[0] + 1, ints[3] - ints[1] + 1], rect_source="caller",
            args=[a if isinstance(a, int) else _expr(a) for a in args],
            roles=roles, bitmaps=bitmaps,
            bitmap_names=[resname.get(b, "?") for b in bitmaps],
            strings=[{"id": s, "text": t} for s, t in strings],
            widget_id=wid, style=style, font_id=fid,
            font_resource=(font_resource_id(fw, fid) if isinstance(fid, int)
                           else host.get("font_resource")),
            parent=host["index"], children=[], depth=host["depth"] + 1, sizeof=None,
            typed=True, sig_source=("inferred-rect" if inferred_rect else "signature"),
            confidence=0.8 if not inferred_rect else 0.7,
            note="expanded from %s's constructor with the parent rect bound" % kind))
        if call.get("obj") is not None:
            out[call["obj"]] = widgets[-1]["index"]
    return out


# ---------------------------------------------------------------------------
# Add-slot discovery (needs traces, so it runs during the first analyze pass)
# ---------------------------------------------------------------------------


def _discover_add_slot(fw, traces):
    """PegThing::Add is the slot most often invoked with a tracked object in both
    r0 and r1.  Cross-checked against PegThing's own slot count."""
    from collections import Counter
    cnt = Counter()
    for _name, (_ctor, tr) in traces.items():
        if tr is None:
            continue
        for v in tr.vcalls:
            a1 = v["args"][1]
            if isinstance(a1, tuple) and a1 and a1[0] == "obj":
                cnt[v["slot"]] += 1
    if not cnt:
        return None
    pt = fw.classes.get("PegThing")
    for slot, _n in cnt.most_common():
        if pt is None or slot < pt.n_slots:
            return slot
    return cnt.most_common(1)[0][0]


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------


def list_classes(src):
    """Every C++ class recovered from the UI RTTI table."""
    return list(analyze(src).class_list)


def list_screens(src):
    """All PegWindow-derived screen classes with their recovered widget layout.

    Accepts an ``s2build.container.Image``, raw image bytes, a path, or the
    ``list[fwres.types.Resource]`` the GUI hands to decoders.  Each returned
    ``ScreenInfo`` is simultaneously a JSON-serialisable dict and an object with
    attribute access.
    """
    return list(analyze(src).screens)


def screen_by_id(src, screen_id):
    """The screen the panel's jump table reaches for `screen_id` (1-based)."""
    for s in analyze(src).screens:
        if s["screen_id"] == screen_id:
            return s
    return None


def screen_geometry(src):
    """{'width': 480, 'height': 272, 'bits_per_pixel': 16, ...} plus its evidence."""
    return dict(analyze(src).geometry)


def referenced_bitmaps(screen):
    """Bitmap *resource ids* (0x2000-based) this screen draws, background first."""
    if isinstance(screen, dict) and "bitmaps" in screen:
        return list(screen["bitmaps"])
    seen, out = set(), []
    for w in screen["widgets"]:
        for b in w["bitmaps"]:
            if b not in seen:
                seen.add(b)
                out.append(b)
    return out


def referenced_strings(screen):
    """[(string_id, text_or_None)] for every string this screen puts on screen."""
    out, seen = [], set()
    for s in screen.get("strings", []):
        if s["id"] not in seen:
            seen.add(s["id"])
            out.append((s["id"], s["text"]))
    return out


def referenced_fonts(screen):
    """Font *resource ids* (0x3000-based) this screen selects."""
    out = []
    f = (screen.get("fonts") or {}).get("screen")
    if f and f.get("resource"):
        out.append(f["resource"])
    for w in screen["widgets"]:
        r = w.get("font_resource")
        if r and r not in out:
            out.append(r)
    return out


def widget_tree(screen):
    """Nested {widget, children:[...]} view of the flat widget list."""
    ws = screen["widgets"]

    def node(i, guard=0):
        w = ws[i]
        return {"index": i, "kind": w["kind"], "rect": w["rect"],
                "bitmaps": w["bitmaps"],
                "text": [s["text"] for s in w["strings"] if s["text"]],
                "children": [node(j, guard + 1) for j in w["children"]
                             if guard < 24 and j != i]}
    return [node(w["index"]) for w in ws if w["parent"] < 0]


def describe(screen):
    """JSON-ready layout description (a deep copy, safe to mutate)."""
    doc = copy.deepcopy(dict(screen))
    doc["ctor"] = "0x%08X" % doc["ctor"]
    doc["type_info"] = "0x%08X" % doc["type_info"]
    doc["vtable"] = "0x%08X" % doc["vtable"]
    for w in doc["widgets"]:
        w["at"] = "0x%08X" % w["at"]
        w["ctor"] = "0x%08X" % w["ctor"]
        if isinstance(w.get("style"), int):
            w["style_hex"] = "0x%08X" % w["style"]
        w["bitmaps_hex"] = ["0x%04X" % b for b in w["bitmaps"]]
    doc["bitmaps_hex"] = ["0x%04X" % b for b in doc["bitmaps"]]
    doc["tree"] = widget_tree(screen)
    return doc


# ---------------------------------------------------------------------------
# composition: draw the screen so the recovery can actually be looked at
# ---------------------------------------------------------------------------


def _default_bitmap_decoder(fw):
    """resource_id -> (w, h, rgba) using fwres.bitmap when it is importable."""
    try:
        from fwres import bitmap as _bm
        from fwres.types import Resource as _Res
    except Exception:
        return None
    d = fw.data
    by_id = {}
    for e in fw.img.entries():
        by_id.setdefault(getattr(e, "resource_id", None), e)
    cache = {}

    def decode(rid):
        if rid in cache:
            return cache[rid]
        e = by_id.get(rid)
        out = None
        if e is not None:
            try:
                if hasattr(e, "payload"):
                    res = e
                else:
                    start, size = e.flash_start, e.size
                    hdr = {"uncompressed_size": u32(d, start + 0x3C),
                           "resource_id": rid, "name": e.name}
                    res = _Res(index=e.index, resource_id=rid, kind="bitmap",
                               name=e.name, flash_start=start, size=size,
                               payload=bytes(d[start + 0x40:start + size]), header=hdr,
                               raw=bytes(d[start:start + size]))
                img = _bm.decode(res)
                if 0 < img.width <= MAX_DIM and 0 < img.height <= MAX_DIM \
                        and len(img.rgba) >= img.width * img.height * 4:
                    out = (img.width, img.height, img.rgba)
            except Exception:
                out = None
        cache[rid] = out
        return out
    return decode


def _default_font_decoder(fw):
    """resource_id -> fwres.font.DecodedFont, or None."""
    try:
        from fwres import font as _ft
        from fwres.types import Resource as _Res
    except Exception:
        return None
    d = fw.data
    by_id = {}
    for e in fw.img.entries():
        by_id.setdefault(getattr(e, "resource_id", None), e)
    cache = {}

    def decode(rid):
        if rid in cache:
            return cache[rid]
        e = by_id.get(rid)
        out = None
        if e is not None:
            try:
                if hasattr(e, "payload"):
                    res = e
                else:
                    start, size = e.flash_start, e.size
                    hdr = {"uncompressed_size": u32(d, start + 0x3C),
                           "resource_id": rid, "name": e.name}
                    res = _Res(index=e.index, resource_id=rid, kind="font",
                               name=e.name, flash_start=start, size=size,
                               payload=bytes(d[start + 0x40:start + size]), header=hdr,
                               raw=bytes(d[start:start + size]))
                out = _ft.decode(res)
            except Exception:
                out = None
        cache[rid] = out
        return out
    return decode


def _blit_rgba(buf, W, H, x0, y0, bw, bh, rgba):
    for y in range(bh):
        ty = y0 + y
        if not (0 <= ty < H):
            continue
        srow = y * bw * 4
        row = ty * W * 4
        for x in range(bw):
            tx = x0 + x
            if not (0 <= tx < W):
                continue
            so = srow + x * 4
            a = rgba[so + 3]
            if not a:
                continue
            o = row + tx * 4
            if a == 255:
                buf[o:o + 4] = rgba[so:so + 4]
            else:
                for ci in range(3):
                    buf[o + ci] = (rgba[so + ci] * a + buf[o + ci] * (255 - a)) // 255
                buf[o + 3] = 255


#: PEG ships a fixed 16-entry palette below the application colour table (whose
#: own indices start at 16 -- see _color_table).  Those 16 entries are *not* in
#: the image's Color_Table resource, so any colour index < 16 is resolved from
#: this standard table and every use of it is reported as ``assumed`` in
#: compose()'s meta.  29 of the image's 447 SetColor calls land here.
PEG_BUILTIN_PALETTE = (
    (0x00, 0x00, 0x00), (0x00, 0x00, 0xA8), (0x00, 0xA8, 0x00), (0x00, 0xA8, 0xA8),
    (0xA8, 0x00, 0x00), (0xA8, 0x00, 0xA8), (0xA8, 0x54, 0x00), (0xA8, 0xA8, 0xA8),
    (0x54, 0x54, 0x54), (0x54, 0x54, 0xFC), (0x54, 0xFC, 0x54), (0x54, 0xFC, 0xFC),
    (0xFC, 0x54, 0x54), (0xFC, 0x54, 0xFC), (0xFC, 0xFC, 0x54), (0xFC, 0xFC, 0xFC),
)

#: Fallback for a text widget whose class-level defaults could not be read out of
#: its constructor.  These are the four bytes PegTextBox's initialiser at
#: 0x00361CEC stores at this+0x1C: PCI_NORMAL, PCI_SELECTED, PCI_NTEXT, PCI_STEXT.
PEG_DEFAULT_COLOR_INDICES = (25, 24, 21, 22)

PCI_NORMAL, PCI_SELECTED, PCI_NTEXT, PCI_STEXT = 0, 1, 2, 3

#: Text is reported as low-contrast when |luma(text) - luma(backdrop)| is this or
#: less.  The comparison is inclusive on purpose -- see compose().
LOW_CONTRAST_LUMA = 24


def _color_rgba(fw, index):
    """(rgba, source).  Application colours come from Color_Table; anything below
    16 is PEG's own built-in palette and is flagged."""
    if not isinstance(index, int):
        return None, "none"
    v = fw.colors.get(index)
    if v is not None:
        return rgb565(v), "Color_Table[%d]" % index
    if 0 <= index < 16:
        r, g, b = PEG_BUILTIN_PALETTE[index]
        return (r, g, b, 255), "assumed PEG built-in palette[%d]" % index
    return None, "unknown index %d" % index


def _text_colors(fw, w):
    """(foreground rgba, background rgba, description) for one text widget.

    Explicit ``SetColor(PCI_NTEXT, n)`` calls recovered from the constructor win;
    otherwise the class defaults its own constructor installed are used.
    """
    cols = w.get("colors") or {}
    defs = (fw.default_colors or {}).get(w["kind"]) \
        or (fw.default_colors or {}).get("PegTextBox") \
        or list(PEG_DEFAULT_COLOR_INDICES)
    src = []
    idx_fg = cols.get("%d" % PCI_NTEXT)
    if idx_fg is None:
        idx_fg = defs[PCI_NTEXT] if len(defs) > PCI_NTEXT else None
        if idx_fg is None:                       # class default only partly read
            idx_fg = PEG_DEFAULT_COLOR_INDICES[PCI_NTEXT]
        src.append("PCI_NTEXT from class default")
    else:
        src.append("PCI_NTEXT from SetColor")
    idx_bg = cols.get("%d" % PCI_NORMAL)
    if idx_bg is None:
        idx_bg = (defs[PCI_NORMAL] if defs else None)
        if idx_bg is None:
            idx_bg = PEG_DEFAULT_COLOR_INDICES[PCI_NORMAL]
    fg, fs = _color_rgba(fw, idx_fg)
    bg, _bs = _color_rgba(fw, idx_bg)
    src.append(fs)
    return (fg or (255, 255, 255, 255)), bg, "; ".join(src)


#: Frame-flag values read out of PegWindow::DrawFrame (0x0035CA38): it switches
#: on ``mStyle & 0x1F`` and only two values reach a border draw -- 2 paints a
#: one-pixel border in colour index 0x12, 0x10 paints a five-pixel border in
#: colour index 0x1A.  The remaining bits (0x04/0x08/0x10) select the multi-line
#: 3D bevel, which compose() does not attempt; see the note in its meta.
_FRAME_FLAGS = {0x02: (1, 0x12), 0x10: (5, 0x1A)}


def _fill_index(fw, w):
    """(colour index for PCI_NORMAL, how it was decided) for one container."""
    cols = w.get("colors") or {}
    i = cols.get("%d" % PCI_NORMAL)
    if isinstance(i, int):
        return i, "SetColor(PCI_NORMAL, %d) by the screen's constructor" % i
    i = ((fw.class_colors or {}).get(w["kind"]) or {}).get("%d" % PCI_NORMAL)
    if isinstance(i, int):
        return i, "SetColor(PCI_NORMAL, %d) in %s's own constructor" % (i, w["kind"])
    defs = (fw.default_colors or {}).get(w["kind"])
    if not defs:
        for base in ((fw.classes.get(w["kind"]).chain if fw.classes.get(w["kind"])
                      else []) or []):
            defs = (fw.default_colors or {}).get(base)
            if defs:
                break
    i = defs[PCI_NORMAL] if defs else None
    if isinstance(i, int):
        return i, "%s's constructor default" % w["kind"]
    return None, "no PCI_NORMAL recovered"


def _fill_rect(buf, W, H, rect, rgba):
    x1, y1, x2, y2 = rect
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(W - 1, x2), min(H - 1, y2)
    if x2 < x1 or y2 < y1:
        return 0
    px = bytes(rgba[:4])
    span = px * (x2 - x1 + 1)
    for y in range(y1, y2 + 1):
        o = (y * W + x1) * 4
        buf[o:o + len(span)] = span
    return (x2 - x1 + 1) * (y2 - y1 + 1)


def _border(buf, W, H, rect, rgba, width):
    n = 0
    for k in range(max(1, width)):
        x1, y1, x2, y2 = rect[0] + k, rect[1] + k, rect[2] - k, rect[3] - k
        if x2 < x1 or y2 < y1:
            break
        n += _fill_rect(buf, W, H, [x1, y1, x2, y1], rgba)
        n += _fill_rect(buf, W, H, [x1, y2, x2, y2], rgba)
        n += _fill_rect(buf, W, H, [x1, y1, x1, y2], rgba)
        n += _fill_rect(buf, W, H, [x2, y1, x2, y2], rgba)
    return n


def _tile_into(buf, W, H, rect, bw, bh, rgba):
    """PegWindow::Draw hands the background texture and the window's client rect
    to the screen driver, which repeats the bitmap over that rect and clips to
    it.  Every panel texture in these images is exactly the size of its window,
    so this is a plain blit in practice -- the tiling is only for safety."""
    x1, y1, x2, y2 = rect
    cx1, cy1 = max(0, x1), max(0, y1)
    cx2, cy2 = min(W - 1, x2), min(H - 1, y2)
    if cx2 < cx1 or cy2 < cy1 or bw <= 0 or bh <= 0:
        return 0
    n = 0
    for ty in range(y1, cy2 + 1, bh):
        for tx in range(x1, cx2 + 1, bw):
            for y in range(bh):
                dy = ty + y
                if not (cy1 <= dy <= cy2):
                    continue
                srow, drow = y * bw * 4, dy * W * 4
                for x in range(bw):
                    dx = tx + x
                    if not (cx1 <= dx <= cx2):
                        continue
                    so = srow + x * 4
                    a = rgba[so + 3]
                    if not a:
                        continue
                    o = drow + dx * 4
                    if a == 255:
                        buf[o:o + 4] = rgba[so:so + 4]
                    else:
                        for ci in range(3):
                            buf[o + ci] = (rgba[so + ci] * a
                                           + buf[o + ci] * (255 - a)) // 255
                        buf[o + 3] = 255
                    n += 1
    return n


def _paint_containers(fw, buf, W, H, widgets, dec, own_class=None):
    """Paint every widget that inherits a PEG *window* Draw, in the order PEG
    paints them (parents before their children).

    The rule is taken from the two implementations themselves, not guessed:

      * ``PegTextBox::Draw`` (0x00362004) and ``PegWindow::Draw`` (0x0035C714)
        both call ``DrawFrame(bFill)`` with ``bFill = !(mStyle & 0x40000000)``.
      * ``PegWindow::DrawFrame`` (0x0035CA38) fills the widget rect with
        ``Color_Table[mColors[PCI_NORMAL]]`` when bFill, and draws a border only
        for ``(mStyle & 0x1F) == 2`` or ``== 0x10``.
      * When the window carries a background texture (SetBackgroundTexture,
        vtable slot 44) PegWindow::Draw tiles that bitmap over the client rect
        instead; that is what the dark rounded panels actually are.

    This separates the four reference screens correctly: DeleteUserScreen and
    VersionScreen own extra ``PegWindow`` panels with textures, CalibrationScreen
    and CleaningScreen do not, and every PegTextBox involved has bit 30 set and so
    fills nothing on any of them.
    """
    out = []
    order = sorted(range(len(widgets)),
                   key=lambda i: (widgets[i].get("depth") or 0, i))
    for i in order:
        w = widgets[i]
        rect = w.get("rect")
        if not rect:
            continue
        if fw.frame_classes and w["kind"] not in fw.frame_classes:
            continue
        if own_class and w["kind"] == own_class:
            # a call inside the screen's constructor that resolves back to the
            # screen's own class is the window itself, not a child of it; its
            # backdrop is already the buffer compose() started from
            continue
        style = w.get("style")
        style_src = "the style word the caller passed"
        if not isinstance(style, int):
            style = (fw.class_style or {}).get(w["kind"])
            style_src = "the style %s hands its own PegWindow base" % w["kind"]
        rec = {"index": i, "kind": w["kind"], "rect": list(rect),
               "style": style, "style_source": style_src, "painted": []}
        tex = w.get("background_bitmap")
        if tex and dec is not None:
            try:
                got = dec(tex)
            except Exception:
                got = None
            if got:
                bw, bh, rgba = got
                _tile_into(buf, W, H, rect, bw, bh, rgba)
                rec["painted"].append(
                    "background texture %04X (%dx%d) tiled over the rect, "
                    "SetBackgroundTexture + PegWindow::Draw" % (tex, bw, bh))
                rec["texture"] = tex
                out.append(rec)
                continue
            rec["painted"].append("background texture %04X would not decode" % tex)
        if not isinstance(style, int):
            continue                        # no style recovered: draw nothing
        if not (style & _STYLE_NOFILL_BIT):
            idx, how = _fill_index(fw, w)
            rgba, csrc = _color_rgba(fw, idx)
            if rgba:
                _fill_rect(buf, W, H, rect, rgba)
                rec["painted"].append(
                    "interior filled %s (%s; %s) because mStyle bit 30 is clear"
                    % (tuple(rgba[:3]), how, csrc))
                rec["fill_rgb"] = list(rgba[:3])
            else:
                rec["painted"].append("interior would be filled but %s" % how)
        bw_, ci = _FRAME_FLAGS.get(style & 0x1F, (0, None))
        if ci is not None:
            rgba, csrc = _color_rgba(fw, ci)
            if rgba:
                _border(buf, W, H, rect, rgba, bw_)
                rec["painted"].append("%d-pixel border %s (%s) from mStyle & 0x1F = 0x%02X"
                                      % (bw_, tuple(rgba[:3]), csrc, style & 0x1F))
        if style & 0x1C:
            rec["painted"].append(
                "mStyle & 0x1C = 0x%02X selects PegWindow::DrawFrame's 3D bevel "
                "lines, which are not drawn here" % (style & 0x1C))
        if rec["painted"]:
            out.append(rec)
    return out


def _luma(c):
    return (c[0] * 299 + c[1] * 587 + c[2] * 114) // 1000


def _text_width(fnt, text):
    n = 0
    for ch in text:
        gl = fnt.glyphs.get(ord(ch))
        n += gl.advance if gl is not None else 4
    return n


def _wrap_text(fnt, text, width):
    """PEG's PegTextBox wraps on whitespace; a single over-wide word is not split."""
    out = []
    for para in text.split("\n"):
        words, line = para.split(), ""
        for word in words:
            cand = (line + " " + word) if line else word
            if line and _text_width(fnt, cand) > width:
                out.append(line)
                line = word
            else:
                line = cand
        out.append(line)
    return [x for x in out] or [""]


def _justify(kind, style):
    """(horizontal justification, evidence) for a widget's text.

    PegPrompt::Draw at 0x0036E2F4 tests the style word directly::

        tst style,#0x40 -> x = client.x1 + inset            (left)
        tst style,#0x20 -> x = client.x2 - textwidth - 1    (right)
        neither         -> x = x1 + ((x2-x1+1) - textwidth)/2   (centred)

    PegTextBox's virtual-origin helper at 0x00362188 uses 0x20 for right and
    0x80 for centred -- and its constructor at 0x00361CA4 unconditionally ORs
    0x80 into the style before handing it to PegThing, so a PegTextBox is always
    horizontally centred no matter what the screen asked for.
    """
    s = style if isinstance(style, int) else 0
    if kind == "PegTextBox":
        return "center", "PegTextBox ctor 0x00361CAC ORs 0x80 (centre) into the style"
    if kind in ("PegPrompt", "PegMenuButton", "PegEditField", "PegCheckBox"):
        if s & 0x40:
            return "left", "style & 0x40 (PegPrompt::Draw 0x0036E2F4)"
        if s & 0x20:
            return "right", "style & 0x20 (PegPrompt::Draw 0x0036E338)"
        return "center", "no 0x40/0x20 in style (PegPrompt::Draw 0x0036E380)"
    return "left", "approximate: %s's Draw() was not decoded" % kind


def _draw_text(buf, W, H, fnt, text, rect, color, justify="left", vjustify="center",
               clip=None, under=None):
    """Draw ``text`` inside the INCLUSIVE rect ``[x1,y1,x2,y2]`` (width x2-x1+1).

    Returns the number of glyphs that actually put ink on the buffer.

    ``under``, when a list, collects ``[sum r, sum g, sum b, n]`` of what was on
    the buffer at every fully-opaque glyph pixel *before* it was overwritten.
    That is the backdrop the reader actually sees the letters against, which is a
    far better contrast test than averaging the whole rect: these labels are
    right-justified inside rects up to 440px wide, so a rect-wide mean is mostly
    pixels no glyph ever touches.
    """
    if not fnt or not text:
        return 0
    x1, y1, x2, y2 = rect
    cx1, cy1, cx2, cy2 = clip if clip else (x1, y1, x2, y2)
    box_w = x2 - x1 + 1
    box_h = y2 - y1 + 1
    cell = max(1, fnt.cell_height)
    lines = _wrap_text(fnt, text, box_w) if justify == "center" and "\n" in text \
        else _wrap_text(fnt, text, box_w)
    total = cell * len(lines)
    if vjustify == "center":
        top = y1 + (box_h - total) // 2
    elif vjustify == "bottom":
        top = y2 + 1 - total
    else:
        top = y1
    drawn = 0
    r, g, b = color[0], color[1], color[2]
    for li, line in enumerate(lines):
        tw = _text_width(fnt, line)
        if justify == "center":
            pen_x = x1 + (box_w - tw) // 2
        elif justify == "right":
            pen_x = x2 - tw
        else:
            pen_x = x1
        pen_y = top + li * cell
        for ch in line:
            gl = fnt.glyphs.get(ord(ch))
            if gl is None:
                pen_x += 4
                continue
            gx, gy = pen_x, pen_y + gl.y_offset
            if gl.width and gl.height and gl.bitmap:
                ink = False
                for yy in range(gl.height):
                    ty = gy + yy
                    if not (cy1 <= ty <= cy2) or not (0 <= ty < H):
                        continue
                    src = yy * gl.width
                    if src + gl.width > len(gl.bitmap):
                        break
                    for xx in range(gl.width):
                        tx = gx + xx
                        if not (cx1 <= tx <= cx2) or not (0 <= tx < W):
                            continue
                        a = gl.bitmap[src + xx]
                        if not a:
                            continue
                        o = (ty * W + tx) * 4
                        if under is not None and a == 255:
                            under[0] += buf[o]
                            under[1] += buf[o + 1]
                            under[2] += buf[o + 2]
                            under[3] += 1
                        buf[o] = (r * a + buf[o] * (255 - a)) // 255
                        buf[o + 1] = (g * a + buf[o + 1] * (255 - a)) // 255
                        buf[o + 2] = (b * a + buf[o + 2] * (255 - a)) // 255
                        buf[o + 3] = 255
                        ink = True
                if ink:
                    drawn += 1
            pen_x += gl.advance
    return drawn


def _mean_rgb(buf, W, H, rect):
    x1, y1, x2, y2 = rect
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(W - 1, x2), min(H - 1, y2)
    if x2 < x1 or y2 < y1:
        return None
    r = g = b = n = 0
    ys = range(y1, y2 + 1, max(1, (y2 - y1 + 1) // 8))
    xs = range(x1, x2 + 1, max(1, (x2 - x1 + 1) // 8))
    for y in ys:
        for x in xs:
            o = (y * W + x) * 4
            r += buf[o]; g += buf[o + 1]; b += buf[o + 2]; n += 1
    return (r // n, g // n, b // n, 255) if n else None


def _resolve_font(fw, screen, w, by_index, kind_font, global_kind_font, any_font):
    """(resource id, how it was decided) for one text widget.

    Order: the widget's own SetFont; the nearest ancestor's; the screen's; the
    font every other widget of the same kind on this screen uses; the font that
    kind uses image-wide; finally any decodable font.  Everything past the first
    two is an approximation and says so, so the GUI can mark it.
    """
    rid = w.get("font_resource")
    if rid:
        return rid, "SetFont on this widget (font id %s)" % w.get("font_id")
    p, guard = w.get("parent", -1), 0
    while isinstance(p, int) and 0 <= p < len(by_index) and guard < 16:
        anc = by_index[p]
        if anc.get("font_resource"):
            return anc["font_resource"], "inherited from parent widget %d" % p
        p, guard = anc.get("parent", -1), guard + 1
    scr = (screen.get("fonts") or {}).get("screen") or {}
    if scr.get("resource"):
        return scr["resource"], "the screen's own SetFont"
    if kind_font.get(w["kind"]):
        return kind_font[w["kind"]], \
            "approximate: the font every other %s on this screen uses" % w["kind"]
    if global_kind_font.get(w["kind"]):
        return global_kind_font[w["kind"]], \
            "approximate: the font %s uses image-wide" % w["kind"]
    return any_font, "approximate: no font recoverable, smallest decodable font used"


def _kind_font_modes(screens):
    from collections import Counter
    cnt = {}
    for s in screens:
        for w in s["widgets"]:
            if w.get("font_resource"):
                cnt.setdefault(w["kind"], Counter())[w["font_resource"]] += 1
    return {k: c.most_common(1)[0][0] for k, c in cnt.items()}


def _outline(buf, W, H, rect, color):
    x1, y1, x2, y2 = rect
    for x in range(max(0, x1), min(W, x2 + 1)):
        for y in (y1, y2):
            if 0 <= y < H:
                o = (y * W + x) * 4
                buf[o:o + 4] = bytes(color)
    for y in range(max(0, y1), min(H, y2 + 1)):
        for x in (x1, x2):
            if 0 <= x < W:
                o = (y * W + x) * 4
                buf[o:o + 4] = bytes(color)


def compose(src, screen, decode_bitmap=None, background=None, draw_text=True,
            debug_boxes=False):
    """Draw the recovered screen: background texture, then every widget bitmap at
    its recovered rect, then every recovered string in the font, colour and
    justification the constructor actually asked for.

    ``debug_boxes`` outlines every widget rect and labels it ``index:kind`` --
    green where the rect came from the caller, amber where it came from a class
    default, red where the text turned out to be invisible against what is
    already on the buffer.

    This is a *reconstruction*, not a screenshot -- see caveat (g) in the module
    docstring.  ``meta["text"]`` carries one entry per drawn string saying which
    font, colour and justification were used and how each was decided, so nothing
    approximate is presented as if it were recovered.
    Returns ``fwres.types.DecodedImage`` when importable, else a tuple.
    """
    fw = analyze(src)
    W = min(max(int(fw.geometry.get("width", 480)), 1), MAX_DIM)
    H = min(max(int(fw.geometry.get("height", 272)), 1), MAX_DIM)
    if background is None:
        bg = fw.colors.get(0x19)
        background = rgb565(bg) if bg is not None else (32, 32, 32, 255)
    buf = bytearray(bytes(background) * (W * H))
    dec = decode_bitmap or _default_bitmap_decoder(fw)
    fdec = _default_font_decoder(fw) if draw_text else None
    drawn = skipped = texts = 0

    if dec is not None and screen.get("background_bitmap"):
        got = None
        try:
            got = dec(screen["background_bitmap"])
        except Exception:
            got = None
        if got:
            bw, bh, rgba = got
            for ty in range(0, H, max(bh, 1)):
                for tx in range(0, W, max(bw, 1)):
                    _blit_rgba(buf, W, H, tx, ty, bw, bh, rgba)
            drawn += 1

    # Container backgrounds go down before any widget bitmap, because PEG paints
    # a window and then its children (PegWindow::Draw ends with DrawChildren).
    containers = _paint_containers(fw, buf, W, H, screen["widgets"], dec,
                                   own_class=screen.get("name"))
    drawn += sum(1 for c in containers if c.get("texture"))

    check_label_x = {}
    if dec is not None:
        for w in screen["widgets"]:
            if not (w["rect"] and w["bitmaps"]):
                skipped += 1
                continue
            try:
                got = dec(w["bitmaps"][0])
            except Exception:
                got = None
            if not got:
                skipped += 1
                continue
            bw, bh, rgba = got
            x, y = w["rect"][:2]
            if w["kind"] == "PegCheckBox":
                # PegCheckBox::Draw (GC2E 0x329CCC): the box 3 px in, centred
                # vertically; its label starts 10 px after the box's width
                y = (y + w["rect"][3]) // 2 - bh // 2
                check_label_x[w["index"]] = x + bw + 10
                x += 3
            _blit_rgba(buf, W, H, x, y, bw, bh, rgba)
            drawn += 1

    # PegPrompt::Draw (1.19.4 0x36E190) fills its rect with its normal colour
    # unless style bit 30 is set, over whatever its parent drew; & 0x1F == 2
    # adds a thin black edge.  Only for prompts the caller marked: the dark
    # boxes round `node:` and `ID:` in a Z-Wave row.
    for w in screen["widgets"]:
        st = w.get("style")
        if w.get("box") and w["rect"] and isinstance(st, int) and (
                not st & _STYLE_NOFILL_BIT):
            rgba, _src = _color_rgba(fw, _fill_index(fw, w)[0])
            if rgba:
                _fill_rect(buf, W, H, w["rect"], rgba)
                if st & 0x1F == 2:
                    _border(buf, W, H, w["rect"], _color_rgba(fw, 0x12)[0], 1)

    from collections import Counter
    widgets = screen["widgets"]
    text_meta, low_contrast, unplaced = [], [], []
    approx_font = 0
    min_delta = None

    if fdec is not None:
        # per-screen and image-wide modal font for each widget kind, used only
        # when the widget itself never got a SetFont
        kind_font = {}
        cnt = {}
        for w in widgets:
            if w.get("font_resource"):
                cnt.setdefault(w["kind"], Counter())[w["font_resource"]] += 1
        for k, c in cnt.items():
            kind_font[k] = c.most_common(1)[0][0]
        global_kind_font = _kind_font_modes(fw.screens)
        any_font = None
        for e in fw.img.entries():
            r = getattr(e, "resource_id", None)
            if isinstance(r, int) and FONT_RID_BASE <= r < RID_STRING_TABLE:
                if fdec(r) is not None:
                    any_font = r
                    break

        for w in widgets:
            body = [s["text"] for s in w["strings"] if s["text"]]
            if not body:
                continue
            if w.get("assigned_to") is not None:
                continue                      # already drawn on the widget it fed
            if not w["rect"]:
                unplaced.append({"index": w["index"], "kind": w["kind"],
                                 "text": body,
                                 "why": "no rect recovered for this widget"})
                continue
            rid, fsrc = _resolve_font(fw, screen, w, widgets, kind_font,
                                      global_kind_font, any_font)
            fnt = fdec(rid) if rid else None
            if fnt is None:
                unplaced.append({"index": w["index"], "kind": w["kind"],
                                 "text": body, "why": "no decodable font (%s)" % fsrc})
                continue
            if fsrc.startswith("approximate"):
                approx_font += 1
            fg, _bg, csrc = _text_colors(fw, w)
            # An explicit per-widget `justify` wins over the style-word default.
            # It is set only by run-time row controls whose list-row label the
            # panel left-aligns even though it is a PegTextBox (see
            # `_append_row_controls`); every other widget keeps the decoded rule.
            if w.get("justify") in ("left", "right", "center"):
                just, jsrc = w["justify"], "explicit per-widget justify override"
            else:
                just, jsrc = _justify(w["kind"], w.get("style"))
            rect = w["rect"]
            if w["index"] in check_label_x:
                rect = [check_label_x[w["index"]]] + list(rect[1:])
                just, jsrc = "left", "PegCheckBox::Draw"
            acc = [0, 0, 0, 0]
            n = _draw_text(buf, W, H, fnt, " ".join(body), rect, fg,
                           justify=just, vjustify="center", under=acc)
            texts += n
            if acc[3]:
                under = (acc[0] // acc[3], acc[1] // acc[3], acc[2] // acc[3], 255)
                usrc = "sampled at the %d opaque glyph pixels" % acc[3]
            else:
                under = _mean_rgb(buf, W, H, w["rect"])
                usrc = "mean of the whole rect (no opaque glyph pixel landed)"
            delta = None if under is None else abs(_luma(fg) - _luma(under))
            # <= not <, so a delta sitting exactly on the threshold is reported.
            faint = delta is not None and delta <= LOW_CONTRAST_LUMA
            if faint:
                low_contrast.append({"index": w["index"], "kind": w["kind"],
                                     "text": body, "rect": w["rect"],
                                     "text_rgb": list(fg[:3]),
                                     "under_rgb": list(under[:3]),
                                     "luma_delta": delta,
                                     "under_source": usrc,
                                     "threshold": LOW_CONTRAST_LUMA,
                                     "why": "text colour matches what is already "
                                            "drawn there; it will be invisible"})
            if delta is not None:
                min_delta = delta if min_delta is None else min(min_delta, delta)
            text_meta.append({"index": w["index"], "kind": w["kind"],
                              "text": body, "rect": w["rect"], "glyphs": n,
                              "font_resource": rid, "font_source": fsrc,
                              "color_rgb": list(fg[:3]), "color_source": csrc,
                              "under_rgb": None if under is None else list(under[:3]),
                              "luma_delta": delta,
                              "justify": just, "justify_source": jsrc,
                              "vertical": "centred in the inclusive rect "
                                          "(PegPrompt::Draw 0x0036E2BC)"})

    if debug_boxes:
        lab = None
        if fdec is not None:
            for r in (0x3003, 0x3000, 0x3001):
                lab = fdec(r)
                if lab is not None:
                    break
        faint_ix = {d["index"] for d in low_contrast}
        seen_corner = {}
        for w in widgets:
            if not w["rect"]:
                continue
            col = (255, 64, 64, 255) if w["index"] in faint_ix else (
                (0, 255, 96, 255) if w.get("rect_source") == "caller"
                else (255, 192, 0, 255))
            _outline(buf, W, H, w["rect"], col)
            if lab is not None:
                x1, y1, x2, y2 = w["rect"]
                # stagger labels of widgets that share a corner so they stay legible
                row = seen_corner.get((x1 // 24, y1 // 6), 0)
                seen_corner[(x1 // 24, y1 // 6)] = row + 1
                ly = y1 + 1 + row * lab.cell_height
                name = w["kind"]
                name = name[3:] if name.startswith("Peg") else name
                _draw_text(buf, W, H, lab, "%d:%s" % (w["index"], name),
                           [x1 + 1, ly, x2, ly + lab.cell_height - 1],
                           col, justify="left", vjustify="top",
                           clip=[0, 0, W - 1, H - 1])

    meta = {"source": "fwres.screens.compose", "screen": screen["name"],
            "widgets_drawn": drawn, "widgets_skipped": skipped,
            "glyphs_drawn": texts, "text_rendered": bool(texts),
            "strings_drawn": len(text_meta),
            "strings_unplaced": unplaced,
            "containers": containers,
            "container_rule": "PegTextBox::Draw / PegWindow::Draw call "
                              "DrawFrame(!(mStyle & 0x40000000)); DrawFrame fills "
                              "with Color_Table[mColors[PCI_NORMAL]] and borders "
                              "only for (mStyle & 0x1F) in {2, 0x10}; a window "
                              "with a SetBackgroundTexture bitmap gets that "
                              "tiled over its rect instead",
            "approximate_fonts": approx_font,
            "low_contrast_threshold": LOW_CONTRAST_LUMA,
            "min_luma_delta": min_delta,
            "low_contrast_text": low_contrast,
            "background_bitmap": screen.get("background_bitmap"),
            "text": text_meta,
            "rect_convention": "inclusive: width = x2-x1+1, height = y2-y1+1",
            "text_alignment": "PegPrompt/PegTextBox justification decoded from "
                              "their Draw()/virtual-origin code; other kinds are "
                              "left-aligned and say so per string",
            "colors": "PCI_NTEXT (SetColor index 2) via Color_Table; indices < 16 "
                      "come from PEG's built-in palette and are flagged as assumed",
            "note": "static reconstruction from constructor calls; no Draw() "
                    "overrides, so mutually exclusive states of the same button "
                    "are all drawn on top of each other"}
    try:
        from fwres.types import DecodedImage
        return DecodedImage(width=W, height=H, rgba=bytes(buf), meta=meta)
    except Exception:
        return (W, H, bytes(buf), meta)


def to_png(image):
    """Minimal RGBA8888 PNG writer (zlib only)."""
    if hasattr(image, "rgba"):
        w, h, rgba = image.width, image.height, image.rgba
    else:
        w, h, rgba = image[0], image[1], image[2]
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        raw += rgba[y * w * 4:(y + 1) * w * 4]

    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + chunk(b"IEND", b""))


def dump_json(src, path):
    fw = analyze(src)
    ok, flat, n = fw.bitmap_bias_fit
    doc = {
        "geometry": fw.geometry,
        "bitmap_id_map": {"split": fw.bitmap_id_split, "bias_low": fw.bitmap_id_bias_low,
                          "bias_high": fw.bitmap_id_bias, "evidence": fw.bitmap_evidence},
        "bitmap_bias_check": {"piecewise": ok, "single_bias": flat, "samples": n},
        "font_id_bias": fw.font_id_bias,
        "string_id_range": [fw.string_bias, fw.string_hi],
        "string_evidence": fw.string_evidence,
        "string_table_entries": len(fw.strings),
        "colors": {"%d" % k: "0x%04X" % v for k, v in sorted(fw.colors.items())},
        "vtable_slots": {"add": fw.slot_add, "set_font": fw.slot_setfont,
                         "set_background_texture": fw.slot_texture,
                         "evidence": fw.slot_evidence},
        "n_classes": len(fw.class_list),
        "screens": [describe(s) for s in fw.screens],
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    return path


# ---------------------------------------------------------------------------
# top-level screen build
# ---------------------------------------------------------------------------


def _child_field_provider(fw, prop):
    """``ctor -> {member offset: that ctor's own object index}`` for every widget a
    constructor parks in one of its own members.

    Evidence: TitleControl's constructor at 0x0039E560 does
    ``bl PegPrompt ; str r0,[r4,#0x9c]`` then ``bl PegPrompt ; str r0,[r4,#0xa0]``
    then ``bl IconStatusControl ; str r0,[r4,#0xa4]``, and every screen that owns a
    title reaches back through ``[title,#0x9c]`` to call SetText on the first
    prompt.  Recovering the map is what lets the resolved string find its widget.
    """
    cache = {}
    depth = [0]

    def provider(ctor):
        if ctor in cache:
            return cache[ctor]
        cache[ctor] = {}                      # also breaks constructor recursion
        if not (fw.code_lo <= ctor < fw.code_hi) or depth[0] >= 4:
            return cache[ctor]
        cls = fw.fn2class.get(ctor)
        if not cls:
            return cache[ctor]
        depth[0] += 1
        try:
            tr = prop.run(ctor, _fn_end(fw, prop, ctor))
        except Exception:
            return cache[ctor]
        finally:
            depth[0] -= 1
        out = {}
        for off, v in (tr.fields or {}).items():
            if isinstance(v, tuple) and v and v[0] == "obj" and v[1] and off >= 0:
                out[off] = v[1]
        cache[ctor] = out
        return out
    return provider


def _build_screens(fw):
    ctor2sid = {v: k for k, v in fw.screen_ctors.items()}
    prop = _Prop(fw.data, fw.code_lo, fw.code_hi)
    W = fw.geometry.get("width", 480)
    H = fw.geometry.get("height", 272)

    fw.sigs, fw.class_rect, fw.class_style, fw.class_colors = _infer_signatures(fw, prop)
    WIDGET_SIGS.clear()
    WIDGET_SIGS.update(fw.sigs)
    prop.child_fields = _child_field_provider(fw, prop)

    resname = {}
    for e in fw.img.entries():
        rid = getattr(e, "resource_id", None)
        if rid is not None:
            resname.setdefault(rid, getattr(e, "name", "?"))

    traces = {}
    for c in _screen_classes(fw):
        ctor = _pick_ctor(c, ctor2sid)
        if ctor is None:
            traces[c.name] = (None, None)
            continue
        try:
            tr = _run_class(fw, prop, ctor)
            binds = _solve_origin(tr.self_rect, W, H)
            if binds:
                tr2 = _run_class(fw, prop, ctor, binds=binds)
                tr2["origin_binds"] = binds
                tr = tr2
        except Exception:
            tr = None
        traces[c.name] = (ctor, tr)

    if fw.slot_add is None:
        fw.slot_add = _discover_add_slot(fw, traces)

    samples = []
    for _name, (_ctor, tr) in traces.items():
        if tr is None:
            continue
        for call in tr.calls:
            kind = _class_of_call(fw, call["target"])
            sig = fw.sigs.get(kind)
            r = _rect_ints(call["rect"]) if call["rect_fresh"] else None
            if not sig or r is None:
                continue
            for i, role in enumerate(sig, start=1):
                if role == "bitmap" and i < len(call["args"]) \
                        and isinstance(call["args"][i], int) and call["args"][i]:
                    samples.append((call["args"][i], r))
                    break
    fw.bitmap_bias_fit = _fit_bitmap_bias(fw, samples)

    screens = []
    for c in _screen_classes(fw):
        ctor, tr = traces[c.name]
        try:
            screens.append(_make_screen(fw, prop, c, ctor, tr, ctor2sid, resname, W, H))
        except Exception as exc:                              # never break the GUI
            fw.notes.append("%s: %s" % (c.name, exc))
            screens.append(ScreenInfo(
                name=c.name, screen_id=ctor2sid.get(ctor), self_rect=None,
                self_rect_expr=None, origin_solved=False, sizeof=None,
                ctor=ctor or 0, type_info=c.type_info, vtable=c.vtable,
                base_chain=c.chain[1:], layout_source="analysis failed: %s" % exc,
                background_bitmap=None, background_name=None, fonts={}, colors={},
                widgets=[], bitmaps=[], bitmap_names=[], strings=[],
                confidence=0.0, n_ctor_calls=0, n_base_calls=0, n_unresolved_calls=0))
    _inherit_base_widgets(fw, screens, resname)
    screens.sort(key=lambda s: (s.screen_id is None, s.screen_id or 0, s.name))
    return screens


def _inherit_base_widgets(fw, screens, resname, rounds=3):
    """Give every subclass the widgets its base-class constructor built.

    A derived window's constructor calls its base's constructor on the same
    `this`, so the base's widgets really are on screen.  ADCDialog does this for
    its seven subclasses; without it PhoneTestScreen, GSMTestScreen, EBTestScreen
    and ImageSensorAuthorizationScreen come back empty.
    """
    by = {s.name: s for s in screens}
    for _ in range(rounds):
        changed = False
        for s in screens:
            if s.get("_inherited") or not s.get("inherited_from"):
                continue
            base = by.get(s["inherited_from"][0])
            if base is None or base is s or base.get("inherited_from"):
                continue
            if not base["widgets"]:
                s["_inherited"] = True
                continue
            add = copy.deepcopy(base["widgets"])
            n = len(add)
            for w in add:
                w["note"] = (w["note"] + "; " if w["note"] else "") +                     "inherited from base class %s" % base["name"]
            for w in s["widgets"]:
                w["index"] += n
                if w["parent"] >= 0:
                    w["parent"] += n
                w["children"] = [i + n for i in w["children"]]
            s["widgets"] = add + s["widgets"]
            if base.get("background_bitmap") and not s.get("background_bitmap"):
                s["background_bitmap"] = base["background_bitmap"]
                s["background_name"] = base.get("background_name")
            seen = set(s["bitmaps"])
            s["bitmaps"] = [b for b in base["bitmaps"] if b not in seen] + s["bitmaps"]
            s["bitmap_names"] = [resname.get(b, "?") for b in s["bitmaps"]]
            sids = {x["id"] for x in s["strings"]}
            s["strings"] = [x for x in base["strings"] if x["id"] not in sids] + s["strings"]
            placed = [x for x in s["widgets"] if x["rect"]]
            known = [x for x in s["widgets"] if x["typed"]]
            tot = len(s["widgets"])
            if tot:
                s["confidence"] = round(min(1.0, 0.25 + 0.45 * (len(known) / tot)
                                            + 0.30 * (len(placed) / max(1, len(known)))), 2)
            s["_inherited"] = True
            changed = True
        if not changed:
            break
    for s in screens:
        s.pop("_inherited", None)


# ---------------------------------------------------------------------------
# self test
# ---------------------------------------------------------------------------

_SAMPLES = [
    ("GC2 1.19.4",   "orig/GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin"),
    ("GC2e 1.24",    "orig/GC2e_cp1_arm7_PRODUCTION_18620_V1.24_en-US.bin"),
    ("GC2 1.19.3.1", "orig/cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin"),
]

_RENDER = ("HomeScreen", "SecurityScreen", "ZWaveToolboxScreen",
           "ThermostatScreen", "ThermostatActionScreen", "ToolboxScreen1",
           "SecurityMenuScreen", "PhoneTestScreen", "AlphaKeypadScreen",
           "NumericKeypadScreen", "SystemHistoryScreen", "UsersScreen")


def _robustness(path):
    """Malformed input must never raise out of the public API."""
    out = []
    with open(path, "rb") as fh:
        good = bytearray(fh.read())

    def probe(tag, data):
        try:
            fw = analyze(bytes(data))
            ss = list_screens(bytes(data))
            n = len(ss)
            if ss:
                describe(ss[0])
                compose(bytes(data), ss[0], draw_text=False)
            out.append("  ok    %-34s -> %d screens" % (tag, n))
        except ValueError as exc:
            out.append("  ok    %-34s -> ValueError: %s" % (tag, str(exc)[:44]))
        except Exception as exc:
            out.append("  FAIL  %-34s -> %s: %s" % (tag, type(exc).__name__, str(exc)[:44]))

    # 1. truncated image
    probe("truncated to 0x9000", bytes(good[:0x9000]) + bytes(len(good) - 0x9000))
    # 2. no records at all
    probe("manifest count = 0", bytes(good[:0x800C]) + b"\x00\x00" + bytes(good[0x800E:]))
    # 3. zero-length UI record
    z = bytearray(good)
    for i in range(u16(z, 0x800C)):
        o = 0x8010 + 0x20 * i
        if u16(z, o) == RID_UI:
            struct.pack_into("<I", z, o + 8, 0)
            break
    probe("UI record size = 0", bytes(z))
    # 4. absurd dimensions in every bitmap header
    z = bytearray(good)
    for i in range(u16(z, 0x800C)):
        o = 0x8010 + 0x20 * i
        rid = u16(z, o)
        if BITMAP_RID_BASE <= rid < FONT_RID_BASE:
            st = u32(z, o + 4)
            if st + 0x50 < len(z):
                struct.pack_into("<HH", z, st + 0x42, 0xFFFF, 0xFFFF)
    probe("bitmap dims = 0xFFFF", bytes(z))
    # 5. garbage UI .data descriptor
    z = bytearray(good)
    for i in range(u16(z, 0x800C)):
        o = 0x8010 + 0x20 * i
        if u16(z, o) == RID_UI:
            st = u32(z, o + 4)
            struct.pack_into("<IIII", z, st + 0x60, 0, 0, 0xFFFFFFF0, 0xFFFFFFFF)
            break
    probe("UI .data descriptor bogus", bytes(z))
    # 6. a list[Resource] with impossible offsets
    class _R:
        pass
    rs = []
    for rid, start, size in ((RID_UI, 0x7FFFFF00, 0x1000), (RID_UI_EXTENSION, -5, 8)):
        r = _R(); r.resource_id = rid; r.flash_start = start; r.size = size
        r.payload = b""; r.raw = b""; r.name = "x"; r.index = 0
        rs.append(r)
    try:
        analyze(rs)
        out.append("  FAIL  %-34s -> no error raised" % "impossible list[Resource]")
    except (ValueError, TypeError) as exc:
        out.append("  ok    %-34s -> %s" % ("impossible list[Resource]",
                                            type(exc).__name__))
    except Exception as exc:
        out.append("  FAIL  %-34s -> %s" % ("impossible list[Resource]",
                                            type(exc).__name__))
    # 7. random byte corruption inside the UI code and .data, 20 rounds
    import random
    rng = random.Random(0xC0FFEE)
    bad = 0
    for _ in range(20):
        z = bytearray(good)
        for _ in range(400):
            o = rng.randrange(0x337000, 0x48686C)
            z[o] = rng.randrange(256)
        try:
            fw = analyze(bytes(z))
            ss = list_screens(bytes(z))
            if ss:
                describe(ss[0])
                widget_tree(ss[0])
                compose(bytes(z), ss[len(ss) // 2], draw_text=True)
        except (ValueError, TypeError):
            pass
        except Exception as exc:
            bad += 1
            out.append("  FAIL  fuzz round -> %s: %s" % (type(exc).__name__, str(exc)[:50]))
    out.append("  %s  %-34s -> %d/20 rounds raised"
               % ("ok  " if not bad else "FAIL", "400 random bytes in UI code/data", bad))
    # 8. rect components forced absurd: compose must clip, not allocate
    p1 = os.path.join(_ROOT, _SAMPLES[0][1])
    try:
        with open(p1, "rb") as fh:
            fwx = analyze(fh.read())
        s = dict(fwx.screens[0])
        s["widgets"] = [dict(w) for w in s["widgets"]]
        for w in s["widgets"]:
            w["rect"] = [-100000, -100000, 100000, 100000]
        compose(p1, s, draw_text=True)
        out.append("  ok    %-34s -> clipped" % "widget rects +-100000")
    except Exception as exc:
        out.append("  FAIL  %-34s -> %s" % ("widget rects +-100000", type(exc).__name__))
    return out


def _selftest():
    grand = []
    for tag, rel in _SAMPLES:
        path = os.path.join(_ROOT, rel)
        if not os.path.exists(path):
            print("skip %s (missing %s)" % (tag, rel))
            continue
        with open(path, "rb") as fh:
            img = Image(fh.read())
        fw = analyze(img)
        print("=" * 78)
        print("%s  %s" % (tag, os.path.basename(path)))
        print("  UI code   %08X-%08X   UI .data %08X-%08X -> RAM %08X"
              % (fw.code_lo, fw.code_hi, fw.data_lo, fw.data_hi, fw.ram_base))
        g = fw.geometry
        print("  panel     %dx%d @%dbpp, fb=%s  (%s)"
              % (g.get("width", 0), g.get("height", 0), g.get("bits_per_pixel", 0),
                 "0x%08X" % g["framebuffer"] if g.get("framebuffer") else "?",
                 g.get("evidence", "")))
        print("  classes   %d   (PegWindow-derived: %d)"
              % (len(fw.class_list), len(_screen_classes(fw))))
        if fw.screen_table:
            print("  dispatch  jump table @%08X, base %08X, %d slots (id 0 = default)"
                  % fw.screen_table)
        print("  slots     Add=%s  SetFont=%s  SetBackgroundTexture=%s   %s"
              % (fw.slot_add, fw.slot_setfont, fw.slot_texture,
                 " ".join("%s:%s" % kv for kv in sorted(fw.slot_evidence.items()))))
        print("  bitmaps   %d;  %s" % (len(fw.bitmap_dims), fw.bitmap_evidence))
        ok, flat, n = fw.bitmap_bias_fit
        print("            rect==bitmap-size check: piecewise %d/%d (%.1f%%), "
              "single-bias-%d %d/%d (%.1f%%)"
              % (ok, n, 100.0 * ok / max(n, 1), fw.bitmap_id_bias, flat, n,
                 100.0 * flat / max(n, 1)))
        print("  fonts     id bias 0x%X -> %s"
              % (fw.font_id_bias,
                 ", ".join("0x%02X=%04X" % (i, font_resource_id(fw, i))
                           for i in range(fw.font_id_bias, fw.font_id_bias + 5)
                           if font_resource_id(fw, i))))
        print("  strings   %d entries, ids %d..%d;  %s"
              % (len(fw.strings), fw.string_bias, fw.string_hi, fw.string_evidence))
        print("  colours   %d entries from Color_Table; text 0x15=%s bg 0x19=%s"
              % (len(fw.colors), rgb565(fw.colors.get(0x15, 0))[:3],
                 rgb565(fw.colors.get(0x19, 0))[:3]))
        print("  sigs      %d constructor signatures (%d seeded, %d inferred)"
              % (len(fw.sigs), len(WIDGET_SIGS_SEED),
                 len(fw.sigs) - len([k for k in WIDGET_SIGS_SEED if k in fw.sigs])))

        nav = [s for s in fw.screens if s.screen_id is not None]
        oth = [s for s in fw.screens if s.screen_id is None]
        tot_w = sum(len(s.widgets) for s in fw.screens)
        placed = sum(1 for s in fw.screens for w in s.widgets if w.rect)
        typed = sum(1 for s in fw.screens for w in s.widgets if w.typed)
        unres = sum(s.n_unresolved_calls for s in fw.screens)
        nav_w = sum(len(s.widgets) for s in nav)
        nav_p = sum(1 for s in nav for w in s.widgets if w.rect)
        nav_t = sum(1 for s in nav for w in s.widgets if w.typed)
        nav_bg = sum(1 for s in nav if s.background_bitmap)
        nav_f = sum(1 for s in nav if s.fonts.get("screen")
                    or any(w.font_id for w in s.widgets))
        wf = sum(1 for s in fw.screens for w in s.widgets if w.font_id)
        from collections import Counter as _C
        fcnt = _C(w.font_resource for s in fw.screens for w in s.widgets
                  if w.font_resource)
        nav_zero = [s.name for s in nav if not any(w.rect for w in s.widgets)]
        parented = sum(1 for s in fw.screens for w in s.widgets if w.parent >= 0)
        nstr = sum(len(s.strings) for s in fw.screens)
        nunres_str = sum(1 for s in fw.screens for x in s.strings if x["text"] is None)
        confs = sorted(s.confidence for s in nav)
        mean = sum(confs) / max(len(confs), 1)
        med = confs[len(confs) // 2] if confs else 0.0
        print("  screens   %d navigable + %d other window classes" % (len(nav), len(oth)))
        print("  widgets   ALL: %d constructed, %d typed, %d placed, %d nested "
              "under another widget" % (tot_w, typed, placed, parented))
        print("            NAV: %d constructed, %d typed (%.0f%%), %d placed (%.0f%% of typed)"
              % (nav_w, nav_t, 100.0 * nav_t / max(nav_w, 1), nav_p,
                 100.0 * nav_p / max(nav_t, 1)))
        print("            %d unresolved calls; %d string refs, %d unresolved"
              % (unres, nstr, nunres_str))
        print("            %d/%d navigable screens have a background texture, "
              "%d select a font" % (nav_bg, len(nav), nav_f))
        print("            %d widgets carry an explicit SetFont: %s"
              % (wf, ", ".join("%04X x%d" % kv for kv in sorted(fcnt.items()))))
        src = _C(w.sig_source for s in fw.screens for w in s.widgets)
        print("            typing source: %s"
              % ", ".join("%s %d" % kv for kv in sorted(src.items())))
        kinds = _C(w.kind for s in fw.screens for w in s.widgets)
        print("            widget classes: %s"
              % ", ".join("%s %d" % kv for kv in kinds.most_common(8)))
        print("  confidence mean %.2f median %.2f; %d/%d >= 0.80; screens with no "
              "placed widget: %d %s"
              % (mean, med, sum(1 for x in confs if x >= 0.80), len(confs),
                 len(nav_zero), nav_zero if nav_zero else ""))
        grand.append((tag, len(nav), nav_w, nav_t, nav_p, mean, len(nav_zero)))

        print()
        print("   id  screen                                   wdg place  conf  bmps strs fnt bg")
        print("   --  --------------------------------------- ---- -----  ----  ---- ---- --- --")
        for s in fw.screens:
            pl = sum(1 for w in s.widgets if w.rect)
            f = (s.fonts.get("screen") or {}).get("resource")
            if f is None:
                fs = [w.font_resource for w in s.widgets if w.font_resource]
                f = max(set(fs), key=fs.count) if fs else None
            print("  %3s  %-39s %4d %5d  %.2f  %4d %4d %3s %2s"
                  % ("-" if s.screen_id is None else s.screen_id, s.name[:39],
                     len(s.widgets), pl, s.confidence,
                     len(referenced_bitmaps(s)), len(referenced_strings(s)),
                     "%04X" % f if f else "-",
                     "%04X" % s.background_bitmap if s.background_bitmap else "-"))

        ex = next((s for s in fw.screens if s.name == "ZWaveToolboxScreen"), None) \
            or (nav[0] if nav else None)
        if ex is not None:
            print()
            print("  --- worked example: %s (screen id %s, confidence %.2f, bg %s) ---"
                  % (ex.name, ex.screen_id, ex.confidence, ex.background_name))
            names = {e.resource_id: e.name for e in fw.img.entries()}
            for w in ex.widgets[:18]:
                txt = "; ".join(repr(s["text"]) for s in w.strings if s["text"])
                bm = ",".join("%04X:%s" % (b, names.get(b, "?")) for b in w.bitmaps)
                print("    %s%-16s %-22s %-30s %s"
                      % ("  " * w.depth, w.kind[:16], str(w.rect), bm[:30], txt[:40]))

        outdir = os.path.join(_ROOT, "analysis", "screens")
        os.makedirs(outdir, exist_ok=True)
        base = os.path.basename(path)
        stem = "gc2e" if base.startswith("GC2e") else base.split("_")[0].lower()
        out = os.path.join(outdir, "screens_%s.json" % stem)
        print("  wrote %s" % dump_json(img, out))
        for want in _RENDER:
            s = next((x for x in fw.screens if x.name == want), None)
            if s is None:
                continue
            try:
                pic = compose(img, s)
            except Exception as exc:
                print("  compose(%s) failed: %s" % (want, exc))
                continue
            meta = pic.meta if hasattr(pic, "meta") else pic[3]
            png = os.path.join(outdir, "screen_%s_%s.png" % (stem, want))
            with open(png, "wb") as fh:
                fh.write(to_png(pic))
            print("  rendered %-24s %2d bitmaps, %3d glyphs -> %s"
                  % (want, meta["widgets_drawn"], meta["glyphs_drawn"],
                     os.path.basename(png)))
        print()

    print("=" * 78)
    print("ROBUSTNESS (malformed input must not raise out of the public API)")
    p0 = os.path.join(_ROOT, _SAMPLES[0][1])
    if os.path.exists(p0):
        for line in _robustness(p0):
            print(line)
    print()
    print("=" * 78)
    print("SUMMARY   image          screens  widgets  typed  placed  conf  empty")
    for tag, n, w, t, p, m, z in grand:
        print("          %-14s %7d %8d %6d %7d  %.2f %6d" % (tag, n, w, t, p, m, z))


if __name__ == "__main__":
    _selftest()
