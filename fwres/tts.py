"""fwres.tts - offline speech synthesis pitched to match the panel's own voice.

The GC2/GC2e voice prompts are 328 class-0x1 records of raw unsigned 8-bit PCM at
8000 Hz mono (see fwres.audio for how that format was settled).  This module
makes new clips in that same format from typed text, so a prompt can be added or
reworded without a recording booth.

================================================================================
WHY THE PRESETS ARE THE NUMBERS THEY ARE - the stock voice, measured
================================================================================
Everything below was measured with `fwres.audio.pitch()` and
`fwres.audio.measure()` -- the project's own analysers, the same code the test
in build/gc2e/tts_offline_test.py re-runs on the synthesized output, so the
target and the check cannot drift apart.

Corpus: GC2 1.19.4 (orig/GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin), all
328 class-0x1 records, minus the 32 whose names mark them as chimes, DTMF, tones
or the pause_* silences -- 296 spoken records.  285 of those score periodicity
>= 0.85 with F0 in 80..350 Hz, i.e. they are cleanly voiced and their pitch can
be trusted.

    F0 (median of the per-record medians)     181.8 Hz
      p05 163.3   p25 173.9   p75 186.0   p95 200.0   min 150.9   max 250.0
    periodicity                               0.977 median
    RMS, whole clip                           0.1425 FS median (p05 0.097, p95 0.210)
    RMS, non-silent frames only               0.1550 FS median (p05 0.112, p95 0.240)
    peak                                      0.586 FS median
    duration                                  0.654 s median (p95 1.04 s)
    zero-crossing rate                        0.103 median
    silent fraction of the envelope           0.171 median

An F0 of 182 Hz with periodicity 0.98 is an adult female speaker; the assumption
in the field notes that these prompts are an American English female voice is
therefore confirmed rather than inherited.

Speaking rate, over the 92 records whose text is unambiguous from the record
name (`carbon_monoxide`, `seventeen`, `refrigerator`, ...):

    3.57 syllables per second of VOICED time (p25 2.44, p75 4.35)
    2.97 syllables per second of TOTAL clip time
    voiced fraction of the clip 0.859 median

Voiced time is the rate figure that matters here: total time is polluted by the
leading and trailing silence each record carries, and how much of that a record
has is a mastering choice, not a property of the speaker.

Spectrum, averaged over 5439 active 512-point frames of the 296 spoken records:

    50% of the energy below   234 Hz
    90%                      2266 Hz
    95%                      2594 Hz
    99%                      2844 Hz
      0- 300 Hz  51.2%     300-1000 Hz  33.8%    1000-2000 Hz   4.5%
   2000-3000 Hz   9.7%    3000-4000 Hz   0.9%

So the stock prompts are effectively band-limited around 2.8-2.9 kHz and carry
almost nothing in the top octave the 8 kHz sample rate would allow.  Nothing has
to be done about that: SAPI asked for an 8 kHz stream produces the same shape,
because the same Nyquist limit applies to it.

================================================================================
THE ENGINE, AND WHY THERE IS NO NEW DEPENDENCY
================================================================================
Windows SAPI5, reached through the .NET `System.Speech` assembly, driven by a
short PowerShell script this module writes to a temp file and runs with
`subprocess`.  `System.Speech` ships with Windows -- there is nothing to install
and nothing to fetch at run time.

pywin32 (`win32com.client`) and comtypes are the usual way to reach SAPI from
Python and BOTH ARE ABSENT from the project venv at C:\\2GIGFW\\.venv.  Adding
one would buy nothing here: the two things this module needs from SAPI are an
8 kHz 8-bit mono output stream and a pitch control, and System.Speech exposes
both (`SpeechAudioFormatInfo`, SSML `<prosody pitch>`).  So the engine is
stdlib-only from Python's side, per the project's "the decoders are pure stdlib"
rule, and `available()` / `why_unavailable()` degrade cleanly on a machine where
PowerShell or the assembly is missing.

Voices actually installed on this machine, from
`(New-Object System.Speech.Synthesis.SpeechSynthesizer).GetInstalledVoices()`:

    Microsoft David Desktop | en-US | Male   | Adult
    Microsoft Zira Desktop  | en-US | Female | Adult

The registry also lists MSTTS_V110_enUS_{DavidM,MarkM,ZiraM} under
HKLM\\SOFTWARE\\Microsoft\\Speech_OneCore\\Voices\\Tokens, but OneCore tokens are
not visible to SAPI5/System.Speech and making them visible means editing the
system speech registry, which is out of scope for a resource editor.  Two real
voices is what there is; `list_voices()` reports whatever is present rather than
this list.

--------------------------------------------------------------------------------
Pitch control: SSML `<prosody pitch="N%">`, and it SATURATES
--------------------------------------------------------------------------------
SAPI's own `<pitch absmiddle="N"/>` tag is not accepted by
`SpeechSynthesizer.SpeakSsml`, so the relative SSML prosody form is used.  It is
monotonic over a limited range and then flattens completely -- measured on one
sentence, rate 0, F0 via `fwres.audio.pitch`:

    Zira    -50% 129.0   -40% 135.6   -20% 186.0   0% 210.5   +20% 235.3
            +40% 258.1   +50% 222.2   +60..+100% 222.2   (pinned)
    David   -40%  70.2   -20%  86.0   0%  96.4   +20% 108.1   +40% 121.2
            +50..+100% 115.9                                   (pinned)

Above roughly +40% the engine stops tracking, so PITCH_MIN/PITCH_MAX clamp the
request into the range where the number asked for is the number delivered.

The decisive consequence: **David tops out near 116-131 Hz**, 50 to 88 Hz below
the 181.8 Hz stock target -- most of an octave.  No (rate, pitch) triple built on
David can be pitch-matched to this panel, so all three presets are built on Zira.
That is a property of the two voices this machine has, not a design preference;
`list_voices()` and `SynthOptions` let a caller drive David anyway if they want a
deliberately different-sounding prompt.

--------------------------------------------------------------------------------
Calibration method
--------------------------------------------------------------------------------
Pitch and rate were NOT calibrated on a test sentence.  A sentence carries
declarative intonation that a one-word panel prompt does not: Zira at -20% reads
183 Hz over a sentence and 151 Hz over isolated words, a 30 Hz gap that would
have put every preset badly off.  Instead, 15 words the panel actually says
(`carbon monoxide`, `motion detector`, `refrigerator`, `supervision`,
`emergency`, `auxiliary`, `system disarmed`, `arming away`, `fire detector`,
`seventeen`, `transmitted`, `interior`, `exterior`, `battery`, `medical`) were
synthesized across rate -4..-2 x pitch -20..+40%, silence-trimmed the same way
this module trims, and the median F0 and median voiced time compared against the
median of the SAME 15 stock records (F0 177.8 Hz, voiced time 0.800 s).

Rate is measured as SPEECH SPAN: first to last envelope frame above 15% of that
clip's OWN peak, ratioed against the same figure for the stock record of the
same word.  The relative floor matters.  The obvious measure -- seconds above
`fwres.audio.measure`'s absolute 0.02 FS floor -- is biased here, because this
module deliberately raises the synthesized level by 1.1-1.3x to match the stock
RMS, and a louder clip puts more frames over a fixed floor.  Measured both ways
on the same 85 words, the same preset scores 0.99x stock on the absolute floor
and 1.18x on the relative one.  The 1.18 is the true figure and the 0.99 was the
gain stage flattering itself; every rate number below is the relative one.

    Zira, pitch +10%, 36 paired words:
        rate -1  0.983      rate -2  1.107      rate -3  1.215

SAPI's default rate 0 is well faster than this panel's speaker; rate -1 lands on
its pace to within 2%, and -2/-3 give the deliberately slower presets.  F0 does
not move with rate: all three read 177.8 Hz at pitch +10%.

Then the pitch grid (median F0 over the 15 words, and the voiced-time ratio
against the same 15 stock records), which is what fixed the three triples:

    Zira rate -2:  -20% 150.9  -10% 160.0   0% 170.2  +10% 181.8  +20% 190.5
    Zira rate -3:  -20% 150.9  -10% 160.0   0% 170.2  +10% 177.8  +20% 190.5
    Zira rate -4:  -20% 150.9  -10% 160.0   0% 170.2  +10% 181.8  +20% 190.5

--------------------------------------------------------------------------------
Confirmation on a paired holdout, and why F0 must always be compared PAIRED
--------------------------------------------------------------------------------
The grid above was then re-run on 22 DIFFERENT words the panel says
(`downstairs`, `upstairs`, `glass break`, `one hundred`, `cell radio`,
`wireless`, `sixteen`, `nineteen`, `no delay`, `exit now`, `ready to arm`,
`image sensor`, `arming stay`, `communications`, `thermostat`, `temperature`,
`perimeter`, `doorbell`, `driveway`, `basement`, `bathroom`, `nursery`), each
scored against ITS OWN stock record - median of the per-word difference
(synth F0 - stock F0 for the same text), stock median 181.8 Hz:

    rate -4:  -20% -25.9   -10% -17.4    0%  -7.4   +10%  +0.0   +20% +12.2
    rate -3:  -20% -24.9   -10% -13.9    0%  -7.2   +10%  +4.0   +20% +12.4
    rate -2:  -20% -26.7   -10% -16.7    0%  -5.6   +10%  +2.0   +20% +13.0

The holdout agrees with the calibration set to within a few Hz at every point,
which is the evidence that these settings generalise rather than fit 15 words.
The final figures each preset carries were then measured over the FULL paired
set - all 85 cleanly-voiced, clean-named spoken records of at least seven
characters, minus the 15 calibration words - because a 20-word median of a
distribution this wide still moves by 10-15 Hz between samples.

It also shows why the comparison has to be PAIRED.  An unpaired check - synth
one set of phrases, compare against the corpus median of a different set - is
meaningless here.  Ten two-word noun phrases with a strong pitch accent
(`front door`, `garage door`, `low battery`) synthesize 35-40 Hz above the same
preset reading isolated polysyllables, because that is what English intonation
does, not because the voice changed.  F0 is a property of the voice AND the
words; only the same words on both sides isolates the voice.  The offline test
therefore scores every preset word-by-word against the stock record of that same
word.

--------------------------------------------------------------------------------
Level
--------------------------------------------------------------------------------
SAPI comes out around 0.10-0.11 FS RMS, roughly 3 dB quieter than the stock
prompts, so a synthesized clip dropped into a bundle would be audibly weaker
than its neighbours.  The output is therefore gain-matched to
TARGET_ACTIVE_RMS = 0.155 FS measured over non-silent frames only -- the stock
median of that same statistic.  Matching whole-clip RMS instead would be wrong:
this module trims the leading and trailing silence that the stock records carry
(median 17% of the clip), so whole-clip RMS is not comparable between the two
until after the trim.  With the active RMS set to 0.155 the trimmed clip's
whole-clip RMS lands near 0.14, against the stock whole-clip median of 0.1425.

The gain is capped by PEAK_CEILING so the RMS match can never drive samples into
the 0x00/0xFF rails; when the cap binds the clip comes out slightly quiet and
`info["peak_limited"]` says so rather than shipping a clipped prompt.

================================================================================
OUTPUT FORMATS
================================================================================
`synth_wav(..., panel_format=True)` writes 8000 Hz / mono / unsigned 8-bit, which
is byte-for-byte what a class-0x1 payload holds and what `encode_audio` would
produce from it.  `panel_format=False` writes the same audio as 16-bit PCM for
listening and inspection in an ordinary audio editor -- the panel's 8-bit
quantisation is not applied, so it is the cleaner rendering of the same take.

There is NO RESAMPLING anywhere in this module.  SAPI is asked for 8 kHz 8-bit
mono directly via `SpeechAudioFormatInfo(8000, AudioBitsPerSample.Eight,
AudioChannel.Mono)` and returns exactly that (verified by reading the RIFF header
back: rate 8000, 1 channel, 1 byte per sample).  Everything after that is gain
and trimming at the native rate, so no anti-alias filter is needed and none is
applied.
"""

