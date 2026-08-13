"""fwres.encode_audio - turn an arbitrary user WAV into panel-native audio bytes.

================================================================================
THE TARGET FORMAT (settled; see fwres/audio.py for the evidence)
================================================================================
A class-0x1xxx record's payload is **raw unsigned 8-bit linear PCM, 8000 Hz,
mono, bias 128**, stored from record +0x40 to the end of the record.  Silence is
0x80.  There is no codec, no header inside the payload, no loop points, no gain
field: the payload IS the samples, one byte each.

    byte[i] = clip(round(sample_i / 256) + 128, 0, 255)
    frames  = len(payload)
    seconds = len(payload) / 8000
    record  = 0x40-byte container header + payload

Two independent checks anchor the numbers this module produces:

  * `pause_250` / `pause_500` / `pause_750` / `pause_1000` are pure 0x80 and
    2000 / 4000 / 6000 / 8000 bytes long, i.e. exactly 8.000 bytes per
    millisecond.  `silence(250) == pause_250.payload`, verified in the
    self-test against the real record.
  * decode -> encode over every class-0x1 record of all three sample images is
    bit-identical (328 + 328 + 328 = 984 records, 0 differences).  The format
    is raw PCM, so a correct encoder MUST be the exact inverse of the decoder;
    anything less than 100% would mean one of the two is wrong.

--------------------------------------------------------------------------------
WHY THE RESAMPLER IS THE HARD PART
--------------------------------------------------------------------------------
A user's WAV is almost always 44100 Hz.  Dropping 441 of every 450 samples
("just take every 5.5th sample") folds everything above 4000 Hz back down into
the audible band: a 6 kHz sibilant lands on 2 kHz, right in the middle of
speech, and it sounds like a swarm of bees.  So the signal is low-pass filtered
BEFORE it is decimated.

The filter is a Kaiser-windowed sinc, evaluated as a polyphase bank:

    ratio = 8000 / in_rate                       (0.18141 for 44100 Hz)
    fc    = 0.5 * min(1, ratio) * 0.90           cycles per INPUT sample
          = 0.0816 for 44100 Hz, i.e. 3600 Hz - the whole speech band, with a
            400 Hz guard below the 4000 Hz output Nyquist
    beta  = Kaiser beta for 90 dB stopband       (8.96)
    taps  = 2 * ceil(KERNEL_ZEROS / (2*fc)) + 1  (393 for 44100 Hz)

`Fraction(8000, in_rate)` gives L/M in lowest terms (80/441 for 44100 Hz), so
output n reads input position n*M/L and needs only L distinct kernels; each is
normalised to sum exactly 1.0 so DC gain is unity for every phase and there is
no phase-dependent amplitude ripple.  An exotic rate whose reduced denominator
would exceed MAX_DENOM is approximated with `limit_denominator`, which shifts
the playback speed by under 0.01% (well under a cent) instead of allocating a
40000-phase bank.

Measured on synthesised tones through the whole chain (the self-test prints
these every run; the figures below are from GC2 1.19.4 on this machine):

    1000 Hz @ 44100 Hz, 1.4 s, 0.85 FS
        recovered peak            1000.00 Hz (error +0.000 Hz)
        THD, resampler only       -121.1 dB
        THD, full chain incl. the 8-bit quantiser   -53.1 dB  (0.22%)
    6000 Hz @ 44100 Hz
        2000 Hz alias band        -109.4 dB relative to the 1 kHz tone
                                  (before quantisation; after it, unmeasurable)
        total output energy       -103.3 dB, output RMS 0.00000 FS
        i.e. the 6 kHz tone is REMOVED, not folded down to 2 kHz

The -53 dB full-chain figure is the format, not the code: 8-bit PCM gives
6.02*8 + 1.76 = 49.9 dB of SNR at full scale, and a 1000 Hz tone at 8000 Hz has
an exactly 8-sample period, so every bit of its quantisation error is forced
into harmonics instead of being spread as noise.  The -121 dB resampler-only
number is what isolates the filter's own quality.

--------------------------------------------------------------------------------
CLIPPING, NOT WRAPAROUND
--------------------------------------------------------------------------------
A sample that overflows is clamped to 0x00 / 0xFF.  Letting it wrap would turn a
loud peak into a full-scale polarity flip - a hard click, far more audible than
the clipping itself.  `encode()` reports how many samples were clamped.

Peak normalisation (default ON) targets 127 counts, not 128: the quantiser maps
+32512 -> 0xFF and -32768 -> 0x00, so normalising to +/-32512 reaches full scale
on the negative rail and one count short on the positive one, and cannot clip.
Pass `normalize=False` for a bit-exact pass-through - that is what makes the
decode/encode round trip lossless.

--------------------------------------------------------------------------------
NUMPY IS OPTIONAL
--------------------------------------------------------------------------------
`fwres.deps.numpy()` is used for the resample gather/dot and for the sample-type
conversions when it is installed, and there is a pure-stdlib implementation of
every one of them.  Both paths build the SAME kernels and the self-test runs
both a 44100 Hz tone and a real 44.1 kHz-resampled speech clip through each:
max |numpy - stdlib| is 1.8e-11 of 32768 (5.6e-16 of full scale, i.e. float64
rounding) and the encoded bytes are identical.

--------------------------------------------------------------------------------
INPUT FORMATS
--------------------------------------------------------------------------------
Accepted: RIFF/WAVE holding 8-bit unsigned, 16/24/32-bit signed integer, or
32/64-bit IEEE float samples, any channel count, any sample rate in
MIN_RATE..MAX_RATE, including WAVE_FORMAT_EXTENSIBLE wrappers of both.
Integer PCM is read with the stdlib `wave` module; float and anything `wave`
declines is read by the small RIFF walker here.

Refused, by name, never by guess: MS ADPCM, IMA/DVI ADPCM, A-law, mu-law,
GSM 6.10, MPEG/MP3-in-WAV, AC-3, and any other tag; RIFX (big-endian);
and non-RIFF containers (MP3, Ogg, FLAC, AIFF, CAF, WMA, MP4/M4A) which are
identified from their magic so the message says what the file actually is.
Every refusal is an `EncodeError` (a ValueError) naming the format found.

Run `python fwres/encode_audio.py` for the full self-test (round trip over every
record of every image, tone measurements, backend agreement, hostile inputs).
================================================================================
"""

from __future__ import annotations

import os
import sys

# `python fwres/encode_audio.py` puts fwres/ itself on sys.path[0], and fwres
# contains types.py, which shadows the stdlib `types` module. Anything imported
# below (fractions -> re -> enum -> types) then explodes inside the stdlib. So
# REPLACE sys.path[0] with the repo root - inserting is not enough, the shadowing
# entry has to go - and do it before the first non-builtin import.
if __name__ == "__main__" and __package__ is None:
    sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    __package__ = "fwres"

import math                                                          # noqa: E402
import struct                                                        # noqa: E402
import wave                                                          # noqa: E402
from fractions import Fraction                                       # noqa: E402

from . import deps                                                   # noqa: E402

__all__ = [
    "SAMPLE_RATE", "CHANNELS", "TARGET_BITS", "DC_BIAS", "BYTES_PER_MS",
    "FULL_SCALE", "MAX_FRAMES", "MAX_INPUT_BYTES", "MIN_RATE", "MAX_RATE",
    "KERNEL_ZEROS", "KERNEL_ROLLOFF", "KERNEL_STOPBAND_DB", "MAX_DENOM",
    "MAX_VOLUME_PCT",
    "EncodeError", "probe_wav", "load_wav", "to_panel_pcm", "encode",
    "encode_file", "estimate", "silence", "panel_pcm_to_s16", "record_size_for",
    "scale_payload", "WAVE_FORMAT_NAMES",
]

# --------------------------------------------------------------------- constants

#: The panel's playback rate. Proven three ways in fwres/audio.py.
SAMPLE_RATE = 8000
CHANNELS = 1
TARGET_BITS = 8
#: Stored samples are unsigned with this bias; SOUNDER's "nothing to play"
#: default is literally `mov r4, #0x80`.
DC_BIAS = 128
#: 8000 samples/s / 1000 ms. The `pause_NNN` record lengths are exactly this.
BYTES_PER_MS = SAMPLE_RATE / 1000.0

#: Peak-normalisation target in s16 units: 127 * 256. See the docstring - going
#: to 32767 instead would clip the positive rail by one count.
FULL_SCALE = 127 * 256

#: Refuse to build a payload longer than this (250 s). The largest real record is
#: 25570 samples = 3.2 s; this exists so a silly input cannot wedge the GUI.
MAX_FRAMES = 2_000_000
#: Refuse to even open a source file bigger than this (256 MiB).
MAX_INPUT_BYTES = 256 * 1024 * 1024
#: Accepted source sample rates.
MIN_RATE = 1000
MAX_RATE = 768_000

#: Sinc zero-crossings each side of the kernel centre. 32 gives a ~700 Hz
#: transition band at 44100 Hz in and 393 taps, which is cheap enough in pure
#: Python (~0.4 s per second of audio) and far sharper than needed.
KERNEL_ZEROS = 32
#: Cutoff as a fraction of the lower Nyquist. 0.90 * 4000 = 3600 Hz, keeping the
#: whole 300-3400 Hz telephone band with a guard for the transition.
KERNEL_ROLLOFF = 0.90
#: Kaiser design stopband attenuation.
KERNEL_STOPBAND_DB = 90.0
#: Largest polyphase denominator we will build a bank for. 441 (44100 Hz) and
#: 6 (48000 Hz) are the real-world cases; the cap only guards absurd rates.
MAX_DENOM = 1024

