"""Optional-dependency layer for the resource explorer.

The decoders are pure stdlib by design and never import this module. Only the
presentation layer does. Every function here has a working stdlib fallback, so the
app is fully functional with nothing installed — dependencies only make it nicer.

    pillow       better resampling, extra export formats
    numpy        fast waveform envelopes on long clips
    sounddevice  cross-platform playback with stop/seek

Run `python -m fwres.deps` for a capability report (the install scripts call this).
"""

from __future__ import annotations

import io
import os
import struct
import sys
import tempfile
import zlib

# --------------------------------------------------------------------------- probe

try:
    from PIL import Image as _PILImage  # type: ignore
    HAVE_PILLOW = True
    _PIL_VERSION = getattr(__import__("PIL"), "__version__", "?")
except Exception:
    _PILImage = None
    HAVE_PILLOW = False
    _PIL_VERSION = ""

try:
    import numpy as _np  # type: ignore
    HAVE_NUMPY = True
    _NP_VERSION = _np.__version__
except Exception:
    _np = None
    HAVE_NUMPY = False
    _NP_VERSION = ""

try:
    import sounddevice as _sd  # type: ignore
    HAVE_SOUNDDEVICE = True
    _SD_VERSION = getattr(_sd, "__version__", "?")
except Exception:
    _sd = None
    HAVE_SOUNDDEVICE = False
    _SD_VERSION = ""

try:
    import winsound as _winsound  # type: ignore
    HAVE_WINSOUND = True
except Exception:
    _winsound = None
    HAVE_WINSOUND = False


def numpy():
    """The numpy module if it imported, else None.

    Lets a module that is otherwise pure stdlib (fwres.encode_audio) opt into a
    fast path without importing numpy itself and without reaching into a private
    name here.  Callers MUST work when this returns None.
    """
    return _np


def capabilities() -> dict:
    return {
        "pillow": {"available": HAVE_PILLOW, "version": _PIL_VERSION,
                   "gives": "high-quality zoom, BMP/GIF/ICO/TIFF export"},
        "numpy": {"available": HAVE_NUMPY, "version": _NP_VERSION,
                  "gives": "fast waveform envelopes"},
        "sounddevice": {"available": HAVE_SOUNDDEVICE, "version": _SD_VERSION,
                        "gives": "cross-platform audio, stop/seek"},
        "winsound": {"available": HAVE_WINSOUND, "version": "stdlib",
                     "gives": "Windows playback fallback (start-to-end only)"},
    }


def report(stream=sys.stdout) -> None:
    caps = capabilities()
    print("    optional capabilities:", file=stream)
    for name, c in caps.items():
        mark = "yes" if c["available"] else " no"
        ver = f" {c['version']}" if c["available"] and c["version"] else ""
        print(f"      [{mark}] {name}{ver} - {c['gives']}", file=stream)
    if not (HAVE_SOUNDDEVICE or HAVE_WINSOUND):
        print("      NOTE: no audio backend; playback disabled (export WAV instead)",
              file=stream)


# ----------------------------------------------------------------------- imaging

def scale_rgba(rgba: bytes, width: int, height: int, factor: int,
               smooth: bool = False) -> tuple[bytes, int, int]:
    """Scale straight RGBA8888 by an integer factor. Returns (rgba, w, h).

    Pixel art wants nearest-neighbour, which is also what the panel does, so that is
    the default even when Pillow is present. `smooth=True` asks for a resampled scale
    and silently falls back to nearest when Pillow is missing.
    """
    if factor < 1:
        raise ValueError("factor must be >= 1")
    if factor == 1:
        return rgba, width, height
    nw, nh = width * factor, height * factor

    if HAVE_PILLOW:
        img = _PILImage.frombytes("RGBA", (width, height), bytes(rgba))
        resample = _PILImage.LANCZOS if smooth else _PILImage.NEAREST
        return img.resize((nw, nh), resample).tobytes(), nw, nh

    # Stdlib nearest-neighbour. Built row-wise with slicing rather than per-pixel
    # loops so an 8x zoom of a full-screen bitmap stays interactive.
    out = bytearray(nw * nh * 4)
    row_stride = width * 4
    new_row_stride = nw * 4
    for y in range(height):
        src = rgba[y * row_stride:(y + 1) * row_stride]
        wide = bytearray(new_row_stride)
        pos = 0
        for x in range(0, row_stride, 4):
            px = src[x:x + 4]
            for _ in range(factor):
                wide[pos:pos + 4] = px
                pos += 4
        base = y * factor * new_row_stride
        for r in range(factor):
            start = base + r * new_row_stride
            out[start:start + new_row_stride] = wide
    return bytes(out), nw, nh


def rgba_to_png(rgba: bytes, width: int, height: int) -> bytes:
    """Encode straight RGBA8888 as PNG. Stdlib only; Pillow used when present."""
    expected = width * height * 4
    if len(rgba) != expected:
        raise ValueError(f"rgba is {len(rgba)} bytes, expected {expected}")

    if HAVE_PILLOW:
        buf = io.BytesIO()
        _PILImage.frombytes("RGBA", (width, height), bytes(rgba)).save(buf, "PNG")
        return buf.getvalue()

    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)                                   # filter type 0 (None)
        raw += rgba[y * stride:(y + 1) * stride]

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + chunk(b"IEND", b""))


def export_image(rgba: bytes, width: int, height: int, path: str) -> None:
    """Write RGBA to `path`. Non-PNG formats require Pillow."""
    lower = path.lower()
    if lower.endswith(".png") or not HAVE_PILLOW:
        if not lower.endswith(".png"):
            raise RuntimeError(
                f"exporting {path.rsplit('.', 1)[-1].upper()} needs Pillow; "
                f"run install.ps1 / install.sh, or export PNG"
            )
        with open(path, "wb") as fh:
            fh.write(rgba_to_png(rgba, width, height))
        return
    img = _PILImage.frombytes("RGBA", (width, height), bytes(rgba))
    if lower.endswith((".bmp", ".jpg", ".jpeg")):
        img = img.convert("RGB")
    img.save(path)