from __future__ import annotations

import math
import os
import struct
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass, field
from xml.sax.saxutils import escape as _xml_escape

from fwres import audio as _audio
from fwres import encode_audio as _enc
from fwres.types import DecodedAudio

__all__ = [
    "TTSError", "TTSUnavailable", "Voice", "VoicePreset", "VOICE_PRESETS",
    "PRESET_ORDER", "available", "why_unavailable", "list_voices",
    "preset", "synth", "synth_wav", "synth_panel_payload",
    "SAMPLE_RATE", "TARGET_ACTIVE_RMS", "STOCK_F0", "STOCK_RATE_SYL_PER_S",
]

#: 8000 Hz mono unsigned 8-bit, from fwres.encode_audio - never a local literal.
SAMPLE_RATE = _enc.SAMPLE_RATE
CHANNELS = _enc.CHANNELS

#: Median F0 of the 285 cleanly-voiced spoken records of GC2 1.19.4. The number
#: every preset is aimed at and the number the offline test asserts against.
STOCK_F0 = 181.8
#: p05..p95 of that same distribution. A preset outside this band would be a
#: voice the panel demonstrably never uses, whatever it measures on its own.
STOCK_F0_P05 = 163.3
STOCK_F0_P95 = 200.0
#: Median syllables per second of voiced time, over the 92 records whose text is
#: recoverable from the record name.
STOCK_RATE_SYL_PER_S = 3.57
#: Median RMS over non-silent frames, 296 spoken records. The gain target.
TARGET_ACTIVE_RMS = 0.155
#: Median whole-clip RMS of the same records, for reference in `info`.
STOCK_RMS = 0.1425