#: Largest percentage `scale_payload` accepts. +20 dB; anything past that is a
#: clipped square wave, so a bigger number can only be a typo.
MAX_VOLUME_PCT = 1000.0

#: RIFF wFormatTag -> human name, for refusal messages that say what was found.
WAVE_FORMAT_NAMES = {
    0x0001: "PCM (integer)",
    0x0002: "Microsoft ADPCM",
    0x0003: "IEEE float",
    0x0006: "ITU G.711 A-law",
    0x0007: "ITU G.711 mu-law",
    0x0010: "OKI ADPCM",
    0x0011: "IMA/DVI ADPCM",
    0x0016: "ITU G.723 ADPCM",
    0x0017: "Dialogic OKI ADPCM",
    0x0020: "Yamaha ADPCM",
    0x0031: "GSM 6.10",
    0x0040: "ITU G.721 ADPCM",
    0x0045: "ITU G.726 ADPCM",
    0x0050: "MPEG audio",
    0x0055: "MPEG Layer 3",
    0x0092: "Dolby AC-3",
    0x0161: "Windows Media Audio 2",
    0x0162: "Windows Media Audio 9 Professional",
    0x0164: "Windows Media Audio 9 Lossless",
    0x2000: "Dolby AC-3 (SPDIF)",
    0xF1AC: "FLAC in WAVE",
    0xFFFE: "WAVE_FORMAT_EXTENSIBLE",
}

_KSDATAFORMAT_SUBTYPE_PCM = bytes.fromhex("0100000000001000800000aa00389b71")
_KSDATAFORMAT_SUBTYPE_FLOAT = bytes.fromhex("0300000000001000800000aa00389b71")

#: (magic offset, magic bytes, container name) for the "this is not a WAV" message.
_CONTAINER_MAGIC = (
    (0, b"OggS", "Ogg (Vorbis/Opus/FLAC)"),
    (0, b"fLaC", "FLAC"),
    (0, b"ID3", "MP3 (with an ID3v2 tag)"),
    (0, b"\xff\xfb", "MP3"),
    (0, b"\xff\xf3", "MP3"),
    (0, b"\xff\xf2", "MP3"),
    (0, b"\xff\xf1", "AAC (ADTS)"),
    (0, b"MAC ", "Monkey's Audio"),
    (0, b"caff", "Apple CAF"),
    (0, b"wvpk", "WavPack"),
    (0, b"\x30\x26\xb2\x75", "ASF/WMA"),
    (4, b"ftyp", "MP4/M4A"),
    (0, b"RIFX", "RIFX (big-endian RIFF)"),
    (0, b"FORM", "AIFF/AIFC"),
    (0, b"\x1aE\xdf\xa3", "Matroska/WebM"),
)


class EncodeError(ValueError):
    """Raised by everything here. A ValueError subclass, like DecodeError."""


# ------------------------------------------------------------- s16 <-> panel u8

def _build_quant_table() -> bytes:
    """256-entry-per-halfword lookup: unsigned 16-bit pattern -> panel byte.

    64 KiB, built once at import in ~20 ms.  Rounds half up and CLAMPS; the
    clamp is what stops a loud peak from wrapping to the opposite rail.
    """
    out = bytearray(65536)
    for u in range(65536):
        s = u - 65536 if u >= 32768 else u
        q = (s + 128) >> 8         # floor((s+128)/256) == round-half-up of s/256
        q += DC_BIAS
        out[u] = 0 if q < 0 else 255 if q > 255 else q
    return bytes(out)


_QUANT16 = _build_quant_table()

# panel byte -> s16 little-endian pair. Exactly fwres.audio's decode table.
_U8_TO_S16 = b"".join(struct.pack("<h", (b - DC_BIAS) * 256) for b in range(256))


def panel_pcm_to_s16(data) -> bytes:
    """Panel bytes -> signed 16-bit little-endian PCM. The inverse of the encoder.

    Identical to what `fwres.audio.decode` produces, so the GUI can preview a
    replacement clip through exactly the same path as a stock one.
    """
    data = _as_bytes(data, "panel pcm")
    tbl = _U8_TO_S16
    return b"".join([tbl[b * 2:b * 2 + 2] for b in data])


def _quantize_floats(samples) -> tuple[bytes, int]:
    """Float s16-scale samples -> panel bytes. Returns (bytes, clipped_count)."""
    out = bytearray(len(samples))
    clipped = 0
    floor = math.floor
    for i, v in enumerate(samples):
        # v/256 + 128 rounded half up, then clamped. Written as one floor so a
        # sample that is exactly (b-128)*256 lands back on b with no drift.
        q = floor(v * 0.00390625 + 128.5)
        if q < 0:
            q = 0
            clipped += 1
        elif q > 255:
            q = 255
            clipped += 1
        out[i] = q
    return bytes(out), clipped


def _np_for(backend: str | None):
    """The numpy module for this backend, or None. 'stdlib' always means None.

    `backend='numpy'` on a machine without numpy quietly degrades to stdlib -
    the two produce the same bytes, so there is nothing to warn about; `info`
    reports which one actually ran.
    """
    return None if backend == "stdlib" else deps.numpy()


def _quantize_s16_bytes(pcm: bytes, backend: str | None = None) -> tuple[bytes, int]:
    """Mono s16 LE bytes -> panel bytes, via the 64 KiB table. Exact and fast."""
    n = len(pcm) // 2
    tbl = _QUANT16
    np = _np_for(backend)
    if np is not None:
        a = np.frombuffer(pcm[:n * 2], dtype="<i2").astype(np.int32)
        q = ((a + 128) >> 8) + DC_BIAS
        clipped = int(((q < 0) | (q > 255)).sum())
        return np.clip(q, 0, 255).astype(np.uint8).tobytes(), clipped
    vals = struct.unpack("<%dH" % n, pcm[:n * 2])
    out = bytes(map(tbl.__getitem__, vals))
    # A clamp can only happen for s16 >= 32640 (rounds to 128 -> 256).
    clipped = sum(1 for v in vals if 32640 <= v < 32768)
    return out, clipped


# ------------------------------------------------------------------- WAV reading

def _as_bytes(obj, what: str) -> bytes:
    if isinstance(obj, bytes):
        return obj
    if isinstance(obj, (bytearray, memoryview)):
        return bytes(obj)
    try:
        return bytes(obj)
    except Exception as exc:                                   # noqa: BLE001
        raise EncodeError(f"{what} is a {type(obj).__name__}, not bytes") from exc


def _identify_container(head: bytes) -> str | None:
    """Name the container when it is clearly not a little-endian RIFF/WAVE."""
    for off, magic, name in _CONTAINER_MAGIC:
        if head[off:off + len(magic)] == magic:
            if magic == b"FORM" and head[8:12] not in (b"AIFF", b"AIFC"):
                continue
            return name
    return None