def export_formats() -> list[str]:
    return [".png", ".bmp", ".gif", ".ico", ".tiff", ".jpg"] if HAVE_PILLOW else [".png"]


# -------------------------------------------------------------------------- audio

def envelope(pcm: bytes, columns: int, sample_width: int = 2,
             channels: int = 1) -> list[tuple[int, int]]:
    """Per-column (min, max) envelope for waveform drawing, normalised to +/-1.0 scale
    as integers in [-32768, 32767]. Uses numpy when available."""
    if columns < 1:
        return []
    if sample_width == 2:
        count = len(pcm) // 2
        if count == 0:
            return [(0, 0)] * columns
        if HAVE_NUMPY:
            a = _np.frombuffer(pcm[:count * 2], dtype="<i2")
            if channels > 1:
                a = a[::channels]
                count = len(a)
            idx = _np.linspace(0, count, columns + 1).astype(int)
            out = []
            for i in range(columns):
                lo, hi = idx[i], max(idx[i + 1], idx[i] + 1)
                seg = a[lo:hi]
                out.append((int(seg.min()), int(seg.max())) if seg.size else (0, 0))
            return out
        import array
        a = array.array("h")
        a.frombytes(pcm[:count * 2])
        if sys.byteorder == "big":
            a.byteswap()
        step = max(1, count // columns)
        out = []
        for i in range(columns):
            seg = a[i * step:(i + 1) * step]
            out.append((min(seg), max(seg)) if seg else (0, 0))
        return out

    # 8-bit unsigned
    if HAVE_NUMPY:
        a = _np.frombuffer(pcm, dtype=_np.uint8).astype(_np.int32) - 128
        idx = _np.linspace(0, len(a), columns + 1).astype(int)
        return [(int(a[idx[i]:max(idx[i + 1], idx[i] + 1)].min()) * 256,
                 int(a[idx[i]:max(idx[i + 1], idx[i] + 1)].max()) * 256)
                for i in range(columns)]
    step = max(1, len(pcm) // columns)
    out = []
    for i in range(columns):
        seg = pcm[i * step:(i + 1) * step]
        out.append(((min(seg) - 128) * 256, (max(seg) - 128) * 256) if seg else (0, 0))
    return out


def pcm_to_wav(pcm: bytes, sample_rate: int, channels: int = 1,
               sample_width: int = 2) -> bytes:
    """Wrap PCM in a RIFF/WAVE container. Stdlib only."""
    byte_rate = sample_rate * channels * sample_width
    block_align = channels * sample_width
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, channels, sample_rate,
                      byte_rate, block_align, sample_width * 8)
    data = struct.pack("<4sI", b"data", len(pcm)) + pcm
    body = b"WAVE" + fmt + data
    return struct.pack("<4sI", b"RIFF", len(body)) + body


class Player:
    """Audio playback with the best available backend.

    sounddevice -> real stop, non-blocking, cross-platform.
    winsound    -> Windows only, async, stop supported, no seek.
    neither     -> `available` is False; the GUI should offer export instead.
    """

    def __init__(self) -> None:
        self.backend = ("sounddevice" if HAVE_SOUNDDEVICE and HAVE_NUMPY
                        else "winsound" if HAVE_WINSOUND else None)
        self._playing = False
        self._temp: str | None = None

    @property
    def available(self) -> bool:
        return self.backend is not None

    def why_unavailable(self) -> str:
        if self.available:
            return ""
        if HAVE_SOUNDDEVICE and not HAVE_NUMPY:
            return "sounddevice needs numpy; run install.ps1 / install.sh"
        return ("no audio backend on this platform; install sounddevice "
                "(install.ps1 / install.sh) or export to WAV")

    def play(self, pcm: bytes, sample_rate: int, channels: int = 1,
             sample_width: int = 2) -> None:
        if self.backend == "sounddevice":
            dtype = "<i2" if sample_width == 2 else _np.uint8
            arr = _np.frombuffer(pcm, dtype=dtype)
            if channels > 1:
                arr = arr.reshape(-1, channels)
            _sd.stop()
            _sd.play(arr, sample_rate)
            self._playing = True
        elif self.backend == "winsound":
            # winsound refuses SND_MEMORY|SND_ASYNC ("Cannot play asynchronously
            # from memory"), and SND_MEMORY alone blocks the UI thread for the whole
            # clip. Spool to a temp file and play that asynchronously instead.
            wav = pcm_to_wav(pcm, sample_rate, channels, sample_width)
            self._cleanup_temp()
            fd, path = tempfile.mkstemp(suffix=".wav", prefix="fwres_")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(wav)
            except Exception:
                os.close(fd) if not fh.closed else None  # pragma: no cover
                raise
            self._temp = path
            _winsound.PlaySound(path, _winsound.SND_FILENAME | _winsound.SND_ASYNC)
            self._playing = True
        else:
            raise RuntimeError(self.why_unavailable())

    def stop(self) -> None:
        if not self._playing:
            return
        if self.backend == "sounddevice":
            _sd.stop()
        elif self.backend == "winsound":
            _winsound.PlaySound(None, _winsound.SND_PURGE)
        self._playing = False
        self._cleanup_temp()

    def _cleanup_temp(self) -> None:
        path, self._temp = getattr(self, "_temp", None), None
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass          # still held by the mixer; the OS reaps it on exit

    def __del__(self):
        try:
            self._cleanup_temp()
        except Exception:
            pass


if __name__ == "__main__":
    report()