#: A frame at or above this RMS (full scale) counts as speech rather than room
#: tone. Not invented here: `fwres.audio.measure()` uses 0.02 for its own
#: env_silent_frac, and reusing it keeps the trim, the gain target and the test
#: all talking about the same thing.
ACTIVE_FLOOR = 0.02
#: Envelope/trim block. 10 ms at 8 kHz = 80 samples, fine enough that the trim
#: never eats a plosive onset.
BLOCK_MS = 10.0
#: Silence kept either side of the speech, so a prompt does not start on the
#: very first sample of the attack. The stock records keep far more (median 17%
#: of the clip is silent) but they are also played back-to-back by the phrase
#: engine, where the pause_* records supply the gaps.
KEEP_PAD_MS = 20.0
#: Gain ceiling. 0.95 FS leaves 6 counts of headroom at the 8-bit rails, so
#: rounding in the quantiser cannot push a sample to 0x00 or 0xFF.
PEAK_CEILING = 0.95

#: SSML relative pitch beyond this stops tracking on both installed voices
#: (measured: Zira pins at 222 Hz from +50%, David at 116 Hz from +50%), so
#: requests are clamped to the range where the engine still answers.
PITCH_MIN = -50
PITCH_MAX = 40
#: System.Speech SpeechSynthesizer.Rate is a documented -10..10 integer.
RATE_MIN = -10
RATE_MAX = 10