def probe_wav(path: str) -> dict:
    """Parse the RIFF header only. Cheap - it never reads the samples.

    Returns {format, format_name, channels, rate, bits, frames, data_offset,
    data_bytes, block_align, file_bytes, extensible}.  Raises EncodeError with a
    message naming what the file actually is when it is not a usable WAV.
    """
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise EncodeError(f"cannot open {path!r}: {exc}") from exc
    if size > MAX_INPUT_BYTES:
        raise EncodeError(
            f"{os.path.basename(path)} is {size / 1048576:.0f} MiB; the limit is "
            f"{MAX_INPUT_BYTES // 1048576} MiB (a panel clip is at most a few seconds)"
        )
    if size < 44:
        raise EncodeError(f"{os.path.basename(path)} is only {size} bytes - too "
                          f"short to be a WAV file")

    with open(path, "rb") as fh:
        head = fh.read(12)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            what = _identify_container(head)
            if what:
                raise EncodeError(
                    f"{os.path.basename(path)} is {what}, not a WAV file. "
                    f"Convert it to WAV (uncompressed PCM) first."
                )
            raise EncodeError(
                f"{os.path.basename(path)} is not a RIFF/WAVE file "
                f"(header {head[:4]!r}/{head[8:12]!r})"
            )

        fmt = None
        data_at = data_len = None
        pos = 12
        riff_end = min(size, 8 + struct.unpack_from("<I", head, 4)[0])
        while pos + 8 <= riff_end:
            fh.seek(pos)
            hdr = fh.read(8)
            if len(hdr) < 8:
                break
            tag = hdr[:4]
            clen = struct.unpack_from("<I", hdr, 4)[0]
            body_at = pos + 8
            if tag == b"fmt ":
                fmt = fh.read(min(clen, 64))
            elif tag == b"data":
                data_at = body_at
                # 0 or 0xFFFFFFFF happens in streamed files: take what is there.
                data_len = clen if 0 < clen <= size - body_at else size - body_at
                if fmt is not None:
                    break
            if clen in (0, 0xFFFFFFFF) and tag != b"data":
                break                                  # malformed; stop walking
            pos = body_at + clen + (clen & 1)
        if fmt is None:
            raise EncodeError(f"{os.path.basename(path)} has no 'fmt ' chunk")
        if data_at is None:
            raise EncodeError(f"{os.path.basename(path)} has no 'data' chunk")

    if len(fmt) < 16:
        raise EncodeError(f"{os.path.basename(path)} has a {len(fmt)}-byte "
                          f"'fmt ' chunk; 16 is the minimum")
    tag, channels, rate, _byte_rate, block_align, bits = struct.unpack_from(
        "<HHIIHH", fmt, 0)
    extensible = False
    if tag == 0xFFFE:
        extensible = True
        if len(fmt) < 40:
            raise EncodeError(
                f"{os.path.basename(path)} is WAVE_FORMAT_EXTENSIBLE but its "
                f"'fmt ' chunk is only {len(fmt)} bytes (40 needed for the GUID)"
            )
        guid = fmt[24:40]
        if guid == _KSDATAFORMAT_SUBTYPE_PCM:
            tag = 0x0001
        elif guid == _KSDATAFORMAT_SUBTYPE_FLOAT:
            tag = 0x0003
        else:
            sub = struct.unpack_from("<H", guid, 0)[0]
            name = WAVE_FORMAT_NAMES.get(sub, f"subformat 0x{sub:04X}")
            raise EncodeError(
                f"{os.path.basename(path)} is WAVE_FORMAT_EXTENSIBLE wrapping "
                f"{name}; only PCM and IEEE float are supported"
            )

    name = WAVE_FORMAT_NAMES.get(tag, f"unknown format tag 0x{tag:04X}")
    if tag not in (0x0001, 0x0003):
        raise EncodeError(
            f"{os.path.basename(path)} is compressed/companded audio: {name} "
            f"(wFormatTag 0x{tag:04X}). Only uncompressed PCM and IEEE float "
            f"WAVs are supported - re-export it as PCM."
        )
    if tag == 0x0003 and bits not in (32, 64):
        raise EncodeError(f"{os.path.basename(path)} claims IEEE float but "
                          f"{bits} bits per sample; only 32 and 64 exist")
    if tag == 0x0001 and bits not in (8, 16, 24, 32):
        raise EncodeError(f"{os.path.basename(path)} is {bits}-bit PCM; only "
                          f"8, 16, 24 and 32 are supported")
    if channels < 1 or channels > 64:
        raise EncodeError(f"{os.path.basename(path)} claims {channels} channels")
    if not (MIN_RATE <= rate <= MAX_RATE):
        raise EncodeError(
            f"{os.path.basename(path)} claims {rate} Hz; the accepted range is "
            f"{MIN_RATE}-{MAX_RATE} Hz"
        )
    frame_size = channels * (bits // 8)
    if frame_size <= 0:
        raise EncodeError(f"{os.path.basename(path)} has a zero-size frame "
                          f"({channels}ch x {bits}-bit)")
    if block_align and block_align != frame_size:
        # Not fatal: some encoders write nonsense here. Trust channels*bits.
        pass
    frames = data_len // frame_size
    if frames <= 0:
        raise EncodeError(f"{os.path.basename(path)} has an empty 'data' chunk")

    return {
        "path": path,
        "format": tag,
        "format_name": "IEEE float" if tag == 0x0003 else "PCM (integer)",
        "extensible": extensible,
        "channels": channels,
        "rate": rate,
        "bits": bits,
        "frames": frames,
        "duration": frames / float(rate),
        "data_offset": data_at,
        "data_bytes": frames * frame_size,
        "block_align": frame_size,
        "file_bytes": size,
    }


def _int_frames_to_s16(raw: bytes, bits: int) -> bytes:
    """Interleaved integer PCM of `bits` width -> interleaved s16 LE."""
    np = deps.numpy()
    if bits == 16:
        n = len(raw) // 2
        if sys.byteorder == "big":
            import array
            a = array.array("h")
            a.frombytes(raw[:n * 2])
            a.byteswap()
            return a.tobytes()
        return bytes(raw[:n * 2])
    if bits == 8:
        # RIFF 8-bit is UNSIGNED. Same expansion fwres.audio.decode uses.
        tbl = _U8_TO_S16
        return b"".join([tbl[b * 2:b * 2 + 2] for b in raw])
    if bits == 24:
        n = len(raw) // 3
        if np is not None:
            a = np.frombuffer(raw[:n * 3], dtype=np.uint8).reshape(n, 3).astype(np.int32)
            v = a[:, 0] | (a[:, 1] << 8) | (a[:, 2] << 16)
            v = np.where(v >= 0x800000, v - 0x1000000, v)
            v = np.clip((v + 128) >> 8, -32768, 32767).astype("<i2")
            return v.tobytes()
        out = bytearray(n * 2)
        for i in range(n):
            o = i * 3
            v = raw[o] | (raw[o + 1] << 8) | (raw[o + 2] << 16)
            if v >= 0x800000:
                v -= 0x1000000
            v = (v + 128) >> 8
            v = -32768 if v < -32768 else 32767 if v > 32767 else v
            struct.pack_into("<h", out, i * 2, v)
        return bytes(out)
    if bits == 32:
        n = len(raw) // 4
        if np is not None:
            a = np.frombuffer(raw[:n * 4], dtype="<i4").astype(np.int64)
            v = np.clip((a + 32768) >> 16, -32768, 32767).astype("<i2")
            return v.tobytes()
        out = bytearray(n * 2)
        for i, v in enumerate(struct.unpack("<%di" % n, raw[:n * 4])):
            v = (v + 32768) >> 16
            v = -32768 if v < -32768 else 32767 if v > 32767 else v
            struct.pack_into("<h", out, i * 2, v)
        return bytes(out)
    raise EncodeError(f"cannot read {bits}-bit integer PCM")


def _float_frames_to_s16(raw: bytes, bits: int) -> bytes:
    """Interleaved IEEE float PCM -> interleaved s16 LE, clipped not wrapped."""
    np = deps.numpy()
    width = bits // 8
    n = len(raw) // width
    if np is not None:
        a = np.frombuffer(raw[:n * width],
                          dtype="<f4" if bits == 32 else "<f8").astype(np.float64)
        a = np.nan_to_num(a, nan=0.0, posinf=1.0, neginf=-1.0)
        v = np.floor(a * 32768.0 + 0.5)
        return np.clip(v, -32768, 32767).astype("<i2").tobytes()
    fmt = "<%d%s" % (n, "f" if bits == 32 else "d")
    out = bytearray(n * 2)
    floor = math.floor
    for i, x in enumerate(struct.unpack(fmt, raw[:n * width])):
        if x != x:                                     # NaN
            v = 0
        else:
            v = floor(x * 32768.0 + 0.5) if -2.0 < x < 2.0 else (
                32767 if x > 0 else -32768)
        v = -32768 if v < -32768 else 32767 if v > 32767 else int(v)
        struct.pack_into("<h", out, i * 2, v)
    return bytes(out)


def load_wav(path: str) -> tuple[bytes, int, int]:
    """Read a WAV file. Returns (pcm_s16_le_interleaved, rate, channels).

    Integer PCM goes through the stdlib `wave` module; IEEE float (which `wave`
    refuses) and anything `wave` declines go through the RIFF walker in
    `probe_wav`.  Any other encoding raises EncodeError naming the format found.
    """
    info = probe_wav(path)
    rate, channels, bits = info["rate"], info["channels"], info["bits"]

    if info["frames"] > MAX_FRAMES * 200:
        raise EncodeError(f"{os.path.basename(path)} holds {info['frames']} "
                          f"frames; that is far beyond anything a panel clip can be")

    raw = None
    if info["format"] == 0x0001:
        try:
            with wave.open(path, "rb") as wf:
                if wf.getcomptype() != "NONE":
                    raise wave.Error(f"comptype {wf.getcomptype()!r} "
                                     f"({wf.getcompname()})")
                # Trust our own probe for the geometry; `wave` agrees for every
                # well-formed file, and where it does not the probe is the one
                # that walked the chunks explicitly.
                rate = wf.getframerate() or rate
                channels = wf.getnchannels() or channels
                bits = (wf.getsampwidth() or (bits // 8)) * 8
                raw = wf.readframes(wf.getnframes())
        except (wave.Error, EOFError, OSError):
            raw = None                                 # fall through to the walker
    if raw is None:
        with open(path, "rb") as fh:
            fh.seek(info["data_offset"])
            raw = fh.read(info["data_bytes"])

    frame_size = channels * (bits // 8)
    usable = len(raw) // frame_size * frame_size
    if usable <= 0:
        raise EncodeError(f"{os.path.basename(path)}: no complete audio frames")
    raw = raw[:usable]

    if info["format"] == 0x0003:
        pcm = _float_frames_to_s16(raw, bits)
    else:
        pcm = _int_frames_to_s16(raw, bits)
    return pcm, rate, channels


# ------------------------------------------------------------------- resampling

def _i0(x: float) -> float:
    """Modified Bessel function of the first kind, order 0. For the Kaiser window."""
    s = 1.0
    t = 1.0
    k = 1
    half = x * 0.5
    while True:
        t *= (half / k) ** 2
        s += t
        if t < s * 1e-17 or k > 200:
            return s
        k += 1


def _kaiser_beta(atten_db: float) -> float:
    """Kaiser's own design formula for a given stopband attenuation."""
    if atten_db > 50.0:
        return 0.1102 * (atten_db - 8.7)
    if atten_db >= 21.0:
        return 0.5842 * (atten_db - 21.0) ** 0.4 + 0.07886 * (atten_db - 21.0)
    return 0.0


def _ratio_terms(in_rate: int, out_rate: int = SAMPLE_RATE) -> tuple[int, int, bool]:
    """(L, M, approximated) such that out[n] reads input position n*M/L."""
    fr = Fraction(out_rate, in_rate)
    approximated = False
    if fr.denominator > MAX_DENOM or fr.numerator > MAX_DENOM * 8:
        fr = fr.limit_denominator(MAX_DENOM)
        approximated = True
    return fr.numerator, fr.denominator, approximated


def _design_bank(L: int, M: int) -> tuple[list, int, dict]:
    """Kaiser-windowed sinc polyphase bank. Returns (kernels, half_width, info).

    kernels[p] is a taps-long list to be dotted with x[i0-hw : i0+hw+1] where
    i0 = (n*M)//L and p = (n*M)%L.  Each phase sums to exactly 1.0, so DC gain is
    unity for every phase and there is no phase-dependent amplitude ripple.
    """
    ratio = L / float(M)
    fc = 0.5 * (min(1.0, ratio) * KERNEL_ROLLOFF if ratio < 1.0 else 0.98)
    hw = int(math.ceil(KERNEL_ZEROS / (2.0 * fc)))
    taps = 2 * hw + 1
    beta = _kaiser_beta(KERNEL_STOPBAND_DB)
    i0b = _i0(beta)
    pi = math.pi
    kernels = []
    for p in range(L):
        frac = p / float(L)
        k = [0.0] * taps
        for t in range(taps):
            arg = frac + (hw - t)
            if abs(arg) >= hw:
                continue
            x = 2.0 * fc * arg
            sinc = 1.0 if x == 0.0 else math.sin(pi * x) / (pi * x)
            r = arg / hw
            w = _i0(beta * math.sqrt(1.0 - r * r)) / i0b
            k[t] = 2.0 * fc * sinc * w
        s = math.fsum(k)
        if s:
            inv = 1.0 / s
            k = [v * inv for v in k]
        kernels.append(k)
    info = {
        "L": L, "M": M, "ratio": ratio, "fc_cycles_per_input_sample": fc,
        "cutoff_hz_at_8k_out": fc * SAMPLE_RATE / ratio if ratio else 0.0,
        "taps": taps, "half_width": hw, "beta": beta,
        "phases": L, "kernel_floats": L * taps,
    }
    return kernels, hw, info


_BANK_CACHE: dict[tuple[int, int], tuple[list, int, dict]] = {}


def _bank(L: int, M: int):
    key = (L, M)
    got = _BANK_CACHE.get(key)
    if got is None:
        got = _design_bank(L, M)
        if len(_BANK_CACHE) > 8:                       # keep it bounded
            _BANK_CACHE.clear()
        _BANK_CACHE[key] = got
    return got


def _out_frames(n_in: int, L: int, M: int) -> int:
    """How many output samples exist for n_in input samples at ratio L/M."""
    if n_in <= 0:
        return 0
    return ((n_in - 1) * L) // M + 1


def _resample(x, L: int, M: int, backend: str) -> tuple[list, dict]:
    """Polyphase resample a float sequence by L/M. `backend` is 'numpy'|'stdlib'."""
    kernels, hw, info = _bank(L, M)
    taps = 2 * hw + 1
    n_in = len(x)
    n_out = _out_frames(n_in, L, M)
    if n_out == 0:
        return [], info

    np = _np_for(backend)
    if np is not None:
        xp = np.zeros(n_in + 2 * hw + 1, dtype=np.float64)
        xp[hw:hw + n_in] = np.asarray(x, dtype=np.float64)
        K = np.asarray(kernels, dtype=np.float64)
        tap_ix = np.arange(taps)
        out = np.empty(n_out, dtype=np.float64)
        chunk = max(1, min(n_out, 4_000_000 // max(taps, 1)))
        for a in range(0, n_out, chunk):
            b = min(a + chunk, n_out)
            t = np.arange(a, b, dtype=np.int64) * M
            i0 = t // L
            ph = (t - i0 * L).astype(np.int64)
            seg = xp[i0[:, None] + tap_ix[None, :]]
            out[a:b] = np.einsum("ij,ij->i", K[ph], seg)
        return out.tolist(), info

    from operator import mul
    xp = [0.0] * hw + list(x) + [0.0] * (hw + 1)
    out = [0.0] * n_out
    for n in range(n_out):
        t = n * M
        i0 = t // L
        kern = kernels[t - i0 * L]
        out[n] = sum(map(mul, kern, xp[i0:i0 + taps]))
    return out, info


# ------------------------------------------------------------------ the encoder

def _downmix(pcm_s16: bytes, channels: int, backend: str | None = None) -> list:
    """Interleaved s16 -> mono float list. AVERAGES the channels, never drops any.

    Taking only the left channel silently throws away half a stereo recording -
    and for a hard-panned or mid/side source, potentially all of the content.
    """
    n = len(pcm_s16) // 2
    np = _np_for(backend)
    if np is not None:
        a = np.frombuffer(pcm_s16[:n * 2], dtype="<i2")
        if channels > 1:
            a = a[:len(a) // channels * channels].reshape(-1, channels)
            return a.mean(axis=1, dtype=np.float64).tolist()
        return a.astype(np.float64).tolist()
    vals = struct.unpack("<%dh" % n, pcm_s16[:n * 2])
    if channels == 1:
        return list(vals)
    frames = n // channels
    inv = 1.0 / channels
    return [sum(vals[i * channels:(i + 1) * channels]) * inv for i in range(frames)]


def encode(pcm_s16, rate: int, channels: int = 1, *, normalize: bool = True,
           backend: str | None = None) -> tuple[bytes, dict]:
    """The full pipeline with a report. `to_panel_pcm` is this without the report.

    Returns (panel_bytes, info) where info carries the resampler design, peak,
    applied gain, clipped-sample count and the resulting duration.
    """
    pcm_s16 = _as_bytes(pcm_s16, "pcm_s16")
    if not isinstance(rate, int) or rate <= 0:
        raise EncodeError(f"sample rate must be a positive int, got {rate!r}")
    if not (MIN_RATE <= rate <= MAX_RATE):
        raise EncodeError(f"{rate} Hz is outside the accepted "
                          f"{MIN_RATE}-{MAX_RATE} Hz range")
    if not isinstance(channels, int) or channels < 1 or channels > 64:
        raise EncodeError(f"channels must be 1..64, got {channels!r}")
    if backend not in (None, "numpy", "stdlib"):
        raise EncodeError(f"backend must be None, 'numpy' or 'stdlib', got {backend!r}")
    use = backend or ("numpy" if deps.numpy() is not None else "stdlib")
    if use == "numpy" and deps.numpy() is None:
        use = "stdlib"                    # asked for numpy, none installed

    frame_bytes = 2 * channels
    n_frames = len(pcm_s16) // frame_bytes
    if n_frames <= 0:
        raise EncodeError(f"no complete frames: {len(pcm_s16)} bytes at "
                          f"{channels} channel(s) x 16-bit")
    pcm_s16 = pcm_s16[:n_frames * frame_bytes]

    L, M, approximated = _ratio_terms(rate)
    n_out = n_frames if rate == SAMPLE_RATE else _out_frames(n_frames, L, M)
    if n_out > MAX_FRAMES:
        raise EncodeError(
            f"that would be {n_out} panel samples = {n_out / SAMPLE_RATE:.1f} s; "
            f"the limit is {MAX_FRAMES / SAMPLE_RATE:.0f} s "
            f"(the longest stock clip is 3.2 s)"
        )

    info = {
        "source_rate": rate, "source_channels": channels,
        "source_frames": n_frames, "source_duration": n_frames / float(rate),
        "backend": use, "normalized": bool(normalize),
        "resampled": rate != SAMPLE_RATE, "downmixed": channels > 1,
    }

    # ---- lossless fast path -------------------------------------------------
    # Already 8000 Hz mono and no gain change: the encode is a pure per-sample
    # table lookup, which is exactly the inverse of fwres.audio.decode. This is
    # what makes the round trip over the 328 stock clips bit-identical. The
    # self-test also runs every one of them through the general path below and
    # asserts the two agree byte for byte, so this is a speed-up, not a bypass.
    if rate == SAMPLE_RATE and channels == 1 and not normalize:
        out, clipped = _quantize_s16_bytes(pcm_s16, use)
        info.update({"path": "direct (no resample, no gain)", "gain": 1.0,
                     "clipped": clipped, "frames": len(out),
                     "duration": len(out) / float(SAMPLE_RATE),
                     "peak_in": _peak_of_s16(pcm_s16, use)})
        return out, info

    # ---- general path -------------------------------------------------------
    mono = _downmix(pcm_s16, channels, use)
    if rate != SAMPLE_RATE:
        mono, rinfo = _resample(mono, L, M, use)
        info["resampler"] = rinfo
        if approximated:
            info["rate_approximated_to"] = rate * L / float(M)
    else:
        info["resampler"] = None

    peak = 0.0
    for v in mono:
        a = -v if v < 0.0 else v
        if a > peak:
            peak = a
    gain = 1.0
    if normalize and peak > 0.0:
        gain = FULL_SCALE / peak
        mono = [v * gain for v in mono]

    out, clipped = _quantize_floats(mono)
    info.update({"path": "resample/downmix/normalise", "gain": gain,
                 "clipped": clipped, "frames": len(out),
                 "duration": len(out) / float(SAMPLE_RATE),
                 "peak_in": peak / 32768.0})
    if not out:
        raise EncodeError("the encoded clip came out empty")
    return out, info


def to_panel_pcm(pcm_s16, rate: int, channels: int = 1, *,
                 normalize: bool = True, backend: str | None = None) -> bytes:
    """Signed 16-bit interleaved PCM -> panel-native bytes (u8, 8000 Hz, mono).

    Downmixes by AVERAGING, resamples with a Kaiser-windowed-sinc polyphase bank
    that low-passes before it decimates, peak-normalises unless told not to, and
    CLIPS rather than wraps.  `normalize=False` makes 8000 Hz mono input a
    bit-exact pass-through.
    """
    return encode(pcm_s16, rate, channels, normalize=normalize, backend=backend)[0]


def _peak_of_s16(pcm: bytes, backend: str | None = None) -> float:
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    np = _np_for(backend)
    if np is not None:
        a = np.frombuffer(pcm[:n * 2], dtype="<i2")
        return float(max(int(a.max()), -int(a.min()))) / 32768.0
    vals = struct.unpack("<%dh" % n, pcm[:n * 2])
    return max(max(vals), -min(vals)) / 32768.0


def encode_file(path: str, *, normalize: bool = True,
                backend: str | None = None) -> tuple[bytes, dict]:
    """load_wav + encode. Returns (panel_bytes, info)."""
    pcm, rate, channels = load_wav(path)
    out, info = encode(pcm, rate, channels, normalize=normalize, backend=backend)
    info["path"] = path
    info["source"] = os.path.basename(path)
    return out, info


# --------------------------------------------------------------------- estimate

def record_size_for(payload_bytes: int) -> int:
    """Whole-record size for a payload of this length: the 0x40 header plus it."""
    return 0x40 + int(payload_bytes)


def estimate(path: str, *, full: bool = False) -> dict:
    """What replacing a clip with `path` would cost, WITHOUT committing to it.

    Header-only by default, so it is instant even on a 100 MB file: the output
    length is fully determined by the input frame count and rate.  `full=True`
    runs the real encode as well and adds peak/gain/clipped.

    Keys: bytes, frames, duration, record_size, plus the source description and
    a `warnings` list the GUI can show verbatim.  On a file we cannot use, the
    same dict comes back with `ok` False and `error` set - it never raises, so a
    file picker can call it on anything.
    """
    out: dict = {"path": path, "source": os.path.basename(str(path)), "ok": False}
    try:
        info = probe_wav(path)
    except EncodeError as exc:
        out["error"] = str(exc)
        return out
    except Exception as exc:                                   # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    rate, channels, frames = info["rate"], info["channels"], info["frames"]
    L, M, approximated = _ratio_terms(rate)
    n_out = frames if rate == SAMPLE_RATE else _out_frames(frames, L, M)

    warnings = []
    if channels > 1:
        warnings.append(f"{channels} channels will be averaged down to mono")
    if rate != SAMPLE_RATE:
        warnings.append(
            f"{rate} Hz will be resampled to {SAMPLE_RATE} Hz "
            f"({'low-pass then decimate' if rate > SAMPLE_RATE else 'interpolate'}, "
            f"L/M = {L}/{M})"
        )
    if rate > 2 * SAMPLE_RATE:
        _, _, kinfo = _bank(L, M)
        warnings.append(
            f"content above {kinfo['cutoff_hz_at_8k_out']:.0f} Hz cannot survive "
            f"an 8 kHz format and is filtered out"
        )
    if approximated:
        warnings.append(
            f"{rate} Hz has no small exact ratio to 8000 Hz; it is approximated "
            f"as {rate * L / float(M):.3f} Hz (speed error "
            f"{abs(rate * L / float(M) / SAMPLE_RATE - 1) * 100:.4f}%)"
        )
    if info["bits"] != 8 or info["format"] != 1:
        warnings.append(f"{info['bits']}-bit {info['format_name']} will be "
                        f"quantised to 8-bit (about 50 dB of SNR)")
    if n_out > MAX_FRAMES:
        out["error"] = (f"{n_out / SAMPLE_RATE:.1f} s exceeds the "
                        f"{MAX_FRAMES / SAMPLE_RATE:.0f} s limit")
        out["bytes"] = n_out
        return out
    if n_out == 0:
        out["error"] = "the file is too short to produce a single 8 kHz sample"
        return out

    out.update({
        "ok": True,
        "bytes": n_out,
        "frames": n_out,
        "duration": n_out / float(SAMPLE_RATE),
        "record_size": record_size_for(n_out),
        "source_rate": rate,
        "source_channels": channels,
        "source_bits": info["bits"],
        "source_format": info["format_name"],
        "source_frames": frames,
        "source_duration": info["duration"],
        "source_bytes": info["file_bytes"],
        "resample_ratio": f"{L}/{M}",
        "warnings": warnings,
    })
    if full:
        try:
            data, einfo = encode_file(path)
            out["encoded"] = data
            out["peak_in"] = einfo.get("peak_in")
            out["gain"] = einfo.get("gain")
            out["clipped"] = einfo.get("clipped")
            if len(data) != n_out:                     # must never happen
                out["warnings"] = warnings + [
                    f"INTERNAL: estimate said {n_out} bytes, encode produced "
                    f"{len(data)}"]
        except EncodeError as exc:
            out["ok"] = False
            out["error"] = str(exc)
    return out


# ---------------------------------------------------------------------- silence

def silence(ms) -> bytes:
    """`ms` milliseconds of digital silence: 0x80 fill, 8 bytes per millisecond.

    This reproduces the stock `pause_*` records exactly - silence(250) is the
    2000-byte payload of `pause_250`, and so on for 500 / 750 / 1000.
    """
    try:
        v = float(ms)
    except (TypeError, ValueError) as exc:
        raise EncodeError(f"silence() wants a number of milliseconds, got "
                          f"{ms!r}") from exc
    if v != v or v in (float("inf"), float("-inf")):
        raise EncodeError(f"silence({ms!r}) is not a finite duration")
    if v < 0:
        raise EncodeError(f"silence({ms!r}): duration cannot be negative")
    n = int(math.floor(v * BYTES_PER_MS + 0.5))
    if n > MAX_FRAMES:
        raise EncodeError(f"silence({ms!r}) would be {n} bytes; the limit is "
                          f"{MAX_FRAMES} ({MAX_FRAMES / SAMPLE_RATE:.0f} s)")
    return b"\x80" * n


# ----------------------------------------------------------------------- volume

def scale_payload(payload, pct) -> bytes:
    """A panel payload with its volume scaled to `pct` percent. Length-preserving.

    Operates directly on the stored class-0x1 bytes, about the 0x80 bias:

        out[i] = clamp(round(DC_BIAS + (payload[i] - DC_BIAS) * pct / 100), 0, 255)

    rounding half up, exactly like the quantiser. 100 returns the input bytes
    unchanged - byte-identical, asserted in the self-test - and 50 halves the
    amplitude (-6 dB). Values over 100 amplify and CLAMP at the rails rather
    than wrap (see "CLIPPING, NOT WRAPAROUND" above). Pure: no I/O, no
    resample, no 16-bit round trip, so a volume edit is exact, deterministic
    and the same length as what it replaces - which is what makes it a trivial
    in-place record patch for the rebuild engine.
    """
    # Strictly bytes-like: bytes(3) is three zero bytes, so the permissive
    # _as_bytes would silently turn a misplaced int into a "payload".
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise EncodeError(f"payload must be bytes, "
                          f"not {type(payload).__name__}")
    data = bytes(payload)
    try:
        f = float(pct)
    except (TypeError, ValueError) as exc:
        raise EncodeError(f"volume percentage must be a number, "
                          f"got {pct!r}") from exc
    if f != f or f in (float("inf"), float("-inf")):
        raise EncodeError(f"volume percentage {pct!r} is not a finite number")
    if f < 0:
        raise EncodeError(f"volume percentage cannot be negative ({pct!r}); "
                          f"0 is silence, 100 leaves the clip alone")
    if f > MAX_VOLUME_PCT:
        raise EncodeError(f"volume percentage {pct!r} is over the "
                          f"{MAX_VOLUME_PCT:g}% (+20 dB) limit")
    if f == 100.0:
        return data
    g = f / 100.0
    floor = math.floor
    tbl = bytes(min(255, max(0, floor(DC_BIAS + (b - DC_BIAS) * g + 0.5)))
                for b in range(256))
    return data.translate(tbl)


# ------------------------------------------------------------------- self-test
# Everything below this line is proof, not product. It is only reached by
# `python fwres/encode_audio.py`.

def _fft(re, im):
    """In-place iterative radix-2 FFT on two float lists. Stdlib only."""
    n = len(re)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            re[i], re[j] = re[j], re[i]
            im[i], im[j] = im[j], im[i]
    length = 2
    while length <= n:
        ang = -2.0 * math.pi / length
        wr, wi = math.cos(ang), math.sin(ang)
        for i in range(0, n, length):
            cr, ci = 1.0, 0.0
            half = length >> 1
            for k in range(i, i + half):
                ur, ui = re[k], im[k]
                vr = re[k + half] * cr - im[k + half] * ci
                vi = re[k + half] * ci + im[k + half] * cr
                re[k], im[k] = ur + vr, ui + vi
                re[k + half], im[k + half] = ur - vr, ui - vi
                cr, ci = cr * wr - ci * wi, cr * wi + ci * wr
        length <<= 1
    return re, im


def _spectrum(samples, n=8192):
    """Hann-windowed magnitude spectrum of the first `n` samples."""
    x = list(samples[:n])
    if len(x) < n:
        x += [0.0] * (n - len(x))
    w = [0.5 - 0.5 * math.cos(2 * math.pi * i / n) for i in range(n)]
    re = [x[i] * w[i] for i in range(n)]
    im = [0.0] * n
    _fft(re, im)
    return [math.hypot(re[i], im[i]) for i in range(n // 2)]


def _peak_freq(mag, rate):
    """Peak bin with parabolic interpolation on the log magnitude."""
    k = max(range(1, len(mag) - 1), key=lambda i: mag[i])
    a, b, c = (math.log(max(mag[k - 1], 1e-30)), math.log(max(mag[k], 1e-30)),
               math.log(max(mag[k + 1], 1e-30)))
    d = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) else 0.0
    return (k + d) * rate / (2.0 * len(mag)), k


def _band_power(mag, rate, f, halfwidth_hz=25.0):
    """Power in the bins within +/-halfwidth of f."""
    n2 = len(mag)
    lo = int(max(0, math.floor((f - halfwidth_hz) * 2 * n2 / rate)))
    hi = int(min(n2 - 1, math.ceil((f + halfwidth_hz) * 2 * n2 / rate)))
    return sum(mag[i] * mag[i] for i in range(lo, hi + 1))


def _thd_db(samples, f0, rate, harmonics=8):
    """20*log10(sqrt(sum harmonic power) / fundamental amplitude)."""
    mag = _spectrum(samples)
    p1 = _band_power(mag, rate, f0)
    if p1 <= 0:
        return 0.0, mag
    ph = 0.0
    for h in range(2, harmonics + 1):
        fh = f0 * h
        if fh >= rate / 2 - 50:
            break
        ph += _band_power(mag, rate, fh)
    return 10.0 * math.log10(ph / p1) if ph > 0 else -200.0, mag


def _tone_s16(freq, rate, seconds, amp=0.85):
    """A pure sine as interleaved mono s16 bytes."""
    n = int(rate * seconds)
    w = 2.0 * math.pi * freq / rate
    a = amp * 32767.0
    return struct.pack("<%dh" % n,
                       *[max(-32768, min(32767, int(round(a * math.sin(w * i)))))
                         for i in range(n)])


def _write_wav(path, pcm, rate, channels, bits, fmt=1):
    """Minimal WAV writer for the self-test (float and 24-bit too)."""
    block = channels * (bits // 8)
    if fmt == 1:
        chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, channels, rate,
                            rate * block, block, bits)
    else:
        chunk = struct.pack("<4sIHHIIHHH", b"fmt ", 18, 3, channels, rate,
                            rate * block, block, bits, 0)
    data = struct.pack("<4sI", b"data", len(pcm)) + pcm
    if len(pcm) & 1:
        data += b"\x00"
    body = b"WAVE" + chunk + data
    with open(path, "wb") as fh:
        fh.write(struct.pack("<4sI", b"RIFF", len(body)) + body)


class _Checks:
    def __init__(self):
        self.passed = self.failed = 0

    def __call__(self, ok, label, detail=""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}"
              f"{('  ' + detail) if detail else ''}")
        if ok:
            self.passed += 1
        else:
            self.failed += 1
        return ok


def _main() -> int:
    import time

    from .audio import decode as audio_decode
    from .inventory import load_firmware

    ck = _Checks()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    np = deps.numpy()

    print("=" * 78)
    print("fwres.encode_audio self-test")
    print("=" * 78)
    print(f"  target        {SAMPLE_RATE} Hz, {CHANNELS} ch, {TARGET_BITS}-bit "
          f"unsigned, bias 0x{DC_BIAS:02X}, {BYTES_PER_MS:g} bytes/ms")
    print(f"  numpy         {'yes ' + np.__version__ if np is not None else 'no (stdlib path only)'}")

    # ------------------------------------------------------------- 1. silence
    print("\n1. silence() vs the stock pause_* records")
    for ms, want in ((250, 2000), (500, 4000), (750, 6000), (1000, 8000)):
        s = silence(ms)
        ck(len(s) == want and set(s) == {0x80},
           f"silence({ms}) is {want} bytes of 0x80", f"got {len(s)}")
    ck(silence(0) == b"", "silence(0) is empty")

    # -------------------------------------------- 2. round trip over the images
    print("\n2. ROUND TRIP: decode every stock clip, re-encode, compare bytes")
    images = [
        ("GC2 1.19.4", "GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin"),
        ("GC2e 1.24", "GC2e_cp1_arm7_PRODUCTION_18620_V1.24_en-US.bin"),
        ("GC2 1.19.3.1", "cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin"),
    ]
    grand_same = grand_diff = grand_skip = 0
    pause_checked = 0
    for label, fn in images:
        path = os.path.join(root, "orig", fn)
        if not os.path.exists(path):
            print(f"   {label}: image not present, skipped")
            continue
        inv = load_firmware(path, verify=False)
        clips = [r for r in inv if r.kind == "audio"]
        same = diff = skip = 0
        fastpath_mismatch = 0
        bad = []
        t0 = time.time()
        for res in clips:
            try:
                dec = audio_decode(res)
            except ValueError:
                skip += 1
                continue
            # normalize=False, already 8 kHz mono -> must be the exact inverse
            back = to_panel_pcm(dec.pcm, dec.sample_rate, dec.channels,
                                normalize=False)
            if back == bytes(res.payload):
                same += 1
            else:
                diff += 1
                if len(bad) < 5:
                    bad.append(res.name)
            # the general (float/resample-capable) path must agree with the
            # direct table path byte for byte -- otherwise the fast path is
            # hiding a bug rather than accelerating a correct answer
            mono = _downmix(dec.pcm, 1)
            gen, _ = _quantize_floats(mono)
            if gen != back:
                fastpath_mismatch += 1
            if res.name.startswith("pause_"):
                ms = int(res.name.split("_")[1])
                if silence(ms) == bytes(res.payload):
                    pause_checked += 1
        dt = time.time() - t0
        ck(diff == 0 and skip == 0,
           f"{label}: {same}/{len(clips)} clips re-encode bit-identical",
           f"{diff} differ ({', '.join(bad)}), {skip} undecodable, {dt:.1f}s")
        ck(fastpath_mismatch == 0,
           f"{label}: fast path == general float path for all {len(clips)} clips",
           f"{fastpath_mismatch} mismatches")
        grand_same += same
        grand_diff += diff
        grand_skip += skip
    ck(pause_checked == 4 * min(3, sum(1 for _, fn in images
                                       if os.path.exists(os.path.join(root, "orig", fn)))),
       f"silence(ms) reproduced every pause_* payload", f"{pause_checked} records")
    print(f"   ROUND-TRIP TOTAL: {grand_same} identical, {grand_diff} different, "
          f"{grand_skip} skipped")

    # ------------------------------------------------------- 3. tone quality
    print("\n3. TONE TEST: 44100 Hz sine -> 8000 Hz panel bytes")
    results = {}
    for freq in (1000.0, 6000.0):
        src = _tone_s16(freq, 44100, 1.4)
        t0 = time.time()
        panel, info = encode(src, 44100, 1, normalize=True)
        dt = time.time() - t0
        # decode exactly the way the panel/fwres.audio does
        rec = [(b - DC_BIAS) * 256.0 for b in panel]
        mid = rec[len(rec) // 4:len(rec) // 4 + 8192]      # skip filter warm-up
        mag = _spectrum(mid)
        f_pk, _ = _peak_freq(mag, SAMPLE_RATE)
        thd, _ = _thd_db(mid, freq if freq < 4000 else f_pk, SAMPLE_RATE)
        # resampler-only figures: same chain without the 8-bit quantiser
        mono = _downmix(src, 1)
        res_only, _ = _resample(mono, *_ratio_terms(44100)[:2],
                                backend=info["backend"])
        mid_f = res_only[len(res_only) // 4:len(res_only) // 4 + 8192]
        mag_f = _spectrum(mid_f)
        thd_f, _ = _thd_db(mid_f, freq if freq < 4000 else 2000.0, SAMPLE_RATE)
        rms = math.sqrt(sum(v * v for v in mid) / len(mid)) / 32768.0
        results[freq] = dict(f_pk=f_pk, thd=thd, thd_f=thd_f, rms=rms,
                             mag=mag, mag_f=mag_f, panel=panel, dt=dt,
                             info=info, mid=mid)
        print(f"   {freq:6.0f} Hz in: {len(panel)} bytes in {dt:.2f}s "
              f"({info['backend']}), peak bin {f_pk:.2f} Hz, "
              f"output rms {rms:.4f} FS")

    r1 = results[1000.0]
    ck(abs(r1["f_pk"] - 1000.0) < 1.0,
       "1 kHz recovers as 1 kHz", f"measured {r1['f_pk']:.3f} Hz "
       f"(error {r1['f_pk'] - 1000.0:+.3f} Hz)")
    ck(r1["thd_f"] < -60.0,
       "resampler-only THD at 1 kHz below -60 dB",
       f"measured {r1['thd_f']:.1f} dB")
    ck(r1["thd"] < -40.0,
       "full-chain THD at 1 kHz below -40 dB (8-bit floor is about -50)",
       f"measured {r1['thd']:.1f} dB = {100 * 10 ** (r1['thd'] / 20):.2f}%")

    # 6 kHz: must be REMOVED, not folded to 2000 Hz
    r6 = results[6000.0]
    p1 = _band_power(r1["mag"], SAMPLE_RATE, 1000.0)
    alias_q = _band_power(r6["mag"], SAMPLE_RATE, 2000.0)
    # measure on the pre-quantisation signal too: the 8-bit noise floor would
    # otherwise mask how good the filter actually is
    p1f = _band_power(r1["mag_f"], SAMPLE_RATE, 1000.0)
    alias_f = _band_power(r6["mag_f"], SAMPLE_RATE, 2000.0)
    rej_q = 10 * math.log10(alias_q / p1) if alias_q > 0 else -200.0
    rej_f = 10 * math.log10(alias_f / p1f) if alias_f > 0 else -200.0
    total6 = 10 * math.log10(sum(v * v for v in r6["mag_f"])
                             / max(1e-30, sum(v * v for v in r1["mag_f"])))
    print(f"   6 kHz alias check: 2000 Hz band is {rej_f:.1f} dB below a 1 kHz "
          f"tone before quantisation, {rej_q:.1f} dB after")
    print(f"   6 kHz total output energy is {total6:.1f} dB below the 1 kHz case")
    ck(rej_f < -60.0, "6 kHz is filtered out, not aliased to 2 kHz "
       "(pre-quantisation)", f"alias {rej_f:.1f} dB")
    ck(total6 < -40.0, "6 kHz input produces essentially no output",
       f"{total6:.1f} dB total")
    ck(r6["rms"] < 0.02, "6 kHz output rms is near zero",
       f"{r6['rms']:.5f} FS vs {r1['rms']:.4f} for 1 kHz")

    # ------------------------------------------------- 4. backend agreement
    print("\n4. numpy path vs stdlib path")
    if np is None:
        print("   numpy not installed; only the stdlib path exists here")
        ck(True, "stdlib path is the only path (numpy absent)")
    else:
        src = _tone_s16(700.0, 44100, 0.5)
        a, _ = encode(src, 44100, 1, normalize=True, backend="numpy")
        t0 = time.time()
        b, _ = encode(src, 44100, 1, normalize=True, backend="stdlib")
        dt = time.time() - t0
        ck(a == b, "44100 Hz sine: numpy and stdlib give identical bytes",
           f"{len(a)} bytes, stdlib took {dt:.2f}s")
        st2 = b"".join(src[i * 2:i * 2 + 2] + src[i * 2:i * 2 + 2]
                       for i in range(len(src) // 2))
        c1, _ = encode(st2, 44100, 2, normalize=True, backend="numpy")
        c2, _ = encode(st2, 44100, 2, normalize=True, backend="stdlib")
        ck(c1 == c2, "stereo downmix + resample + normalise: both backends agree",
           f"{len(c1)} bytes")
        mono = _downmix(src, 1)
        L, M, _ = _ratio_terms(44100)
        fa, _ = _resample(mono, L, M, "numpy")
        fb, _ = _resample(mono, L, M, "stdlib")
        worst = max(abs(x - y) for x, y in zip(fa, fb))
        ck(worst < 1e-6, "pre-quantisation float outputs agree",
           f"max |numpy - stdlib| = {worst:.3e} of 32768 "
           f"({worst / 32768.0:.2e} FS)")
        # a real speech clip, not just a tone
        speech = None
        path = os.path.join(root, "orig",
                            "GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin")
        if os.path.exists(path):
            inv = load_firmware(path, verify=False)
            for res in inv:
                if res.kind == "audio" and res.name == "emergency":
                    speech = audio_decode(res)
                    break
        if speech is not None:
            up = _upsample_for_test(speech.pcm, 8000, 44100)
            a2, _ = encode(up, 44100, 1, normalize=True, backend="numpy")
            b2, _ = encode(up, 44100, 1, normalize=True, backend="stdlib")
            ck(a2 == b2, "real speech clip through both backends is identical",
               f"{len(a2)} bytes")

    # ---------------------------------------------------- 5. file formats
    print("\n5. WAV reader: every accepted sample format")
    import tempfile
    tmp = tempfile.mkdtemp(prefix="fwres_enc_")
    base = _tone_s16(500.0, 8000, 0.25)                    # 2000 frames
    n = len(base) // 2
    vals = struct.unpack("<%dh" % n, base)

    variants = []
    variants.append(("16-bit PCM", base, 16, 1))
    variants.append(("8-bit PCM", bytes(((v >> 8) + 128) & 0xFF for v in vals), 8, 1))
    variants.append(("24-bit PCM",
                     b"".join(struct.pack("<i", v << 8)[:3] for v in vals), 24, 1))
    variants.append(("32-bit PCM",
                     struct.pack("<%di" % n, *[v << 16 for v in vals]), 32, 1))
    variants.append(("32-bit float",
                     struct.pack("<%df" % n, *[v / 32768.0 for v in vals]), 32, 3))
    variants.append(("64-bit float",
                     struct.pack("<%dd" % n, *[v / 32768.0 for v in vals]), 64, 3))
    ref = None
    for name, payload, bits, fmt in variants:
        p = os.path.join(tmp, name.replace(" ", "_").replace("-", "") + ".wav")
        _write_wav(p, payload, 8000, 1, bits, fmt)
        try:
            out, _ = encode_file(p, normalize=False)
        except EncodeError as exc:
            ck(False, f"read {name}", str(exc))
            continue
        if ref is None:
            ref = out
            ck(len(out) == 2000, f"read {name}", f"{len(out)} bytes")
        else:
            worst = max(abs(x - y) for x, y in zip(out, ref))
            ck(len(out) == 2000 and worst <= 1, f"read {name}",
               f"{len(out)} bytes, max deviation from the 16-bit reference "
               f"{worst} count(s)")

    # stereo downmix must AVERAGE, not take the left channel
    left = struct.pack("<%dh" % n, *vals)
    right = struct.pack("<%dh" % n, *[-v for v in vals])
    inter = b"".join(left[i * 2:i * 2 + 2] + right[i * 2:i * 2 + 2] for i in range(n))
    p = os.path.join(tmp, "antiphase_stereo.wav")
    _write_wav(p, inter, 8000, 2, 16, 1)
    out, _ = encode_file(p, normalize=False)
    ck(set(out) == {0x80},
       "anti-phase stereo averages to digital silence (proves it is not "
       "taking the left channel)", f"{len(out)} bytes, values {sorted(set(out))}")
    inter2 = b"".join(left[i * 2:i * 2 + 2] + left[i * 2:i * 2 + 2] for i in range(n))
    p = os.path.join(tmp, "dual_mono.wav")
    _write_wav(p, inter2, 8000, 2, 16, 1)
    out2, _ = encode_file(p, normalize=False)
    ck(out2 == ref, "dual-mono stereo averages back to the mono result")

    # 44100 Hz stereo -> the realistic user case
    st = b"".join(_tone_s16(440.0, 44100, 0.5)[i * 2:i * 2 + 2] * 2
                  for i in range(int(44100 * 0.5)))
    p = os.path.join(tmp, "user_44k_stereo.wav")
    _write_wav(p, st, 44100, 2, 16, 1)
    est = estimate(p)
    out3, info3 = encode_file(p)
    ck(est["ok"] and est["bytes"] == len(out3),
       "estimate() predicts the exact byte count without encoding",
       f"predicted {est.get('bytes')}, produced {len(out3)}")
    ck(abs(est["duration"] - 0.5) < 0.001,
       "estimate() duration is right", f"{est['duration']:.4f}s")
    ck(est["record_size"] == len(out3) + 0x40,
       "estimate() record_size includes the 0x40 header",
       f"{est['record_size']} = 0x40 + {len(out3)}")
    print(f"   estimate warnings: {est['warnings']}")

    # ----------------------------------------------------- 6. hostile input
    print("\n6. refusals - every one must be an EncodeError naming the problem")
    hostile = []
    p = os.path.join(tmp, "mulaw.wav")
    _write_wav(p, b"\x00" * 512, 8000, 1, 8, 1)
    with open(p, "r+b") as fh:                  # rewrite the format tag to mu-law
        fh.seek(20)
        fh.write(struct.pack("<H", 7))
    hostile.append(("mu-law WAV", p, "mu-law"))
    p2 = os.path.join(tmp, "imaadpcm.wav")
    _write_wav(p2, b"\x00" * 512, 8000, 1, 8, 1)
    with open(p2, "r+b") as fh:
        fh.seek(20)
        fh.write(struct.pack("<H", 0x11))
    hostile.append(("IMA ADPCM WAV", p2, "ADPCM"))
    p3 = os.path.join(tmp, "notawav.mp3")
    with open(p3, "wb") as fh:
        fh.write(b"ID3\x03\x00\x00\x00" + b"\x00" * 128)
    hostile.append(("an MP3 with a .wav-ish name", p3, "MP3"))
    p4 = os.path.join(tmp, "flac.wav")
    with open(p4, "wb") as fh:
        fh.write(b"fLaC" + b"\x00" * 128)
    hostile.append(("a FLAC file", p4, "FLAC"))
    p5 = os.path.join(tmp, "truncated.wav")
    with open(p5, "wb") as fh:
        fh.write(b"RIFF\x24\x00\x00\x00WAVE")
    hostile.append(("a 12-byte stub", p5, ""))
    p6 = os.path.join(tmp, "empty.wav")
    open(p6, "wb").close()
    hostile.append(("an empty file", p6, ""))
    p7 = os.path.join(tmp, "nodata.wav")
    with open(p7, "wb") as fh:
        # big enough to clear the "too short" guard, so this really does
        # exercise the missing-'data'-chunk path
        body = (b"WAVE" + struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 8000,
                                      8000, 1, 8)
                + struct.pack("<4sI", b"LIST", 64) + b"INFO" + b"\x00" * 60)
        fh.write(struct.pack("<4sI", b"RIFF", len(body)) + body)
    hostile.append(("a WAV with no data chunk", p7, "data"))
    p7b = os.path.join(tmp, "zerodata.wav")
    _write_wav(p7b, b"", 8000, 1, 16, 1)        # exactly 44 bytes, no samples
    hostile.append(("a WAV whose data chunk is empty", p7b, "empty"))
    p8 = os.path.join(tmp, "missing.wav")
    hostile.append(("a path that does not exist", p8, ""))
    p9 = os.path.join(tmp, "badrate.wav")
    _write_wav(p9, b"\x00" * 512, 8000, 1, 16, 1)
    with open(p9, "r+b") as fh:
        fh.seek(24)
        fh.write(struct.pack("<I", 3))          # 3 Hz
    hostile.append(("a 3 Hz WAV", p9, "Hz"))

    for label, path, want in hostile:
        try:
            encode_file(path)
            ck(False, f"refuse {label}", "it was ACCEPTED")
        except EncodeError as exc:
            ck(want.lower() in str(exc).lower() if want else True,
               f"refuse {label}", str(exc)[:96])
        except Exception as exc:                               # noqa: BLE001
            ck(False, f"refuse {label}",
               f"raised {type(exc).__name__} instead of EncodeError: {exc}")
        e = estimate(path)
        ck(e.get("ok") is False and "error" in e,
           f"estimate() reports instead of raising on {label}",
           str(e.get("error", ""))[:70])

    print("\n   direct-call refusals")
    for label, call in (
        ("silence(-1)", lambda: silence(-1)),
        ("silence('x')", lambda: silence("x")),
        ("silence(inf)", lambda: silence(float("inf"))),
        ("silence(1e9)", lambda: silence(1e9)),
        ("encode(b'', 8000)", lambda: encode(b"", 8000)),
        ("encode(b'\\0'*8, 0)", lambda: encode(b"\0" * 8, 0)),
        ("encode(b'\\0'*8, 8000, 0)", lambda: encode(b"\0" * 8, 8000, 0)),
        ("encode(None, 8000)", lambda: encode(None, 8000)),
        ("encode(..., backend='cuda')",
         lambda: encode(b"\0" * 8, 8000, 1, backend="cuda")),
        ("a 400 s clip", lambda: encode(b"\0" * 2 * 4_000_000, 8000)),
    ):
        try:
            call()
            ck(False, f"refuse {label}", "it was ACCEPTED")
        except EncodeError as exc:
            ck(True, f"refuse {label}", str(exc)[:88])
        except Exception as exc:                               # noqa: BLE001
            ck(False, f"refuse {label}",
               f"raised {type(exc).__name__}, not EncodeError: {exc}")

    # ------------------------------------------------ 7. clipping, not wrap
    print("\n7. clipping, not wraparound")
    hot = struct.pack("<8h", 32767, -32768, 30000, -30000, 32767, 0, -32768, 100)
    out, info = encode(hot, 8000, 1, normalize=False)
    ck(out[0] == 0xFF and out[1] == 0x00,
       "full-scale +/- clamp to 0xFF / 0x00, not to each other",
       f"bytes {out.hex(' ')}")
    ck(info["clipped"] == 2, "clipped samples are counted",
       f"clipped={info['clipped']}")
    out_n, info_n = encode(hot, 8000, 1, normalize=True)
    ck(info_n["clipped"] == 0,
       "peak normalisation never clips (it targets 127, not 128)",
       f"gain {info_n['gain']:.4f}, clipped {info_n['clipped']}")
    ck(silence(10) == to_panel_pcm(b"\x00\x00" * 80, 8000, 1, normalize=False),
       "an all-zero s16 clip encodes to 0x80 fill")
    quiet = struct.pack("<4h", 1000, -1000, 500, -500)
    ck(to_panel_pcm(quiet, 8000, 1, normalize=True)[0] == 0xFF,
       "normalisation actually raises a quiet clip to full scale")

    # ------------------------------------------------ 8. resampler geometry
    print("\n8. resampler design, per input rate")
    for rate in (8000, 11025, 16000, 22050, 32000, 44100, 48000, 96000, 44101):
        L, M, approx = _ratio_terms(rate)
        _, hw, kinfo = _bank(L, M)
        note = f"  approximated to {rate * L / float(M):.2f} Hz" if approx else ""
        print(f"   {rate:6d} Hz -> L/M {L:4d}/{M:4d}  taps {kinfo['taps']:4d}  "
              f"cutoff {kinfo['cutoff_hz_at_8k_out']:7.1f} Hz  "
              f"bank {kinfo['kernel_floats']:6d} floats{note}")
        s = _tone_s16(300.0, rate, 0.12)
        o = to_panel_pcm(s, rate, 1)
        ck(len(o) == _out_frames(len(s) // 2, L, M) if rate != 8000
           else len(o) == len(s) // 2,
           f"{rate} Hz -> {len(o)} bytes", f"{len(o) / 8000.0:.4f}s")

    # DC gain: a constant must stay constant through any ratio
    print("\n   DC and unity-gain checks")
    for rate in (11025, 22050, 44100, 48000):
        dc = struct.pack("<%dh" % (rate // 2), *([16000] * (rate // 2)))
        mono = _downmix(dc, 1)
        L, M, _ = _ratio_terms(rate)
        r, _ = _resample(mono, L, M, "numpy" if np is not None else "stdlib")
        core = r[len(r) // 4:-len(r) // 4] if len(r) > 8 else r
        err = max(abs(v - 16000.0) for v in core) / 16000.0
        ck(err < 1e-6, f"{rate} Hz: DC passes at unity gain",
           f"max relative error {err:.2e}")

    # ------------------------------------------------ 9. scale_payload (volume)
    print("\n9. scale_payload: percentage volume on the panel-native bytes")
    ramp = bytes(range(256))
    ck(scale_payload(ramp, 100) is not None
       and scale_payload(ramp, 100) == ramp,
       "100% is a byte-identical no-op over all 256 byte values")
    half = scale_payload(ramp, 50)
    # round-half-up of 128 + (b-128)/2 is (b+129)//2 for every byte value
    ck(half == bytes((b + 129) // 2 for b in range(256)),
       "50% halves the deviation from 0x80, rounding half up",
       f"0x00->0x{half[0]:02X} 0x80->0x{half[0x80]:02X} 0xFF->0x{half[255]:02X}")
    ck(len(half) == 256, "length is preserved")
    loud = scale_payload(ramp, 400)
    ck(loud[0] == 0x00 and loud[255] == 0xFF and loud[0x80] == 0x80
       and min(loud) == 0 and max(loud) == 255,
       "400% clamps at the rails, never wraps",
       f"0x00->0x{loud[0]:02X} 0xFF->0x{loud[255]:02X}")
    ck(scale_payload(ramp, 0) == b"\x80" * 256, "0% is digital silence")
    ck(scale_payload(silence(100), 50) == silence(100),
       "silence stays silence at any volume")
    for label, call in (
        ("scale_payload(-5)", lambda: scale_payload(ramp, -5)),
        ("scale_payload('x')", lambda: scale_payload(ramp, "x")),
        ("scale_payload(None)", lambda: scale_payload(ramp, None)),
        ("scale_payload(inf)", lambda: scale_payload(ramp, float("inf"))),
        ("scale_payload(nan)", lambda: scale_payload(ramp, float("nan"))),
        ("scale_payload(2000)", lambda: scale_payload(ramp, 2000)),
        ("scale_payload(3, 100)", lambda: scale_payload(3, 100)),
    ):
        try:
            call()
            ck(False, f"refuse {label}", "it was ACCEPTED")
        except EncodeError as exc:
            ck(True, f"refuse {label}", str(exc)[:80])
        except Exception as exc:                               # noqa: BLE001
            ck(False, f"refuse {label}",
               f"raised {type(exc).__name__}, not EncodeError: {exc}")
    # over the real reference clip when the image is present
    ref_img = os.path.join(root, "orig", images[0][1])
    if os.path.exists(ref_img):
        inv = load_firmware(ref_img, verify=False)
        dtmf = next((r for r in inv
                     if getattr(r, "resource_id", 0) == 0x1113), None)
        if ck(dtmf is not None and len(dtmf.payload) == 808,
              "dtmf_5 (id 0x1113) present with its 808-byte payload",
              f"{len(dtmf.payload) if dtmf is not None else 0} bytes"):
            orig = bytes(dtmf.payload)
            ck(scale_payload(orig, 100) == orig,
               "dtmf_5: 100% is a byte-identical no-op")
            h = scale_payload(orig, 50)
            worst = max(abs((o - 128) - 2 * (s - 128))
                        for o, s in zip(orig, h))
            ck(len(h) == len(orig) and worst <= 1,
               "dtmf_5: 50% halves every sample within rounding",
               f"max |(in-128) - 2*(out-128)| = {worst}")

    print("\n" + "=" * 78)
    print(f"ROUND TRIP: {grand_same} stock clips re-encoded bit-identical, "
          f"{grand_diff} different")
    print(f"1 kHz  : recovered {r1['f_pk']:.2f} Hz, THD {r1['thd']:.1f} dB "
          f"({100 * 10 ** (r1['thd'] / 20):.2f}%) full chain, "
          f"{r1['thd_f']:.1f} dB resampler only")
    print(f"6 kHz  : alias at 2 kHz is {rej_f:.1f} dB down (pre-quantisation), "
          f"total output {total6:.1f} dB down -> filtered, not aliased")
    print(f"CHECKS : {ck.passed} passed, {ck.failed} failed")
    print("=" * 78)
    return 0 if ck.failed == 0 and grand_diff == 0 else 1


def _upsample_for_test(pcm_s16: bytes, in_rate: int, out_rate: int) -> bytes:
    """Crude zero-order-hold upsample, used only to manufacture a 44.1 kHz
    speech source for the backend-agreement check. Quality is irrelevant there;
    both backends see the identical input."""
    n = len(pcm_s16) // 2
    vals = struct.unpack("<%dh" % n, pcm_s16[:n * 2])
    m = int(n * out_rate / in_rate)
    out = [vals[min(n - 1, i * in_rate // out_rate)] for i in range(m)]
    return struct.pack("<%dh" % m, *out)


if __name__ == "__main__":
    raise SystemExit(_main())
