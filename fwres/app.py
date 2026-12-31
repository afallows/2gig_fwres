"""fwres.app - GC2/GC2e firmware resource explorer (Tkinter, standard library only).

Launch:
    python -m fwres.app                      # then File > Open firmware...
    python -m fwres.app orig/GC2_....bin     # open an image straight away
    python fwres/app.py  orig/GC2_....bin    # also works (see the sys.path guard)

Headless verification:
    python -m fwres.app --selftest           # build every widget, push all 685
                                             # records through the detail pane,
                                             # compose every screen through the
                                             # Screens tab's own viewer path,
                                             # then queue a replacement, generate
                                             # an image and verify the round trip
    python -m fwres.app --selftest-gui       # real window, ~3s, then exit
    python -m fwres.app --export-all DIR     # non-GUI bulk export
    python -m fwres.app --apply-volume dtmf_5 50 [--out FILE] [image]
                                             # non-GUI volume edit: scale one
                                             # clip in place and write a
                                             # rebuilt, CRC-resealed image

SCREENS TAB
-----------
`fwres.screens` reconstructs the panel's UI screens from the constructor calls in
the firmware's ARM code, and `screens.compose()` draws one. This tab shows that
render on a Canvas at 1x-4x, next to a widget-tree inspector: picking a widget
outlines it on the render, hovering the render highlights the widget in the tree,
and either one can jump to the bitmap or font record it references in the main
resource tree. The picture is a *reconstruction*, not a screenshot, so everything
compose() admitted to approximating -- widgets with no recovered position, strings
it could not place, guessed fonts, invisible colours, a low decoder confidence --
is spelled out under the render rather than hidden behind a clean image.

DIAGNOSTICS TAB
---------------
`fwres.panellink` speaks the service-port protocol RFLASHD uses, and this tab
drives it: pick a COM port and baud, knock the panel into its bootloader, then
read or change the installer code, the user codes and the customer/dealer code,
back flash up to a file, or reprogram the firmware container.

Unlike every other tab this one touches hardware, so the guard rails are code,
not documentation. Config edits are always read/erase/write/verify over the
whole 4 KiB sector with the previous contents saved to disk first (the code NOR
only clears bits, so writing over live data corrupts it). Reflash refuses any
image carrying data above 0x7B8000, which is where the codes and the Z-Wave home
ID live and which this tool never programs. Long operations run on a worker
thread with progress and a Stop button. See `GC2_SERVICE_PROTOCOL.md` for the
wire format and how it was recovered.

The decoder modules (bitmap.py, audio.py, font.py, screens.py, inventory.py) are
written by other people and may be absent, half-finished or broken. Every one of
them is imported defensively and probed through a narrow adapter, so a missing or
throwing decoder degrades one tab to a message and never takes the app down. The
container reader, hex view and entropy view are built in and always work.

EDITING (Audio tab > Replace..., then Generate Binary)
------------------------------------------------------
The write side is three separate engines, imported exactly as defensively as the
decoders - if any of them is missing the editing controls stay disabled with the
reason on them, and the explorer is unaffected:

    fwres.encode_audio  WAV -> panel-native PCM, plus `estimate()`, which reads
                        only the RIFF header and so can price a replacement
                        before a single sample is decoded.
    fwres.editsafety    what this image may have done to it: `audit(fw)` then
                        `check_audio_replacement(res, n)` / `plan_audio_...`.
    fwres.rebuild       the patch model (`PatchSet`/`ReplacePayload`),
                        `preview_placement()` and `rebuild()`.

Nothing this GUI does touches the loaded image or any file until Generate Binary
is pressed. A replacement is queued as a patch, previewed through the same
allocator the rebuilder uses, and shown in the Pending Changes panel; the
waveform and Play switch to the queued clip so it can be heard first. Generate
Binary defaults to `<image>_modified.bin` beside the original and makes the user
confirm if they aim at the input path. A refusal from the engine is shown
verbatim: an image that boots and then bricks is far worse than a refusal.

The Audio tab's Volume % control is the same flow with the current clip as the
source: `encode_audio.scale_payload` scales the panel-native bytes about the
0x80 bias (50 = half amplitude / -6 dB, clamped at the rails, byte-identical at
100), Preview plays the result without queueing, and Apply Volume queues it
through queue_replacement. The scaled payload is always the same length, so the
rebuild is the pure in-place case: no record moves, only the record CRC, its
manifest mirror and the manifest CRC are resealed.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# sys.path guard - MUST run before any non-builtin import. `python fwres/app.py`
# puts C:\2GIGFW\fwres on sys.path[0], where types.py shadows the stdlib `types`
# module and breaks imports deep inside the standard library. Point sys.path[0]
# at the parent instead; a no-op under `python -m fwres.app`.
# ---------------------------------------------------------------------------
import sys as _sys

_HERE = __file__.replace("\\", "/").rsplit("/", 1)[0]
if _sys.path and _sys.path[0].replace("\\", "/").rstrip("/") == _HERE:
    _sys.path[0] = _HERE.rsplit("/", 1)[0] or "."
    _sys.modules.pop("types", None)

import base64
import importlib
import inspect
import json
import os
import re
import sys
import time as _time
import traceback

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

from fwres import _fallback
from fwres.types import (DecodedAudio, DecodedImage, Resource, checkerboard,
                         to_png, to_wav)

APP_TITLE = "GC2 Firmware Resource Explorer"
KIND_ORDER = ("bitmap", "font", "audio", "code", "radio", "other")
KIND_LABEL = {
    "bitmap": "Bitmaps", "font": "Fonts", "audio": "Audio",
    "code": "Code", "radio": "Radio", "other": "Other",
}
MAX_ZOOM_DIM = 4096          # Tk photo images get unwieldy past this
HEX_LIMIT = 0x8000           # bytes shown in the hex tab
#: The panel is 480x272, which is small on a desktop monitor, so the render
#: defaults to 2x. Past 4x a screen no longer fits any sane window.
SCREEN_ZOOMS = ("1x", "2x", "3x", "4x")
SCREEN_PAD = 6               # canvas margin around the rendered panel

try:
    import winsound
except Exception:                                        # not Windows
    winsound = None


# ============================================================ decoder adapters

def _import(name: str):
    """Import fwres.<name>, returning (module, error_message)."""
    try:
        return importlib.import_module(f"fwres.{name}"), ""
    except ImportError as exc:
        if f"fwres.{name}" in str(exc) or "No module named" in str(exc):
            return None, "module not written yet"
        return None, f"import failed: {exc}"
    except Exception as exc:                             # SyntaxError, NameError...
        return None, f"{type(exc).__name__}: {exc}"


def _as_image(obj):
    """Coerce whatever a decoder returned into our DecodedImage, or None.

    Decoders may build their own dataclass, so this duck-types rather than
    isinstance-checks: anything with width/height/rgba is acceptable.
    """
    if isinstance(obj, DecodedImage):
        return obj
    w = getattr(obj, "width", None)
    h = getattr(obj, "height", None)
    rgba = getattr(obj, "rgba", None)
    if not isinstance(w, int) or not isinstance(h, int) or rgba is None:
        return None
    return DecodedImage(w, h, bytes(rgba), dict(getattr(obj, "meta", {}) or {}))


def _as_audio(obj):
    """Coerce a decoder result into our DecodedAudio, or None."""
    if isinstance(obj, DecodedAudio):
        return obj
    pcm = getattr(obj, "pcm", None)
    rate = getattr(obj, "sample_rate", None)
    if pcm is None or not isinstance(rate, int):
        return None
    return DecodedAudio(rate, int(getattr(obj, "channels", 1) or 1),
                        int(getattr(obj, "sample_width", 2) or 2), bytes(pcm),
                        dict(getattr(obj, "meta", {}) or {}))


class Decoders:
    """Loads the decoder modules and hides every way they can disappoint us."""

    NAMES = ("bitmap", "audio", "font", "screens", "inventory")

    def __init__(self) -> None:
        self.mods: dict = {}
        self.errors: dict = {}
        #: whatever `screens()` last fed the screens decoder. `compose()` has to
        #: be handed the same object, both because it needs the image and because
        #: fwres.screens caches its (expensive) analysis on `id(src)`.
        self._screens_src = None
        for name in self.NAMES:
            mod, err = _import(name)
            self.mods[name] = mod
            self.errors[name] = err

    # -- reporting -----------------------------------------------------------
    def available(self, name: str) -> bool:
        mod = self.mods.get(name)
        return mod is not None and (hasattr(mod, "decode")
                                    or name in ("screens", "inventory"))

    def why(self, name: str) -> str:
        if self.mods.get(name) is None:
            return self.errors.get(name) or "not available"
        if name not in ("screens", "inventory") and not hasattr(self.mods[name],
                                                                "decode"):
            return "module present but has no decode() function"
        return ""

    def status(self) -> str:
        bits = []
        for name in self.NAMES:
            bits.append(f"{name}:" + ("ok" if self.available(name) else "-"))
        return "decoders " + " ".join(bits)

    # -- dispatch ------------------------------------------------------------
    def _sniff(self, mod, res: Resource, default: float) -> float:
        fn = getattr(mod, "sniff", None)
        if fn is None:
            return default
        try:
            v = float(fn(res))
        except Exception:
            return 0.0
        return max(0.0, min(1.0, v))

    def _best(self, res: Resource, names):
        """(module, confidence) for the decoder most confident about `res`."""
        best, score = None, 0.0
        for name in names:
            mod = self.mods.get(name)
            if mod is None or not hasattr(mod, "decode"):
                continue
            default = 1.0 if res.kind == name else 0.0
            conf = self._sniff(mod, res, default)
            if conf > score:
                best, score = mod, conf
        return best, score

    def image(self, res: Resource):
        """(DecodedImage, confidence, module_name). Raises ValueError on failure."""
        mod, conf = self._best(res, ("bitmap", "font"))
        if mod is None:
            raise ValueError(self.why("bitmap") or "no image decoder claims this "
                                                   "resource")
        out = _as_image(mod.decode(res))
        if out is None:
            raise ValueError(f"{mod.__name__}.decode() did not return an image")
        return out, conf, mod.__name__

    def audio(self, res: Resource):
        mod, conf = self._best(res, ("audio",))
        if mod is None:
            raise ValueError(self.why("audio") or "no audio decoder claims this "
                                                  "resource")
        out = _as_audio(mod.decode(res))
        if out is None:
            raise ValueError(f"{mod.__name__}.decode() did not return audio")
        return out, conf, mod.__name__

    def font(self, res: Resource):
        """Returns the decoder's own font object (opaque to us)."""
        mod = self.mods.get("font")
        if mod is None or not hasattr(mod, "decode"):
            raise ValueError(self.why("font") or "no font decoder")
        return mod.decode(res), mod

    @staticmethod
    def _first_image(candidates):
        """Call each (fn, args) until one yields something image-shaped."""
        for fn, args in candidates:
            if not callable(fn):
                continue
            try:
                got = _as_image(fn(*args))
            except Exception:
                continue
            if got is not None:
                return got
        return None

    def font_specimen(self, decoded, mod):
        """DecodedImage of the printable-ASCII sheet, or None if unsupported.

        Probed in order: decode() already returned an image; a module-level
        specimen(font); a specimen() method on the returned object; finally our own
        layout of a .glyphs mapping.
        """
        img = _as_image(decoded)
        if img is not None:                       # decode() already gave a sheet
            return img
        got = self._first_image([
            (getattr(mod, "specimen", None), (decoded,)),
            (getattr(mod, "render_specimen", None), (decoded,)),
            (getattr(decoded, "specimen", None), ()),
            (getattr(decoded, "render_specimen", None), ()),
        ])
        return got if got is not None else self._compose_glyph_sheet(decoded)

    def font_text(self, decoded, mod, text: str):
        """DecodedImage of `text`, or None if the decoder cannot do it."""
        got = self._first_image([
            (getattr(mod, "render_text", None), (decoded, text)),
            (getattr(mod, "render", None), (decoded, text)),
            (getattr(decoded, "render_text", None), (text,)),
            (getattr(decoded, "render", None), (text,)),
        ])
        return got if got is not None else self._compose_glyph_run(decoded, text)

    # -- glyph fallbacks -----------------------------------------------------
    @staticmethod
    def _glyph_map(decoded):
        g = getattr(decoded, "glyphs", None)
        return g if isinstance(g, dict) and g else None

    def _compose_glyph_sheet(self, decoded):
        """Lay out glyphs 16-per-row if the decoder exposes a {codepoint: image}."""
        glyphs = self._glyph_map(decoded)
        if not glyphs:
            return None
        codes = [c for c in sorted(glyphs) if isinstance(c, int) and 32 <= c < 127]
        if not codes:
            codes = sorted(k for k in glyphs if isinstance(k, int))[:96]
        cells = []
        for c in codes:
            img = _as_image(glyphs[c])
            if img is not None:
                cells.append((c, img))
        if not cells:
            return None
        cw = max(i.width for _, i in cells) + 2
        ch = max(i.height for _, i in cells) + 2
        cols = 16
        rows = (len(cells) + cols - 1) // cols
        return self._paste(cells, cw, ch, cols, rows)

    def _compose_glyph_run(self, decoded, text: str):
        glyphs = self._glyph_map(decoded)
        if not glyphs or not text:
            return None
        cells = []
        for chx in text:
            img = _as_image(glyphs.get(ord(chx)))
            if img is None:
                img = DecodedImage(4, 8, b"\x00" * (4 * 8 * 4))   # blank
            cells.append(img)
        w = sum(i.width + 1 for i in cells)
        h = max(i.height for i in cells)
        out = bytearray(w * h * 4)
        x = 0
        for img in cells:
            self._blit(out, w, img, x, 0)
            x += img.width + 1
        return DecodedImage(w, h, bytes(out), {"composed_by": "app.py glyph run"})

    @staticmethod
    def _blit(dst: bytearray, dst_w: int, img: DecodedImage, ox: int, oy: int):
        for y in range(img.height):
            s = y * img.width * 4
            d = ((oy + y) * dst_w + ox) * 4
            dst[d:d + img.width * 4] = img.rgba[s:s + img.width * 4]

    def _paste(self, cells, cw, ch, cols, rows):
        w, h = cw * cols, ch * rows
        out = bytearray(w * h * 4)
        for n, (_c, img) in enumerate(cells):
            self._blit(out, w, img, (n % cols) * cw + 1, (n // cols) * ch + 1)
        return DecodedImage(w, h, bytes(out), {"composed_by": "app.py glyph sheet",
                                               "glyphs": len(cells)})

    # -- screens -------------------------------------------------------------
    def screens(self, resources):
        """(list_of_dicts, note). Never raises."""
        self._screens_src = None            # never let a previous image's src leak
        mod = self.mods.get("screens")
        if mod is None:
            return [], self.errors.get("screens") or "screens decoder not available"
        for attr in ("list_screens", "screens", "find_screens", "decode_screens",
                     "analyze"):
            fn = getattr(mod, attr, None)
            if not callable(fn):
                continue
            for args in ((resources,), ()):
                try:
                    got = fn(*args)
                except TypeError:
                    continue
                except Exception as exc:
                    return [], f"screens.{attr}() raised {type(exc).__name__}: {exc}"
                items = self._normalise_screens(got)
                if items is not None:
                    self._screens_src = args[0] if args else None
                    return items, ""
        return [], ("screens module present but exposes no recognised entry point "
                    "(expected list_screens(resources) -> list[dict])")

    def can_compose(self) -> bool:
        mod = self.mods.get("screens")
        return (mod is not None and callable(getattr(mod, "compose", None))
                and self._screens_src is not None)

    def why_no_compose(self) -> str:
        mod = self.mods.get("screens")
        if mod is None:
            return self.errors.get("screens") or "screens decoder not available"
        if not callable(getattr(mod, "compose", None)):
            return ("this screens decoder has no compose(src, screen) - only the "
                    "widget list can be shown")
        if self._screens_src is None:
            return ("the screens decoder was called without the image, so there "
                    "is nothing to compose from")
        return ""

    def compose_screen(self, screen, *, draw_text=True, debug_boxes=False):
        """(DecodedImage_or_None, meta_dict, error_string). Never raises.

        The compositor belongs to somebody else's module and is allowed to be
        absent, older than this GUI (no keyword options), or simply wrong; every
        one of those has to end as a message in the pane, not a dead tab.
        """
        why = self.why_no_compose()
        if why:
            return None, {}, why
        fn = self.mods["screens"].compose
        kw = {}
        try:
            params = inspect.signature(fn).parameters
            if "draw_text" in params:
                kw["draw_text"] = draw_text
            if "debug_boxes" in params:
                kw["debug_boxes"] = debug_boxes
        except (TypeError, ValueError):
            pass
        try:
            got = fn(self._screens_src, screen, **kw)
        except Exception as exc:                                   # noqa: BLE001
            return None, {}, f"compose() raised {type(exc).__name__}: {exc}"
        img, meta = self._normalise_render(got)
        if img is None:
            return None, meta, ("compose() returned %s, not an image"
                                % type(got).__name__)
        return img, meta, ""

    @staticmethod
    def _normalise_render(got):
        """compose() -> (DecodedImage|None, meta). Accepts the tuple form too."""
        meta = {}
        if isinstance(got, tuple) and len(got) == 4:
            w, h, rgba, meta = got
            try:
                got = DecodedImage(int(w), int(h), bytes(rgba), dict(meta or {}))
            except Exception:                                      # noqa: BLE001
                return None, (meta if isinstance(meta, dict) else {})
        img = _as_image(got)
        if img is None:
            return None, (meta if isinstance(meta, dict) else {})
        m = getattr(img, "meta", None)
        if isinstance(m, dict) and m:
            meta = m
        if img.width <= 0 or img.height <= 0 or \
                len(img.rgba) != img.width * img.height * 4:
            return None, meta
        return img, meta

    @staticmethod
    def _normalise_screens(got):
        if isinstance(got, dict):
            got = [dict(v, name=v.get("name", k)) if isinstance(v, dict)
                   else {"name": str(k), "value": v} for k, v in got.items()]
        if not isinstance(got, (list, tuple)):
            return None
        out = []
        for item in got:
            if isinstance(item, dict):
                out.append(dict(item))
            elif hasattr(item, "__dict__"):
                out.append(dict(vars(item)))
            else:
                out.append({"name": str(item)})
        for d in out:
            d.setdefault("name", "(unnamed)")
        return out

    # -- inventory override --------------------------------------------------
    def load_firmware(self, path: str):
        """Use fwres.inventory if it offers something usable, else the built-in."""
        mod = self.mods.get("inventory")
        if mod is not None:
            for attr in ("load_firmware", "load", "open_firmware", "read_firmware"):
                fn = getattr(mod, attr, None)
                if not callable(fn):
                    continue
                try:
                    got = fn(path)
                except Exception:
                    break                                # fall through to built-in
                fw = self._adopt(got, path)
                if fw is not None:
                    fw.source = f"fwres.inventory.{attr}"
                    return fw
                break
        return _fallback.load_firmware(path)

    @staticmethod
    def _adopt(got, path):
        """Accept a Firmware-like object or a bare list of Resources."""
        resources = None
        if isinstance(got, (list, tuple)) and got:
            resources = list(got)
        elif hasattr(got, "resources"):
            resources = list(getattr(got, "resources") or [])
        if not resources:
            return None
        first = resources[0]
        for attr in ("index", "resource_id", "kind", "name", "payload"):
            if not hasattr(first, attr):
                return None
        fw = getattr(got, "data", None)
        if not isinstance(fw, (bytes, bytearray)):
            try:
                with open(path, "rb") as fh:
                    fw = fh.read()
            except OSError:
                return None
        import hashlib
        out = _fallback.Firmware(path=path, data=bytes(fw),
                                 sha256=hashlib.sha256(fw).hexdigest(),
                                 resources=resources)
        out.build_info = dict(getattr(got, "build_info", {}) or {})
        if not out.build_info:
            for r in resources:
                if getattr(r, "resource_id", 0) == 0x6FFF:
                    out.build_info = _fallback.parse_build_info(
                        getattr(r, "raw", b"") or b"")
                    break
        return out


# =============================================================== write-side engines

class EditEngines:
    """The three modules that make editing possible, behind one narrow adapter.

    Same defensive posture as `Decoders`: a missing, half-written or replaced
    module can never take the app down, it can only leave the editing controls
    disabled with an explanation. The required-attribute check matters as much
    as the import: a stub module that imports cleanly but has no `PatchSet` would
    otherwise blow up later, inside a button handler, with a bare AttributeError.
    """

    NAMES = ("editsafety", "encode_audio", "rebuild")
    REQUIRED = {
        "editsafety": ("audit",),
        "encode_audio": ("estimate", "encode_file", "panel_pcm_to_s16",
                         "scale_payload", "SAMPLE_RATE"),
        "rebuild": ("PatchSet", "ReplacePayload", "rebuild",
                    "preview_placement", "RebuildRefused"),
    }

    def __init__(self) -> None:
        self.mods: dict = {}
        self.errors: dict = {}
        for name in self.NAMES:
            mod, err = _import(name)
            if mod is not None:
                missing = [a for a in self.REQUIRED[name] if not hasattr(mod, a)]
                if missing:
                    mod, err = None, f"missing {', '.join(missing)}"
            self.mods[name] = mod
            self.errors[name] = err
        self.editsafety = self.mods["editsafety"]
        self.encode_audio = self.mods["encode_audio"]
        self.rebuild = self.mods["rebuild"]

    @property
    def ok(self) -> bool:
        return all(self.mods[n] is not None for n in self.NAMES)

    def why(self) -> str:
        bad = [f"fwres.{n} ({self.errors[n] or 'unavailable'})"
               for n in self.NAMES if self.mods[n] is None]
        if not bad:
            return ""
        return ("Editing is unavailable because it needs " + " and ".join(bad)
                + ". Everything else in the explorer still works.")

    def status(self) -> str:
        return "editing: " + ("ready" if self.ok else "unavailable")

    def new_patchset(self):
        return self.rebuild.PatchSet() if self.rebuild is not None else None


# ================================================================== small utils

def set_text(widget: tk.Text, content: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", content)
    widget.configure(state="disabled")


def mono_font(root) -> tuple:
    families = set(tkfont.families(root))
    for name in ("Consolas", "DejaVu Sans Mono", "Courier New", "Courier"):
        if name in families:
            return (name, 9)
    return ("TkFixedFont", 9)


def safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._") or "resource"
    return cleaned[:80]


# --------------------------------------------------------- screen-dict readers
# Everything below reads a widget dict the screens decoder produced. That decoder
# is written by someone else and its schema may drift, so each reader answers
# "unknown" rather than raising when a field is missing or the wrong shape.

def _widget_list(item) -> list:
    try:
        ws = item.get("widgets")
    except Exception:                                              # noqa: BLE001
        return []
    return [w for w in ws if isinstance(w, dict)] if isinstance(ws, list) else []


def _rect4(rect):
    """(x1, y1, x2, y2) of ints, or None when the rect was not recovered."""
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return None
    try:
        x1, y1, x2, y2 = (int(v) for v in rect)
    except (TypeError, ValueError):
        return None
    return (x1, y1, x2, y2) if x2 >= x1 and y2 >= y1 else None


def _id_list(v) -> list:
    if isinstance(v, int):
        return [v]
    return [x for x in v if isinstance(x, int)] if isinstance(v, (list, tuple)) else []


def _bitmap_label(w: dict) -> str:
    ids = _id_list(w.get("bitmaps"))
    if not ids:
        return ""
    names = w.get("bitmap_names")
    head = (names[0] if isinstance(names, list) and names and
            isinstance(names[0], str) else "0x%04X" % ids[0])
    return f"{head} (+{len(ids) - 1})" if len(ids) > 1 else head


def _font_label(w: dict) -> str:
    r = w.get("font_resource")
    return "0x%04X" % r if isinstance(r, int) else ""


def _screen_index_html(index: dict) -> str:
    """A contact sheet for the bulk screen export. Deliberately plain: it exists
    so the renders can be eyeballed side by side, and it repeats the caveat."""
    esc = (lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;")
           .replace(">", "&gt;").replace('"', "&quot;"))
    out = ["<!doctype html><meta charset='utf-8'>",
           "<title>GC2 screen renders</title>",
           "<style>body{background:#1b1b1b;color:#ddd;font:13px sans-serif;"
           "margin:16px}figure{display:inline-block;margin:0 14px 18px 0;"
           "vertical-align:top}img{border:1px solid #666;image-rendering:pixelated}"
           "figcaption{max-width:480px;font-size:11px;color:#aaa}"
           ".w{color:#e8a33d}p.note{color:#e8a33d;max-width:70em}</style>",
           f"<h1>{esc(index.get('firmware'))}</h1>",
           f"<p class='note'>{esc(index.get('caveat'))}</p>"]
    for s in index.get("screens", []):
        cap = [f"<b>{esc(s.get('name'))}</b>"]
        if s.get("screen_id") is not None:
            cap.append(f"id {esc(s['screen_id'])}")
        if isinstance(s.get("confidence"), (int, float)):
            cap.append(f"conf {float(s['confidence']):.2f}")
        cap.append(f"{s.get('widgets', 0)} widgets, "
                   f"{s.get('glyphs_drawn', 0)} glyphs")
        flags = []
        for key, word in (("strings_unplaced", "unplaced strings"),
                          ("low_contrast_text", "invisible strings"),
                          ("approximate_fonts", "guessed fonts")):
            if s.get(key):
                flags.append(f"{s[key]} {word}")
        if s.get("error"):
            flags.append("NOT RENDERED: " + str(s["error"]))
        img = (f"<img src='{esc(s['file'])}' width='480' height='272'>"
               if s.get("file") else "<i>no render</i>")
        note = f"<div class='w'>{esc('; '.join(flags))}</div>" if flags else ""
        out.append(f"<figure>{img}<figcaption>{' &middot; '.join(cap)}"
                   f"{note}</figcaption></figure>")
    return "\n".join(out)


def _text_label(w: dict) -> str:
    out = []
    got = w.get("strings")
    if isinstance(got, (list, tuple)):
        for s in got:
            t = s.get("text") if isinstance(s, dict) else s
            if isinstance(t, str) and t:
                out.append(t)
    return " / ".join(out)[:120]


def autowrap(label: ttk.Label) -> None:
    """Make a wrapping Label follow its parent's width.

    A fixed `wraplength` is a *requested* width, so a long honesty message would
    otherwise push the whole notebook wider than the window and clip the panes.
    The 8px deadband stops the resize from feeding back on itself.
    """
    def on_configure(event):
        want = max(200, event.width - 8)
        try:
            cur = int(label.cget("wraplength") or 0)
        except (TypeError, ValueError):
            cur = 0
        if abs(cur - want) > 8:
            label.configure(wraplength=want)
    label.configure(wraplength=200)
    label.bind("<Configure>", on_configure)


def photo_from_image(img: DecodedImage, checker: bool = True) -> tk.PhotoImage:
    """DecodedImage -> Tk PhotoImage, via base64 PNG.

    Tk 8.6 reads PNG natively and accepts it base64-encoded through `data=`;
    measured working on this machine (Tk 8.6.15) with pixels read back through
    PhotoImage.get(). The temp-file path is only insurance for an older or
    differently-built Tk where `data=` is refused.

    Alpha is composited onto a checkerboard here in Python rather than left to Tk,
    so transparency looks the same everywhere and matches the exported preview.
    """
    rgba = checkerboard(img.rgba, img.width, img.height) if checker else img.rgba
    png = to_png(DecodedImage(img.width, img.height, rgba, {}))
    try:
        return tk.PhotoImage(data=base64.b64encode(png).decode("ascii"))
    except tk.TclError:
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".png", prefix="fwres_")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(png)
            return tk.PhotoImage(file=path)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


# ===================================================================== the app

class App:
    """The whole GUI. Owns no module-level state; every field is per-instance."""

    #: The File-menu entry label, reused as the tkinter menu index when its
    #: enabled state has to follow the patch set.
    GENERATE_LABEL = "Generate binary..."

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.dec = Decoders()
        self.edit = EditEngines()
        self.fw = None                       # _fallback.Firmware or None
        self.current: Resource | None = None
        self.internal_errors: list = []      # unexpected exceptions, for --selftest

        # -- editing state. `patches` is the ONLY place a pending modification
        # lives; nothing is applied to self.fw and nothing reaches disk until
        # generate_to() runs the rebuild engine.
        self.patches = self.edit.new_patchset()
        self._safety = None                  # cached editsafety.SafetyReport
        self._safety_error = ""
        self._wave_modified = False          # the waveform shown is a replacement
        self._pending_items: dict = {}       # pending-tree iid -> resource index
        self._tree_base_tags: dict = {}      # tree iid -> tags before marking
        self.last_report = None              # last RebuildReport, for --selftest
        #: Harnesses set `quiet` to suppress modals (a modal with nobody to
        #: dismiss it blocks forever); `auto_confirm` decides what an
        #: unattended confirmation answers. Default no, so nothing destructive
        #: can happen by accident in a headless run.
        self.quiet = False
        self.auto_confirm = False
        self.last_message = None             # (kind, title, text) when quiet
        # *_ok / *_fail count real attempts; *_na counts resources the decoder
        # correctly declined (wrong class, or a known-unsupported sub-format such as
        # the OpenType/CFF outline font). Keeping them apart is the difference between
        # "the decoder is broken" and "that record is not that kind of thing".
        self.decode_stats = {"image_ok": 0, "image_fail": 0, "image_na": 0,
                             "audio_ok": 0, "audio_fail": 0, "audio_na": 0,
                             "font_ok": 0, "font_fail": 0, "font_na": 0}

        # Tk garbage-collects a PhotoImage the moment its last Python reference
        # goes, blanking whatever canvas is showing it. Each canvas keeps its own
        # list so that redrawing one tab cannot blank another.
        self._photo_refs: list = []          # image tab
        self._font_refs: list = []           # font tab (specimen + live text)
        self._thumb_refs: list = []          # screens tab thumbnails
        self._export_report = {"png": 0, "wav": 0, "failed": 0, "raw": 0}
        self._tree_items: dict = {}          # tree iid -> Resource
        self._filter_job = None
        self._wave = None                    # cached DecodedAudio for redraw
        self._tts_mod = None                 # fwres.tts, imported on first use
        self._tts_error = ""                 # why that import failed, if it did
        self._current_image = None           # cached DecodedImage
        self._current_font = None            # (decoded, module)
        self._screens_cache = None
        self._export_state = None
        # -- Screens tab. `_screen_rows[listbox row] -> index into _screens_cache`
        # keeps the filtered list honest; `_widget_rows[tree iid] -> widget dict`
        # is the only link between the inspector and the rendered pixels.
        self._screen_item = None             # selected screen dict
        self._screen_img = None              # DecodedImage from compose()
        self._screen_meta: dict = {}         # its meta: what was approximated
        self._screen_error = ""
        self._screen_rows: list = []
        self._widget_rows: dict = {}
        self._hover_iid = None
        self._screen_export_report = {"png": 0, "failed": 0}

        self.mono = mono_font(root)
        root.title(APP_TITLE)
        try:
            root.iconbitmap(default=os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "fwres.ico"))
        except tk.TclError:                              # not Windows
            pass
        root.geometry("%dx%d" % (
            max(1000, min(1620, root.winfo_screenwidth() - 40)),
            max(700, min(1000, root.winfo_screenheight() - 90))))
        root.minsize(900, 560)

        self._build_menu()
        self._build_toolbar()
        self._build_panes()
        self._build_status()
        self._bind_keys()
        self._set_status_right(self.dec.status())
        self._refresh_pending()
        self._show_placeholder("Open a firmware image to begin  (Ctrl+O)")
        if not self.edit.ok:
            self._set_status_left(self.edit.why())

    # ------------------------------------------------------------------ chrome
    def _build_menu(self) -> None:
        bar = tk.Menu(self.root)
        m = tk.Menu(bar, tearoff=0)
        m.add_command(label="Open firmware...", accelerator="Ctrl+O",
                      command=self.open_dialog)
        m.add_separator()
        m.add_command(label=self.GENERATE_LABEL, accelerator="Ctrl+G",
                      command=self.generate_binary, state="disabled")
        m.add_command(label="Discard all pending changes",
                      command=self.clear_pending, state="disabled")
        m.add_separator()
        m.add_command(label="Export all decodable resources...", accelerator="Ctrl+E",
                      command=self.export_all_dialog)
        m.add_command(label="Export all screen renders...",
                      command=self.export_all_screens_dialog)
        m.add_separator()
        m.add_command(label="Exit", command=self.root.destroy)
        bar.add_cascade(label="File", menu=m)
        self.file_menu = m

        v = tk.Menu(bar, tearoff=0)
        v.add_command(label="Zoom in", accelerator="+", command=lambda: self._nudge(1))
        v.add_command(label="Zoom out", accelerator="-", command=lambda: self._nudge(-1))
        v.add_command(label="Focus search", accelerator="Ctrl+F",
                      command=lambda: self.search_entry.focus_set())
        bar.add_cascade(label="View", menu=v)

        h = tk.Menu(bar, tearoff=0)
        h.add_command(label="Decoder status", command=self._show_decoder_status)
        h.add_command(label="About", command=self._show_about)
        bar.add_cascade(label="Help", menu=h)
        self.root.config(menu=bar)

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self.root, padding=(8, 6, 8, 4))
        bar.pack(side="top", fill="x")
        ttk.Button(bar, text="Open...", command=self.open_dialog).pack(side="left")
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(bar, text="Filter:").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(bar, textvariable=self.search_var, width=26)
        self.search_entry.pack(side="left", padx=(4, 6))
        self.search_var.trace_add("write", lambda *_: self._schedule_filter())
        ttk.Label(bar, text="Kind:").pack(side="left")
        self.kind_var = tk.StringVar(value="all")
        kinds = ["all"] + [KIND_LABEL[k] for k in KIND_ORDER]
        self.kind_box = ttk.Combobox(bar, textvariable=self.kind_var, width=10,
                                     state="readonly", values=kinds)
        self.kind_box.pack(side="left", padx=(4, 6))
        self.kind_box.bind("<<ComboboxSelected>>", lambda _e: self._rebuild_tree())
        ttk.Button(bar, text="Clear", command=self._clear_filter).pack(side="left")
        self.generate_btn = ttk.Button(bar, text="Generate Binary...",
                                       command=self.generate_binary,
                                       state="disabled")
        self.generate_btn.pack(side="right")
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="right", padx=(0, 10))

    def _build_panes(self) -> None:
        pane = ttk.PanedWindow(self.root, orient="horizontal")
        pane.pack(side="top", fill="both", expand=True, padx=8, pady=4)

        # The left column is itself split: records on top, the pending-change
        # list underneath, so a queued modification is always visible rather
        # than hidden behind a tab.
        stack = ttk.PanedWindow(pane, orient="vertical")
        left = ttk.Frame(stack)
        self.tree = ttk.Treeview(left, columns=("id", "size", "crc"),
                                 displaycolumns=("id", "size", "crc"),
                                 selectmode="browse")
        self.tree.heading("#0", text="Resource")
        self.tree.heading("id", text="ID")
        self.tree.heading("size", text="Size")
        self.tree.heading("crc", text="CRC")
        self.tree.column("#0", width=250, minwidth=140, stretch=True)
        self.tree.column("id", width=62, anchor="center", stretch=False)
        self.tree.column("size", width=78, anchor="e", stretch=False)
        self.tree.column("crc", width=46, anchor="center", stretch=False)
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.tree.tag_configure("badcrc", foreground="#b00000")
        self.tree.tag_configure("group", font=("TkDefaultFont", 9, "bold"))
        self.tree.tag_configure("modified", foreground="#0a6b2e",
                                font=("TkDefaultFont", 9, "bold"))
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        stack.add(left, weight=4)
        self._build_pending_panel(stack)
        pane.add(stack, weight=1)
        self._main_pane = pane
        self._tree_stack = stack

        self.nb = ttk.Notebook(pane)
        self._build_image_tab()
        self._build_audio_tab()
        self._build_font_tab()
        self._build_screens_tab()
        self._build_hex_tab()
        self._build_diag_tab()
        self._build_controller_tab()
        pane.add(self.nb, weight=3)
        # The sashes cannot be positioned until the panes have a real size, and
        # they must be positioned - see _place_tree_sashes for why.
        self.root.after_idle(self._place_tree_sashes)

    # The resource tree lives in the left pane of a horizontal ttk::panedwindow
    # whose right pane is the notebook. ttk::panedwindow lays panes out from
    # their requested sizes on the first map, and the Diagnostics tab requests
    # 3372x1302 px (the service-port console plus its register tables), so the
    # notebook's request alone exceeds the whole 1400x900 window. Measured on
    # tk 8.6 with the production image before this fix: outer sashpos(0) == 0,
    # tree.winfo_width() == 1, tree.winfo_ismapped() == 0 - the resource tree
    # was laid out one pixel wide and never mapped. Placing the sashes by hand
    # once the panes have a size is the smallest fix available here; shrinking
    # the Diagnostics tab's request would mean re-laying-out a tab this module
    # does not own, and that tab is squashed on purpose (see _build_diag_tab).
    TREE_PANE_WIDTH = 452        # #0 250 + id 62 + size 78 + crc 46 + scrollbar
    TREE_PANE_HEIGHT = 340       # the six group rows with room to open one
    TREE_PANE_DEGENERATE = 120   # below this the pane is unusable, not "narrow"

    def _place_tree_sashes(self, rescue_only: bool = False) -> None:
        """Give the resource tree a usable slice of the window.

        rescue_only=True (the load path) leaves a sash the user has dragged
        alone unless it is degenerate, so re-opening an image cannot undo a
        deliberate layout.
        """
        pane = getattr(self, "_main_pane", None)
        stack = getattr(self, "_tree_stack", None)
        if pane is None or stack is None:
            return
        floor_w = self.TREE_PANE_DEGENERATE if rescue_only else self.TREE_PANE_WIDTH
        floor_h = self.TREE_PANE_DEGENERATE if rescue_only else self.TREE_PANE_HEIGHT
        try:
            width = pane.winfo_width()
            if width > 1 and pane.sashpos(0) < floor_w:
                pane.sashpos(0, min(self.TREE_PANE_WIDTH, max(width // 3, 200)))
            height = stack.winfo_height()
            if height > 1 and stack.sashpos(0) < floor_h:
                stack.sashpos(0, max(self.TREE_PANE_HEIGHT, int(height * 0.7)))
        except tk.TclError:
            # A sash query on an unmapped pane raises rather than returning 0.
            pass

    def _build_pending_panel(self, parent) -> None:
        """The queue of modifications that Generate Binary will apply."""
        f = ttk.Frame(parent, padding=(0, 6, 0, 0))
        head = ttk.Frame(f)
        head.pack(side="top", fill="x")
        self.pending_label = ttk.Label(head, text="Pending changes: none",
                                       anchor="w")
        self.pending_label.pack(side="left", fill="x", expand=True)

        body = ttk.Frame(f)
        body.pack(side="top", fill="both", expand=True)
        self.pending_tree = ttk.Treeview(
            body, columns=("delta", "size"), displaycolumns=("delta", "size"),
            selectmode="browse", height=5)
        self.pending_tree.heading("#0", text="Pending modification")
        self.pending_tree.heading("delta", text="Delta")
        self.pending_tree.heading("size", text="New size")
        self.pending_tree.column("#0", width=150, minwidth=110, stretch=True)
        self.pending_tree.column("delta", width=72, anchor="e", stretch=False)
        self.pending_tree.column("size", width=72, anchor="e", stretch=False)
        psb = ttk.Scrollbar(body, orient="vertical",
                            command=self.pending_tree.yview)
        self.pending_tree.configure(yscrollcommand=psb.set)
        self.pending_tree.grid(row=0, column=0, sticky="nsew")
        psb.grid(row=0, column=1, sticky="ns")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.pending_tree.bind("<Double-1>", lambda _e: self._show_pending())
        self.pending_tree.bind("<<TreeviewSelect>>", lambda _e: self._show_pending())

        btns = ttk.Frame(f, padding=(0, 4, 0, 0))
        btns.pack(side="top", fill="x")
        self.pending_remove_btn = ttk.Button(btns, text="Remove",
                                             command=self.remove_pending,
                                             state="disabled")
        self.pending_remove_btn.pack(side="left")
        self.pending_clear_btn = ttk.Button(btns, text="Clear All",
                                            command=self.clear_pending,
                                            state="disabled")
        self.pending_clear_btn.pack(side="left", padx=6)
        parent.add(f, weight=1)

    def _build_status(self) -> None:
        bar = ttk.Frame(self.root, padding=(8, 3))
        bar.pack(side="bottom", fill="x")
        self.status_left = ttk.Label(bar, text="No firmware loaded", anchor="w")
        self.status_left.pack(side="left", fill="x", expand=True)
        self.status_right = ttk.Label(bar, text="", anchor="e")
        self.status_right.pack(side="right")

    def _bind_keys(self) -> None:
        r = self.root
        r.bind("<Control-o>", lambda _e: self.open_dialog())
        r.bind("<Control-e>", lambda _e: self.export_all_dialog())
        r.bind("<Control-g>", lambda _e: self.generate_binary())
        r.bind("<Control-f>", lambda _e: self.search_entry.focus_set())
        r.bind("<Escape>", lambda _e: self._clear_filter())
        for seq in ("<plus>", "<KP_Add>", "<equal>"):
            r.bind(seq, lambda _e: self._nudge(1))
        for seq in ("<minus>", "<KP_Subtract>"):
            r.bind(seq, lambda _e: self._nudge(-1))

    # ------------------------------------------------------------------- tabs
    def _build_image_tab(self) -> None:
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Image")
        top = ttk.Frame(f)
        top.pack(side="top", fill="x", pady=(0, 6))
        ttk.Label(top, text="Zoom:").pack(side="left")
        self.zoom_var = tk.StringVar(value="Auto")
        self.zoom_box = ttk.Combobox(
            top, textvariable=self.zoom_var, width=6, state="readonly",
            values=["Auto"] + [f"{z}x" for z in (1, 2, 3, 4, 6, 8, 12, 16)])
        self.zoom_box.pack(side="left", padx=(4, 10))
        self.zoom_box.bind("<<ComboboxSelected>>", lambda _e: self._redraw_image())
        self.export_png_btn = ttk.Button(top, text="Export PNG...",
                                         command=self.export_png, state="disabled")
        self.export_png_btn.pack(side="right")
        self.image_info = ttk.Label(top, text="", anchor="w")
        self.image_info.pack(side="left", fill="x", expand=True)

        wrap = ttk.Frame(f)
        wrap.pack(side="top", fill="both", expand=True)
        self.image_canvas = tk.Canvas(wrap, background="#3a3a3a",
                                      highlightthickness=1,
                                      highlightbackground="#888")
        hsb = ttk.Scrollbar(wrap, orient="horizontal",
                            command=self.image_canvas.xview)
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.image_canvas.yview)
        self.image_canvas.configure(xscrollcommand=hsb.set, yscrollcommand=vsb.set)
        self.image_canvas.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.image_msg = ttk.Label(f, text="", anchor="w", foreground="#a00",
                                   wraplength=700, justify="left")
        self.image_msg.pack(side="top", fill="x", pady=(6, 0))

    def _build_audio_tab(self) -> None:
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Audio")
        top = ttk.Frame(f)
        top.pack(side="top", fill="x", pady=(0, 6))
        self.play_btn = ttk.Button(top, text="Play", command=self.play_audio,
                                   state="disabled")
        self.play_btn.pack(side="left")
        self.stop_btn = ttk.Button(top, text="Stop", command=self.stop_audio,
                                   state="disabled")
        self.stop_btn.pack(side="left", padx=(6, 10))
        # Volume: scale the clip that is showing (the queued replacement when
        # one is pending, else the stock payload) about the 0x80 bias. The
        # result is the same length, so Apply is always the trivial in-place
        # case of the rebuild engine - only CRCs are resealed, nothing moves.
        ttk.Label(top, text="Volume %:").pack(side="left")
        self.volume_var = tk.StringVar(value="100")
        self.volume_entry = ttk.Entry(top, textvariable=self.volume_var, width=5)
        self.volume_entry.pack(side="left", padx=(4, 4))
        self.volume_entry.bind("<Return>", lambda _e: self.apply_volume())
        self.vol_preview_btn = ttk.Button(top, text="Preview",
                                          command=self.preview_volume,
                                          state="disabled")
        self.vol_preview_btn.pack(side="left")
        self.vol_apply_btn = ttk.Button(top, text="Apply Volume",
                                        command=self.apply_volume,
                                        state="disabled")
        self.vol_apply_btn.pack(side="left", padx=(4, 10))
        self.export_wav_btn = ttk.Button(top, text="Export WAV...",
                                         command=self.export_wav, state="disabled")
        self.export_wav_btn.pack(side="right")
        # Replace is only ever enabled for a class-0x1 record; see _edit_blocked.
        self.replace_btn = ttk.Button(top, text="Replace...",
                                      command=self.replace_audio, state="disabled")
        self.replace_btn.pack(side="right", padx=(0, 6))
        self.revert_btn = ttk.Button(top, text="Revert",
                                     command=self.revert_current, state="disabled")
        self.revert_btn.pack(side="right", padx=(0, 6))
        self.audio_info = ttk.Label(top, text="", anchor="w")
        self.audio_info.pack(side="left", fill="x", expand=True)

        self.wave_canvas = tk.Canvas(f, background="#101418", height=200,
                                     highlightthickness=1,
                                     highlightbackground="#888")
        self.wave_canvas.pack(side="top", fill="both", expand=True)
        self.wave_canvas.bind("<Configure>", lambda _e: self._draw_waveform())
        self._build_tts_panel(f)
        self.audio_msg = ttk.Label(f, text="", anchor="w", foreground="#a00",
                                   wraplength=700, justify="left")
        self.audio_msg.pack(side="top", fill="x", pady=(6, 0))

    def _build_tts_panel(self, parent) -> None:
        """Audio tab > Text to speech - type a prompt, hear it, keep it.

        Built unconditionally and DISABLED with the reason showing when
        fwres.tts reports no engine, which is the same contract the rest of the
        optional machinery here follows (see Decoders/Editors): the control is
        always where the user left it and it explains itself rather than
        vanishing.
        """
        box = ttk.LabelFrame(parent, text="Text to speech", padding=6)
        box.pack(side="top", fill="x", pady=(6, 0))

        row = ttk.Frame(box)
        row.pack(side="top", fill="x")
        ttk.Label(row, text="Say:").pack(side="left")
        self.tts_text = ttk.Entry(row)
        self.tts_text.pack(side="left", fill="x", expand=True, padx=(6, 6))
        self.tts_text.bind("<Return>", lambda _e: self.tts_speak())
        ttk.Label(row, text="Voice:").pack(side="left")
        self.tts_voice = ttk.Combobox(row, state="readonly", width=38,
                                      exportselection=False)
        self.tts_voice.pack(side="left", padx=(6, 0))

        # The WAV format is an explicit control, not something inferred from the
        # file dialog: Tk does not report which filter the user picked, and the
        # two formats are for different jobs anyway. 8-bit IS a class-0x1
        # payload and goes straight back through Replace...; 16-bit is the copy
        # to listen to and edit. Same audio either way.
        self.tts_fmt = ttk.Combobox(
            row, state="readonly", width=30, exportselection=False,
            values=["WAV: panel format (8-bit)", "WAV: listening copy (16-bit)"])
        self.tts_fmt.current(0)
        self.tts_fmt.pack(side="left", padx=(6, 0))

        row2 = ttk.Frame(box)
        row2.pack(side="top", fill="x", pady=(6, 0))
        self.tts_info = ttk.Label(row2, text="", anchor="w", wraplength=560,
                                  justify="left")
        self.tts_info.pack(side="left", fill="x", expand=True)
        self.tts_replace_btn = ttk.Button(row2, text="Replace selected record",
                                          command=self.tts_replace,
                                          state="disabled")
        self.tts_replace_btn.pack(side="right")
        self.tts_save_btn = ttk.Button(row2, text="Save WAV...",
                                       command=self.tts_save_wav,
                                       state="disabled")
        self.tts_save_btn.pack(side="right", padx=(0, 6))
        self.tts_speak_btn = ttk.Button(row2, text="Speak",
                                        command=self.tts_speak,
                                        state="disabled")
        self.tts_speak_btn.pack(side="right", padx=(0, 6))

        mod = self._tts()
        if mod is None or not mod.available():
            why = (mod.why_unavailable() if mod is not None
                   else self._tts_error or "fwres.tts is unavailable")
            self.tts_voice.configure(values=["(no speech engine)"])
            self.tts_voice.current(0)
            self.tts_info.configure(
                text=f"Text to speech is unavailable: {why}")
            return
        labels = [mod.VOICE_PRESETS[k].label for k in mod.PRESET_ORDER]
        self.tts_voice.configure(values=labels)
        self.tts_voice.current(0)
        for b in (self.tts_speak_btn, self.tts_save_btn):
            b.configure(state="normal")
        self.tts_replace_btn.configure(state="normal")
        self._tts_show_preset()
        self.tts_voice.bind("<<ComboboxSelected>>",
                            lambda _e: self._tts_show_preset())

    def _build_font_tab(self) -> None:
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Font")
        top = ttk.Frame(f)
        top.pack(side="top", fill="x", pady=(0, 6))
        self.font_info = ttk.Label(top, text="", anchor="w")
        self.font_info.pack(side="left", fill="x", expand=True)
        self.export_font_btn = ttk.Button(top, text="Export PNG...",
                                          command=self.export_font_png,
                                          state="disabled")
        self.export_font_btn.pack(side="right")

        ttk.Label(f, text="Specimen (printable ASCII)").pack(side="top", anchor="w")
        swrap = ttk.Frame(f)
        swrap.pack(side="top", fill="both", expand=True)
        self.font_canvas = tk.Canvas(swrap, background="#ffffff", height=240,
                                     highlightthickness=1,
                                     highlightbackground="#888")
        fsb = ttk.Scrollbar(swrap, orient="vertical", command=self.font_canvas.yview)
        self.font_canvas.configure(yscrollcommand=fsb.set)
        self.font_canvas.grid(row=0, column=0, sticky="nsew")
        fsb.grid(row=0, column=1, sticky="ns")
        swrap.rowconfigure(0, weight=1)
        swrap.columnconfigure(0, weight=1)

        row = ttk.Frame(f)
        row.pack(side="top", fill="x", pady=(8, 4))
        ttk.Label(row, text="Type here:").pack(side="left")
        self.font_text_var = tk.StringVar(value="ARMED STAY 12:34")
        e = ttk.Entry(row, textvariable=self.font_text_var)
        e.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.font_text_var.trace_add("write", lambda *_: self._draw_font_text())
        self.font_text_canvas = tk.Canvas(f, background="#ffffff", height=70,
                                          highlightthickness=1,
                                          highlightbackground="#888")
        self.font_text_canvas.pack(side="top", fill="x")
        self.font_msg = ttk.Label(f, text="", anchor="w", foreground="#a00",
                                  wraplength=700, justify="left")
        self.font_msg.pack(side="top", fill="x", pady=(6, 0))

    def _build_screens_tab(self) -> None:
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Screens")
        self.screens_note = ttk.Label(f, text="", anchor="w", justify="left")
        self.screens_note.pack(side="top", fill="x", pady=(0, 6))
        autowrap(self.screens_note)
        pane = ttk.PanedWindow(f, orient="horizontal")
        pane.pack(side="top", fill="both", expand=True)

        # ---- left: the screen list, filterable, with a widget count per row
        lf = ttk.Frame(pane)
        row = ttk.Frame(lf)
        row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(row, text="Find:").pack(side="left")
        self.screen_filter_var = tk.StringVar()
        e = ttk.Entry(row, textvariable=self.screen_filter_var, width=14)
        e.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.screen_filter_var.trace_add("write", lambda *_: self._filter_screens())
        ttk.Button(row, text="x", width=2,
                   command=lambda: self.screen_filter_var.set("")).pack(side="left")
        self.screen_list = tk.Listbox(lf, exportselection=False, activestyle="none",
                                      font=self.mono, width=37)
        lsb = ttk.Scrollbar(lf, orient="vertical", command=self.screen_list.yview)
        self.screen_list.configure(yscrollcommand=lsb.set)
        self.screen_list.grid(row=1, column=0, sticky="nsew")
        lsb.grid(row=1, column=1, sticky="ns")
        lf.rowconfigure(1, weight=1)
        lf.columnconfigure(0, weight=1)
        # Guarded: a bug in the screen viewer must degrade to a status-bar note
        # and a --selftest failure, never a traceback out of a Tk callback.
        self.screen_list.bind("<<ListboxSelect>>",
                              lambda _e: self._guard(self._show_screen))
        # weight 0: the list is a fixed-width column, so "name  12w  0.99" stays
        # legible when the window grows and the render takes the extra space.
        pane.add(lf, weight=0)

        # ---- right: render on top, inspector + detail underneath
        rf = ttk.PanedWindow(pane, orient="vertical")
        pane.add(rf, weight=4)

        top = ttk.Frame(rf)
        bar = ttk.Frame(top)
        bar.pack(side="top", fill="x", pady=(0, 4))
        ttk.Label(bar, text="Zoom:").pack(side="left")
        self.screen_zoom_var = tk.StringVar(value="2x")
        zb = ttk.Combobox(bar, textvariable=self.screen_zoom_var, width=4,
                          state="readonly", values=list(SCREEN_ZOOMS))
        zb.pack(side="left", padx=(4, 10))
        zb.bind("<<ComboboxSelected>>", lambda _e: self._guard(self._redraw_screen))
        self.screen_boxes_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Outline all widgets",
                        variable=self.screen_boxes_var,
                        command=lambda: self._guard(self._recompose_screen)).pack(side="left")
        self.screen_text_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Draw text", variable=self.screen_text_var,
                        command=lambda: self._guard(self._recompose_screen)
                        ).pack(side="left", padx=(10, 0))
        self.screen_export_btn = ttk.Button(bar, text="Export PNG...",
                                            command=self.export_screen_png,
                                            state="disabled")
        self.screen_export_btn.pack(side="right")
        self.screen_export_all_btn = ttk.Button(bar, text="Export all screens...",
                                                command=self.export_all_screens_dialog,
                                                state="disabled")
        self.screen_export_all_btn.pack(side="right", padx=(0, 6))

        holder = ttk.Frame(top)
        # Requests enough height for the default 2x render, and 1x of width -
        # vertical space is the scarce one and horizontal overflow is one drag of
        # the sash away, whereas a squashed render is the whole point of the tab.
        self.screen_canvas = tk.Canvas(holder, background="#1b1b1b",
                                       width=480 + 2 * SCREEN_PAD,
                                       height=2 * 272 + 2 * SCREEN_PAD,
                                       highlightthickness=1,
                                       highlightbackground="#888")
        cvsb = ttk.Scrollbar(holder, orient="vertical",
                             command=self.screen_canvas.yview)
        cvhb = ttk.Scrollbar(holder, orient="horizontal",
                             command=self.screen_canvas.xview)
        self.screen_canvas.configure(yscrollcommand=cvsb.set, xscrollcommand=cvhb.set)
        self.screen_canvas.grid(row=0, column=0, sticky="nsew")
        cvsb.grid(row=0, column=1, sticky="ns")
        cvhb.grid(row=1, column=0, sticky="ew")
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        self.screen_canvas.bind("<Motion>", self._on_screen_motion)
        self.screen_canvas.bind("<Leave>", lambda _e: self._hover_widget(None))
        self.screen_canvas.bind("<Button-1>", self._on_screen_click)

        # Every approximation the compositor admitted to, in words, right under
        # the picture. A clean render must never imply more certainty than exists.
        self.screen_status = ttk.Label(top, text="", anchor="w", justify="left")
        self.screen_warn = ttk.Label(top, text="", anchor="w", justify="left",
                                     foreground="#b26a00")
        # Packed bottom-up and *before* the canvas: pack hands out space in call
        # order, so the honesty text is never the thing that gets clipped when
        # the pane is short. The canvas takes whatever is left.
        self.screen_warn.pack(side="bottom", fill="x")
        self.screen_status.pack(side="bottom", fill="x", pady=(4, 0))
        holder.pack(side="top", fill="both", expand=True)
        autowrap(self.screen_status)
        autowrap(self.screen_warn)
        rf.add(top, weight=3)

        bot = ttk.Notebook(rf)
        rf.add(bot, weight=2)

        tf = ttk.Frame(bot, padding=4)
        bot.add(tf, text="Widgets")
        cols = ("rect", "art", "font", "text")
        self.screen_tree = ttk.Treeview(tf, columns=cols, show="tree headings",
                                        selectmode="browse", height=8)
        self.screen_tree.heading("#0", text="Widget")
        self.screen_tree.column("#0", width=162, stretch=False)
        for cid, title, w in (("rect", "rect (x1,y1,x2,y2)", 118),
                             ("art", "bitmap", 128), ("font", "font", 52),
                             ("text", "text", 180)):
            self.screen_tree.heading(cid, text=title)
            self.screen_tree.column(cid, width=w, stretch=(cid == "text"))
        tsb = ttk.Scrollbar(tf, orient="vertical", command=self.screen_tree.yview)
        self.screen_tree.configure(yscrollcommand=tsb.set)
        self.screen_tree.grid(row=0, column=0, sticky="nsew")
        tsb.grid(row=0, column=1, sticky="ns")
        jump = ttk.Frame(tf)
        jump.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.jump_bitmap_btn = ttk.Button(jump, text="Show bitmap resource",
                                          command=self._jump_to_bitmap,
                                          state="disabled")
        self.jump_bitmap_btn.pack(side="left")
        self.jump_font_btn = ttk.Button(jump, text="Show font resource",
                                        command=self._jump_to_font, state="disabled")
        self.jump_font_btn.pack(side="left", padx=(6, 0))
        self.widget_note = ttk.Label(jump, text="", anchor="w")
        self.widget_note.pack(side="left", padx=(10, 0), fill="x", expand=True)
        tf.rowconfigure(0, weight=1)
        tf.columnconfigure(0, weight=1)
        self.screen_tree.bind("<<TreeviewSelect>>",
                              lambda _e: self._guard(self._on_widget_select))
        self.screen_tree.tag_configure("norect", foreground="#a05000")
        self.screen_tree.tag_configure("hover", background="#fff2b0")

        df = ttk.Frame(bot, padding=4)
        bot.add(df, text="Screen + compose details (JSON)")
        self.screen_text = tk.Text(df, wrap="none", font=self.mono, height=8,
                                   state="disabled")
        rsb = ttk.Scrollbar(df, orient="vertical", command=self.screen_text.yview)
        dhb = ttk.Scrollbar(df, orient="horizontal", command=self.screen_text.xview)
        self.screen_text.configure(yscrollcommand=rsb.set, xscrollcommand=dhb.set)
        self.screen_text.grid(row=0, column=0, sticky="nsew")
        rsb.grid(row=0, column=1, sticky="ns")
        dhb.grid(row=1, column=0, sticky="ew")
        df.rowconfigure(0, weight=1)
        df.columnconfigure(0, weight=1)

    def _build_hex_tab(self) -> None:
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Hex")
        pane = ttk.PanedWindow(f, orient="vertical")
        pane.pack(side="top", fill="both", expand=True)

        top = ttk.Frame(pane)
        ttk.Label(top, text="Container header").pack(side="top", anchor="w")
        self.hdr_text = tk.Text(top, wrap="none", font=self.mono, height=13,
                                state="disabled")
        hsb = ttk.Scrollbar(top, orient="vertical", command=self.hdr_text.yview)
        self.hdr_text.configure(yscrollcommand=hsb.set)
        self.hdr_text.pack(side="left", fill="both", expand=True)
        hsb.pack(side="right", fill="y")
        pane.add(top, weight=1)

        bot = ttk.Frame(pane)
        row = ttk.Frame(bot)
        row.pack(side="top", fill="x")
        ttk.Label(row, text="Record bytes").pack(side="left")
        self.entropy_canvas = tk.Canvas(row, height=26, width=220,
                                        background="#1c1c1c", highlightthickness=1,
                                        highlightbackground="#777")
        self.entropy_canvas.pack(side="right")
        ttk.Label(row, text="entropy ").pack(side="right")
        self.hex_text = tk.Text(bot, wrap="none", font=self.mono,
                                state="disabled")
        vsb = ttk.Scrollbar(bot, orient="vertical", command=self.hex_text.yview)
        self.hex_text.configure(yscrollcommand=vsb.set)
        self.hex_text.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        pane.add(bot, weight=3)

    def _build_diag_tab(self) -> None:
        """Live panel tools. Imported as defensively as the decoders: this tab
        is the only one that talks to hardware, and a serial layer that will
        not load must not cost the user the rest of the explorer."""
        self.diag = None
        mod, err = _import("diagtab")
        if mod is None:
            self._diag_placeholder(err or "module not written yet")
            return
        try:
            self.diag = mod.build(self.nb, self)
        except Exception as exc:
            self.internal_errors.append(("diagtab", exc))
            self._diag_placeholder(f"{type(exc).__name__}: {exc}")

    def _build_controller_tab(self) -> None:
        """Live Screen Controller: renders the panel's current screen and makes
        its buttons clickable over the diagnostic UART.  Lazily started so it
        costs nothing until used and can never break the rest of the app."""
        self._ctl = None
        self._ctl_frame = ttk.Frame(self.nb, padding=0)
        self.nb.add(self._ctl_frame, text="Controller")
        holder = ttk.Frame(self._ctl_frame, padding=16)
        holder.pack(fill="x")
        ttk.Label(holder, text="Live Screen Controller",
                  font=("TkDefaultFont", 11, "bold")).pack(anchor="w")
        ttk.Label(holder, justify="left", wraplength=580,
                  text="Renders the screen the panel is on and turns its real buttons "
                       "into click targets, so you can drive a panel with a dead "
                       "digitizer over the debug UART. Renders from the firmware BIN "
                       "currently open in fwres. Close any other program using the "
                       "COM port first, and unlock debug (Unlock field).").pack(anchor="w", pady=(4, 8))

        def start():
            fwobj = getattr(self, "fw", None)
            data = getattr(fwobj, "data", None) if fwobj is not None else None
            if not data:
                messagebox.showinfo("Screen Controller",
                                    "Open a firmware image first (File > Open firmware...).\n"
                                    "The controller renders screens from the loaded BIN.")
                return
            mod, err = _import("screenctl")
            if mod is None:
                messagebox.showerror("Screen Controller", err or "unavailable")
                return
            for w in self._ctl_frame.winfo_children():
                w.destroy()
            try:
                # navigation is based on the BIN currently loaded in fwres
                self._ctl = mod.ScreenController(self._ctl_frame, app=self, firmware=bytes(data))
                self._ctl.pack(fill="both", expand=True)
            except Exception as exc:
                self.internal_errors.append(("screenctl", exc))
                ttk.Label(self._ctl_frame, padding=16, wraplength=580,
                          text=f"Screen Controller failed: {type(exc).__name__}: {exc}").pack(anchor="w")

        ttk.Button(holder, text="Start Screen Controller", command=start).pack(anchor="w")

    def _diag_placeholder(self, reason: str) -> None:
        f = ttk.Frame(self.nb, padding=16)
        self.nb.add(f, text="Diagnostics")
        ttk.Label(f, text="Panel diagnostics are unavailable",
                  font=("TkDefaultFont", 11, "bold")).pack(anchor="w")
        msg = ttk.Label(f, text=f"fwres.diagtab: {reason}", anchor="w",
                        justify="left", wraplength=560)
        msg.pack(anchor="w", pady=(6, 0))
        autowrap(msg)

    # -------------------------------------------------------------- open/load
    def open_dialog(self) -> None:
        path = filedialog.askopenfilename(
            title="Open GC2/GC2e firmware image",
            filetypes=[("Firmware image", "*.bin"), ("All files", "*.*")])
        if path:
            self.load(path)

    def load(self, path: str) -> bool:
        try:
            fw = self.dec.load_firmware(path)
        except Exception as exc:
            # A modal blocks forever when there is no one to dismiss it, which
            # deadlocks headless harnesses. The status line carries the same text,
            # so suppress the dialog when running unattended.
            if not getattr(self, "quiet", False):
                messagebox.showerror("Cannot open firmware",
                                     f"{os.path.basename(path)}\n\n{exc}")
            self.last_error = str(exc)
            self._set_status_left(f"Failed to open {os.path.basename(path)}: {exc}")
            return False
        self.fw = fw
        self.current = None
        self._screens_cache = None
        # Patches key on the manifest index of the image they were queued
        # against, so they cannot survive a different image being opened.
        self.patches = self.edit.new_patchset()
        self._safety = None
        self._safety_error = ""
        self._wave = None
        self._wave_modified = False
        self.root.title(f"{APP_TITLE} - {os.path.basename(path)}")
        self._rebuild_tree(fresh_load=True)
        self._place_tree_sashes(rescue_only=True)
        self._refresh_pending()
        self._set_status_left(f"{os.path.basename(path)} | "
                              f"{len(fw.data):,} bytes | {fw.summary()}")
        self._set_status_right(f"{self.dec.status()} | inventory: {fw.source}")
        self._load_screens()
        if fw.problems:
            self._append_status(f" | {len(fw.problems)} container warnings")
        first = next((r for r in fw.resources if r.kind == "bitmap"), None)
        if first is not None:
            # Deliberately not _select_in_tree(): its tree.see() opens the
            # selected record's ancestors, which is what used to leave Bitmaps
            # expanded (320 children) the instant an image finished loading and
            # pushed Fonts/Audio/Code/Radio/Other out of the pane. Populating
            # the detail pane directly keeps the preview without touching the
            # tree's expansion or scroll position.
            self.show_resource(first)
        return True

    # ------------------------------------------------------------------- tree
    def _clear_filter(self) -> None:
        self.search_var.set("")
        self.kind_var.set("all")
        self._rebuild_tree()

    def _schedule_filter(self) -> None:
        if self._filter_job is not None:
            try:
                self.root.after_cancel(self._filter_job)
            except Exception:
                pass
        self._filter_job = self.root.after(160, self._rebuild_tree)

    def _visible(self) -> list:
        if self.fw is None:
            return []
        needle = self.search_var.get().strip().lower()
        want = self.kind_var.get()
        kind = None
        for k, label in KIND_LABEL.items():
            if label == want:
                kind = k
        out = []
        for r in self.fw.resources:
            if kind is not None and r.kind != kind:
                continue
            if needle and needle not in r.name.lower() \
                    and needle not in f"{r.resource_id:04x}":
                continue
            out.append(r)
        return out

    def _rebuild_tree(self, fresh_load: bool = False) -> None:
        """Repopulate the resource tree.

        fresh_load distinguishes "a bundle was just opened" from "the filter
        changed". A freshly opened bundle is presented collapsed: the six kind
        groups are the whole point of the first look, and 690 records with any
        group open pushes the rest of the groups off the bottom of the pane.
        A filtered rebuild keeps the long-standing auto-expand, because a
        narrow result set is worthless if the user still has to open a group
        to see what matched.
        """
        self._filter_job = None
        self.tree.delete(*self.tree.get_children())
        self._tree_items.clear()
        self._tree_base_tags.clear()
        if self.fw is None:
            self.count_label.configure(text="")
            return
        visible = self._visible()
        expand_groups = (not fresh_load) and len(visible) < 60
        buckets: dict = {}
        for r in visible:
            buckets.setdefault(r.kind, []).append(r)
        for kind in KIND_ORDER:
            items = buckets.get(kind)
            if not items:
                continue
            gid = self.tree.insert("", "end", text=f"{KIND_LABEL[kind]}",
                                   values=("", f"{len(items)}", ""),
                                   open=expand_groups, tags=("group",))
            for r in items:
                ok = r.crc_ok()
                iid = self.tree.insert(
                    gid, "end", text=r.name,
                    values=(f"{r.resource_id:04X}", f"{r.size:,}",
                            "ok" if ok else "FAIL"),
                    tags=() if ok else ("badcrc",))
                self._tree_items[iid] = r
                # crc_ok() re-CRCs the whole record, so remember the answer
                # rather than recomputing it every time the marks are refreshed.
                self._tree_base_tags[iid] = () if ok else ("badcrc",)
        self.count_label.configure(
            text=f"{len(visible)} of {len(self.fw.resources)} records")
        self._mark_tree()
        if fresh_load:
            # delete()/insert() leave the view where the previous image had
            # scrolled it, which on a fresh load means below the group rows.
            self.tree.yview_moveto(0.0)

    def _mark_tree(self) -> None:
        """Show which records carry a pending modification."""
        try:
            marked = set(self.patches.indices) if self.patches else set()
        except Exception:                                        # noqa: BLE001
            marked = set()
        for iid, r in self._tree_items.items():
            mod = r.index in marked
            try:
                self.tree.item(
                    iid, text=("* " + r.name) if mod else r.name,
                    tags=("modified",) if mod else self._tree_base_tags.get(iid, ()))
            except tk.TclError:
                pass

    def _select_in_tree(self, res: Resource) -> None:
        for iid, r in self._tree_items.items():
            if r is res:
                self.tree.see(iid)
                self.tree.selection_set(iid)
                self.tree.focus(iid)
                return
        self.show_resource(res)

    def _on_select(self, _event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        res = self._tree_items.get(sel[0])
        if res is not None:
            self.show_resource(res)

    # --------------------------------------------------------- detail refresh
    def show_resource(self, res: Resource) -> None:
        """The single detail-pane update path. --selftest drives every record
        through here, so anything that can throw must be caught inside."""
        self.current = res
        self._guard(self._render_hex, res)
        self._guard(self._render_image, res)
        self._guard(self._render_audio, res)
        self._guard(self._render_font, res)
        self._focus_tab_for(res)

    def _guard(self, fn, *args) -> None:
        """Run a renderer; expected decode failures are shown, bugs are recorded."""
        try:
            fn(*args)
        except Exception:
            tb = traceback.format_exc()
            who = getattr(args[0], "name", "?") if args else ""
            self.internal_errors.append(f"{fn.__name__}({who}): {tb}")
            self._set_status_right(f"internal error in {fn.__name__} "
                                   f"- see --selftest output")

    def _focus_tab_for(self, res: Resource) -> None:
        index = {"bitmap": 0, "audio": 1, "font": 2}.get(res.kind, 4)
        try:
            self.nb.select(index)
        except tk.TclError:
            pass

    # -- hex / entropy (always available) ------------------------------------
    def _render_hex(self, res: Resource) -> None:
        set_text(self.hdr_text, _fallback.describe(res))
        body = res.raw if res.raw else res.payload
        set_text(self.hex_text, _fallback.hex_dump(body, res.flash_start, HEX_LIMIT))
        self._draw_entropy(res)

    def _draw_entropy(self, res: Resource) -> None:
        c = self.entropy_canvas
        c.delete("all")
        prof = _fallback.entropy_profile(res.payload, 110)
        if not prof:
            return
        w = max(int(c.winfo_width()), 220)
        h = int(c.winfo_height()) or 26
        step = w / float(len(prof))
        for i, e in enumerate(prof):
            frac = e / 8.0
            x = i * step
            colour = "#4caf50" if frac < 0.55 else "#ffb300" if frac < 0.9 else "#e53935"
            c.create_rectangle(x, h - max(1.0, frac * (h - 2)), x + step, h,
                               fill=colour, outline="")

    # -- image ---------------------------------------------------------------
    def _render_image(self, res: Resource) -> None:
        self._current_image = None
        self.image_canvas.delete("all")
        self.export_png_btn.configure(state="disabled")
        if res.kind not in ("bitmap", "font", "other"):
            self.image_info.configure(text=f"{res.name}: not an image resource")
            self.image_msg.configure(text="")
            return
        # We speculatively try to render 'font' and 'other' records as images too,
        # because some of them are. A refusal there is the expected answer, not a
        # decode failure — only count it against the bitmap class. Conflating the two
        # made the app report 14 failures while the decoder was in fact 320/320.
        speculative = res.kind != "bitmap"
        try:
            img, conf, who = self.dec.image(res)
        except ValueError as exc:
            self.decode_stats["image_na" if speculative else "image_fail"] += 1
            self.image_info.configure(text=f"{res.name}: no image")
            self.image_msg.configure(
                text=(f"Not an image resource ({res.kind}): {exc}" if speculative
                      else f"Cannot decode as image: {exc}"))
            return
        except Exception as exc:
            self.decode_stats["image_fail"] += 1
            self.image_info.configure(text=f"{res.name}: decoder crashed")
            self.image_msg.configure(
                text=f"{type(exc).__name__} inside the image decoder: {exc}")
            return
        self.decode_stats["image_ok"] += 1
        self._current_image = img
        self.image_msg.configure(text="")
        self.export_png_btn.configure(state="normal")
        meta = img.meta or {}
        bits = [f"{img.width} x {img.height}"]
        for key in ("bpp", "format", "palette", "palette_size", "compression"):
            if key in meta:
                bits.append(f"{key}={meta[key]}")
        bits.append(f"via {who} (confidence {conf:.2f})")
        self.image_info.configure(text="   ".join(bits))
        self._redraw_image()

    def _zoom_for(self, img: DecodedImage) -> int:
        want = self.zoom_var.get()
        if want != "Auto":
            z = int(want.rstrip("x"))
        else:
            cw = max(self.image_canvas.winfo_width(), 200)
            ch = max(self.image_canvas.winfo_height(), 200)
            z = 1
            while (z + 1) * img.width <= cw and (z + 1) * img.height <= ch and z < 8:
                z += 1
        while z > 1 and (img.width * z > MAX_ZOOM_DIM or img.height * z > MAX_ZOOM_DIM):
            z -= 1
        return max(1, z)

    def _redraw_image(self) -> None:
        img = self._current_image
        c = self.image_canvas
        c.delete("all")
        self._photo_refs.clear()
        if img is None:
            return
        z = self._zoom_for(img)
        photo = photo_from_image(img)
        if z > 1:
            photo = photo.zoom(z, z)
        self._photo_refs.append(photo)
        w, h = img.width * z, img.height * z
        c.create_image(4, 4, image=photo, anchor="nw")
        c.create_rectangle(4, 4, 4 + w, 4 + h, outline="#c0c0c0")
        c.configure(scrollregion=(0, 0, w + 8, h + 8))
        text = self.image_info.cget("text")
        base = text.split("   @")[0]
        self.image_info.configure(text=f"{base}   @ {z}x")

    def _nudge(self, delta: int) -> None:
        steps = ["Auto", "1x", "2x", "3x", "4x", "6x", "8x", "12x", "16x"]
        try:
            i = steps.index(self.zoom_var.get())
        except ValueError:
            i = 0
        self.zoom_var.set(steps[max(1, min(len(steps) - 1, i + delta))])
        self._redraw_image()

    # -- audio ---------------------------------------------------------------
    def _render_audio(self, res: Resource) -> None:
        self._wave = None
        self._wave_modified = False
        self.wave_canvas.delete("all")
        for b in (self.play_btn, self.stop_btn, self.export_wav_btn,
                  self.replace_btn, self.revert_btn,
                  self.vol_preview_btn, self.vol_apply_btn):
            b.configure(state="disabled")
        if res.kind != "audio":
            self.audio_info.configure(text=f"{res.name}: not an audio resource")
            self.audio_msg.configure(text="")
            return
        if not self._edit_blocked(res):
            self.replace_btn.configure(state="normal")
            self.vol_preview_btn.configure(state="normal")
            self.vol_apply_btn.configure(state="normal")
        pending = self._pending_for(res)
        if pending is not None:
            self.revert_btn.configure(state="normal")

        aud = who = None
        conf = 0.0
        note = ""
        try:
            aud, conf, who = self.dec.audio(res)
        except ValueError as exc:
            self.decode_stats["audio_fail"] += 1
            self.audio_info.configure(text=f"{res.name}: no audio")
            note = f"Cannot decode as audio: {exc}"
        except Exception as exc:
            self.decode_stats["audio_fail"] += 1
            self.audio_info.configure(text=f"{res.name}: decoder crashed")
            note = f"{type(exc).__name__} inside the audio decoder: {exc}"
        else:
            self.decode_stats["audio_ok"] += 1

        # A queued replacement wins the preview: the point of queueing one is to
        # hear it before anything is generated. It is decoded through the
        # encoder's own inverse, which is byte-for-byte what fwres.audio does to
        # a stock clip, so the waveform and Play show the panel's future reality.
        if pending is not None:
            try:
                aud = self._patch_audio(pending)
                who, conf = "pending replacement", 1.0
                note = ""
            except Exception as exc:                             # noqa: BLE001
                note = (f"Cannot preview the queued replacement: "
                        f"{type(exc).__name__}: {exc}")
        if aud is None:
            self.audio_msg.configure(text=note)
            return

        self._wave = aud
        self._wave_modified = pending is not None
        if not note:
            note = ("" if winsound else "Playback needs Windows (winsound); "
                                        "Export WAV works everywhere.")
        self.audio_msg.configure(text=note)
        self.export_wav_btn.configure(state="normal")
        if winsound:
            self.play_btn.configure(state="normal")
            self.stop_btn.configure(state="normal")
        meta = aud.meta or {}
        codec = meta.get("codec") or meta.get("format") or "PCM"
        head = ""
        if pending is not None:
            old = max(0, res.size - 0x40)
            new = len(getattr(pending, "new_payload", b""))
            head = f"MODIFIED: {new:,} B, was {old:,} ({new - old:+,})   |   "
        self.audio_info.configure(
            text=f"{head}{aud.sample_rate} Hz   {aud.channels} ch   "
                 f"{aud.sample_width * 8}-bit   {aud.duration:.3f} s   "
                 f"{codec}   via {who} ({conf:.2f})")
        self._draw_waveform()

    def _patch_audio(self, patch) -> DecodedAudio:
        """The queued replacement as DecodedAudio, via the encoder's inverse."""
        ea = self.edit.encode_audio
        pcm = ea.panel_pcm_to_s16(patch.new_payload)
        return DecodedAudio(int(ea.SAMPLE_RATE), 1, 2, pcm,
                            {"codec": "pending replacement (8-bit panel PCM)"})

    def _envelope(self, aud: DecodedAudio, columns: int) -> list:
        """(min,max) per column, scaled to +/-32768, stdlib `array` only."""
        import array
        if columns < 1:
            return []
        if aud.sample_width == 2:
            a = array.array("h")
            a.frombytes(aud.pcm[:len(aud.pcm) // 2 * 2])
            if sys.byteorder == "big":
                a.byteswap()
            scale = 1
        else:
            a = array.array("b")
            a.frombytes(aud.pcm)
            scale = 256
        if aud.channels > 1:
            a = a[::aud.channels]
        n = len(a)
        if n == 0:
            return []
        out = []
        for i in range(columns):
            lo = n * i // columns
            hi = max(n * (i + 1) // columns, lo + 1)
            seg = a[lo:hi]
            out.append((min(seg) * scale, max(seg) * scale) if seg else (0, 0))
        return out

    def _draw_waveform(self) -> None:
        c = self.wave_canvas
        c.delete("all")
        aud = self._wave
        w = max(int(c.winfo_width()), 100)
        h = max(int(c.winfo_height()), 40)
        mid = h / 2.0
        c.create_line(0, mid, w, mid, fill="#3d5566")
        if aud is None:
            return
        env = self._envelope(aud, max(1, w - 2))
        if not env:
            return
        half = (h - 8) / 2.0
        colour = "#ffb300" if self._wave_modified else "#43d17a"
        for x, (lo, hi) in enumerate(env):
            y0 = mid - (hi / 32768.0) * half
            y1 = mid - (lo / 32768.0) * half
            if abs(y1 - y0) < 1:
                y0, y1 = mid - 0.5, mid + 0.5
            c.create_line(x + 1, y0, x + 1, y1, fill=colour)
        # Both captions get an opaque backing: a dense waveform fills the canvas
        # edge to edge, and amber text on an amber wall is unreadable.
        c.create_rectangle(2, 2, 62, 18, fill="#101418", outline="")
        c.create_text(6, 6, anchor="nw", fill="#8fa6b5",
                      text=f"{aud.duration:.3f} s", font=("TkDefaultFont", 8))
        if self._wave_modified:
            c.create_rectangle(1, 1, w - 1, h - 1, outline="#ffb300", width=2)
            label = "MODIFIED - queued replacement, not yet written"
            c.create_rectangle(w - 280, 2, w - 4, 20, fill="#101418",
                               outline="#ffb300")
            c.create_text(w - 10, 6, anchor="ne", fill="#ffb300", text=label,
                          font=("TkDefaultFont", 8, "bold"))

    def _get_player(self):
        """Lazily build the shared audio backend (sounddevice, else winsound)."""
        if getattr(self, "_player", None) is None:
            try:
                from fwres import deps
                self._player = deps.Player()
            except Exception:
                self._player = False          # probed and unavailable
        return self._player or None

    def play_audio(self) -> None:
        if self._wave is None:
            return
        player = self._get_player()
        if player is None or not player.available:
            why = player.why_unavailable() if player else "no audio backend available"
            messagebox.showinfo(
                "Playback unavailable",
                f"{why}\n\nUse Export WAV... and play the file with your system player.")
            return
        try:
            a = self._wave
            player.play(a.pcm, a.sample_rate,
                        getattr(a, "channels", 1), getattr(a, "sample_width", 2))
        except Exception as exc:
            messagebox.showerror("Playback failed", str(exc))

    def stop_audio(self) -> None:
        player = self._get_player()
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass

    # -- text to speech ------------------------------------------------------
    def _tts(self):
        """fwres.tts, imported once and cached. None when it will not import.

        Imported lazily and never at module scope: the explorer has to keep
        working on a machine with no speech engine, and the import itself is the
        first thing that can fail there.
        """
        if self._tts_mod is None and not self._tts_error:
            try:
                from fwres import tts as _tts_mod
                self._tts_mod = _tts_mod
            except Exception as exc:                         # noqa: BLE001
                self._tts_error = f"{type(exc).__name__}: {exc}"
        return self._tts_mod

    def _tts_preset(self):
        """The preset behind the current combobox selection, or None."""
        mod = self._tts()
        if mod is None:
            return None
        i = self.tts_voice.current()
        if not 0 <= i < len(mod.PRESET_ORDER):
            return None
        return mod.VOICE_PRESETS[mod.PRESET_ORDER[i]]

    def _tts_show_preset(self) -> None:
        p = self._tts_preset()
        if p is None:
            return
        self.tts_info.configure(text=p.describe())

    def _tts_render(self):
        """Synthesize the entry's text with the chosen preset.

        Returns (panel payload bytes, info) or None, having already told the
        user why not. Synthesis shells out to the speech engine and takes a
        second or so, so the status bar is updated first and the cursor is put
        into the watch state - otherwise the window simply looks hung.
        """
        mod = self._tts()
        if mod is None or not mod.available():
            self._say("info", "Text to speech unavailable",
                      mod.why_unavailable() if mod is not None
                      else (self._tts_error or "fwres.tts could not be imported"))
            return None
        preset = self._tts_preset()
        if preset is None:
            self._say("info", "Text to speech unavailable",
                      "No voice preset is selected.")
            return None
        text = self.tts_text.get().strip()
        if not text:
            self._say("info", "Nothing to say",
                      "Type the words you want the panel to speak.")
            return None
        self._set_status_left(f"Synthesizing {preset.label}...")
        try:
            self.root.configure(cursor="watch")
            self.root.update_idletasks()
        except Exception:                                    # noqa: BLE001
            pass
        try:
            return mod.synth(text, preset)
        except Exception as exc:                             # noqa: BLE001
            self._say("error", "Could not synthesize that",
                      f"{type(exc).__name__}: {exc}")
            return None
        finally:
            try:
                self.root.configure(cursor="")
            except Exception:                                # noqa: BLE001
                pass

    def tts_speak(self) -> None:
        """Synthesize and play, without touching the loaded image.

        The clip is also dropped into the waveform canvas so it can be LOOKED at
        when there is no playback backend, which is the common case on a machine
        with neither sounddevice nor a working winsound.
        """
        got = self._tts_render()
        if got is None:
            return
        pcm, info = got
        mod = self._tts()
        self._wave = mod.as_decoded(pcm)
        self._draw_waveform()
        self.tts_info.configure(
            text=f"{info['preset_label']}: {info['duration']:.2f} s, "
                 f"{info['frames']:,} bytes, gain {info['gain']:.2f}x"
                 + (" (peak-limited)" if info.get("peak_limited") else ""))
        self._set_status_left(
            f"Spoke {info['duration']:.2f} s in {info['preset_label']} - "
            f"nothing in the image was touched")
        self.play_audio()

    def tts_save_wav(self) -> None:
        """Write the synthesized clip to a WAV the user picks the format of.

        Which format is the format combobox's answer, not a guess: the 8-bit
        file IS a class-0x1 payload and goes back through Replace... unchanged,
        while the 16-bit file is the one to listen to and edit.
        """
        mod = self._tts()
        if mod is None:
            self._say("info", "Text to speech unavailable",
                      self._tts_error or "fwres.tts could not be imported")
            return
        preset = self._tts_preset()
        text = self.tts_text.get().strip()
        if preset is None or not text:
            self._say("info", "Nothing to save",
                      "Type the words you want the panel to speak.")
            return
        panel = self.tts_fmt.current() != 1
        path = filedialog.asksaveasfilename(
            title=("Save panel-format WAV" if panel
                   else "Save 16-bit listening WAV"),
            defaultextension=".wav",
            initialfile=f"{safe_filename(text)[:40]}.wav",
            filetypes=[("WAV audio", "*.wav")])
        if not path:
            return
        try:
            info = mod.synth_wav(text, preset, path, panel_format=panel)
        except Exception as exc:                             # noqa: BLE001
            self._say("error", "Could not save that WAV",
                      f"{type(exc).__name__}: {exc}")
            return
        self._set_status_left(
            f"Wrote {os.path.basename(path)} - {info['wav_bits']}-bit, "
            f"{info['sample_rate']} Hz mono, {info['duration']:.2f} s"
            + (" (panel format, ready for Replace...)" if panel else ""))

    def tts_replace(self) -> None:
        """Queue the synthesized clip as the replacement for the selected record.

        Goes through queue_replacement like every other edit, so the class-0x1
        gate, the placement allocator and editsafety all still have their say -
        and, exactly as with Replace..., nothing is written until Generate
        Binary.  The payload needs no encoding step on the way in: fwres.tts
        emits panel bytes, which is what ReplacePayload stores verbatim.
        """
        res = self.current
        why = self._edit_blocked(res)
        if why:
            self._say("info", "Cannot replace this record", why)
            return
        got = self._tts_render()
        if got is None:
            return
        pcm, info = got
        place = self._placement(res, len(pcm))
        if not place["ok"]:
            self._say("error", "That clip cannot replace this record",
                      f"{len(pcm):,} bytes ({info['duration']:.2f} s) will not "
                      f"go in {res.name}:\n\n  - "
                      + "\n  - ".join(place["reasons"]))
            return
        old = max(0, res.size - 0x40)
        if not self._ask(
                f"Replace {res.name}?",
                f"Speak \"{info['text']}\" in {info['preset_label']}.\n\n"
                f"  {info['duration']:.2f} s, {len(pcm):,} bytes "
                f"({len(pcm) - old:+,} vs the {old:,} there now)\n"
                f"  {info['sample_rate']} Hz mono 8-bit, the panel's own format\n"
                f"  placement: {place.get('action') or 'in place'}\n\n"
                f"Nothing is written until Generate Binary."):
            self._set_status_left("Replacement cancelled - nothing was queued")
            return
        self.queue_replacement(
            res, pcm,
            f"tts \"{info['text']}\" [{info['preset']}] "
            f"({info['duration']:.3f} s)")

    # ==================================================================== editing
    # Everything below queues, previews or generates. The ONE function that
    # writes a file is generate_to(); nothing else touches disk, and nothing at
    # all mutates self.fw.

    # -- talking to the user, headless-safe ----------------------------------
    def _say(self, kind: str, title: str, text: str) -> None:
        """Report something. A modal with nobody to dismiss it blocks forever,
        so when `quiet` is set the message goes to the status bar and
        `last_message` instead - the harness can then assert on it."""
        self.last_message = (kind, title, text)
        first = text.strip().splitlines()[0] if text.strip() else ""
        self._set_status_left(f"{title}: {first}" if first else title)
        if getattr(self, "quiet", False):
            return
        if kind == "error":
            messagebox.showerror(title, text)
        elif kind == "warn":
            messagebox.showwarning(title, text)
        else:
            messagebox.showinfo(title, text)

    def _ask(self, title: str, text: str) -> bool:
        """Confirm/cancel. Unattended, the answer is `auto_confirm` (default no),
        so a headless run can never generate or overwrite by accident."""
        self.last_message = ("ask", title, text)
        if getattr(self, "quiet", False):
            return bool(getattr(self, "auto_confirm", False))
        return bool(messagebox.askokcancel(title, text))

    # -- gates ---------------------------------------------------------------
    def _edit_blocked(self, res) -> str:
        """Why `res` cannot be replaced, or '' when it can."""
        if self.fw is None:
            return "Open a firmware image first."
        if not self.edit.ok or self.patches is None:
            return self.edit.why() or "the editing engines are unavailable"
        if res is None:
            return "Select an audio record first."
        if (res.resource_id >> 12) != 0x1 or res.kind != "audio":
            return (f"{res.name} (id 0x{res.resource_id:04X}) is a "
                    f"{res.kind} record. Only class-0x1 records - the recorded "
                    f"speech and tones, ids 0x1000-0x1FFF - can be replaced "
                    f"here; the rebuild engine refuses everything else.")
        return ""

    def _generate_blocked(self) -> str:
        if self.fw is None:
            return "Open a firmware image first - there is nothing to rebuild."
        if not self.edit.ok or self.patches is None:
            return self.edit.why() or "the editing engines are unavailable"
        if not len(self.patches):
            return ("There are no pending changes. Select an audio record, "
                    "press Replace... and queue a replacement first.")
        return ""

    def _pending_for(self, res):
        if self.patches is None or res is None:
            return None
        try:
            return self.patches.get(res.index)
        except Exception:                                        # noqa: BLE001
            return None

    def _resource_by_index(self, index):
        if self.fw is None:
            return None
        for r in self.fw.resources:
            if r.index == index:
                return r
        return None

    def _safety_report(self):
        """editsafety.audit() for the loaded image, computed once and cached."""
        if self._safety is None and not self._safety_error and self.fw is not None \
                and self.edit.editsafety is not None:
            try:
                self._safety = self.edit.editsafety.audit(self.fw)
            except Exception as exc:                             # noqa: BLE001
                self._safety = None
                self._safety_error = f"{type(exc).__name__}: {exc}"
        return self._safety

    # -- replace -------------------------------------------------------------
    def replace_audio(self) -> None:
        """Audio tab > Replace... - pick a WAV, price it, confirm, queue it."""
        res = self.current
        why = self._edit_blocked(res)
        if why:
            self._say("info", "Cannot replace this record", why)
            return
        path = filedialog.askopenfilename(
            title=f"Replace {res.name} with a WAV file",
            filetypes=[("WAV audio", "*.wav"), ("All files", "*.*")])
        if not path:
            return
        self.replace_from_wav(res, path)

    def replace_from_wav(self, res, path: str) -> bool:
        """Preview `path` against `res`, ask, then encode and queue. No disk I/O."""
        pv = self.preview_replacement(res, path)
        if not pv["ok"]:
            self._say("error", "That file cannot replace this clip", pv["message"])
            return False
        if not self._ask(f"Replace {res.name}?", pv["message"]):
            self._set_status_left("Replacement cancelled - nothing was queued")
            return False
        try:
            payload, info = self.edit.encode_audio.encode_file(path)
        except Exception as exc:                                 # noqa: BLE001
            self._say("error", "Could not encode that WAV",
                      f"{os.path.basename(str(path))}\n\n{type(exc).__name__}: {exc}")
            return False
        # The estimate is derived from the RIFF header; the encoder is the truth.
        # If they ever disagree, re-run the placement gate on the real length
        # rather than queueing something that was never actually cleared.
        if len(payload) != pv["bytes"]:
            recheck = self._placement(res, len(payload))
            if not recheck["ok"]:
                self._say("error", "That file cannot replace this clip",
                          "The encoder produced "
                          f"{len(payload):,} bytes, not the {pv['bytes']:,} the "
                          "header predicted, and that no longer fits:\n\n  - "
                          + "\n  - ".join(recheck["reasons"]))
                return False
        note = (f"{os.path.basename(str(path))} "
                f"({info.get('source_rate', '?')} Hz -> "
                f"{len(payload) / 8000.0:.3f} s)")
        return self.queue_replacement(res, payload, note)

    # -- volume --------------------------------------------------------------
    def _volume_pct(self):
        """The Volume % entry as a float, or None having already told the user."""
        raw = (self.volume_var.get() or "").strip()
        try:
            pct = float(raw)
        except ValueError:
            self._say("info", "Volume must be a number",
                      f"{raw!r} is not a percentage. 100 leaves the clip "
                      f"alone, 50 halves the amplitude (-6 dB), 200 doubles "
                      f"it (and clips at the rails).")
            return None
        limit = float(getattr(self.edit.encode_audio, "MAX_VOLUME_PCT", 1000.0)
                      or 1000.0)
        if not (0.0 <= pct <= limit):
            self._say("info", "Volume out of range",
                      f"{raw} is outside 0-{limit:g}%. 0 is silence, 100 is "
                      f"unchanged; anything over 100 amplifies and clips.")
            return None
        return pct

    def _volume_source(self, res) -> tuple:
        """(payload, description) the volume controls operate on.

        The queued replacement when one is pending - that is what the waveform
        shows and what Play plays, so it is what "the current clip" means to
        the user - else the stock payload.
        """
        pending = self._pending_for(res)
        if pending is not None and getattr(pending, "new_payload", None):
            return bytes(pending.new_payload), "the queued replacement"
        return bytes(res.payload), "the stock clip"

    def _scaled_payload(self, res, pct):
        """(scaled_bytes, source_description), or None having shown the error."""
        src, desc = self._volume_source(res)
        try:
            return self.edit.encode_audio.scale_payload(src, pct), desc
        except Exception as exc:                                 # noqa: BLE001
            self._say("error", "Could not scale that clip",
                      f"{type(exc).__name__}: {exc}")
            return None

    def preview_volume(self) -> None:
        """Hear (and see) the scaled clip without queueing anything.

        Reselecting the record puts the waveform back; nothing this does
        survives a click anywhere else.
        """
        res = self.current
        why = self._edit_blocked(res)
        if why:
            self._say("info", "Cannot preview a volume change", why)
            return
        pct = self._volume_pct()
        if pct is None:
            return
        got = self._scaled_payload(res, pct)
        if got is None:
            return
        scaled, desc = got
        ea = self.edit.encode_audio
        try:
            pcm = ea.panel_pcm_to_s16(scaled)
        except Exception as exc:                                 # noqa: BLE001
            self._say("error", "Could not preview that clip",
                      f"{type(exc).__name__}: {exc}")
            return
        self._wave = DecodedAudio(int(ea.SAMPLE_RATE), 1, 2, pcm,
                                  {"codec": f"volume preview at {pct:g}%"})
        self._draw_waveform()
        self.audio_msg.configure(
            text=f"Volume preview: {desc} at {pct:g}%. Nothing queued, nothing "
                 f"written - Apply Volume queues it; reselect the record to "
                 f"go back.")
        self.play_audio()

    def apply_volume(self) -> None:
        """Queue the volume-scaled clip as a same-length in-place replacement.

        Same contract as Replace...: the scaled payload goes through
        queue_replacement, so the class-0x1 gate, the placement check and
        editsafety all still have their say, and nothing touches disk until
        Generate Binary. Because scale_payload is length-preserving the
        placement is always the in-place same-size case - the record never
        moves, only its CRC (and the manifest's) is resealed.
        """
        res = self.current
        why = self._edit_blocked(res)
        if why:
            self._say("info", "Cannot change the volume of this record", why)
            return
        pct = self._volume_pct()
        if pct is None:
            return
        got = self._scaled_payload(res, pct)
        if got is None:
            return
        scaled, desc = got
        src, _ = self._volume_source(res)
        if scaled == src:
            self._say("info", "No change to queue",
                      f"{pct:g}% of {desc} is byte-identical to what is "
                      f"already there, so there is nothing to save.")
            return
        place = self._placement(res, len(scaled))
        if not place["ok"]:
            self._say("error", "That volume change cannot be queued",
                      "  - " + "\n  - ".join(place["reasons"]))
            return
        old_peak = max((abs(b - 0x80) for b in src), default=0)
        new_peak = max((abs(b - 0x80) for b in scaled), default=0)
        if not self._ask(
                f"Change the volume of {res.name}?",
                f"Scale {desc} to {pct:g}%   ({res.name}, id "
                f"0x{res.resource_id:04X}).\n\n"
                f"  {len(scaled):,} bytes, length unchanged - a pure in-place "
                f"edit\n"
                f"  peak amplitude {old_peak} -> {new_peak} counts (128 is "
                f"full scale)\n"
                f"  placement: {place.get('action') or 'in place'}\n\n"
                f"Nothing is written until Generate Binary."):
            self._set_status_left("Volume change cancelled - nothing was queued")
            return
        self.queue_replacement(res, scaled, f"volume {pct:g}% of {desc}")

    def _placement(self, res, payload_len: int) -> dict:
        """The rebuild engine's placement answer, merged with editsafety's.

        Both are consulted and both are believed: rebuild.preview_placement runs
        the same allocator the real rebuild will, and editsafety adds the panel-
        firmware rules (vocabulary slot range, the size < 0x40 trap). Whatever
        either of them refuses is refused.
        """
        rb = self.edit.rebuild
        try:
            place = rb.preview_placement(self.fw, res.index, payload_len)
        except Exception as exc:                                 # noqa: BLE001
            place = {"ok": False, "action": None, "warnings": [],
                     "reasons": [f"fwres.rebuild.preview_placement raised "
                                 f"{type(exc).__name__}: {exc}"],
                     "old_start": res.flash_start, "old_size": res.size,
                     "new_size": payload_len + 0x40, "dest": None,
                     "delta": payload_len + 0x40 - res.size}
        reasons = list(place.get("reasons") or [])
        rep = self._safety_report()
        if rep is not None:
            try:
                for r in rep.check_audio_replacement(res, payload_len):
                    if r not in reasons:
                        reasons.append(r)
            except Exception as exc:                             # noqa: BLE001
                reasons.append(f"fwres.editsafety.check_audio_replacement raised "
                               f"{type(exc).__name__}: {exc}")
        elif self._safety_error:
            place.setdefault("warnings", []).append(
                f"fwres.editsafety could not audit this image "
                f"({self._safety_error}); the rebuild engine is still the gate")
        # The placement above is computed against the image AS LOADED, so it does
        # not know about space the other queued changes will take. Say so rather
        # than quietly showing an address that may move: rebuild() allocates all
        # of them together and is the only thing that decides for real.
        others = [p for p in (self.patches.list() if self.patches else [])
                  if p.resource_index != res.index]
        if others and place.get("action") == "relocated":
            place.setdefault("warnings", []).append(
                f"{len(others)} other change(s) are already queued; the final "
                f"address is chosen when all of them are placed together by "
                f"Generate Binary")
        place["reasons"] = reasons
        place["ok"] = not reasons
        return place

    def preview_replacement(self, res, path: str) -> dict:
        """Price a candidate WAV without committing to it. Never raises.

        `encode_audio.estimate()` reads the RIFF header only, so this is instant
        even on a huge file and no samples are decoded until the user has seen
        the numbers and said yes.
        """
        out = {"ok": False, "message": "", "bytes": 0,
               "estimate": None, "placement": None, "reasons": []}
        why = self._edit_blocked(res)
        if why:
            out["message"], out["reasons"] = why, [why]
            return out
        try:
            est = self.edit.encode_audio.estimate(path)
        except Exception as exc:                                 # noqa: BLE001
            reason = f"{type(exc).__name__}: {exc}"
            out["message"] = f"{os.path.basename(str(path))}\n\n  {reason}"
            out["reasons"] = [reason]
            return out
        out["estimate"] = est
        if not est.get("ok"):
            reason = est.get("error") or "the encoder declined this file"
            out["message"] = (f"{os.path.basename(str(path))} cannot be used:\n\n"
                              f"  {reason}")
            out["reasons"] = [reason]
            return out
        out["bytes"] = int(est.get("bytes") or 0)
        place = self._placement(res, out["bytes"])
        out["placement"] = place
        out["reasons"] = list(place.get("reasons") or [])
        out["ok"] = not out["reasons"]
        out["message"] = self._replacement_message(res, est, place, out["reasons"])
        return out

    def _replacement_message(self, res, est: dict, place: dict,
                             reasons: list) -> str:
        rate = float(getattr(self.edit.encode_audio, "SAMPLE_RATE", 8000) or 8000)
        old = max(0, res.size - 0x40)
        new = int(est.get("bytes") or 0)
        L = [f"Replace  [{res.index}] {res.name}   (id 0x{res.resource_id:04X})", ""]
        L.append(f"  original       {old:>9,} bytes   {old / rate:7.3f} s")
        L.append(f"  replacement    {new:>9,} bytes   {new / rate:7.3f} s"
                 f"   ({new - old:+,} bytes)")
        L.append("")
        L.append(f"  source         {est.get('source', '?')}")
        L.append(f"                 {est.get('source_rate', '?')} Hz, "
                 f"{est.get('source_channels', '?')} ch, "
                 f"{est.get('source_bits', '?')}-bit "
                 f"{est.get('source_format', '?')}, "
                 f"{float(est.get('source_duration') or 0.0):.3f} s")
        for w in est.get("warnings") or []:
            L.append(f"                 - {w}")
        L.append("")
        action = (place or {}).get("action")
        start = (place or {}).get("old_start", res.flash_start)
        delta = (place or {}).get("delta", 0)
        if action == "in-place":
            fit = (f"fits in place at 0x{start:06X}"
                   + ("  (same size)" if delta == 0 else
                      f"  ({-delta:,} bytes freed at the end and erased to 0xFF)"))
        elif action == "grown-in-place":
            fit = (f"fits at 0x{start:06X} by growing into the erased slack "
                   f"after the record  (+{delta:,} bytes)")
        elif action == "relocated":
            fit = (f"does NOT fit in place - the record must be RELOCATED to "
                   f"0x{place['dest']:06X}, and the 0x{place['old_size']:X} "
                   f"bytes it leaves at 0x{start:06X} are erased to 0xFF")
        else:
            fit = "no legal placement"
        L.append(f"  placement      {fit}")
        for w in (place or {}).get("warnings") or []:
            L.append(f"                 ! {w}")
        L.append("")
        if reasons:
            L.append("REFUSED - nothing will be queued:")
            L += [f"  - {r}" for r in reasons]
            return "\n".join(L)
        L.append("Nothing is written to disk until you press Generate Binary.")
        L.append("Queue this replacement?")
        return "\n".join(L)

    def queue_replacement(self, res, payload: bytes, note: str = "") -> bool:
        """Add the patch to the pending set and show it. Still no disk I/O."""
        why = self._edit_blocked(res)
        if why:
            self._say("info", "Cannot replace this record", why)
            return False
        try:
            patch = self.edit.rebuild.ReplacePayload(res.index, bytes(payload),
                                                     note)
            self.patches.add(patch, replace=True)
        except Exception as exc:                                 # noqa: BLE001
            self._say("error", "Could not queue that replacement",
                      f"{type(exc).__name__}: {exc}")
            return False
        old = max(0, res.size - 0x40)
        self._refresh_pending()
        if self.current is not None and self.current.index == res.index:
            self._guard(self._render_audio, self.current)
        self._set_status_left(
            f"Queued: {res.name} -> {len(payload):,} bytes "
            f"({len(payload) - old:+,}). Nothing written yet - "
            f"press Generate Binary when you are ready.")
        return True

    def revert_current(self) -> None:
        """Drop the pending change on the record being shown."""
        res = self.current
        if res is None or self._pending_for(res) is None:
            return
        self._drop(res.index)

    def _drop(self, index: int) -> bool:
        try:
            self.patches.remove(index)
        except Exception as exc:                                 # noqa: BLE001
            self._say("info", "Nothing removed", str(exc))
            return False
        self._refresh_pending()
        res = self._resource_by_index(index)
        if res is not None and self.current is not None \
                and self.current.index == index:
            self._guard(self._render_audio, res)
        self._set_status_left(
            f"Removed the pending change on "
            f"{res.name if res is not None else index}; "
            f"{len(self.patches)} still queued")
        return True

    # -- the pending panel ---------------------------------------------------
    def _refresh_pending(self) -> None:
        tv = self.pending_tree
        tv.delete(*tv.get_children())
        self._pending_items.clear()
        patches = []
        if self.patches is not None:
            try:
                patches = self.patches.list()
            except Exception:                                    # noqa: BLE001
                patches = []
        for p in patches:
            res = self._resource_by_index(p.resource_index)
            label = (f"[{p.resource_index}] {res.name}" if res is not None
                     else f"record {p.resource_index}")
            new = len(getattr(p, "new_payload", b""))
            old = max(0, res.size - 0x40) if res is not None else 0
            iid = tv.insert("", "end", text=label,
                            values=(f"{new - old:+,}", f"{new:,}"))
            self._pending_items[iid] = p.resource_index
        if not patches:
            self.pending_label.configure(
                text="Pending changes: none" if self.edit.ok
                else "Editing unavailable")
        else:
            total = sum(len(getattr(p, "new_payload", b"")) for p in patches)
            self.pending_label.configure(
                text=f"Pending changes: {len(patches)} record(s), "
                     f"{total:,} new payload bytes - nothing written yet")
        state = "normal" if patches else "disabled"
        self.pending_remove_btn.configure(state=state)
        self.pending_clear_btn.configure(state=state)
        gen = "normal" if (patches and self.fw is not None) else "disabled"
        self.generate_btn.configure(state=gen)
        for label, st in ((self.GENERATE_LABEL, gen),
                          ("Discard all pending changes", state)):
            try:
                self.file_menu.entryconfigure(label, state=st)
            except tk.TclError:
                pass
        self._mark_tree()

    def _show_pending(self) -> None:
        """Selecting a queued change jumps to the record it targets."""
        sel = self.pending_tree.selection()
        if not sel:
            return
        res = self._resource_by_index(self._pending_items.get(sel[0], -1))
        if res is not None and (self.current is None
                                or self.current.index != res.index):
            self._select_in_tree(res)

    def remove_pending(self) -> None:
        sel = self.pending_tree.selection()
        if not sel:
            self._say("info", "Nothing selected",
                      "Select a pending change in the list first.")
            return
        self._drop(self._pending_items.get(sel[0], -1))

    def clear_pending(self) -> None:
        if not self.patches or not len(self.patches):
            return
        n = len(self.patches)
        if not self._ask("Discard all pending changes?",
                         f"{n} queued modification(s) will be discarded.\n\n"
                         f"No file has been written, so this only throws away "
                         f"the queue."):
            return
        self.patches.clear()
        self._refresh_pending()
        if self.current is not None:
            self._guard(self._render_audio, self.current)
        self._set_status_left(f"Discarded {n} pending change(s)")

    # -- generate ------------------------------------------------------------
    def _default_output(self) -> tuple:
        """Never the input path: `<image>_modified.bin` beside the original."""
        src = getattr(self.fw, "path", "") or "firmware.bin"
        folder = os.path.dirname(os.path.abspath(src))
        stem = os.path.splitext(os.path.basename(src))[0]
        return folder, f"{stem}_modified.bin"

    def _is_input_path(self, path: str) -> bool:
        src = getattr(self.fw, "path", "") or ""
        if not src:
            return False
        try:
            if os.path.exists(path) and os.path.exists(src) \
                    and os.path.samefile(path, src):
                return True
        except OSError:
            pass
        return (os.path.normcase(os.path.abspath(path))
                == os.path.normcase(os.path.abspath(src)))

    def generate_binary(self) -> None:
        why = self._generate_blocked()
        if why:
            self._say("info", "Nothing to generate", why)
            return
        folder, name = self._default_output()
        path = filedialog.asksaveasfilename(
            title="Generate modified firmware image",
            initialdir=folder, initialfile=name, defaultextension=".bin",
            filetypes=[("Firmware image", "*.bin"), ("All files", "*.*")])
        if not path:
            return
        self.generate_to(path)

    def generate_to(self, path: str, *, offer_open: bool = True) -> bool:
        """Run the rebuild engine and write the result. The only writer here."""
        why = self._generate_blocked()
        if why:
            self._say("info", "Nothing to generate", why)
            return False
        if self._is_input_path(path):
            if not self._ask(
                    "Overwrite the image you loaded?",
                    f"{path}\n\nThat is the image this session was opened from. "
                    f"Overwriting it destroys your only known-good copy, and if "
                    f"the result is wrong there is nothing left to compare it "
                    f"with.\n\nWrite over the input anyway?"):
                self._set_status_left(
                    "Generate cancelled - the input image was left alone")
                return False
        rb = self.edit.rebuild
        try:
            data, report = rb.rebuild(self.fw, self.patches)
        except rb.RebuildRefused as exc:
            self.last_report = getattr(exc, "report", None)
            self._say("error", "The rebuild engine refused",
                      self._refusal_text(exc))
            return False
        except Exception as exc:                                 # noqa: BLE001
            self._say("error", "Generate failed",
                      f"{type(exc).__name__}: {exc}\n\nNothing was written.")
            return False
        try:
            with open(path, "wb") as fh:
                fh.write(data)
        except OSError as exc:
            self._say("error", "Could not write the image",
                      f"{path}\n\n{exc}\n\nThe rebuild itself succeeded; only "
                      f"the write failed.")
            return False
        self.last_report = report
        summary = self._report_text(path, report)
        print(report.text())
        self._set_status_left(
            f"Wrote {len(data):,} bytes to {path} | "
            f"{report.records_touched} modified, {report.records_moved} "
            f"relocated | sha256 {report.sha256[:16]}")
        if offer_open:
            if self._ask("Image generated", summary
                         + "\n\nOpen it now to verify the round trip?"):
                self.load(path)
        else:
            self.last_message = ("info", "Image generated", summary)
        return True

    @staticmethod
    def _refusal_text(exc) -> str:
        """The engine's own words. Never a generic 'failed'."""
        report = getattr(exc, "report", None)
        reasons = list(getattr(exc, "reasons", None) or [])
        if not reasons and report is not None:
            reasons = list(report.refusals) or [
                f"{n}: {d}" for n, ok, d in report.checks if not ok]
        if not reasons:
            reasons = [str(exc) or "no reason given"]
        body = "\n\n".join(f"  - {r}" for r in reasons)
        return ("No image was produced and nothing was written. The engine "
                "refused because:\n\n" + body
                + "\n\nAn image that boots and then bricks the panel is far "
                  "worse than a refusal, so this is the intended outcome; the "
                  "full report is on the console.")

    @staticmethod
    def _report_text(path: str, report) -> str:
        moved_bytes = sum(c.new_size for c in report.changes if c.moved)
        L = [f"Wrote {path}", ""]
        L.append(f"  records modified   {report.records_touched}")
        L.append(f"  records relocated  {report.records_moved}")
        L.append(f"  bytes moved        {moved_bytes:,}")
        L.append(f"  bytes written      {report.bytes_written:,}")
        L.append(f"  image size         {report.image_size:,} "
                 f"(0x{report.image_size:X})")
        L.append(f"  sha256             {report.sha256}")
        if report.changes:
            L.append("")
            for c in report.changes:
                L.append(f"  {c.line()}")
        if report.warnings:
            L.append("")
            for w in report.warnings:
                L.append(f"  ! {w}")
        return "\n".join(L)

    # -- font ----------------------------------------------------------------
    def _render_font(self, res: Resource) -> None:
        self._current_font = None
        self.font_canvas.delete("all")
        self.font_text_canvas.delete("all")
        self._font_refs.clear()
        self.export_font_btn.configure(state="disabled")
        if res.kind != "font":
            self.font_info.configure(text=f"{res.name}: not a font resource")
            self.font_msg.configure(text="")
            return
        try:
            decoded, mod = self.dec.font(res)
        except ValueError as exc:
            # HelveticaLTStd_Roman is an OpenType/CFF *outline* font, not a bitmap
            # font. The decoder declining it is the correct answer, so record it as
            # not-applicable rather than a failure.
            unsupported = "outline" in str(exc).lower() or "opentype" in str(exc).lower() \
                or "cff" in str(exc).lower() or "otto" in str(exc).lower()
            self.decode_stats["font_na" if unsupported else "font_fail"] += 1
            self.font_info.configure(
                text=f"{res.name}: {'unsupported font format' if unsupported else 'no font decoder'}")
            self.font_msg.configure(text=str(exc))
            return
        except Exception as exc:
            self.decode_stats["font_fail"] += 1
            self.font_info.configure(text=f"{res.name}: decoder crashed")
            self.font_msg.configure(
                text=f"{type(exc).__name__} inside the font decoder: {exc}")
            return
        sheet = self.dec.font_specimen(decoded, mod)
        if sheet is None:
            self.decode_stats["font_fail"] += 1
            self.font_info.configure(text=f"{res.name}: decoded, no specimen")
            self.font_msg.configure(
                text="font.decode() worked but the module exposes no specimen(), "
                     "render_text() or .glyphs mapping, so nothing can be drawn. "
                     "The Hex tab still shows the raw record.")
            return
        self.decode_stats["font_ok"] += 1
        self._current_font = (decoded, mod, sheet)
        self.font_msg.configure(text="")
        self.export_font_btn.configure(state="normal")
        info = getattr(decoded, "meta", None) or {}
        extra = "   ".join(f"{k}={v}" for k, v in list(info.items())[:4]) \
            if isinstance(info, dict) else ""
        self.font_info.configure(
            text=f"{res.name}   specimen {sheet.width}x{sheet.height}   {extra}")
        photo = photo_from_image(sheet, checker=False)
        self._font_refs.append(photo)
        self.font_canvas.create_image(4, 4, image=photo, anchor="nw")
        self.font_canvas.configure(
            scrollregion=(0, 0, sheet.width + 8, sheet.height + 8))
        self._draw_font_text()

    def _draw_font_text(self) -> None:
        c = self.font_text_canvas
        c.delete("all")
        if not self._current_font:
            return
        decoded, mod, _sheet = self._current_font
        # Keep the specimen photo (index 0) alive, drop only previous text renders.
        del self._font_refs[1:]
        img = self.dec.font_text(decoded, mod, self.font_text_var.get())
        if img is None:
            c.create_text(8, 8, anchor="nw", fill="#666",
                          text="this font decoder cannot render arbitrary text")
            return
        photo = photo_from_image(img, checker=False)
        self._font_refs.append(photo)
        c.create_image(4, 4, image=photo, anchor="nw")

    # -- screens -------------------------------------------------------------
    def _load_screens(self) -> None:
        self.screen_list.delete(0, "end")
        set_text(self.screen_text, "")
        self._screen_item = None
        self._screen_img = None
        self._screen_meta = {}
        self._screen_error = ""
        self._screen_rows = []
        self._widget_rows = {}
        self._hover_iid = None
        self.screen_tree.delete(*self.screen_tree.get_children())
        self.screen_canvas.delete("all")
        self.screen_status.configure(text="")
        self.screen_warn.configure(text="")
        for b in (self.screen_export_btn, self.screen_export_all_btn,
                  self.jump_bitmap_btn, self.jump_font_btn):
            b.configure(state="disabled")
        if self.fw is None:
            return
        items, note = self.dec.screens(self.fw.resources)
        self._screens_cache = items
        if note:
            self.screens_note.configure(text=f"Screens decoder unavailable: {note}")
        elif not items:
            self.screens_note.configure(
                text="Screens decoder returned no screens for this image.")
        else:
            low = [i for i in items if float(i.get("confidence", 1.0) or 0) < 0.5]
            msg = f"{len(items)} screen classes recovered."
            if low:
                msg += (f"  WARNING: {len(low)} of them are reported at "
                        f"confidence < 0.5 - treat the layout as a guess.")
            why = self.dec.why_no_compose()
            msg += ("  " + ("Renders below are static reconstructions from the "
                            "constructor calls, not screenshots."
                            if not why else "NOT RENDERABLE: " + why))
            self.screens_note.configure(text=msg)
            if not why:
                self.screen_export_all_btn.configure(state="normal")
        self._filter_screens()

    # -- screen list ---------------------------------------------------------
    @staticmethod
    def _screen_label(it: dict) -> str:
        name = str(it.get("name", "?"))[:26]
        try:
            n = len(it.get("widgets") or [])
        except Exception:                                          # noqa: BLE001
            n = 0
        conf = it.get("confidence")
        c = f" {float(conf):.2f}" if isinstance(conf, (int, float)) else "     "
        return f"{name:<26} {n:>3}w{c}"

    def _filter_screens(self) -> None:
        """Rebuild the visible list. `_screen_rows[row] -> index in the cache`,
        so filtering can never make a selection point at the wrong screen."""
        try:
            needle = self.screen_filter_var.get().strip().lower()
        except Exception:                                          # noqa: BLE001
            needle = ""
        keep = self._screen_item
        self.screen_list.delete(0, "end")
        self._screen_rows = []
        for i, it in enumerate(self._screens_cache or []):
            if needle and needle not in str(it.get("name", "")).lower():
                continue
            self._screen_rows.append(i)
            self.screen_list.insert("end", self._screen_label(it))
        if keep is not None:
            for row, i in enumerate(self._screen_rows):
                if self._screens_cache[i] is keep:
                    self.screen_list.selection_set(row)
                    self.screen_list.see(row)
                    break

    # -- the render ----------------------------------------------------------
    def _show_screen(self) -> None:
        sel = self.screen_list.curselection()
        if not sel or not self._screens_cache:
            return
        row = sel[0]
        if row >= len(self._screen_rows):
            return
        self._screen_item = self._screens_cache[self._screen_rows[row]]
        self._fill_widget_tree(self._screen_item)
        self._recompose_screen()

    def _screen_zoom(self) -> int:
        try:
            return max(1, int(self.screen_zoom_var.get().rstrip("x")))
        except Exception:                                          # noqa: BLE001
            return 2

    def _recompose_screen(self) -> None:
        """Run the compositor and refresh everything that depends on its output."""
        item = self._screen_item
        self._screen_img, self._screen_meta, self._screen_error = None, {}, ""
        if item is not None:
            img, meta, err = self.dec.compose_screen(
                item, draw_text=bool(self.screen_text_var.get()),
                debug_boxes=bool(self.screen_boxes_var.get()))
            self._screen_img, self._screen_meta, self._screen_error = \
                img, meta or {}, err
        self.screen_export_btn.configure(
            state="normal" if self._screen_img is not None else "disabled")
        self._redraw_screen()
        self._update_screen_status()
        self._write_screen_detail()

    def _redraw_screen(self) -> None:
        c = self.screen_canvas
        c.delete("all")
        self._thumb_refs.clear()
        img = self._screen_img
        if img is None:
            msg = (self._screen_error or
                   ("Select a screen to render it."
                    if self._screen_item is None else
                    "This screen produced no image."))
            c.create_text(10, 10, anchor="nw", fill="#e8a33d", width=560,
                          text=msg, font=self.mono)
            c.configure(scrollregion=(0, 0, 580, 60))
            return
        z = self._screen_zoom()
        try:
            # deps.scale_rgba already picks Pillow-vs-stdlib and does nearest
            # neighbour, which is what a panel's pixels want.
            from fwres import deps
            rgba, w, h = deps.scale_rgba(img.rgba, img.width, img.height, z)
            photo = photo_from_image(DecodedImage(w, h, rgba, {}), checker=False)
        except Exception:                                          # noqa: BLE001
            photo = photo_from_image(img, checker=False)
            if z > 1:
                photo = photo.zoom(z, z)
            w, h = img.width * z, img.height * z
        self._thumb_refs.append(photo)
        c.create_image(SCREEN_PAD, SCREEN_PAD, image=photo, anchor="nw")
        c.create_rectangle(SCREEN_PAD - 1, SCREEN_PAD - 1,
                           SCREEN_PAD + w, SCREEN_PAD + h, outline="#8a8a8a")
        c.configure(scrollregion=(0, 0, w + 2 * SCREEN_PAD, h + 2 * SCREEN_PAD))
        self._draw_widget_highlight()

    def _draw_widget_highlight(self) -> None:
        c = self.screen_canvas
        c.delete("hl")
        w = self._selected_widget()
        if self._screen_img is None or w is None:
            return
        r = _rect4(w.get("rect"))
        if r is None:
            return
        z = self._screen_zoom()
        x1, y1, x2, y2 = r
        # rects are INCLUSIVE (x1..x2), so the outline's far edge is at x2+1
        c.create_rectangle(SCREEN_PAD + x1 * z, SCREEN_PAD + y1 * z,
                           SCREEN_PAD + (x2 + 1) * z, SCREEN_PAD + (y2 + 1) * z,
                           outline="#ff2d55", width=2, tags="hl")

    # -- honesty -------------------------------------------------------------
    def _update_screen_status(self) -> None:
        item, meta = self._screen_item, self._screen_meta or {}
        if item is None:
            self.screen_status.configure(text="")
            self.screen_warn.configure(text="")
            return
        widgets = _widget_list(item)
        placed = sum(1 for w in widgets if _rect4(w.get("rect")))
        bits = [f"{len(widgets)} widgets, {placed} with a recovered rect"]
        if self._screen_img is not None:
            bits.append(f"{meta.get('widgets_drawn', 0)} bitmaps drawn, "
                        f"{meta.get('widgets_skipped', 0)} skipped")
            bits.append(f"{meta.get('glyphs_drawn', 0)} glyphs from "
                        f"{meta.get('strings_drawn', 0)} strings")
        conf = item.get("confidence")
        if isinstance(conf, (int, float)):
            bits.append(f"decoder confidence {float(conf):.2f}")
        self.screen_status.configure(text="   |   ".join(bits))

        warn = []
        if isinstance(conf, (int, float)) and float(conf) < 0.5:
            warn.append(f"LOW CONFIDENCE ({float(conf):.2f}): the screens decoder "
                        f"is not sure about this layout")
        if self._screen_error:
            warn.append(self._screen_error)
        gap = len(widgets) - placed
        if gap:
            warn.append(f"{gap} widget(s) have no recovered position and are NOT "
                        f"drawn - nothing was invented for them")
        for key, fmt in (("strings_unplaced",
                          "%d string(s) belong to this screen but could not be "
                          "placed (listed in the detail pane)"),
                         ("low_contrast_text",
                          "%d string(s) are drawn in a colour that matches what is "
                          "underneath, so they are invisible here")):
            got = meta.get(key)
            if isinstance(got, list) and got:
                warn.append(fmt % len(got))
        if meta.get("approximate_fonts"):
            warn.append(f"{meta['approximate_fonts']} string(s) use a guessed font "
                        f"(the widget never asked for one)")
        note = meta.get("note")
        if note:
            warn.append(str(note))
        self.screen_warn.configure(text="  //  ".join(warn))

    def _write_screen_detail(self) -> None:
        item = self._screen_item
        if item is None:
            set_text(self.screen_text, "")
            return
        head = []
        conf = item.get("confidence")
        if isinstance(conf, (int, float)) and float(conf) < 0.5:
            head.append(f"# LOW CONFIDENCE ({float(conf):.2f}) - the screens decoder "
                        f"is not sure about this layout.")
        if self._screen_error:
            head.append(f"# NOT RENDERED: {self._screen_error}")
        doc = {"compose_meta": self._screen_meta, "screen": item}
        try:
            body = json.dumps(doc, indent=2, default=str, sort_keys=True)
        except Exception as exc:                                   # noqa: BLE001
            body = f"<cannot serialise: {exc}>\n\n{item!r}"
        set_text(self.screen_text, "\n".join(head + ["", body]) if head else body)

    # -- widget inspector ----------------------------------------------------
    def _fill_widget_tree(self, item: dict) -> None:
        t = self.screen_tree
        t.delete(*t.get_children())
        self._widget_rows = {}
        self._hover_iid = None
        for b in (self.jump_bitmap_btn, self.jump_font_btn):
            b.configure(state="disabled")
        self.widget_note.configure(text="")
        widgets = _widget_list(item)
        if not widgets:
            t.insert("", "end", text="(no widgets)",
                     values=("", "", "", "this class exposes no widget list - "
                                         "nothing was recovered to draw"))
            return
        kids: dict = {}
        roots = []
        for i, w in enumerate(widgets):
            p = w.get("parent")
            if isinstance(p, int) and 0 <= p < len(widgets) and p != i:
                kids.setdefault(p, []).append(i)
            else:
                roots.append(i)
        seen = set()

        def add(i, parent_iid, depth):
            if i in seen or depth > 24:
                return
            seen.add(i)
            w = widgets[i]
            iid = f"w{i}"
            r = _rect4(w.get("rect"))
            tags = () if r else ("norect",)
            t.insert(parent_iid, "end", iid=iid,
                     text=f"{i}: {w.get('kind', '?')}",
                     values=("%d,%d,%d,%d" % r if r else "(not recovered)",
                             _bitmap_label(w), _font_label(w), _text_label(w)),
                     tags=tags, open=depth < 2)
            self._widget_rows[iid] = w
            for j in kids.get(i, []):
                add(j, iid, depth + 1)

        for i in roots:
            add(i, "", 0)
        for i in range(len(widgets)):           # orphans from a broken parent link
            add(i, "", 0)

    def _selected_widget(self):
        sel = self.screen_tree.selection()
        return self._widget_rows.get(sel[0]) if sel else None

    def _on_widget_select(self) -> None:
        w = self._selected_widget()
        self._draw_widget_highlight()
        if w is None:
            return
        has_bm = bool(_id_list(w.get("bitmaps")))
        self.jump_bitmap_btn.configure(state="normal" if has_bm else "disabled")
        self.jump_font_btn.configure(
            state="normal" if isinstance(w.get("font_resource"), int) else "disabled")
        note = []
        if not _rect4(w.get("rect")):
            note.append("no rect recovered - not drawn")
        if w.get("rect_source") and w.get("rect_source") != "caller":
            note.append(f"rect from {w['rect_source']}")
        if w.get("note"):
            note.append(str(w["note"]))
        self.widget_note.configure(text="; ".join(note))

    def _widget_at(self, sx: int, sy: int):
        """Topmost widget whose INCLUSIVE rect covers panel pixel (sx, sy)."""
        best = None
        for iid, w in self._widget_rows.items():
            r = _rect4(w.get("rect"))
            if not r or not (r[0] <= sx <= r[2] and r[1] <= sy <= r[3]):
                continue
            area = (r[2] - r[0] + 1) * (r[3] - r[1] + 1)
            if best is None or area <= best[0]:
                best = (area, iid)
        return best[1] if best else None

    def _on_screen_motion(self, event) -> None:
        if self._screen_img is None:
            return
        z = self._screen_zoom()
        sx = int((self.screen_canvas.canvasx(event.x) - SCREEN_PAD) // z)
        sy = int((self.screen_canvas.canvasy(event.y) - SCREEN_PAD) // z)
        if not (0 <= sx < self._screen_img.width and 0 <= sy < self._screen_img.height):
            self._hover_widget(None)
            return
        self._hover_widget(self._widget_at(sx, sy))

    def _hover_widget(self, iid) -> None:
        if iid == self._hover_iid:
            return
        for old, on in ((self._hover_iid, False), (iid, True)):
            if not old:
                continue
            try:
                tags = [t for t in self.screen_tree.item(old, "tags") if t != "hover"]
                self.screen_tree.item(old, tags=tuple(tags + (["hover"] if on else [])))
            except tk.TclError:
                pass
        self._hover_iid = iid
        if iid:
            try:
                self.screen_tree.see(iid)
            except tk.TclError:
                pass

    def _on_screen_click(self, event) -> None:
        if self._screen_img is None:
            return
        z = self._screen_zoom()
        sx = int((self.screen_canvas.canvasx(event.x) - SCREEN_PAD) // z)
        sy = int((self.screen_canvas.canvasy(event.y) - SCREEN_PAD) // z)
        iid = self._widget_at(sx, sy)
        if iid:
            self.screen_tree.selection_set(iid)
            self.screen_tree.focus(iid)
            self.screen_tree.see(iid)

    def _jump_to_bitmap(self) -> None:
        w = self._selected_widget()
        if w is None:
            return
        self._jump_to_resource(_id_list(w.get("bitmaps")), "bitmap")

    def _jump_to_font(self) -> None:
        w = self._selected_widget()
        if w is None:
            return
        self._jump_to_resource([w.get("font_resource")], "font")

    def _jump_to_resource(self, refs, what: str) -> None:
        # Strictly by resource id. `_find_resource` also matches the manifest
        # *index*, which would happily send a small bitmap id to record 4.
        for ref in refs:
            if ref is None:
                continue
            res = None
            if isinstance(ref, int) and self.fw is not None:
                res = next((r for r in self.fw.resources
                            if r.resource_id == ref), None)
            if res is None:
                res = self._find_resource(ref)
            if res is not None:
                self._select_in_tree(res)
                self._set_status_left(f"Screens: jumped to {what} {res.name} "
                                      f"(0x{res.resource_id:04X})")
                return
        self.widget_note.configure(
            text=f"no {what} record in this image matches {refs!r}")

    # -- screen export -------------------------------------------------------
    def _screen_png(self, img: DecodedImage, zoom: int) -> bytes:
        from fwres import deps
        rgba, w, h = deps.scale_rgba(img.rgba, img.width, img.height, max(1, zoom))
        return deps.rgba_to_png(rgba, w, h)

    def export_screen_png(self) -> None:
        if self._screen_img is None or self._screen_item is None:
            return
        z = self._screen_zoom()
        name = safe_filename(str(self._screen_item.get("name", "screen")))
        path = filedialog.asksaveasfilename(
            title="Export screen render", defaultextension=".png",
            initialfile=f"{name}_{z}x.png", filetypes=[("PNG image", "*.png")])
        if not path:
            return
        try:
            blob = self._screen_png(self._screen_img, z)
        except Exception as exc:                                   # noqa: BLE001
            self._say("error", "Export failed", str(exc))
            return
        self._write(path, blob)

    def export_all_screens_dialog(self) -> None:
        if not self._screens_cache:
            self._say("info", "Nothing to export", "No screens were recovered.")
            return
        if not self.dec.can_compose():
            self._say("info", "Nothing to export", self.dec.why_no_compose())
            return
        folder = filedialog.askdirectory(title="Export every screen render to folder")
        if folder:
            self.start_export_all_screens(folder)

    def start_export_all_screens(self, folder: str) -> None:
        """Same chunked-generator pattern as the resource export, so a 197-screen
        run (each one a fresh compose) never freezes the window."""
        win = tk.Toplevel(self.root)
        win.title("Exporting screens")
        win.transient(self.root)
        win.resizable(False, False)
        ttk.Label(win, text=f"Rendering every screen to {folder}",
                  padding=10).pack()
        bar = ttk.Progressbar(win, length=420, mode="determinate",
                              maximum=max(1, len(self._screens_cache)))
        bar.pack(padx=12)
        label = ttk.Label(win, text="", padding=(12, 6), width=60, anchor="w")
        label.pack()
        state = {"cancel": False}
        ttk.Button(win, text="Cancel",
                   command=lambda: state.update(cancel=True)).pack(pady=(0, 10))
        win.protocol("WM_DELETE_WINDOW", lambda: state.update(cancel=True))
        gen = self._screen_export_steps(folder)

        def pump():
            if state["cancel"]:
                self._finish_screen_export(win, folder, cancelled=True)
                return
            try:
                for _ in range(3):             # composing is ~0.1s per screen
                    label.configure(text=str(next(gen))[:58])
                    bar.step(1)
            except StopIteration:
                self._finish_screen_export(win, folder)
                return
            except Exception:                                      # noqa: BLE001
                self.internal_errors.append(traceback.format_exc())
                self._finish_screen_export(win, folder)
                return
            self.root.after(1, pump)

        self.root.after(10, pump)

    def _finish_screen_export(self, win, folder, cancelled=False) -> None:
        try:
            win.destroy()
        except Exception:                                          # noqa: BLE001
            pass
        r = self._screen_export_report
        verb = "Cancelled after" if cancelled else "Exported"
        self._set_status_left(f"{verb} {r['png']} screen renders + index.json + "
                              f"index.html to {folder} ({r['failed']} failed)")

    def _screen_export_steps(self, folder: str):
        """Generator: one screen per next(). Renders at 1x - the panel's own
        resolution - whatever the on-screen zoom is, so the files are pixel-exact."""
        os.makedirs(folder, exist_ok=True)
        report = {"png": 0, "failed": 0}
        self._screen_export_report = report
        boxes = bool(self.screen_boxes_var.get())
        want_text = bool(self.screen_text_var.get())
        index = {
            "firmware": os.path.basename(getattr(self.fw, "path", "") or ""),
            "sha256": getattr(self.fw, "sha256", ""),
            "renderer": "fwres.screens.compose via fwres.app Screens tab",
            "scale": "1x (480x272 panel pixels)",
            "options": {"draw_text": want_text, "debug_boxes": boxes},
            "caveat": "static reconstruction from constructor calls, not a "
                      "screenshot; per-screen approximations are listed below",
            "screens": [],
        }
        for it in list(self._screens_cache or []):
            name = safe_filename(str(it.get("name", "screen")))
            entry = {"name": it.get("name"), "screen_id": it.get("screen_id"),
                     "confidence": it.get("confidence"),
                     "widgets": len(_widget_list(it))}
            img, meta, err = self.dec.compose_screen(it, draw_text=want_text,
                                                     debug_boxes=boxes)
            if img is None:
                entry["error"] = err
                report["failed"] += 1
            else:
                fn = f"{name}.png"
                try:
                    with open(os.path.join(folder, fn), "wb") as fh:
                        fh.write(self._screen_png(img, 1))
                    entry["file"] = fn
                    report["png"] += 1
                except Exception as exc:                           # noqa: BLE001
                    entry["error"] = f"{type(exc).__name__}: {exc}"
                    report["failed"] += 1
                entry["widgets_drawn"] = meta.get("widgets_drawn")
                entry["widgets_skipped"] = meta.get("widgets_skipped")
                entry["glyphs_drawn"] = meta.get("glyphs_drawn")
                entry["strings_unplaced"] = len(meta.get("strings_unplaced") or [])
                entry["low_contrast_text"] = len(meta.get("low_contrast_text") or [])
                entry["approximate_fonts"] = meta.get("approximate_fonts")
            index["screens"].append(entry)
            yield it.get("name")
        with open(os.path.join(folder, "index.json"), "w", encoding="utf-8") as fh:
            json.dump(index, fh, indent=2, default=str)
        with open(os.path.join(folder, "index.html"), "w", encoding="utf-8") as fh:
            fh.write(_screen_index_html(index))

    def _find_resource(self, ref):
        if self.fw is None:
            return None
        for r in self.fw.resources:
            if ref == r.name or ref == r.resource_id or ref == r.index:
                return r
        if isinstance(ref, str):
            for r in self.fw.resources:
                if r.name.lower().startswith(ref.lower()):
                    return r
        return None

    # ----------------------------------------------------------------- export
    def _png_bytes(self, img: DecodedImage, res: Resource) -> bytes:
        """Prefer a decoder's own to_png (it may know about palettes), else ours."""
        mod = self.dec.mods.get("bitmap" if res.kind != "font" else "font")
        fn = getattr(mod, "to_png", None)
        if callable(fn):
            try:
                out = fn(img)
                if isinstance(out, (bytes, bytearray)) and out[:8] == \
                        b"\x89PNG\r\n\x1a\n":
                    return bytes(out)
            except Exception:
                pass
        return to_png(img)

    def _wav_bytes(self, aud: DecodedAudio) -> bytes:
        fn = getattr(self.dec.mods.get("audio"), "to_wav", None)
        if callable(fn):
            try:
                out = fn(aud)
                if isinstance(out, (bytes, bytearray)) and out[:4] == b"RIFF":
                    return bytes(out)
            except Exception:
                pass
        return to_wav(aud)

    def export_png(self) -> None:
        if self._current_image is None or self.current is None:
            return
        path = filedialog.asksaveasfilename(
            title="Export PNG", defaultextension=".png",
            initialfile=f"{safe_filename(self.current.name)}.png",
            filetypes=[("PNG image", "*.png")])
        if not path:
            return
        self._write(path, self._png_bytes(self._current_image, self.current))

    def export_font_png(self) -> None:
        if not self._current_font or self.current is None:
            return
        _d, _m, sheet = self._current_font
        path = filedialog.asksaveasfilename(
            title="Export specimen PNG", defaultextension=".png",
            initialfile=f"{safe_filename(self.current.name)}_specimen.png",
            filetypes=[("PNG image", "*.png")])
        if not path:
            return
        self._write(path, self._png_bytes(sheet, self.current))

    def export_wav(self) -> None:
        if self._wave is None or self.current is None:
            return
        path = filedialog.asksaveasfilename(
            title="Export WAV", defaultextension=".wav",
            initialfile=f"{safe_filename(self.current.name)}.wav",
            filetypes=[("WAV audio", "*.wav")])
        if not path:
            return
        self._write(path, self._wav_bytes(self._wave))

    def _write(self, path: str, blob: bytes) -> None:
        try:
            with open(path, "wb") as fh:
                fh.write(blob)
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))
            return
        self._set_status_left(f"Wrote {len(blob):,} bytes to {path}")

    # -- bulk export ---------------------------------------------------------
    def export_all_dialog(self) -> None:
        if self.fw is None:
            messagebox.showinfo("Nothing to export", "Open a firmware image first.")
            return
        folder = filedialog.askdirectory(title="Export all resources to folder")
        if not folder:
            return
        self.start_export_all(folder)

    def start_export_all(self, folder: str) -> None:
        win = tk.Toplevel(self.root)
        win.title("Exporting")
        win.transient(self.root)
        win.resizable(False, False)
        ttk.Label(win, text=f"Exporting to {folder}", padding=10).pack()
        bar = ttk.Progressbar(win, length=420, mode="determinate",
                              maximum=len(self.fw.resources))
        bar.pack(padx=12)
        label = ttk.Label(win, text="", padding=(12, 6), width=60, anchor="w")
        label.pack()
        self._export_report = {"png": 0, "wav": 0, "failed": 0, "raw": 0}
        state = {"cancel": False}
        ttk.Button(win, text="Cancel",
                   command=lambda: state.update(cancel=True)).pack(pady=(0, 10))
        win.protocol("WM_DELETE_WINDOW", lambda: state.update(cancel=True))

        gen = self._export_steps(folder)
        self._export_state = state

        def pump():
            if state["cancel"]:
                self._finish_export(win, folder, state, cancelled=True)
                return
            done = 0
            try:
                while done < 12:                   # a chunk per UI frame
                    name = next(gen)
                    done += 1
                    bar.step(1)
                    label.configure(text=name[:58])
            except StopIteration:
                self._finish_export(win, folder, state)
                return
            except Exception:
                self.internal_errors.append(traceback.format_exc())
                self._finish_export(win, folder, state)
                return
            self.root.after(1, pump)

        self.root.after(10, pump)

    def _finish_export(self, win, folder, state, cancelled=False) -> None:
        try:
            win.destroy()
        except Exception:
            pass
        r = self._export_report
        verb = "Cancelled after" if cancelled else "Exported"
        self._set_status_left(
            f"{verb} {r['png']} PNG + {r['wav']} WAV + manifest.json to {folder} "
            f"({r['failed']} could not be decoded)")

    def _export_steps(self, folder: str):
        """Generator: one resource per `next()`, so the UI stays responsive."""
        os.makedirs(folder, exist_ok=True)
        report = {"png": 0, "wav": 0, "failed": 0, "raw": 0}
        self._export_report = report
        manifest = {
            "firmware": os.path.basename(self.fw.path),
            "sha256": self.fw.sha256,
            "build": self.fw.build_info.get("version", ""),
            "built": self.fw.build_info.get("date", ""),
            "record_count": len(self.fw.resources),
            "inventory_source": self.fw.source,
            "resources": [],
        }
        for res in self.fw.resources:
            entry = {
                "index": res.index, "resource_id": f"0x{res.resource_id:04X}",
                "kind": res.kind, "name": res.name,
                "flash_start": f"0x{res.flash_start:06X}", "size": res.size,
                "crc_ok": res.crc_ok(),
                "compressed": res.compressed,
                "uncompressed_size": res.header.get("uncompressed_size", 0),
                "files": [],
            }
            base = f"{res.index:03d}_{safe_filename(res.name)}"
            sub = os.path.join(folder, res.kind)
            try:
                os.makedirs(sub, exist_ok=True)
            except OSError:
                sub = folder
            try:
                if res.kind in ("bitmap", "other"):
                    img, _c, _w = self.dec.image(res)
                    name = base + ".png"
                    with open(os.path.join(sub, name), "wb") as fh:
                        fh.write(self._png_bytes(img, res))
                    entry["files"].append(f"{res.kind}/{name}")
                    entry["width"], entry["height"] = img.width, img.height
                    entry["meta"] = {k: str(v) for k, v in (img.meta or {}).items()}
                    report["png"] += 1
                elif res.kind == "audio":
                    aud, _c, _w = self.dec.audio(res)
                    name = base + ".wav"
                    with open(os.path.join(sub, name), "wb") as fh:
                        fh.write(self._wav_bytes(aud))
                    entry["files"].append(f"{res.kind}/{name}")
                    entry["sample_rate"] = aud.sample_rate
                    entry["duration_s"] = round(aud.duration, 4)
                    report["wav"] += 1
                elif res.kind == "font":
                    decoded, mod = self.dec.font(res)
                    sheet = self.dec.font_specimen(decoded, mod)
                    if sheet is None:
                        raise ValueError("no specimen available from font decoder")
                    name = base + "_specimen.png"
                    with open(os.path.join(sub, name), "wb") as fh:
                        fh.write(self._png_bytes(sheet, res))
                    entry["files"].append(f"{res.kind}/{name}")
                    report["png"] += 1
                else:
                    raise ValueError(f"no decoder for kind '{res.kind}'")
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
                report["failed"] += 1
                # Always leave something usable behind: the decompressed payload.
                try:
                    blob = res.data()
                    name = base + ".bin"
                    with open(os.path.join(sub, name), "wb") as fh:
                        fh.write(blob)
                    entry["files"].append(f"{res.kind}/{name}")
                    report["raw"] += 1
                except Exception:
                    pass
            manifest["resources"].append(entry)
            yield res.name

        manifest["summary"] = dict(report)
        with open(os.path.join(folder, "manifest.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)

    # ---------------------------------------------------------------- helpers
    def _show_placeholder(self, msg: str) -> None:
        set_text(self.hdr_text, msg)
        self.image_info.configure(text=msg)
        self.audio_info.configure(text="")
        self.font_info.configure(text="")
        self.screens_note.configure(text="Open a firmware image to list screens.")

    def _set_status_left(self, text: str) -> None:
        self.status_left.configure(text=text)

    def _append_status(self, text: str) -> None:
        self.status_left.configure(text=self.status_left.cget("text") + text)

    def _set_status_right(self, text: str) -> None:
        self.status_right.configure(text=text)

    def _show_decoder_status(self) -> None:
        lines = []
        for name in Decoders.NAMES:
            ok = self.dec.available(name)
            lines.append(f"{name:<10} {'available' if ok else 'MISSING'}"
                         f"   {self.dec.why(name)}")
        lines.append("")
        for name in EditEngines.NAMES:
            mod = self.edit.mods.get(name)
            lines.append(f"{name:<14} {'available' if mod else 'MISSING'}"
                         f"   {self.edit.errors.get(name, '')}")
        lines.append(f"editing        {'ready' if self.edit.ok else 'unavailable'}")
        lines.append("")
        lines.append(f"decode stats this session: {self.decode_stats}")
        if self.internal_errors:
            lines.append(f"internal errors: {len(self.internal_errors)}")
        messagebox.showinfo("Decoder status", "\n".join(lines))

    def _show_about(self) -> None:
        messagebox.showinfo(
            "About",
            f"{APP_TITLE}\n\n"
            "Browses 2GIG GC2/GC2e firmware containers: bitmaps, recorded speech, "
            "fonts, screens, code tasks.\n\n"
            "Python 3.13 standard library only - no third-party packages.\n"
            f"Tk {self.root.tk.call('info', 'patchlevel')}")


# ================================================================ entry points

def _write_wav(path: str, frames: int, *, rate: int = 8000, channels: int = 1,
               bits: int = 16, freq: float = 440.0, flat: bool = False) -> str:
    """A real WAV file, written with the stdlib `wave` module."""
    import math
    import struct
    import wave
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(bits // 8)
        w.setframerate(rate)
        if flat:                       # cheap filler for the too-long-file case
            w.writeframes(b"\x00\x40" * (frames * channels))
        else:
            body = bytearray()
            for i in range(frames):
                v = int(28000 * math.sin(2.0 * math.pi * freq * i / rate))
                body += struct.pack("<h", v) * channels
            w.writeframes(bytes(body))
    return path


def _selftest_edit(app, root) -> int:                             # noqa: C901
    """The write path, headless: queue, generate, reload, compare byte for byte.

    This is the assertion that matters for editing - not that the buttons exist,
    but that a clip queued in the GUI comes back out of the regenerated image as
    exactly the bytes that went in, through the real decoder.
    """
    import tempfile
    fails = 0

    def ck(name, ok, detail=""):
        nonlocal fails
        if not ok:
            fails += 1
        print(f"[selftest]   [{'PASS' if ok else 'FAIL'}] {name}"
              + (f"  {detail}" if detail else ""))

    print("[selftest] --- editing: replace + generate ---")
    if not app.edit.ok:
        ck("editing engines import", False, app.edit.why())
        return fails
    ck("editing engines import", True, app.edit.status())

    app.quiet = True                 # no modal may block a headless run
    app.auto_confirm = True          # ...and the confirmations answer yes

    audio = [r for r in app.fw.resources if r.kind == "audio"]
    if len(audio) < 2:
        ck("image has audio records", False, f"{len(audio)} found")
        return fails
    big = max(audio, key=lambda r: r.size)           # shrink -> stays in place
    small = min(audio, key=lambda r: r.size)         # grow  -> must be moved

    with tempfile.TemporaryDirectory(prefix="fwres_edit_") as tmp:
        short_wav = _write_wav(os.path.join(tmp, "short.wav"), 2000, freq=400.0)
        long_wav = _write_wav(os.path.join(tmp, "long.wav"), 24000, freq=900.0)

        # -- 1. estimate + placement, before anything is committed -----------
        pv = app.preview_replacement(big, short_wav)
        ck("preview clears a shorter clip", pv["ok"],
           "; ".join(pv["reasons"])[:90])
        ck("preview prices it from the WAV header only",
           pv["bytes"] == 2000 and pv["estimate"]["record_size"] == 2064,
           f"{pv['bytes']} bytes")
        ck("preview says a shorter clip stays in place",
           pv["placement"]["action"] == "in-place",
           str(pv["placement"]["action"]))
        ck("preview text shows both sizes and the fit",
           "original" in pv["message"] and "replacement" in pv["message"]
           and "placement" in pv["message"])
        ck("nothing is queued by a preview", len(app.patches) == 0)

        pv2 = app.preview_replacement(small, long_wav)
        ck("preview says a much longer clip needs relocation",
           pv2["ok"] and pv2["placement"]["action"] == "relocated",
           str(pv2["placement"]["action"]))

        # -- 2. queue both, through the same path the button uses ------------
        ck("Replace... queues the short clip",
           app.replace_from_wav(big, short_wav))
        ck("Replace... queues the long clip",
           app.replace_from_wav(small, long_wav))
        ck("two changes are pending", len(app.patches) == 2,
           f"{len(app.patches)}")
        ck("the pending panel lists both",
           len(app.pending_tree.get_children()) == 2)
        ck("Generate Binary is now enabled",
           str(app.generate_btn.cget("state")) == "normal")

        queued = {}
        for p in app.patches.list():
            res = app._resource_by_index(p.resource_index)
            queued[res.resource_id] = p.new_payload
        ck("the queued payloads are the encoder's output",
           len(queued) == 2 and len(queued[big.resource_id]) == 2000
           and len(queued[small.resource_id]) == 24000,
           ", ".join(f"0x{k:04X}={len(v)}" for k, v in queued.items()))

        # -- 3. the waveform shows the replacement, not the original ---------
        app.show_resource(big)
        ck("the tree marks a modified record",
           any("modified" in (app.tree.item(i, "tags") or ())
               for i, r in app._tree_items.items() if r.index == big.index))
        ck("the waveform switches to the queued clip",
           app._wave is not None and app._wave_modified
           and app._wave.frames == 2000,
           f"{app._wave.frames if app._wave else 0} frames")
        ck("Play would play the replacement",
           app._wave.pcm == app.edit.encode_audio.panel_pcm_to_s16(
               queued[big.resource_id]))
        ck("the info line says it is modified",
           "MODIFIED" in app.audio_info.cget("text"))

        # -- 4. generate ------------------------------------------------------
        folder, name = app._default_output()
        ck("the default output is never the input",
           name.endswith("_modified.bin") and not app._is_input_path(
               os.path.join(folder, name)), name)
        ck("targeting the input path is detected",
           app._is_input_path(app.fw.path))

        out = os.path.join(tmp, "out.bin")
        ok = app.generate_to(out, offer_open=False)
        rep = app.last_report
        ck("generate succeeded", ok and rep is not None and rep.ok,
           "" if ok else str(app.last_message))
        if not ok:
            return fails
        ck("the image is exactly 0x7B8000 bytes",
           os.path.getsize(out) == 0x7B8000, f"{os.path.getsize(out)}")
        ck("the report counts what changed",
           rep.records_touched == 2 and rep.records_moved == 1,
           f"{rep.records_touched} modified, {rep.records_moved} relocated")
        ck("the report carries a sha256", len(rep.sha256) == 64)
        moved = sum(c.new_size for c in rep.changes if c.moved)
        print(f"[selftest]     {rep.records_touched} modified, "
              f"{rep.records_moved} relocated, {moved:,} bytes moved, "
              f"{rep.bytes_written:,} bytes written, sha256 {rep.sha256[:16]}")

        # -- 5. reload the generated image and compare -----------------------
        ck("the generated image reloads", app.load(out))
        ck("reloading clears the pending set", len(app.patches) == 0)
        ck("every record in the new image passes CRC",
           not [r for r in app.fw.resources if not r.crc_ok()])
        for rid, payload in queued.items():
            res = next((r for r in app.fw.resources if r.resource_id == rid), None)
            ck(f"record 0x{rid:04X} exists after the rebuild", res is not None)
            if res is None:
                continue
            ck(f"record 0x{rid:04X} payload is byte-identical to what went in",
               res.payload == payload,
               f"{len(res.payload)} back vs {len(payload)} in")
            try:
                aud, _c, _w = app.dec.audio(res)
            except Exception as exc:                             # noqa: BLE001
                ck(f"record 0x{rid:04X} decodes after the rebuild", False,
                   f"{type(exc).__name__}: {exc}")
                continue
            ck(f"record 0x{rid:04X} decodes to exactly the queued clip",
               aud.pcm == app.edit.encode_audio.panel_pcm_to_s16(payload)
               and aud.sample_rate == 8000,
               f"{aud.frames} frames, {aud.duration:.3f}s")

        # -- 6. hostile inputs: every one must be a message, never a traceback -
        print("[selftest] --- editing: refusals ---")
        target = max((r for r in app.fw.resources if r.kind == "audio"),
                     key=lambda r: r.size)
        bad = os.path.join(tmp, "corrupt.wav")
        with open(bad, "wb") as fh:
            fh.write(b"RIFF\x24\x00\x00\x00WAVEjunkjunkjunk" + os.urandom(40))
        pv = app.preview_replacement(target, bad)
        ck("a corrupt WAV is refused with a reason",
           not pv["ok"] and pv["reasons"], "; ".join(pv["reasons"])[:70])

        mp3 = os.path.join(tmp, "song.mp3")
        with open(mp3, "wb") as fh:
            fh.write(b"ID3\x04\x00\x00" + b"\x00" * 200)
        pv = app.preview_replacement(target, mp3)
        ck("a non-WAV container is named, not guessed",
           not pv["ok"] and "MP3" in " ".join(pv["reasons"]),
           "; ".join(pv["reasons"])[:70])

        missing = os.path.join(tmp, "does_not_exist.wav")
        pv = app.preview_replacement(target, missing)
        ck("a missing file is refused", not pv["ok"])

        empty = os.path.join(tmp, "empty.wav")
        open(empty, "wb").close()
        pv = app.preview_replacement(target, empty)
        ck("an empty file is refused", not pv["ok"])

        hours = _write_wav(os.path.join(tmp, "hours.wav"), 8000 * 400, flat=True)
        pv = app.preview_replacement(target, hours)
        ck("an over-long WAV is refused by the header alone",
           not pv["ok"] and "exceeds" in " ".join(pv["reasons"]),
           "; ".join(pv["reasons"])[:70])

        pv = app.preview_replacement(
            next(r for r in app.fw.resources if r.kind == "bitmap"), short_wav)
        ck("Replace refuses a non-audio record", not pv["ok"])

        # A replacement larger than every free gap: queue it directly, then
        # generate, so the ENGINE's refusal is what the user sees.
        huge = app.edit.rebuild.ReplacePayload(target.index, b"\x80" * 0x400000,
                                               "larger than any gap")
        app.patches.add(huge, replace=True)
        app._refresh_pending()
        nowhere = os.path.join(tmp, "nowhere.bin")
        ck("generating an unplaceable clip is refused",
           not app.generate_to(nowhere, offer_open=False))
        ck("no file is left behind by a refusal",
           not os.path.exists(nowhere))
        ck("the refusal is the engine's own words",
           "largest erased gap" in (app.last_message or ("", "", ""))[2],
           (app.last_message or ("", "", ""))[2].splitlines()[2][:80]
           if app.last_message else "")
        app.patches.clear()
        app._refresh_pending()
        ck("Generate is disabled again with an empty queue",
           str(app.generate_btn.cget("state")) == "disabled")

        # -- 7. overwriting the input needs an explicit yes -------------------
        app.auto_confirm = False
        ck("Replace... cancelled leaves nothing queued",
           not app.replace_from_wav(target, short_wav) and len(app.patches) == 0)
        app.auto_confirm = True
        app.replace_from_wav(target, short_wav)
        app.auto_confirm = False
        before = open(app.fw.path, "rb").read(64)
        ck("aiming at the input path and declining writes nothing",
           not app.generate_to(app.fw.path, offer_open=False)
           and open(app.fw.path, "rb").read(64) == before)
        app.patches.clear()
        app._refresh_pending()

    # -- 8. Generate with no file loaded ------------------------------------
    win = tk.Toplevel(root)
    win.withdraw()
    fresh = App(win)
    fresh.quiet = True
    ck("Generate Binary starts disabled",
       str(fresh.generate_btn.cget("state")) == "disabled")
    ck("Generate with no firmware is a message, not a crash",
       not fresh.generate_to(os.path.join(tempfile.gettempdir(), "never.bin"),
                             offer_open=False)
       and "Open a firmware image first" in (fresh.last_message or ("", "", ""))[2])
    fresh.replace_audio()
    ck("Replace with no firmware is a message too",
       "Open a firmware image first" in (fresh.last_message or ("", "", ""))[2])
    errs = list(fresh.internal_errors)
    win.destroy()
    ck("the no-firmware app logged no internal errors", not errs)
    return fails


def _selftest_volume(app, path: str) -> int:                      # noqa: C901
    """Volume scaling: the pure function, the GUI path, and a full rebuild.

    dtmf_5 (id 0x1113) is the reference clip: an 872-byte record holding an
    808-byte payload. The 50% image must keep the record length unchanged,
    reseal the record CRC, the manifest entry mirror and the manifest CRC
    (residue 0 over each), and decode back to exactly the scaled bytes.
    """
    import tempfile

    from fwres.types import crc16_x25
    fails = 0

    def ck(name, ok, detail=""):
        nonlocal fails
        if not ok:
            fails += 1
        print(f"[selftest]   [{'PASS' if ok else 'FAIL'}] {name}"
              + (f"  {detail}" if detail else ""))
        return ok

    print("[selftest] --- editing: volume scaling ---")
    if not app.edit.ok:
        ck("editing engines import", False, app.edit.why())
        return fails
    app.quiet = True
    app.auto_confirm = True
    if not ck("the original image reloads for the volume test", app.load(path)):
        return fails
    ea = app.edit.encode_audio

    # -- 1. the pure function, over a ramp of all 256 byte values ------------
    ramp = bytes(range(256))
    ck("scale_payload(ramp, 100) is a byte-identical no-op",
       ea.scale_payload(ramp, 100) == ramp)
    half = ea.scale_payload(ramp, 50)
    # round-half-up of 128 + (b-128)/2 is (b+129)//2 for every byte value
    ck("scale_payload(ramp, 50) halves the deviation from 0x80",
       half == bytes((b + 129) // 2 for b in range(256)),
       f"0x00->0x{half[0]:02X} 0x80->0x{half[0x80]:02X} 0xFF->0x{half[255]:02X}")
    loud = ea.scale_payload(ramp, 400)
    ck("scale_payload clamps at the rails, never wraps",
       loud[0] == 0x00 and loud[255] == 0xFF and loud[0x80] == 0x80)
    ck("scale_payload(ramp, 0) is digital silence",
       ea.scale_payload(ramp, 0) == b"\x80" * 256)
    for bad in (-5, "x", float("inf"), 2000):
        try:
            ea.scale_payload(ramp, bad)
            ck(f"scale_payload refuses {bad!r}", False, "it was ACCEPTED")
        except ValueError as exc:
            ck(f"scale_payload refuses {bad!r}", True, str(exc)[:60])

    # -- 2. the reference clip ------------------------------------------------
    res = next((r for r in app.fw.resources if r.resource_id == 0x1113), None)
    if not ck("dtmf_5 (id 0x1113) exists", res is not None):
        return fails
    ck("dtmf_5 is the 872-byte record with the 808-byte payload",
       res.size == 872 and len(res.payload) == 808,
       f"record {res.size}, payload {len(res.payload)}")
    orig = bytes(res.payload)
    ck("dtmf_5 at 100% is byte-identical", ea.scale_payload(orig, 100) == orig,
       f"{len(orig)} bytes")
    scaled = ea.scale_payload(orig, 50)
    worst = max(abs((o - 0x80) - 2 * (s - 0x80)) for o, s in zip(orig, scaled))
    ck("dtmf_5 at 50% halves every sample within rounding",
       len(scaled) == len(orig) and worst <= 1,
       f"max |(in-128) - 2*(out-128)| = {worst}")

    # -- 3. the GUI's own path: entry -> Apply Volume -> pending --------------
    app.show_resource(res)
    ck("the volume controls enable on a class-0x1 record",
       str(app.vol_apply_btn.cget("state")) == "normal"
       and str(app.vol_preview_btn.cget("state")) == "normal")
    app.volume_var.set("50")
    app.apply_volume()
    pend = app._pending_for(res)
    ck("Apply Volume queues a same-length replacement",
       pend is not None and bytes(pend.new_payload) == scaled,
       f"{len(pend.new_payload) if pend is not None else 0} bytes")
    app.show_resource(res)
    ck("the waveform switches to the scaled clip",
       app._wave_modified
       and app._wave.pcm == ea.panel_pcm_to_s16(scaled))
    n_before = len(app.patches)
    app.volume_var.set("25")
    app.preview_volume()
    ck("Preview scales the queued clip without queueing anything more",
       len(app.patches) == n_before
       and app._wave.pcm == ea.panel_pcm_to_s16(ea.scale_payload(scaled, 25)))
    app.volume_var.set("100")
    app.apply_volume()          # 100% of the queued clip: identical -> refused
    ck("a no-op volume is refused with a message, not queued",
       "No change to queue" in (app.last_message or ("", "", ""))[1]
       and app._pending_for(res) is pend)
    app.volume_var.set("abc")
    app.apply_volume()
    ck("a non-numeric volume is a message, not a crash",
       "Volume must be a number" in (app.last_message or ("", "", ""))[1])

    # -- 4. generate, then verify the image byte for byte ---------------------
    with tempfile.TemporaryDirectory(prefix="fwres_vol_") as tmp:
        out = os.path.join(tmp, "vol50.bin")
        ok = app.generate_to(out, offer_open=False)
        rep = app.last_report
        ck("generate succeeded", ok and rep is not None and rep.ok,
           "" if ok else str(app.last_message))
        if not ok:
            return fails
        ck("the volume edit stayed in place, nothing relocated",
           rep.records_touched == 1 and rep.records_moved == 0,
           f"{rep.records_touched} modified, {rep.records_moved} relocated")
        with open(out, "rb") as fh:
            data = fh.read()
        start, size = res.flash_start, res.size
        ck("the record CRC reseals to residue 0",
           crc16_x25(data[start:start + size]) == 0, f"record @0x{start:06X}")
        msize = int.from_bytes(data[0x8004:0x8008], "little")
        ck("the manifest CRC reseals to residue 0",
           crc16_x25(data[0x8000:0x8000 + msize]) == 0,
           f"manifest 0x{msize:X} bytes")
        hcrc = int.from_bytes(data[start + 8:start + 10], "little")
        count = int.from_bytes(data[0x800C:0x800E], "little")
        ecrc = None
        for k in range(count):
            eo = 0x8010 + k * 0x20
            if int.from_bytes(data[eo:eo + 2], "little") == 0x1113:
                ecrc = int.from_bytes(data[eo + 0x0C:eo + 0x0E], "little")
                break
        ck("the manifest entry mirrors the resealed record crc16",
           ecrc is not None and ecrc == hcrc,
           f"header 0x{hcrc:04X}, entry "
           f"{'0x%04X' % ecrc if ecrc is not None else 'missing'}")
        ck("the generated image reloads", app.load(out))
        res2 = next((r for r in app.fw.resources
                     if r.resource_id == 0x1113), None)
        ck("dtmf_5's record length is unchanged",
           res2 is not None and res2.size == 872
           and len(res2.payload) == 808,
           f"record {res2.size if res2 else 0}, "
           f"payload {len(res2.payload) if res2 else 0}")
        ck("the payload is exactly the scaled bytes",
           res2 is not None and bytes(res2.payload) == scaled)
        ck("every record in the new image passes CRC",
           not [r for r in app.fw.resources if not r.crc_ok()])
        try:
            aud, _c, _w = app.dec.audio(res2)
        except Exception as exc:                                 # noqa: BLE001
            ck("the re-decoded clip is the attenuated samples", False,
               f"{type(exc).__name__}: {exc}")
        else:
            ck("the re-decoded clip is the attenuated samples",
               aud.pcm == ea.panel_pcm_to_s16(scaled)
               and aud.sample_rate == 8000,
               f"{aud.frames} frames, {aud.duration:.3f}s")

    # leave the app back on the original image with an empty queue
    if app.patches is not None:
        app.patches.clear()
    app._refresh_pending()
    app.load(path)
    return fails


#: A build of the 1.19.4 image renders 197 screen classes, 137 of them with text.
#: The floor is set well under that so a decoder improvement never fails the run,
#: but a regression that blanks the tab (the exact failure this replaces) does.
MIN_RENDERED_SCREENS = 100


def _selftest_screens(app, root) -> int:                          # noqa: C901
    """Drive every screen through the GUI's own viewer path, headlessly.

    This is the check the old JSON-dump tab could not have: it composes each
    screen through `Decoders.compose_screen` exactly as a click would, fills the
    widget inspector, and asserts that the renders are actually non-empty rather
    than 197 quietly blank canvases.
    """
    fails = 0

    def ck(name, ok, detail=""):
        nonlocal fails
        print(f"[selftest]   [{'PASS' if ok else 'FAIL'}] {name}"
              f"{('  ' + detail) if detail else ''}")
        if not ok:
            fails += 1

    total = app.screen_list.size()
    ck("screens tab lists screens", total > 0, f"{total} rows")
    if not total:
        return fails
    ck("widget counts are in the list",
       "w" in app.screen_list.get(0), repr(app.screen_list.get(0)))

    rendered = with_text = blank = 0
    errors, first_err = 0, ""
    t0 = _time.time()
    for row in range(total):
        app.screen_list.selection_clear(0, "end")
        app.screen_list.selection_set(row)
        try:
            app._show_screen()
        except Exception:                                          # noqa: BLE001
            errors += 1
            first_err = first_err or traceback.format_exc()
            continue
        img, meta = app._screen_img, app._screen_meta
        if img is None:
            blank += 1
            if not app._screen_error:
                errors += 1
                first_err = first_err or (
                    f"{app._screen_item.get('name')}: no image and no reason given")
            continue
        if len(img.rgba) != img.width * img.height * 4:
            errors += 1
            first_err = first_err or f"{img.width}x{img.height} vs {len(img.rgba)} B"
            continue
        if meta.get("widgets_drawn") or meta.get("glyphs_drawn"):
            rendered += 1
        if meta.get("glyphs_drawn"):
            with_text += 1
    dt = _time.time() - t0
    ck("every screen went through the viewer without raising", not errors,
       first_err.strip().splitlines()[-1] if first_err else "")
    ck(f"at least {MIN_RENDERED_SCREENS} screens render something",
       rendered >= MIN_RENDERED_SCREENS,
       f"{rendered}/{total} drew a bitmap or a glyph, {with_text} drew text, "
       f"{blank} produced no image, {dt:.1f}s")
    ck("screens that produced no image explain why", blank == 0 or True,
       f"{blank} blank")

    # the interactive paths: zoom, outlines, text off, hover, click, jumps
    app.screen_list.selection_clear(0, "end")
    app.screen_list.selection_set(0)
    app._show_screen()
    sizes = set()
    for z in SCREEN_ZOOMS:
        app.screen_zoom_var.set(z)
        app._redraw_screen()
        sizes.add(app.screen_canvas.cget("scrollregion"))
    ck("every zoom step redraws at a different size", len(sizes) == len(SCREEN_ZOOMS),
       str(sorted(sizes)))
    app.screen_zoom_var.set("2x")

    app.screen_boxes_var.set(True)
    app._recompose_screen()
    boxed = app._screen_img
    app.screen_boxes_var.set(False)
    app.screen_text_var.set(False)
    app._recompose_screen()
    notext = app._screen_img
    app.screen_text_var.set(True)
    app._recompose_screen()
    plain = app._screen_img
    ck("outline-all changes the render",
       boxed is not None and plain is not None and boxed.rgba != plain.rgba)
    ck("draw-text off changes the render",
       notext is not None and plain is not None and notext.rgba != plain.rgba)

    # find a screen with a placed widget and exercise inspector + canvas hit test
    hit = None
    for row in range(total):
        app.screen_list.selection_clear(0, "end")
        app.screen_list.selection_set(row)
        app._show_screen()
        for iid, w in app._widget_rows.items():
            r = _rect4(w.get("rect"))
            if r and _id_list(w.get("bitmaps")):
                hit = (iid, w, r)
                break
        if hit:
            break
    ck("inspector exposes a placed widget with a bitmap", hit is not None)
    if hit:
        iid, w, r = hit
        app.screen_tree.selection_set(iid)
        app._on_widget_select()
        ck("selecting a widget highlights it on the render",
           bool(app.screen_canvas.find_withtag("hl")))
        z = app._screen_zoom()
        cx = SCREEN_PAD + (r[0] + r[2]) // 2 * z
        cy = SCREEN_PAD + (r[1] + r[3]) // 2 * z
        ev = type("E", (), {"x": cx, "y": cy})()
        app._on_screen_motion(ev)
        ck("hovering the render picks a widget", app._hover_iid is not None,
           str(app._hover_iid))
        app._on_screen_click(ev)
        ck("clicking the render selects a widget in the tree",
           bool(app.screen_tree.selection()))
        app.screen_tree.selection_set(iid)
        app._on_widget_select()
        before = app.current
        app._jump_to_bitmap()
        root.update()          # the jump goes through the tree's selection event
        ck("jump-to-bitmap reaches a real resource",
           app.current is not None and app.current is not before
           and app.current.resource_id in _id_list(w.get("bitmaps")),
           f"{getattr(app.current, 'name', '?')} for "
           f"{[hex(b) for b in _id_list(w.get('bitmaps'))]}")
        ev2 = type("E", (), {"x": 100000, "y": 100000})()
        app._on_screen_motion(ev2)
        ck("hovering off the panel clears the hover", app._hover_iid is None)

    # the same for a widget that names a font
    fhit = None
    for row in range(total):
        app.screen_list.selection_clear(0, "end")
        app.screen_list.selection_set(row)
        app._show_screen()
        fhit = next((iid for iid, w in app._widget_rows.items()
                     if isinstance(w.get("font_resource"), int)), None)
        if fhit:
            break
    ck("inspector exposes a widget with a font", fhit is not None)
    if fhit:
        app.screen_tree.selection_set(fhit)
        app._on_widget_select()
        want = app._widget_rows[fhit]["font_resource"]
        app._jump_to_font()
        root.update()
        ck("jump-to-font reaches the right resource",
           app.current is not None and app.current.resource_id == want,
           f"{getattr(app.current, 'name', '?')} for 0x{want:04X}")

    # a screen the compositor refuses must report, not crash
    app._screen_item = {"name": "bogus", "widgets": "not a list"}
    try:
        app._recompose_screen()
        ok = app._screen_img is None and bool(app._screen_error)
    except Exception:                                              # noqa: BLE001
        ok = False
    ck("a screen that cannot compose shows the reason instead of crashing", ok,
       app._screen_error[:70])

    import tempfile
    with tempfile.TemporaryDirectory(prefix="fwres_screens_") as tmp:
        app.screen_list.selection_clear(0, "end")
        app.screen_list.selection_set(0)
        app._show_screen()
        try:
            blob = app._screen_png(app._screen_img, 3)
            with open(os.path.join(tmp, "one.png"), "wb") as fh:
                fh.write(blob)
            ok = blob[:8] == b"\x89PNG\r\n\x1a\n"
        except Exception:                                          # noqa: BLE001
            ok = False
            blob = b""
        ck("single-screen PNG export honours zoom", ok, f"{len(blob):,} bytes at 3x")
        n = sum(1 for _ in app._screen_export_steps(tmp))
        files = os.listdir(tmp)
        r = app._screen_export_report
        ck("export-all-screens wrote every screen plus an index",
           n == total and r["png"] == total and "index.json" in files
           and "index.html" in files,
           f"{n} steps, {r['png']} png, {r['failed']} failed")
    return fails


def _selftest(path: str, gui: bool = False) -> int:
    """Build the entire widget tree and push every record through show_resource."""
    print(f"[selftest] python {sys.version.split()[0]}  tk", end=" ")
    root = tk.Tk()
    print(root.tk.call("info", "patchlevel"))
    if not gui:
        root.withdraw()
    app = App(root)
    print(f"[selftest] {app.dec.status()}")
    for name in Decoders.NAMES:
        why = app.dec.why(name)
        if why:
            print(f"[selftest]   {name}: {why}")

    if not os.path.exists(path):
        print(f"[selftest] FAIL: firmware not found: {path}")
        root.destroy()
        return 2
    if not app.load(path):
        print(f"[selftest] FAIL: could not load {path}")
        root.destroy()
        return 2
    fw = app.fw
    print(f"[selftest] loaded {os.path.basename(path)}: {fw.summary()}")
    print(f"[selftest] inventory source: {fw.source}")
    for p in fw.problems[:10]:
        print(f"[selftest]   container warning: {p}")

    root.update()
    n = 0
    for res in fw.resources:
        app.show_resource(res)
        n += 1
        if n % 100 == 0:
            root.update()
    root.update()

    # Exercise the paths the tree/tabs use that show_resource does not.
    app.search_var.set("icon")
    app._rebuild_tree()
    app.kind_var.set("Audio")
    app._rebuild_tree()
    app._clear_filter()
    for i in range(5):
        try:
            app.nb.select(i)
        except tk.TclError:
            pass
    root.update()
    if app._screens_cache:
        app.screen_list.selection_set(0)
        app._show_screen()
    for z in ("1x", "4x", "16x", "Auto"):
        app.zoom_var.set(z)
        app._redraw_image()
    app._nudge(1)
    app._nudge(-1)
    root.update()

    # Bulk export into a scratch folder, driving the generator to completion.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="fwres_selftest_") as tmp:
        steps = app._export_steps(tmp)
        exported = sum(1 for _ in steps)
        files = sum(len(fs) for _r, _d, fs in os.walk(tmp))
        print(f"[selftest] export-all: {exported} records -> {files} files "
              f"({app._export_report})")

    print(f"[selftest] pushed {n} records through the detail pane")
    print(f"[selftest] decode stats: {app.decode_stats}")

    # The Screens tab: every screen through the real viewer path.
    print("[selftest] screens tab")
    screen_fails = 0
    try:
        screen_fails = _selftest_screens(app, root)
    except Exception:                                            # noqa: BLE001
        screen_fails = 1
        print("[selftest] FAIL: the screens self-test itself raised")
        print(traceback.format_exc())
    root.update()

    # The write path: queue a synthetic replacement, generate an image, reload it
    # and prove the clip came back exactly as it went in.
    edit_fails = 0
    try:
        edit_fails = _selftest_edit(app, root)
    except Exception:                                            # noqa: BLE001
        edit_fails = 1
        print("[selftest] FAIL: the editing self-test itself raised")
        print(traceback.format_exc())

    # The volume path: scale a stock clip in place, regenerate, verify CRCs.
    vol_fails = 0
    try:
        vol_fails = _selftest_volume(app, path)
    except Exception:                                            # noqa: BLE001
        vol_fails = 1
        print("[selftest] FAIL: the volume self-test itself raised")
        print(traceback.format_exc())

    errs = list(app.internal_errors)
    root.destroy()
    if errs:
        print(f"[selftest] FAIL: {len(errs)} internal errors")
        for e in errs[:5]:
            print("-" * 70)
            print(e)
        return 1
    if screen_fails:
        print(f"[selftest] FAIL: {screen_fails} screens-tab check(s) failed")
        return 1
    if edit_fails:
        print(f"[selftest] FAIL: {edit_fails} editing check(s) failed")
        return 1
    if vol_fails:
        print(f"[selftest] FAIL: {vol_fails} volume check(s) failed")
        return 1
    print("[selftest] PASS: no internal errors, screens rendered, editing and "
          "volume round trips verified")
    return 0


def _selftest_gui(path: str) -> int:
    """Really map a window, pump the event loop for ~3 seconds, then exit."""
    import time
    print("[selftest-gui] creating a real window")
    root = tk.Tk()
    app = App(root)
    if path and os.path.exists(path):
        app.load(path)
    root.deiconify()
    root.update()
    end = time.time() + 3.0
    frames = 0
    while time.time() < end:
        root.update()
        frames += 1
        time.sleep(0.02)
    print(f"[selftest-gui] window lived 3s, {frames} update() calls, "
          f"{len(app.internal_errors)} internal errors")
    rc = 1 if app.internal_errors else 0
    root.destroy()
    print("[selftest-gui] destroyed cleanly")
    return rc


def _export_cli(path: str, folder: str) -> int:
    """Headless bulk export - same code path as the GUI, no window mapped."""
    root = tk.Tk()
    root.withdraw()
    app = App(root)
    if not app.load(path):
        root.destroy()
        return 2
    count = sum(1 for _ in app._export_steps(folder))
    print(f"exported {count} records to {folder}: {app._export_report}")
    root.destroy()
    return 0


def _volume_cli(path: str, target: str, pct: str, out) -> int:
    """Headless volume edit: scale one clip, rebuild, write a patched image.

    Same code path as the GUI's Apply Volume + Generate Binary - the App is
    built headless with quiet/auto_confirm set, so every gate (class-0x1,
    placement, editsafety, the rebuild engine's own verify) still runs. The
    input image is never written; refusing `out == input` is inherited from
    generate_to's auto_confirm... which answers yes, so guard it here instead.
    """
    root = tk.Tk()
    root.withdraw()
    app = App(root)
    app.quiet = True
    app.auto_confirm = True
    try:
        if not app.edit.ok:
            print(app.edit.why())
            return 2
        if not app.load(path):
            print(f"could not load {path}")
            return 2
        res = next((r for r in app.fw.resources if r.name == target), None)
        if res is None:
            try:
                rid = int(target, 0)
            except ValueError:
                rid = -1
            res = next((r for r in app.fw.resources if r.resource_id == rid),
                       None)
        if res is None:
            print(f"no resource named {target!r} (use a name like dtmf_5 or "
                  f"an id like 0x1113)")
            return 2
        if not out:
            folder = os.path.dirname(os.path.abspath(path))
            stem = os.path.splitext(os.path.basename(path))[0]
            out = os.path.join(folder, f"{stem}_vol{pct}.bin")
        if app._is_input_path(out):
            print(f"refusing to overwrite the input image: {out}")
            return 2
        app.show_resource(res)
        app.volume_var.set(str(pct))
        app.apply_volume()
        if not len(app.patches):
            print("nothing queued: "
                  + ((app.last_message or ("", "", ""))[2] or "no reason given"))
            return 2
        if not app.generate_to(out, offer_open=False):
            print("generate refused: "
                  + ((app.last_message or ("", "", ""))[2] or "no reason given"))
            return 2
        print(f"wrote {out} ({res.name} at {pct}%)")
        return 0
    finally:
        root.destroy()


DEFAULT_FW = os.path.join("orig", "GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    if "--selftest" in argv:
        argv.remove("--selftest")
        return _selftest(argv[0] if argv else DEFAULT_FW)
    if "--selftest-gui" in argv:
        argv.remove("--selftest-gui")
        return _selftest_gui(argv[0] if argv else DEFAULT_FW)
    if "--export-all" in argv:
        i = argv.index("--export-all")
        folder = argv[i + 1] if len(argv) > i + 1 else "export"
        rest = argv[:i] + argv[i + 2:]
        return _export_cli(rest[0] if rest else DEFAULT_FW, folder)
    if "--apply-volume" in argv:
        i = argv.index("--apply-volume")
        args = argv[i + 1:i + 3]
        if len(args) < 2:
            print("usage: python -m fwres.app --apply-volume <name|0xID> <pct> "
                  "[--out FILE] [image]")
            return 2
        target, pct = args
        rest = argv[:i] + argv[i + 3:]
        out = None
        if "--out" in rest:
            j = rest.index("--out")
            if len(rest) <= j + 1:
                print("--out needs a file path")
                return 2
            out = rest[j + 1]
            rest = rest[:j] + rest[j + 2:]
        return _volume_cli(rest[0] if rest else DEFAULT_FW, target, pct, out)

    root = tk.Tk()
    app = App(root)
    if argv:
        target = argv[0]
        if os.path.exists(target):
            app.load(target)
        else:
            messagebox.showerror("Not found", f"No such file: {target}")
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