#: Longest clip this module will hand back. The longest stock class-0x1 record
#: is chime_5 at 3.196 s and the longest spoken one is 1.896 s; 30 s is far
#: beyond anything a panel prompt could be and exists only to stop a runaway
#: paste from allocating hundreds of megabytes.
MAX_SECONDS = 30.0

#: How long the synthesizer is given before the subprocess is killed. SAPI
#: renders a one-second prompt in well under a second; a minute means something
#: is wedged, not slow.
SYNTH_TIMEOUT_S = 60.0

_POWERSHELL = "powershell.exe"


class TTSError(RuntimeError):
    """Anything this module refuses to do. Raised instead of returning junk."""


class TTSUnavailable(TTSError):
    """No usable speech engine on this machine. Carries the reason in str()."""


@dataclass(frozen=True)
class Voice:
    """One SAPI5 voice as System.Speech reports it."""

    name: str
    culture: str = ""
    gender: str = ""
    age: str = ""
    enabled: bool = True

    def __str__(self) -> str:
        bits = [b for b in (self.culture, self.gender) if b]
        return f"{self.name} ({', '.join(bits)})" if bits else self.name


@dataclass(frozen=True)
class VoicePreset:
    """A (voice, rate, pitch) triple plus the numbers that justify it.

    `measured_f0`, `f0_offset` and `measured_rate_ratio` are not aspirations:
    they are what the 22-word paired holdout actually produced at these
    settings.  `f0_offset` is the median of the PER-WORD difference against the
    stock record of that same word, and it is the figure the offline test
    re-derives, because an absolute F0 depends on the words as much as on the
    voice (see the module docstring).
    """

    key: str
    label: str
    voice: str
    rate: int
    pitch_pct: int
    measured_f0: float
    f0_offset: float
    measured_rate_ratio: float
    note: str = ""

    def describe(self) -> str:
        return (f"{self.label}: {self.voice}, rate {self.rate:+d}, "
                f"pitch {self.pitch_pct:+d}% -> F0 {self.measured_f0:.1f} Hz "
                f"({self.f0_offset:+.1f} Hz vs the same words spoken by the "
                f"panel), pace {self.measured_rate_ratio:.2f}x stock")


#: The three presets.
#:
#: All three are Zira because Zira is the only voice on this machine that can
#: reach the stock 181.8 Hz at all -- see the pitch-saturation table in the
#: module docstring; David pins at 116-131 Hz.  What separates them is where
#: they sit inside the stock F0 distribution and how fast they talk, and all
#: three land between p05 (163.3 Hz) and p95 (200.0 Hz) of the 285 real records,
#: so none of them is a pitch the panel never uses.
#:
#: Every figure below is the median over the FULL 85-word paired set (all the
#: cleanly-voiced, clean-named spoken records of GC2 1.19.4 that are at least
#: seven characters long, minus the 15 calibration words).  `measured_f0` is the
#: absolute median; `f0_offset` is the median per-word difference against the
#: stock record of that same word, and it is the claim the offline test
#: re-checks, because an absolute F0 says as much about the words as the voice.
#: `measured_rate_ratio` is the speech-span ratio against the same records.
#:
#:   key          voice rate pitch   F0      offset  IQR of offset   pace  actRMS
#:   panel_match  Zira   -1  +10%  177.8 Hz   -3.9  -17.8..+11.6   0.950  0.1525
#:   warm_low     Zira   -2  -10%  156.9 Hz  -22.8  -36.6..-10.2   1.061  0.1511
#:   clear_slow   Zira   -3  +20%  186.0 Hz   +7.9   -8.3..+21.2   1.171  0.1528
#:
#: The offset IQRs are wide, and honestly so: on any given word the synthesizer
#: may put its accent somewhere the voice talent did not, which moves that
#: word's F0 by 20-40 Hz in either direction.  What is being matched is the
#: voice across the vocabulary, not any single prompt, so the median is the
#: figure that means anything and the spread is reported rather than hidden.
VOICE_PRESETS: dict[str, VoicePreset] = {
    "panel_match": VoicePreset(
        key="panel_match",
        label="Panel match (closest to stock)",
        voice="Microsoft Zira Desktop",
        rate=-1,
        pitch_pct=10,
        measured_f0=177.8,
        f0_offset=-3.9,
        measured_rate_ratio=0.95,
        note=("The closest triple there is: 3.9 Hz under the panel reading the "
              "same 85 words - about one step of the analyser - at 0.95x its "
              "speaking pace. Use this when the new prompt has to sit "
              "unnoticed next to the original recordings."),
    ),
    "warm_low": VoicePreset(
        key="warm_low",
        label="Warm low (darker, unhurried)",
        voice="Microsoft Zira Desktop",
        rate=-2,
        pitch_pct=-10,
        measured_f0=156.9,
        f0_offset=-22.8,
        measured_rate_ratio=1.06,
        note=("Two semitones under the panel and 6% slower. 156.9 Hz is below "
              "p05 (163.3 Hz) but inside the observed range (min 150.9 Hz), "
              "so it is a pitch this vocabulary does reach, at the dark end of "
              "it. Reads warmer and less bright, which carries better through "
              "a small sounder than a bright take does."),
    ),
    "clear_slow": VoicePreset(
        key="clear_slow",
        label="Clear slow (brighter, easiest to follow)",
        voice="Microsoft Zira Desktop",
        rate=-3,
        pitch_pct=20,
        measured_f0=186.0,
        f0_offset=7.9,
        measured_rate_ratio=1.17,
        note=("Sits on p75 (186.0 Hz) and speaks 17% slower than the panel. "
              "The most intelligible of the three for long prompts and for "
              "anyone listening from the next room."),
    ),
}

#: Presentation order for the GUI selector: closest match first.
PRESET_ORDER = ("panel_match", "warm_low", "clear_slow")


@dataclass
class SynthOptions:
    """An off-preset (voice, rate, pitch) for callers who want to experiment.

    Not exposed in the GUI. The presets are the supported settings; this exists
    so the calibration work above can be reproduced without editing the module.
    """

    voice: str
    rate: int = 0
    pitch_pct: int = 0
    label: str = "custom"
    key: str = "custom"
    measured_f0: float = 0.0
    measured_rate_ratio: float = 0.0
    note: str = ""


# ------------------------------------------------------------------ availability

_WHY: list = [None]          # cached (available, reason); probe once per process


def _probe() -> tuple[bool, str]:
    if _WHY[0] is not None:
        return _WHY[0]
    if not sys.platform.startswith("win"):
        out = (False, f"speech synthesis here is Windows SAPI5; this is "
                      f"{sys.platform}")
    else:
        try:
            r = _run_ps("Add-Type -AssemblyName System.Speech; "
                        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                        "$s.GetInstalledVoices().Count; $s.Dispose()")
        except TTSError as exc:
            # TTSError as well as TTSUnavailable: a probe that times out is a
            # machine that cannot synthesize, and reporting that as "no engine"
            # with the reason attached is more use than an exception from a
            # function whose whole job is to answer yes or no.
            out = (False, str(exc))
        else:
            n = 0
            for line in r.splitlines():
                line = line.strip()
                if line.isdigit():
                    n = int(line)
                    break
            out = ((True, "") if n > 0 else
                   (False, "System.Speech loaded but no SAPI5 voice is "
                           "installed (Settings > Time & language > Speech)"))
    _WHY[0] = out
    return out


def available() -> bool:
    """True when a prompt can actually be synthesized on this machine."""
    return _probe()[0]


def why_unavailable() -> str:
    """The reason `available()` is False, or '' when it is True."""
    return _probe()[1]


def _run_ps(script: str) -> str:
    """Run a PowerShell script from a temp file and return stdout.

    Via a file rather than -Command because the SSML the caller's text ends up
    in is full of quotes and angle brackets, and one level of shell quoting is
    one level too many to get right by hand.  The text itself never reaches the
    script anyway -- it is passed in a separate UTF-8 file (see `_ps_script`) --
    but the same argument applies to the SSML template around it.
    """
    fd, path = tempfile.mkstemp(suffix=".ps1", prefix="fwres_tts_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(script)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [_POWERSHELL, "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-File", path],
                capture_output=True, text=True, timeout=SYNTH_TIMEOUT_S,
                creationflags=flags)
        except FileNotFoundError as exc:
            raise TTSUnavailable(f"{_POWERSHELL} is not on PATH: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise TTSError(f"the speech engine did not finish within "
                           f"{SYNTH_TIMEOUT_S:.0f} s") from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise TTSUnavailable(
                f"PowerShell exited {proc.returncode}"
                + (f": {err.splitlines()[0][:300]}" if err else ""))
        return proc.stdout or ""
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def list_voices() -> list[Voice]:
    """Every SAPI5 voice System.Speech can see, in the order it reports them.

    Returns [] rather than raising when there is no engine, so a GUI can call it
    unconditionally and show `why_unavailable()` when the list is empty.
    """
    if not available():
        return []
    try:
        out = _run_ps(
            "Add-Type -AssemblyName System.Speech\n"
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            "foreach ($iv in $s.GetInstalledVoices()) {\n"
            "  $v = $iv.VoiceInfo\n"
            # `|` and not a tab: a tab has to be written as a backtick escape
            # inside a PowerShell double-quoted string, and a `\t` in a Python
            # source string that reaches a PowerShell SINGLE-quoted string
            # arrives as a literal backslash-t. `|` cannot appear in a SAPI
            # voice name, culture or gender, so it needs no escaping at all.
            "  Write-Output ('VOICE|' + $v.Name + '|' + $v.Culture + '|' +\n"
            "                $v.Gender + '|' + $v.Age + '|' + $iv.Enabled)\n"
            "}\n"
            "$s.Dispose()\n")
    except TTSError:
        return []
    voices = []
    for line in out.splitlines():
        if not line.startswith("VOICE|"):
            continue
        parts = line.rstrip("\r\n").split("|")[1:]
        parts += [""] * (5 - len(parts))
        voices.append(Voice(name=parts[0], culture=parts[1], gender=parts[2],
                            age=parts[3], enabled=parts[4].strip().lower() != "false"))
    return voices


def preset(key) -> VoicePreset:
    """Look a preset up by key, by label, or pass one straight through."""
    if isinstance(key, (VoicePreset, SynthOptions)):
        return key
    if isinstance(key, str):
        if key in VOICE_PRESETS:
            return VOICE_PRESETS[key]
        for p in VOICE_PRESETS.values():
            if key in (p.label, p.voice):
                return p
    raise TTSError(f"unknown voice preset {key!r}; have "
                   f"{', '.join(PRESET_ORDER)}")


def _resolve_voice(name: str) -> str:
    """The preset's voice if it is installed, else the closest thing there is.

    A preset names `Microsoft Zira Desktop` because that is what this machine
    has and what the calibration was done on.  On a machine without it the
    module still has to produce something, so it falls back to the first en-US
    voice of the same gender the preset implies, then to any en-US voice, then
    to whatever is first.  The F0 numbers in the preset no longer apply after a
    fallback and `synth()` says so in `info["voice_substituted"]`.
    """
    voices = list_voices()
    if not voices:
        raise TTSUnavailable(why_unavailable() or "no SAPI5 voice available")
    names = [v.name for v in voices]
    if name in names:
        return name
    want_female = "zira" in name.lower()
    for v in voices:
        if v.culture.lower().startswith("en-us") and \
                (v.gender.lower() == ("female" if want_female else "male")):
            return v.name
    for v in voices:
        if v.culture.lower().startswith("en"):
            return v.name
    return names[0]


# --------------------------------------------------------------------- synthesis

def _ps_script(text_path: str, wav_path: str, voice: str, rate: int,
               pitch_pct: int) -> str:
    """The PowerShell that renders one clip.

    The spoken text is READ FROM A FILE, never interpolated into the script.
    That is the whole reason the text file exists: a prompt containing a quote,
    a `$`, or a backtick would otherwise be PowerShell source.  It is
    XML-escaped on the Python side before it is written, so it is inert inside
    the SSML too.
    """
    sign = "+" if pitch_pct >= 0 else ""
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "Add-Type -AssemblyName System.Speech\n"
        "$text = [System.IO.File]::ReadAllText("
        + _ps_str(text_path) + ", [System.Text.Encoding]::UTF8)\n"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
        "$s.SelectVoice(" + _ps_str(voice) + ")\n"
        "$s.Rate = " + str(int(rate)) + "\n"
        "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo("
        + str(SAMPLE_RATE) + ", "
        "[System.Speech.AudioFormat.AudioBitsPerSample]::Eight, "
        "[System.Speech.AudioFormat.AudioChannel]::Mono)\n"
        "$s.SetOutputToWaveFile(" + _ps_str(wav_path) + ", $fmt)\n"
        "$ssml = '<speak version=\"1.0\" "
        "xmlns=\"http://www.w3.org/2001/10/synthesis\" xml:lang=\"en-US\">"
        "<prosody pitch=\"" + sign + str(int(pitch_pct)) + "%\">' + $text + "
        "'</prosody></speak>'\n"
        "$s.SpeakSsml($ssml)\n"
        "$s.SetOutputToNull()\n"
        "$s.Dispose()\n"
        "Write-Output 'OK'\n"
    )


def _ps_str(s: str) -> str:
    """A PowerShell single-quoted literal. Only `'` is special inside one."""
    return "'" + str(s).replace("'", "''") + "'"


def _read_panel_wav(path: str) -> bytes:
    """Read the WAV SAPI just wrote and return its samples as panel bytes.

    Asserts the format rather than adapting to it: this module ASKED for 8000 Hz
    unsigned 8-bit mono and the point of asking was to avoid a resampler.  If
    Windows ever hands back something else, that is a fact worth an exception,
    not something to paper over with a silent conversion.
    """
    with wave.open(path, "rb") as w:
        rate, chans, width, n = (w.getframerate(), w.getnchannels(),
                                 w.getsampwidth(), w.getnframes())
        raw = w.readframes(n)
    if (rate, chans, width) != (SAMPLE_RATE, CHANNELS, 1):
        raise TTSError(
            f"the speech engine returned {rate} Hz / {chans} ch / {width * 8}-bit, "
            f"not the {SAMPLE_RATE} Hz / {CHANNELS} ch / 8-bit it was asked for; "
            f"refusing to resample silently")
    if not raw:
        raise TTSError("the speech engine produced no samples for that text")
    return raw


def _blocks(samples: list, block: int) -> list:
    """Per-block RMS in full-scale units, over signed 16-bit samples."""
    out = []
    for i in range(0, len(samples), block):
        seg = samples[i:i + block]
        if not seg:
            break
        out.append(math.sqrt(sum(v * v for v in seg) / len(seg)) / 32768.0)
    return out


def _trim_and_gain(s16: list) -> tuple[list, dict]:
    """Drop the leading/trailing silence, then gain-match to the stock level.

    SAPI pads every render with silence whose length depends on the voice and
    the rate, and it is not the panel's silence: a class-0x1 record's own lead-in
    is part of how the phrase engine spaces prompts.  Trimming here means the
    record holds speech and nothing else, and it is also what makes the active
    RMS comparable with the stock corpus (see the module docstring).
    """
    block = max(1, int(SAMPLE_RATE * BLOCK_MS / 1000.0))
    env = _blocks(s16, block)
    loud = [i for i, v in enumerate(env) if v >= ACTIVE_FLOOR]
    info = {"trimmed_lead_ms": 0.0, "trimmed_tail_ms": 0.0}
    if not loud:
        raise TTSError("that text rendered to silence - nothing above the "
                       f"{ACTIVE_FLOOR:.2f} FS speech floor")
    pad = max(1, int(round(KEEP_PAD_MS / BLOCK_MS)))
    lo = max(0, loud[0] - pad)
    hi = min(len(env), loud[-1] + 1 + pad)
    info["trimmed_lead_ms"] = lo * BLOCK_MS
    info["trimmed_tail_ms"] = (len(env) - hi) * BLOCK_MS
    s16 = s16[lo * block:hi * block]

    env = _blocks(s16, block)
    active = [v for v in env if v >= ACTIVE_FLOOR]
    rms_in = math.sqrt(sum(v * v for v in active) / len(active)) if active else 0.0
    peak_in = max((abs(v) for v in s16), default=0) / 32768.0
    gain = TARGET_ACTIVE_RMS / rms_in if rms_in > 0 else 1.0
    limited = False
    if peak_in * gain > PEAK_CEILING:
        gain = PEAK_CEILING / peak_in if peak_in > 0 else 1.0
        limited = True
    s16 = [int(round(v * gain)) for v in s16]
    s16 = [-32768 if v < -32768 else 32767 if v > 32767 else v for v in s16]
    info.update({"active_rms_in": rms_in, "peak_in": peak_in, "gain": gain,
                 "peak_limited": limited,
                 "target_active_rms": TARGET_ACTIVE_RMS})
    return s16, info


def synth(text: str, spec="panel_match") -> tuple[bytes, dict]:
    """Synthesize `text` and return (panel PCM bytes, info).

    The bytes are exactly what a class-0x1 record's payload holds: unsigned
    8-bit, bias 128, 8000 Hz, mono, one byte per sample.  Hand them straight to
    `fwres.rebuild.ReplacePayload` or wrap them with `synth_wav`.
    """
    text = (text or "").strip()
    if not text:
        raise TTSError("nothing to say: the text is empty")
    p = preset(spec)
    if not available():
        raise TTSUnavailable(why_unavailable())

    voice = _resolve_voice(p.voice)
    rate = max(RATE_MIN, min(RATE_MAX, int(p.rate)))
    pitch = max(PITCH_MIN, min(PITCH_MAX, int(p.pitch_pct)))

    tmp = tempfile.mkdtemp(prefix="fwres_tts_")
    txt_path = os.path.join(tmp, "text.txt")
    wav_path = os.path.join(tmp, "out.wav")
    try:
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write(_xml_escape(text))
        _run_ps(_ps_script(txt_path, wav_path, voice, rate, pitch))
        if not os.path.exists(wav_path):
            raise TTSError("the speech engine wrote no file; the voice may be "
                           "installed but not usable")
        raw = _read_panel_wav(wav_path)
    finally:
        for f in (txt_path, wav_path):
            try:
                os.unlink(f)
            except OSError:
                pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass

    if len(raw) > int(MAX_SECONDS * SAMPLE_RATE):
        raise TTSError(f"that text is {len(raw) / SAMPLE_RATE:.1f} s long; the "
                       f"limit here is {MAX_SECONDS:.0f} s (the longest stock "
                       f"clip is 3.2 s)")

    s16 = list(struct.unpack("<%dh" % (len(raw)),
                             _enc.panel_pcm_to_s16(raw)))
    s16, ginfo = _trim_and_gain(s16)

    # normalize=False keeps this a pure per-sample table lookup: the input is
    # already 8000 Hz mono, so the encode is exactly the inverse of
    # fwres.audio.decode and no resampler or second gain stage runs.
    pcm = _enc.to_panel_pcm(struct.pack("<%dh" % len(s16), *s16),
                            SAMPLE_RATE, CHANNELS, normalize=False)

    info = {
        "text": text,
        "preset": getattr(p, "key", "custom"),
        "preset_label": getattr(p, "label", "custom"),
        "voice_requested": p.voice,
        "voice_used": voice,
        "voice_substituted": voice != p.voice,
        "rate": rate,
        "pitch_pct": pitch,
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "bits": 8,
        "encoding": "unsigned linear, bias 128",
        "frames": len(pcm),
        "duration": len(pcm) / float(SAMPLE_RATE),
        "record_size": _enc.record_size_for(len(pcm)),
        "expected_f0": getattr(p, "measured_f0", 0.0),
        "stock_f0": STOCK_F0,
        "resampled": False,
    }
    info.update(ginfo)
    return pcm, info


def synth_wav(text: str, spec="panel_match", path: str = "",
              *, panel_format: bool = True) -> dict:
    """Synthesize `text` to a WAV file. Returns the `synth` info plus the path.

    `panel_format=True` (the default) writes 8000 Hz / mono / UNSIGNED 8-BIT --
    the panel's own format, so the file can be fed straight back through
    `fwres.encode_audio.encode_file()` unchanged and the Audio tab's Replace...
    path will accept it without touching a sample.

    `panel_format=False` writes the same take as 16-bit PCM at 8000 Hz.  Nothing
    is upsampled and no detail is invented; it simply skips the 8-bit
    quantisation, which is the format to hand to an audio editor or to listen
    to when judging whether the voice is right.
    """
    if not path:
        raise TTSError("synth_wav needs an output path")
    pcm, info = synth(text, spec)
    if panel_format:
        # audio.to_wav is the project's only RIFF writer and it re-biases an
        # 8-bit clip on the way out, so hand it the signed form of the same
        # bytes and it writes them back unchanged.
        signed = bytes((b - 128) & 0xFF for b in pcm)
        wav = _audio.to_wav(DecodedAudio(SAMPLE_RATE, CHANNELS, 1, signed))
        info["wav_bits"] = 8
    else:
        wav = _audio.to_wav(DecodedAudio(SAMPLE_RATE, CHANNELS, 2,
                                         _enc.panel_pcm_to_s16(pcm)))
        info["wav_bits"] = 16
    with open(path, "wb") as fh:
        fh.write(wav)
    info["path"] = path
    info["panel_format"] = bool(panel_format)
    info["wav_bytes"] = len(wav)
    return info


def synth_panel_payload(text: str, spec="panel_match") -> bytes:
    """Just the class-0x1 payload bytes. `synth` without the report."""
    return synth(text, spec)[0]


def as_decoded(pcm: bytes) -> DecodedAudio:
    """Panel bytes -> DecodedAudio, so audio.measure()/pitch() can be run on it.

    The one seam the offline test needs: it lets the synthesized clip be pushed
    through exactly the analysers that produced the stock targets.
    """
    return DecodedAudio(SAMPLE_RATE, CHANNELS, 2, _enc.panel_pcm_to_s16(pcm),
                        {"codec": "PCM (uncompressed)", "source_bits": 8,
                         "synthesized": True})


def _main() -> int:
    """`python -m fwres.tts [text]` - report the engine and render the presets."""
    ok = available()
    print("engine        : Windows SAPI5 via System.Speech (PowerShell)")
    print(f"available     : {ok}" + ("" if ok else f"  ({why_unavailable()})"))
    print(f"stock target  : F0 {STOCK_F0:.1f} Hz, active RMS "
          f"{TARGET_ACTIVE_RMS:.3f} FS, {STOCK_RATE_SYL_PER_S:.2f} syl/voiced-s")
    if not ok:
        return 1
    print("voices        :")
    for v in list_voices():
        print(f"  {v}")
    print("presets       :")
    for key in PRESET_ORDER:
        print(f"  {VOICE_PRESETS[key].describe()}")
    text = " ".join(sys.argv[1:]).strip()
    if not text:
        return 0
    for key in PRESET_ORDER:
        pcm, info = synth(text, key)
        a = as_decoded(pcm)
        m = _audio.measure(a)
        p = _audio.pitch(a)
        print(f"  {key:<12} {info['duration']:.2f} s  F0 {p['f0']:6.1f} Hz  "
              f"rms {m['rms']:.4f}  peak {m['peak']:.3f}  gain {info['gain']:.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
