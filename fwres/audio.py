"""fwres.audio - decoder for the GC2/GC2e recorded-speech resources (class 0x1xxx).

================================================================================
THE FORMAT (settled from the data AND from the code that plays it)
================================================================================
Class 0x1 records are **raw uncompressed 8-bit unsigned linear PCM at 8000 Hz,
mono**, stored from record offset +0x40 to the end of the record.  There is no
codec, no per-block state, no ADPCM, no companding.  Silence is 0x80.

    payload      = record[0x40:]            (== Resource.payload)
    frame_count  = len(payload)             (1 byte per sample)
    sample[i]    = payload[i] - 128         (signed, -128..+127)
    duration     = frame_count / 8000

--------------------------------------------------------------------------------
Evidence 0 - the `pause_*` records state their own duration in their name
--------------------------------------------------------------------------------
Four records are pure silence whose names give the intended length in ms.  In
ALL THREE images they are byte-for-byte:

    pause_250   id 0x111E  record size 0x0810  payload 2000 bytes, every one 0x80
    pause_500   id 0x111F  record size 0x0FE0  payload 4000 bytes, every one 0x80
    pause_750   id 0x1120  record size 0x17B0  payload 6000 bytes, every one 0x80
    pause_1000  id 0x111D  record size 0x1F80  payload 8000 bytes, every one 0x80

2000 bytes == 250 ms exactly, i.e. 8.0000 bytes per millisecond.  This single
fact pins down four things at once and leaves no room for a guess:

  * sample rate is 8000 Hz, exactly (not 6 kHz, not 11.025 kHz);
  * there is exactly ONE BYTE PER SAMPLE -- at 4-bit ADPCM those 2000 bytes
    would be 4000 samples = 500 ms and the names would all be wrong by 2x;
  * the payload really does start at +0x40 (2000 = 0x810 - 0x40, on the nose);
  * 0x80 is the silence / rest value, so the samples are unsigned with bias 128.

--------------------------------------------------------------------------------
Evidence 1 - the container says "not compressed", and the boundary is +0x40
--------------------------------------------------------------------------------
The 0x40-byte record header carries an uncompressed-size field at +0x3C.  In
GC2 1.19.4 that field is non-zero for all 320 bitmaps and all 5 class-3 fonts,
and those payloads begin with the zlib header `78 9c`:

    SYS_BTN_Bitmap  +0x3C = 0x00000174   +0x40 = 78 9c 3d 90 bf 4b ...  (inflates
                                          to exactly 372 = 0x174 bytes)
    helvetica_14_bo +0x3C = 0x00006E00   +0x40 = 78 9c ed 5d 7b ac ...  (inflates
                                          to exactly 28160 = 0x6E00 bytes)

For all 328 class-0x1 records in all three images the field is 0x00000000 and
bytes +0x20..+0x40 are entirely zero, i.e. "payload stored raw".  Example, the
whole header of `abort` @0x7B7200 (size 0x0D38):

    0000  55 cc 77 33 38 0d 00 00 78 9d 01 00 01 00 02 10  |U.w38...x.......|
    0010  61 62 6f 72 74 00 00 00 00 00 00 00 00 00 00 00  |abort...........|
    0020  00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00  |................|
    0030  00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00  |................|
    0040  80 80 80 80 80 80 80 80 80 80 80 80 80 80 80 80  |................|   <- PCM
    ...
    0d28  7f 7f 7f 7f 7f 7f 7f 7f 80 80 80 80 80 80 80 80  |................|

Competing payload boundaries, counted over all 328 records of GC2 1.19.4 (the
self-test prints this table): the number of records whose first eight sample
bytes are all 0x80 is 0 at +0x20, 0 at +0x30, 0 at +0x3C, and 215 at +0x40.
Only +0x40 works, because +0x3C..+0x40 is the (zero) uncompressed_size and
would otherwise appear as four full-scale-negative samples - a click at the head
of every clip.

--------------------------------------------------------------------------------
Evidence 2 - the SOUNDER task's sine tables name their own frequencies
--------------------------------------------------------------------------------
SOUNDER is record 11: GC2 1.19.4 / 1.19.3.1 flash 0x2EB000..0x2F53A7, GC2e 1.24
flash 0x24F000..0x259793.  It is XIP (flash_start == load address; one .data
descriptor 0x2F5318 -> 0x015E3000).  Addresses below are GC2 1.19.4.

Its rodata at 0x2F500C is a table of 12-byte NAMES for the built-in generators:

    0x2F500C "RelayOnTone"   0x2F5018 "Sin 0062"   0x2F5024 "Sin 0125"
    0x2F5030 "Sin 0250"      0x2F503C "Sin 0500"   0x2F5048 "Sin 1000"
    0x2F5054 "Sin 2000"      0x2F5060 "KeyAckData" 0x2F506C "RingBackData"

and the waveform data follows immediately.  Every table is 8-bit unsigned centred
on 0x80 - the same encoding as the speech records - and the six sine tables each
hold exactly ONE CYCLE of the frequency their name states:

  addr       n   first bytes                     named f   n * f
  0x2F521C  128  80 84 89 8d 91 96 ... 73 77 7c    62.5    8000
  0x2F529C   64  80 89 91 9a a2 aa ... 5e 66 6f   125.0    8000
  0x2F52DC   32  80 91 a2 b2 bf ca ... 4e 5e 6f   250.0    8000
  0x2F52FC   16  80 a2 bf d3 da d3 bf a2 80 5e
                 41 2d 26 2d 41 5e                500.0    8000
  0x2F530C    8  80 bf da bf 80 41 26 41         1000.0    8000
  0x2F5314    4  80 da 80 26                     2000.0    8000

All six agree, so the playback rate is **fs = 8000 Hz exactly**.

Each table is least-squares fitted against a single sine cycle (the self-test
does this every run): amplitude comes out 89.5-90.0 counts (= 0x5A) in all six,
with RMS error 0.00-0.33 counts for five of them.  The 128-entry table has RMS
error 0.79 because of a single bad byte at index 60 - GC2/GC2 1.19.3.1
0x2F5258, GC2e 0x259644 - which stores 0x9A where the sine wants 0x92.  The
surrounding run is monotonically descending `9e 9a 96 [9a] 8d 89 84`, so the
byte is out of order as well as off by 8 counts: it is a transcription typo in
the ROM table, identical in all three images.  Flagged here so nobody later
mistakes it for a decoder bug.

Also in the block: RelayOnTone data at 0x2F507C (112 samples = 7 repeats of a
16-sample period, i.e. 500 Hz), KeyAckData at 0x2F50EC (202 samples, ~25 ms),
then two bytes of padding, then RingBackData at 0x2F51B8 (100 samples = 10
repeats of a 10-sample period, i.e. 800 Hz), running up to the sine block.

There is no IMA step table (7,8,9,10,11,12,13,14,...) and no index table
(-1,-1,-1,-1,2,4,6,8) anywhere in the SOUNDER task, in any of the three images -
the self-test searches u8/u16/s8/s32 encodings of both every run and reports zero
hits.  Nothing in SOUNDER performs a nibble unpack.

--------------------------------------------------------------------------------
Evidence 3 - the DTMF records are a frequency ruler and they read 8000 Hz
--------------------------------------------------------------------------------
Twelve records `dtmf_0` .. `dtmf_9`, `dtmf_star`, `dtmf_pound` are 872 bytes each
= 808 samples.  DTMF digits are defined by exact row/column tone pairs, so a DFT
of the payload gives the sample rate directly: fs = f_true * N / peak_bin.
Decoding at 1 byte/sample and taking the two strongest bins of each:

    record        bins (N=808)   implied fs from row / column tone
    dtmf_1        70, 122        697*808/70  = 8045   1209*808/122 = 8007
    dtmf_5        78, 135        770*808/78  = 7976   1336*808/135 = 7996
    dtmf_9        86, 149        852*808/86  = 8005   1477*808/149 = 8010
    dtmf_pound    95, 149        941*808/95  = 8004   1477*808/149 = 8010
    ... all 12 records recover their correct standard pair

Bin spacing at N=808 is fs/N ~ 9.9 Hz, so every one of the 24 measurements is
within one bin of 8000 Hz.  A wrong bit depth (e.g. 4-bit ADPCM) would double or
quadruple the implied rate and would not produce two clean tones at all.

--------------------------------------------------------------------------------
Evidence 4 - THE PLAYBACK PATH IN SOUNDER, INSTRUCTION BY INSTRUCTION
--------------------------------------------------------------------------------
This is the decisive one: the code that pushes samples at the DAC was located,
and it reads the format exactly as described above.  Addresses GC2 1.19.4; the
self-test re-locates the same code in every image without hardcoding them.

`sounder_play_phrase` @0x2EFB28.. walks a phrase struct.  At 0x2EFC20:

    2EFC20  add  r8, r4, #0x104      ; r8 = &phrase->word_index
    2EFC24  ldrh r1, [r8]            ; i = phrase->word_index
    2EFC28  lsl  r1, r1, #1
    2EFC2C  add  r2, r4, #4          ; phrase->words[] (u16 word ids)
    2EFC30  add  r1, r1, r2
    2EFC34  ldrh r1, [r1]            ; word_id
    2EFC38  lsl  r2, r1, #2
    2EFC3C  sub  r1, r2, r1
    2EFC40  lsl  r1, r1, #2          ; word_id * 12
    2EFC44  ldr  r2, [pc, #-0x170]   ; = 0x0101C69C  vocabulary table (RAM)
    2EFC48  add  r2, r1, r2          ; &voc[word_id]   (12-byte entries)
    2EFC4C  ldr  r1, [r4, #0x110]    ; byte offset reached inside the clip
    2EFC50  ldr  r2, [r2]            ; voc[word_id].samples  (pointer)
    2EFC54  add  r1, r1, r2
    2EFC58  ldrb r4, [r1]            ; <-- ONE BYTE = ONE SAMPLE
    2EFC5C  b    0x2EFC64
    2EFC60  mov  r4, #0x80           ; <-- NOTHING TO PLAY => 0x80 (silence)
    ...
    2EFCF0  mov  r1, r4              ; sample byte, 0..255
    2EFCF4  lsl  r1, r1, #1          ; * 2  -> index a u16 table
    2EFCF8  ldr  r2, [pc, #0xbb4]    ; = 0x01005840  volume LUT (RAM, 256 x u16)
    2EFCFC  add  r1, r1, r2
    2EFD00  ldrh r1, [r1]            ; duty = lut[sample]
    2EFD04  ldr  r8, [pc, #0xbac]    ; = 0xFFF8701C  PWM channel-1 duty register
    2EFD08  str  r1, [r8]

Three things fall straight out of that:

  * `ldrb` - one byte per sample, no nibble unpacking, no state;
  * the "nothing to play" default is literally `mov r4, #0x80`, so 0x80 is the
    idle/silence code by the panel's own definition;
  * the sample byte indexes a 256-entry table, i.e. it is an UNSIGNED 0..255
    quantity, not a signed one.

A second, identical push sits at 0x2EFE74 driving 0xFFF87010 (PWM channel 0).
The self-test finds both copies in all three images by pattern, not by address.

--------------------------------------------------------------------------------
Evidence 5 - the sample clock and the PWM DAC (resolves the old unknowns)
--------------------------------------------------------------------------------
`sounder_init` prints its compile-time constants.  The debug strings are at
0x2F45F4 "PWM_PERIOD             %d" and 0x2F4610 "SAMPLING_PERIOD        %d",
and the printf calls are at 0x2F045C..0x2F0498:

    2F045C  ldr r2, [pc, #0x4b4]   ; [0x2F0918] = 0x00000133 = 307    PWM_PERIOD
    2F0460  ldr r1, [pc, #0x4b4]   ; "PWM_PERIOD             %d"
    2F0464  ldr r0, [pc, #0x4b4]   ; "sounder_init"
    2F0468  bl  0x10300
    2F046C  ldr r2, [pc, #0x4b0]   ; [0x2F0924] = 0x00001333 = 4915   SAMPLING_PERIOD
    2F0470  ldr r1, [pc, #0x4b0]   ; "SAMPLING_PERIOD        %d"
    ...
    2F0484  mov r2, #0x5c          ;                       = 92      PWM_PERIOD_LPM
    2F048C  ldr r2, [pc, #0x49c]   ; [0x2F0930] = 0x000005C3 = 1475   SAMPLING_PERIOD_LPM

The same four values are recovered from all three images by the self-test, which
walks string -> literal-pool slot -> the `ldr` that loads it -> the preceding
`ldr`/`mov` that supplies the value, so no address is hardcoded.

Those numbers are then written to the PWM block by CORE at 0x41F60..0x41FF8
(0xFFF87000 is the peripheral base; the selection between the normal and the LPM
set comes from bits [3:1] of 0xFFF0000C read at 0x41F08):

    normal set                      LPM set
    0xFFF8700C <- 307  ch0 period   0xFFF8700C <- 92
    0xFFF87018 <- 307  ch1 period   0xFFF87018 <- 92
    0xFFF87024 <- 4915 ch2 period   0xFFF87024 <- 1475

and the two audio pushes above write the ch0 / ch1 DUTY registers 0xFFF87010 and
0xFFF8701C.  So channels 0 and 1 are the audio PWM outputs and channel 2 is the
sample-rate tick.  SAMPLING_PERIOD / PWM_PERIOD = 4915 / 307 = **16.01**, and
1475 / 92 = 16.03: the DAC is a 16x-oversampled PWM, one new sample every 16
carrier cycles, in both clock configurations.  That is the structural reason the
samples are unsigned - 0x80 is 50% duty, i.e. the resting output of the filter.

`unk_pwm_input_clock`: the absolute PWM input clock is NOT read off the code, so
this evidence gives the OVERSAMPLING RATIO and the encoding, not an independent
measurement of fs.  For fs to be 8000 Hz the clock must be 8000*4915 = 39.32 MHz
(39.3216 MHz = 1200 x 32.768 kHz fits, and then the LPM clock would be
39.3216/3.3333 = 11.796 MHz giving 7998 Hz - both self-consistent), but that is
inference, not proof, and fs is already nailed down three other ways.

--------------------------------------------------------------------------------
Evidence 6 - playback gain is a LINEAR volume LUT, so the decode needs no curve
--------------------------------------------------------------------------------
The 256-entry u16 table at RAM 0x01005840 that the push above indexes is rebuilt
by CORE at 0x43A6C ("setting master_volume to %d" @0x2F45C0,
"sounder_update_volumes" @0x2F45DC).  Decompiled:

    P    = PWM_PERIOD (307 normal, 92 LPM)          ; chosen at 0x43A7C/0x43A84
    vol  = byte at 0x007F1014 + 0x269               ; the stored volume setting
    half = (P - 1) // 2                             ; 153
    d    = min(half, (|i - 128| * (P - 1) * vol + 12750) // 25500)
    lut[i] = half - d   if i < 128 else min(P - 1, half + d)

12750 is exactly half of 25500, i.e. the round-to-nearest constant, and 25500 =
255 * 100 - so `vol` is a percentage.  At vol = 100 and |i-128| = 128 the term is
128*306*100/25500 = 153.6, which clamps to 153 = half: a full-scale sample uses
the entire PWM swing.  The mapping is **strictly linear in the sample value** -
there is no mu-law, A-law or any other companding anywhere in the chain, and the
only thing volume does is scale it.  So the samples this module returns are the
correct, unattenuated linear PCM; the panel applies `vol/100` on top at play time
and nothing else.

--------------------------------------------------------------------------------
Evidence 7 - how a word id becomes a pointer (the vocabulary table)
--------------------------------------------------------------------------------
`voc[]` at RAM 0x0101C69C is an array of 12-byte entries indexed by word id;
+0x00 is the sample pointer, +0x04 is a length that CORE tests for "is this word
present" (0x440D4, 0x44118, 0x44194, 0x441D8), +0x08 is `unk_voc_08`.  Word ids
are bounds-checked against 0x200 at 0x44144, with special ranges at 0x1EA (490)
and 0x1F3 (499).  The pointer at +0x00 already points AT THE SAMPLES, which is
why there is no `add rX, rY, #0x40` anywhere in SOUNDER: something else (the
CORE resource accessor that fills this table) adds the 0x40 header size.  The
phrase composition itself - which word ids spell "system in alarm, front door" -
lives in the class-4 `Phrase_Table` / `Vocabulary_Tabl` records and is out of
scope for this module.

================================================================================
IT IS REALLY SPEECH - MEASURED AND LOOKED AT, NOT ASSUMED
================================================================================
Corpus statistics over all 328 decoded class-0x1 records of GC2 1.19.4:

  * byte histogram over all 1,824,762 payload bytes: mean 127.98 (0x80 = 128),
    sd 21.3, mode 0x80, and only 0.29% of bytes within 8 counts of either rail -
    a properly levelled recording, not a mis-scaled one;
  * mean zero-crossing rate 0.129 (white noise, and any wrong codec, sits at
    ~0.50; the self-test decodes a white-noise control through the identical
    code path and it measures 0.516);
  * mean |sample[i+1] - sample[i]| = 3.7 counts read as u8-biased-128, versus
    29.0 read as signed 8-bit and 85.3 for uniform noise: the adopted reading is
    the smooth one by a factor of eight;
  * the whole-corpus mean sample value is -0.021 of +/-128 read as u8; read as
    signed 8-bit it is -28.5, and as signed 16-bit LE it is -7164 of +/-32768.
    Only the adopted reading has no DC offset;
  * mu-law / A-law are excluded outright: their silence codes are 0xFF / 0x7F /
    0xD5 and the four `pause_*` records are 100% 0x80;
  * 320 of 328 clips reach a normalised autocorrelation >= 0.70 at a lag in the
    human pitch range; the noise control reaches 0.194;
  * median F0 = 181.8 Hz with an inter-quartile range of only 173.9-186.0 Hz
    across 300 clips.  One narrow, consistent pitch across the whole vocabulary
    is exactly what a single voice actress recorded in one session looks like;
    a decoding error could not manufacture it;
  * the 8 clips below the 0.70 threshold are the 4 silent `pause_*` records
    (rms 0.000, correctly non-periodic) plus `buzzer_warning`, `alarm_obnoxious`,
    `trouble` and `perimeter` -- the first two are deliberately harsh warning
    tones, the last two are speech that the crude median estimator just misses.

Per-word envelopes have the shape speech has, e.g. `abort` in 20 ms RMS frames:

    |.%%%-.:@@@@@@@@%%#+: |
      a-  b-  o r t      -- onset, a brief dip at the stop consonant /b/, the
                            sustained voiced "or", then a clean decay to silence.

Every one of the 984 WAVs written by the self-test is re-opened with the stdlib
`wave` module and confirmed to be 8000 Hz / mono / 16-bit with the expected frame
count, and its frames compare byte-identical to `decode(res).pcm`, so the export
path adds nothing and loses nothing.

And a 256-point spectrogram of the decoded PCM was rendered to PNG and looked at
(analysis/spec.py -> analysis/audio/spec_*.png).  `fire_detector` shows four
voiced blocks separated by silences, each an evenly spaced stack of harmonics on
an ~180 Hz fundamental, with formant bands that MOVE across the syllable and a
falling pitch contour on the final "-tor"; `emergency` shows the same plus a
broadband high-frequency band with no low harmonics at the end - the /s/ of
"-cy".  Harmonic stacks with smooth pitch contours and separate sibilant noise
bands are not something a wrong codec can manufacture.

================================================================================
NOTES FOR THE GUI
================================================================================
* Playback: `winsound.PlaySound(to_wav(decode(res)), SND_MEMORY | SND_ASYNC)`
  works directly on the bytes, no temp file.  `fwres.deps.Player` already wraps
  this and falls back to sounddevice when installed.
* `decode` is cheap (a 256-entry table lookup); the whole 328-record vocabulary
  decodes in well under a second.  `measure` and especially `pitch` are NOT
  cheap - `pitch` is O(frames * lags * window) in pure Python.  Draw waveforms
  from `measure(...)["envelope"]`, or from `fwres.deps.envelope`, and only call
  `pitch` on demand.  `pitch` caps itself at `max_frames` analysis frames so its
  cost is bounded no matter how long the clip is.
* Key the list by resource_id, NOT by name: 0x110B and 0x110C are two DIFFERENT
  recordings (18716 and 18250 bytes) that are both literally named
  "chime_ding_don" - it is a real collision in the firmware, not name truncation.
* The audio is identical across builds: every distinct name is byte-for-byte the
  same payload in GC2 1.19.4, GC2e 1.24 and GC2 1.19.3.1 (the self-test checks
  this record by record).  A decoded-clip cache can be shared across images.
* Not everything in class 0x1 is a spoken word.  The families are: spoken
  vocabulary (~300), `dtmf_*` (12 tone pairs, 101 ms each), `chime_*`,
  `beep_*`, `siren`/`co_siren`/`buzzer_warning`/`alarm_obnoxious` (harsh alert
  tones - deliberately aperiodic, correctly reported as non-speech), and the four
  `pause_*` silences.  `describe()` labels each one; it is a WAVEFORM verdict
  (silence / steady tone / voiced / noise-like), not a semantic one - a musical
  chime is genuinely voiced and is reported as such.
* `system_armed_s`, `system_in_alarm` and `system_in_bell` run 1.5-1.9 s; they
  are whole phrases, not single words, so the duration is expected.
* `sniff` separates cleanly and by a wide margin: the lowest class-0x1 score in
  any of the three images is 0.939 (`co_siren`) and every one of the 357/362
  non-class-0x1 records scores exactly 0.000.  The separation comes from the
  resource_id nibble, which is the panel's own rule; the waveform-shape score
  deliberately does NOT decide it, because it cannot (`String_Table` scores 0.38
  on shape and so does the genuinely-audio `co_siren`).
* Malformed input never escapes as anything but `DecodeError` (a `ValueError`).
  `decode` tolerates a truncated record, a payload that still carries its 0x40
  header, a `bytearray`/`memoryview` payload, a header that is not a dict, a
  lying `size` field, and a payload that really is a zlib stream (it inflates it
  and decodes the result); it refuses an empty one, one under 8 bytes, one whose
  sample count exceeds `MAX_FRAMES`, and one flagged compressed that is not
  actually a zlib stream.  `sniff`, `measure`, `pitch`, `describe` and `to_wav`
  are exercised on the same 25 malformed cases every run.

================================================================================
"""

from __future__ import annotations

import math
import os
import struct
import sys
import zlib

if __name__ == "__main__" and __package__ is None:      # allow `python fwres/audio.py`
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "fwres"

from .types import (
    HEADER_SIZE,
    MAGIC,
    DecodeError,
    DecodedAudio,
    Resource,
)

__all__ = [
    "SAMPLE_RATE", "CHANNELS", "SOURCE_BITS", "DC_BIAS", "MAX_FRAMES",
    "PWM_PERIOD", "SAMPLING_PERIOD", "PWM_PERIOD_LPM", "SAMPLING_PERIOD_LPM",
    "PWM_OVERSAMPLE",
    "sniff", "decode", "to_wav", "measure", "pitch", "describe",
    "SOUNDER_TONE_TABLES", "SOUNDER_TONE_ANCHOR", "SOUNDER_SPAN",
    "SOUNDER_SPAN_GC2E", "DTMF_PAIRS", "sounder_periods", "sounder_sample_push",
]

#: Derived from the SOUNDER wavetable lengths, confirmed by the DTMF spectra and
#: by the `pause_NNN` record lengths.
SAMPLE_RATE = 8000
CHANNELS = 1
#: Bits per sample as STORED in flash. The decoder widens to 16 on output.
SOURCE_BITS = 8
#: Stored samples are unsigned with this bias; 0x80 is digital silence, and the
#: SOUNDER "nothing to play" default is literally `mov r4, #0x80`.
DC_BIAS = 128
#: Refuse anything longer than this (2000 s). The largest real record is 25570
#: samples = 3.2 s; this only exists so a corrupt size cannot wedge the GUI.
MAX_FRAMES = 16_000_000

#: sounder_init's compile-time constants, recovered from all three images
#: (see Evidence 5). Units are PWM-block counter ticks.
PWM_PERIOD = 307
SAMPLING_PERIOD = 4915
PWM_PERIOD_LPM = 92
SAMPLING_PERIOD_LPM = 1475
#: SAMPLING_PERIOD / PWM_PERIOD -- the PWM DAC's oversampling ratio.
PWM_OVERSAMPLE = 16

#: (offset from the start of the 128-entry table, sample count, named frequency Hz).
#: The six tables are stored back to back, longest first.
SOUNDER_TONE_TABLES = (
    (0x00, 128, 62.5),
    (0x80, 64, 125.0),
    (0xC0, 32, 250.0),
    (0xE0, 16, 500.0),
    (0xF0, 8, 1000.0),
    (0xF8, 4, 2000.0),
)
#: The 1000 Hz + 2000 Hz tables concatenated. Unique in every image, so it anchors
#: the whole block without hardcoding an address (GC2e puts SOUNDER elsewhere).
SOUNDER_TONE_ANCHOR = bytes.fromhex("80bfdabf8041264180da8026")
#: Offset from the anchor back to the start of the 128-entry table.
SOUNDER_TONE_ANCHOR_BACK = 0xF0
#: Index of the one bad byte in the 128-entry 62.5 Hz table (stores 0x9A, the
#: sine wants 0x92). A ROM typo, present identically in all three images.
SOUNDER_TONE_BAD_INDEX = 60
#: SOUNDER task record 11: (flash_start, flash_end) per image build.
SOUNDER_SPAN = (0x2EB000, 0x2F53A7)            # GC2 1.19.4 and 1.19.3.1
SOUNDER_SPAN_GC2E = (0x24F000, 0x259793)       # GC2e 1.24

#: Standard DTMF (row, column) tones, used by the self-test as a frequency ruler.
DTMF_PAIRS = {
    "dtmf_1": (697, 1209), "dtmf_2": (697, 1336), "dtmf_3": (697, 1477),
    "dtmf_4": (770, 1209), "dtmf_5": (770, 1336), "dtmf_6": (770, 1477),
    "dtmf_7": (852, 1209), "dtmf_8": (852, 1336), "dtmf_9": (852, 1477),
    "dtmf_star": (941, 1209), "dtmf_0": (941, 1336), "dtmf_pound": (941, 1477),
}

# u8 (unsigned, bias 128) -> s16 little endian. Exact: (b-128) * 256.
_U8_TO_S16 = b"".join(struct.pack("<h", (b - DC_BIAS) * 256) for b in range(256))
_S16_TABLE = [_U8_TO_S16[i * 2:i * 2 + 2] for i in range(256)]


# --------------------------------------------------------------------- internals

def _as_bytes(obj) -> bytes:
    """Coerce a payload to `bytes`. Raises DecodeError on anything unusable."""
    if obj is None:
        raise DecodeError("payload is None")
    if isinstance(obj, bytes):
        return obj
    if isinstance(obj, (bytearray, memoryview)):
        return bytes(obj)
    try:
        return bytes(obj)
    except Exception as exc:                                   # noqa: BLE001
        raise DecodeError(f"payload is a {type(obj).__name__}, not bytes") from exc


def _header_of(res: Resource) -> dict:
    """`res.header` if it is a mapping, otherwise an empty dict. Never raises."""
    h = getattr(res, "header", None)
    return h if isinstance(h, dict) else {}


def _strip_header(data: bytes) -> tuple[bytes, bool]:
    """Drop a 0x40 record header if the caller handed us the whole record.

    `Resource.payload` is already past the header by contract, but the GUI, a
    unit test or an ad-hoc slice may not be, and silently decoding 64 bytes of
    header as samples would put a loud click at the front of every clip.
    """
    if len(data) >= HEADER_SIZE and len(data) >= 4:
        try:
            if struct.unpack_from("<I", data, 0)[0] == MAGIC:
                return data[HEADER_SIZE:], True
        except struct.error:
            pass
    return data, False


def _pcm_bytes(res: Resource) -> tuple[bytes, dict]:
    """The stored 8-bit unsigned samples for `res`, plus notes about how we got them.

    Handles, in order: a whole record instead of a payload; a payload that is
    really a zlib stream (the container's +0x3C says how long the inflated form
    should be).  Everything that goes wrong raises DecodeError.
    """
    notes: dict = {}
    data = _as_bytes(getattr(res, "payload", None))
    data, had_header = _strip_header(data)
    if had_header:
        notes["stripped_record_header"] = True

    hdr = _header_of(res)
    usize = hdr.get("uncompressed_size") or 0
    try:
        usize = int(usize)
    except (TypeError, ValueError):
        usize = 0

    # A class-0x1 record has never been seen compressed in any of the three
    # sample images, but the container clearly supports it, so handle it rather
    # than special-casing: if +0x3C is set AND the payload really is a zlib
    # stream, inflate and decode the result as PCM.
    if usize > 0 and data[:1] == b"\x78":
        try:
            out = zlib.decompress(data)
        except zlib.error as exc:
            raise DecodeError(
                f"header +0x3C says {usize} bytes but the zlib stream is "
                f"corrupt ({exc})"
            ) from exc
        if len(out) != usize:
            raise DecodeError(
                f"payload inflated to {len(out)} bytes but header +0x3C says "
                f"{usize}"
            )
        notes["compressed"] = True
        notes["zlib_inflated_from"] = len(data)
        data = out
    elif usize > 0:
        # Flagged compressed but no zlib header. Do not guess: refuse.
        raise DecodeError(
            f"header +0x3C says {usize} (compressed) but the payload starts "
            f"{data[:4].hex(' ') or '<empty>'}, not a zlib stream"
        )

    return data, notes


def _looks_like_u8_pcm(data: bytes) -> float:
    """0.0-1.0 that `data` is 8-bit unsigned PCM centred on 0x80. Never raises."""
    try:
        n = len(data)
        if n < 64:
            return 0.0
        step = max(1, n // 4096)
        sample = data[::step]
        m = len(sample)
        if m < 2:
            return 0.0
        mean = sum(sample) / m
        # 1. DC level must sit near 128.
        dc = max(0.0, 1.0 - abs(mean - DC_BIAS) / 32.0)
        # 2. The head or the tail should be silence (0x80) -- every clip is topped
        #    and tailed with it. Checked on the real data, not the subsample.
        edge = 0.0
        if data[:8] == b"\x80" * 8:
            edge += 0.5
        if data[-8:] == b"\x80" * 8:
            edge += 0.5
        # 3. Consecutive samples must be correlated; random bytes are not. Speech
        #    at 8 kHz moves slowly: mean |delta| is 3.7 over the whole corpus,
        #    against 85.3 for uniform noise.
        delta = sum(abs(sample[i + 1] - sample[i]) for i in range(m - 1)) / (m - 1)
        smooth = max(0.0, 1.0 - delta / 85.0)
        return max(0.0, min(1.0, 0.45 * dc + 0.25 * edge + 0.30 * smooth))
    except Exception:                                          # noqa: BLE001
        return 0.0


# ----------------------------------------------------------------------- contract

def sniff(res: Resource) -> float:
    """Confidence that this module can decode `res`. Cheap, never raises."""
    try:
        rid = getattr(res, "resource_id", -1)
        if not isinstance(rid, int):
            return 0.0
        hdr = _header_of(res)
        payload = getattr(res, "payload", None)
        if not payload:
            return 0.0
        if (rid >> 12) & 0xF != 0x1 or rid < 0x1000:
            # Not class 0x1. The resource_id nibble is the panel's own rule and
            # it is what actually separates audio from everything else -- the
            # waveform-shape score does NOT (String_Table scores 0.38 on it and
            # so does the genuinely-audio `co_siren`). So claim a non-class-0x1
            # record only when something else already called it audio, or when
            # it looks overwhelmingly like u8 PCM, and never above 0.60 so a
            # dedicated decoder always outranks us.
            if hdr.get("uncompressed_size"):
                return 0.0            # a zlib stream is never our raw PCM
            if getattr(res, "kind", None) == "audio":
                return 0.60
            data, _ = _strip_header(_as_bytes(payload))
            shape = _looks_like_u8_pcm(data)
            return round(0.45 * shape, 3) if shape >= 0.80 else 0.0
        data, _ = _strip_header(_as_bytes(payload))
        if len(data) < 8:
            return 0.0
        if hdr.get("uncompressed_size"):
            # Class 0x1 flagged compressed: we can still handle it (we inflate
            # then decode), but it has never been seen, so stay below a raw one.
            return 0.85 if data[:1] == b"\x78" else 0.20
        # Class 0x1 with a raw payload: this is ours. Shape check only refines.
        return 0.90 + 0.10 * _looks_like_u8_pcm(data)
    except Exception:                                          # noqa: BLE001
        return 0.0


def decode(res: Resource) -> DecodedAudio:
    """Decode a 0x1xxx speech/tone record to signed 16-bit little-endian PCM.

    Raises DecodeError (a ValueError) and nothing else on bad input.
    """
    try:
        data, notes = _pcm_bytes(res)
    except DecodeError:
        raise
    except Exception as exc:                                   # noqa: BLE001
        raise DecodeError(f"cannot read the payload: {exc}") from exc

    name = getattr(res, "name", "<unnamed>")
    if not data:
        raise DecodeError(f"{name}: empty payload (record size "
                          f"{getattr(res, 'size', '?')})")
    if len(data) < 8:
        raise DecodeError(f"{name}: only {len(data)} sample bytes, too short")
    if len(data) > MAX_FRAMES:
        raise DecodeError(
            f"{name}: {len(data)} sample bytes is {len(data)/SAMPLE_RATE:.0f} s, "
            f"beyond the {MAX_FRAMES/SAMPLE_RATE:.0f} s sanity limit "
            f"(MAX_FRAMES); the record header is probably corrupt"
        )

    # A record can be short of what its header claims when the image itself is
    # truncated. Decoding what is there is more useful to the GUI than refusing,
    # so just say so in the metadata.
    truncated = False
    size = getattr(res, "size", 0)
    if isinstance(size, int) and size > HEADER_SIZE and not notes.get("compressed"):
        want = size - HEADER_SIZE
        if len(data) < want:
            truncated = True

    table = _S16_TABLE
    pcm = b"".join([table[b] for b in data])

    meta = {
        "codec": "PCM (uncompressed)",
        "source_bits": SOURCE_BITS,
        "source_encoding": "unsigned linear, bias 0x80",
        "stored_bytes": len(data),
        "payload_offset": HEADER_SIZE,
        "frames": len(data),
        "duration": len(data) / float(SAMPLE_RATE),
        "sample_rate_evidence": (
            "pause_NNN record lengths + SOUNDER sine-table lengths + DTMF spectra"
        ),
        "compressed": bool(notes.get("compressed")),
        "truncated": truncated,
        # +0x10..+0x3C is the name field (0x2C bytes). Audio names are all
        # short, so +0x20..+0x3C is zero padding in every one of the 328
        # records of all three images -- there is no hidden per-clip header
        # there (no rate, no loop points, no gain).
        "hdr_20_3C": "zero padding (name field tail)",
        # Playback path, from the code (Evidence 4-6):
        "playback": (
            "SOUNDER ldrb's one byte per tick, indexes a 256-entry u16 volume "
            "LUT and writes a PWM duty register; silence default is mov #0x80"
        ),
        "pwm_period": PWM_PERIOD,
        "sampling_period": SAMPLING_PERIOD,
        "pwm_oversample": PWM_OVERSAMPLE,
        "playback_gain": (
            "linear: duty = 153 +/- (|s-128| * 306 * vol_pct + 12750)//25500, "
            "clamped; no companding anywhere in the chain"
        ),
        # Honest unknowns, named per the project rules.
        "unk_pwm_input_clock": (
            "absolute PWM counter clock not read off the code; fs=8000 Hz "
            "implies 39.32 MHz but that is inference"
        ),
        "unk_word08_hi": (
            "high half of the record's +0x08 word is 0x0001 for every class-0x1 "
            "record in all three images (0x8000 for bitmaps/fonts); meaning "
            "unverified, but the CRC is the low half either way"
        ),
    }
    if notes.get("stripped_record_header"):
        meta["stripped_record_header"] = True
    if notes.get("zlib_inflated_from"):
        meta["zlib_inflated_from"] = notes["zlib_inflated_from"]

    return DecodedAudio(sample_rate=SAMPLE_RATE, channels=CHANNELS,
                        sample_width=2, pcm=pcm, meta=meta)


def to_wav(a: DecodedAudio) -> bytes:
    """RIFF/WAVE wrapper. Pure `struct`; 8-bit PCM is re-biased as RIFF requires."""
    pcm = _as_bytes(getattr(a, "pcm", b""))
    width = getattr(a, "sample_width", 2)
    chans = getattr(a, "channels", 1)
    rate = getattr(a, "sample_rate", SAMPLE_RATE)
    if width not in (1, 2) or chans < 1 or rate <= 0:
        raise DecodeError(f"cannot wrap {width * 8}-bit/{chans}ch/{rate}Hz as WAV")
    if width == 1:
        pcm = bytes((b + 128) & 0xFF for b in pcm)
    block = chans * width
    pcm = pcm[:len(pcm) // block * block]          # never emit a partial frame
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, chans, rate,
                      rate * block, block, width * 8)
    data = struct.pack("<4sI", b"data", len(pcm)) + pcm
    if len(pcm) & 1:
        data += b"\x00"                                # RIFF chunks are word-aligned
    body = b"WAVE" + fmt + data
    return struct.pack("<4sI", b"RIFF", len(body)) + body


# --------------------------------------------------------------------- measuring

def _samples_of(a: DecodedAudio) -> tuple:
    """Signed sample tuple for a DecodedAudio of either width. Never raises."""
    pcm = _as_bytes(getattr(a, "pcm", b""))
    width = getattr(a, "sample_width", 2)
    chans = max(1, getattr(a, "channels", 1))
    if width == 1:
        s = tuple((b - 256 if b > 127 else b) * 256 for b in pcm)
    else:
        n = len(pcm) // 2
        s = struct.unpack("<%dh" % n, pcm[:n * 2])
    if chans > 1:
        s = s[::chans]
    return s


def measure(a: DecodedAudio, frame_ms: float = 20.0) -> dict:
    """Objective descriptors used to prove the decode is speech and not noise.

    Returns peak/rms (0-1 full scale), zero-crossing rate (crossings per sample),
    and a per-frame RMS envelope.  Speech: strong onset, sustained voiced
    segments, decay, ZCR well under 0.5.  Wrong codec: flat envelope, ZCR ~0.5.
    """
    samples = _samples_of(a)
    n = len(samples)
    if n == 0:
        raise DecodeError("cannot measure an empty clip")
    rate = getattr(a, "sample_rate", SAMPLE_RATE) or SAMPLE_RATE

    peak = max(max(samples), -min(samples))
    energy = 0
    crossings = 0
    prev = samples[0]
    for s in samples:
        energy += s * s
        if (s < 0) != (prev < 0):
            crossings += 1
        prev = s
    rms = math.sqrt(energy / n)

    step = max(1, int(rate * max(1.0, frame_ms) / 1000.0))
    env = []
    for i in range(0, n, step):
        seg = samples[i:i + step]
        env.append(math.sqrt(sum(v * v for v in seg) / len(seg)) / 32768.0)

    silent = sum(1 for v in env if v < 0.02)
    loud = [v for v in env if v >= 0.02]
    return {
        "frames": n,
        "duration": n / float(rate),
        "peak": peak / 32768.0,
        "rms": rms / 32768.0,
        "crest_db": 20 * math.log10(peak / rms) if rms > 0 and peak > 0 else 0.0,
        "zcr": crossings / float(n),
        "envelope": env,
        "env_frames": len(env),
        "env_peak": max(env) if env else 0.0,
        "env_silent_frac": silent / float(len(env)) if env else 0.0,
        #: max/mean of the non-silent frames. ~1 means flat (noise or a steady
        #: tone), >2 means the level really moves the way speech does.
        "env_dynamic": (max(loud) / (sum(loud) / len(loud))) if loud else 0.0,
    }


def pitch(a: DecodedAudio, frame_ms: float = 32.0, fmin: float = 60.0,
          fmax: float = 400.0, max_frames: int = 200) -> dict:
    """Glottal pitch over the voiced frames -- the decisive speech/noise test.

    Voiced speech is quasi-periodic: the normalised autocorrelation at the pitch
    lag runs 0.8-1.0 and the period lands in the human range. Any wrong codec
    (ADPCM read as PCM, wrong bit depth, a byte-swap) destroys that periodicity
    and the score collapses towards the ~0.2 a white-noise control scores.

    Returns median F0 over voiced frames, the median periodicity score, the
    relative spread of the per-frame F0s, and how many frames were voiced.
    `max_frames` bounds the cost: the analysis frames are strided so a 3 s chime
    costs the same as a 0.4 s word.
    """
    empty = {"f0": 0.0, "periodicity": 0.0, "f0_spread": 0.0,
             "voiced_frames": 0, "frames_tested": 0}
    samples = _samples_of(a)
    n = len(samples)
    rate = getattr(a, "sample_rate", SAMPLE_RATE) or SAMPLE_RATE
    w = int(rate * max(1.0, frame_ms) / 1000.0)
    if n < max(512, 2 * w) or w < 8:
        return empty
    lag_lo = max(2, int(rate / max(1.0, fmax)))
    lag_hi = min(w - 1, int(rate / max(1.0, fmin)))
    if lag_hi <= lag_lo:
        return empty

    starts = list(range(0, n - w, w // 2))
    if len(starts) > max_frames:                     # bound the work, keep spread
        stride = (len(starts) + max_frames - 1) // max_frames
        starts = starts[::stride]
    frames = [samples[i:i + w] for i in starts]
    energies = [sum(v * v for v in f) / w for f in frames]
    if not energies or max(energies) <= 0:
        return dict(empty, frames_tested=len(frames))
    thresh = max(energies) * 0.15

    f0s, scores = [], []
    for frame, e in zip(frames, energies):
        if e < thresh:
            continue
        mean = sum(frame) / w
        seg = [v - mean for v in frame]
        r0 = sum(v * v for v in seg)
        if r0 <= 0:
            continue
        best_score, best_lag = 0.0, 0
        for lag in range(lag_lo, lag_hi):
            m = w - lag
            r = sum(seg[i] * seg[i + lag] for i in range(m))
            # normalise by the overlap so long lags are not penalised
            score = r / (r0 * m / w)
            if score > best_score:
                best_score, best_lag = score, lag
        if best_lag:
            f0s.append(rate / best_lag)
            scores.append(best_score)

    if not scores:
        return dict(empty, frames_tested=len(frames))
    f0s.sort()
    scores.sort()
    k = len(f0s)
    med = f0s[k // 2]
    spread = (f0s[(3 * k) // 4] - f0s[k // 4]) / med if med else 0.0
    return {
        "f0": med,
        "periodicity": scores[len(scores) // 2],
        "f0_spread": spread,
        "voiced_frames": len(scores),
        "frames_tested": len(frames),
    }


def describe(a: DecodedAudio, m: dict | None = None, p: dict | None = None) -> str:
    """A WAVEFORM verdict for the detail pane, with the reasoning in the text.

    This classifies the signal (silence / steady tone / voiced / noise-like), not
    its meaning.  A musical `chime_*` really is voiced and periodic and is
    reported that way; what establishes that the vocabulary is *speech* is the
    corpus-level statistics in the module docstring, not this per-clip label.

    Pass the `measure` and `pitch` dicts if you already have them; `pitch` is the
    strong discriminator and is computed on demand when omitted.
    """
    m = m or measure(a)
    if m["rms"] < 1e-4:
        return "digital silence (all samples 0x80)"
    p = p if p is not None else pitch(a)
    per, f0 = p["periodicity"], p["f0"]

    if m["zcr"] > 0.40 and per < 0.70:
        return (f"noise-like / harsh alert tone (ZCR {m['zcr']:.2f}, "
                f"periodicity {per:.2f})")
    if m["env_dynamic"] < 1.30 and per >= 0.90:
        return (f"steady tone ({f0:.0f} Hz, flat envelope, "
                f"periodicity {per:.2f})")
    if per >= 0.70 and 70.0 <= f0 <= 320.0 and m["zcr"] < 0.42:
        return (f"voiced / speech-like (F0 {f0:.0f} Hz, periodicity {per:.2f}, "
                f"ZCR {m['zcr']:.2f})")
    if m["env_dynamic"] < 1.6 and m["env_silent_frac"] < 0.05:
        return f"steady tone (flat envelope, periodicity {per:.2f})"
    if m["env_dynamic"] >= 1.8 and m["zcr"] < 0.42:
        return "speech-like (clear onset/decay, low ZCR, weak periodicity)"
    return f"non-speech sound (periodicity {per:.2f}, ZCR {m['zcr']:.2f})"


# ----------------------------------------------- SOUNDER code archaeology helpers

def _ldr_pc_target(word: int, at: int) -> int | None:
    """Target address of `ldr rX, [pc, #imm12]`, or None if not that instruction."""
    if (word & 0x0F7F0000) not in (0x051F0000, 0x059F0000):
        return None
    up = (word >> 23) & 1
    imm = word & 0xFFF
    return at + 8 + (imm if up else -imm)


def _mov_imm_value(word: int) -> int | None:
    """Value of `mov rX, #imm`, or None if not that instruction."""
    if (word & 0x0FEF0000) != 0x03A00000:
        return None
    rot = ((word >> 8) & 0xF) * 2
    imm = word & 0xFF
    return ((imm >> rot) | (imm << (32 - rot))) & 0xFFFFFFFF if rot else imm


def sounder_periods(blob: bytes, lo: int, hi: int) -> dict:
    """Recover sounder_init's PWM/sampling constants from any image.

    Walks debug string -> literal-pool slot that points at it -> the `ldr` that
    loads that slot -> the nearby instruction that loads r2, which is the `%d`
    argument (the printf is `f(r0=func_name, r1=fmt, r2=value)`).  No address is
    hardcoded, so it works for GC2 and GC2e alike.  Returns
    {label: (value, string_addr, printf_addr)}; a label is absent when it could
    not be traced.
    """
    out: dict[str, tuple[int, int, int]] = {}
    for label in (b"PWM_PERIOD", b"SAMPLING_PERIOD",
                  b"PWM_PERIOD_LPM", b"SAMPLING_PERIOD_LPM"):
        seg = blob[lo:hi]
        s_addr = None
        pos = 0
        while True:                      # skip "PWM_PERIOD" inside "PWM_PERIOD_LPM"
            p = seg.find(label, pos)
            if p < 0:
                break
            if seg[p + len(label):p + len(label) + 1] != b"_":
                s_addr = lo + p
                break
            pos = p + 1
        if s_addr is None:
            continue
        pat = struct.pack("<I", s_addr)
        slot = None
        for a in range(lo, hi - 4, 4):
            if blob[a:a + 4] == pat:
                slot = a
                break
        if slot is None:
            continue
        for a in range(lo + 4, hi - 4, 4):
            if _ldr_pc_target(struct.unpack_from("<I", blob, a)[0], a) != slot:
                continue
            # The value lands in r2. It is either a pool load or a mov-immediate,
            # and it may sit either side of the format-string load, so search
            # outwards from `a` for the nearest instruction writing r2.
            val = None
            for d in (-1, 1, -2, 2, -3, 3, 4, 5):
                at = a + 4 * d
                if not (lo <= at < hi - 4):
                    continue
                w = struct.unpack_from("<I", blob, at)[0]
                if (w >> 12) & 0xF != 2:                  # rd must be r2
                    continue
                v = _mov_imm_value(w)
                if v is None:
                    t = _ldr_pc_target(w, at)
                    if t is None or not (lo <= t < hi - 4):
                        continue
                    v = struct.unpack_from("<I", blob, t)[0]
                    if v >= lo and v < hi:                # that is a pointer, not a count
                        continue
                val = v
                break
            if val is not None:
                out[label.decode()] = (val, s_addr, a)
            break
    return out


def sounder_sample_push(blob: bytes, lo: int, hi: int) -> list[tuple[int, int, int]]:
    """Find the PCM sample pushes in a SOUNDER task, by pattern not by address.

    The pattern is the silence default `mov r4, #0x80` followed within 40 words
    by `lsl r1, r1, #1` / `ldrh r1, [r1]` / `str r1, [r8]` -- i.e. sample byte,
    doubled to index a u16 table, loaded, written to a PWM duty register.
    Returns [(code_addr, lut_base, pwm_duty_register), ...].
    """
    MOV_R4_80 = struct.pack("<I", 0xE3A04080)
    LSL1, LDRH, STR_R1_R8 = 0xE1A01081, 0xE1D110B0, 0xE5881000
    found: list[tuple[int, int, int]] = []
    pos = lo
    while True:
        p = blob.find(MOV_R4_80, pos, hi)
        if p < 0:
            break
        if p % 4 or p + 4 * 49 > hi:
            pos = p + 1
            continue
        words = [struct.unpack_from("<I", blob, p + 4 * i)[0] for i in range(1, 49)]
        if LSL1 in words and LDRH in words and STR_R1_R8 in words:
            i_lsl = words.index(LSL1)
            lut = reg = 0
            for j in range(i_lsl, min(i_lsl + 12, len(words))):
                t = _ldr_pc_target(words[j], p + 4 * (j + 1))
                if t is None or not (0 <= t < len(blob) - 4):
                    continue
                v = struct.unpack_from("<I", blob, t)[0]
                if v >> 24 == 0xFF:
                    reg = v
                elif not lut:
                    lut = v
            found.append((p, lut, reg))
        pos = p + 4
    return found


# ------------------------------------------------------------------- self-test

def _dft_peaks(samples, count=2, min_sep=5):
    """Brute-force DFT peak bins. Only used by the self-test on 808-sample clips."""
    n = len(samples)
    mags = []
    for f in range(1, n // 2):
        re = im = 0.0
        w = -2.0 * math.pi * f / n
        for k, v in enumerate(samples):
            re += v * math.cos(w * k)
            im += v * math.sin(w * k)
        mags.append((math.hypot(re, im), f))
    mags.sort(reverse=True)
    peaks = []
    for mag, f in mags:
        if all(abs(f - p) > min_sep for p in peaks):
            peaks.append(f)
        if len(peaks) == count:
            break
    return sorted(peaks)


def _sine_fit(tbl: bytes) -> tuple[float, float, float]:
    """Least-squares fit of one sine cycle over `tbl`. -> (amplitude, max_err, rms_err)."""
    n = len(tbl)
    c = sum((v - DC_BIAS) * math.sin(2 * math.pi * k / n) for k, v in enumerate(tbl)) * 2 / n
    s = sum((v - DC_BIAS) * math.cos(2 * math.pi * k / n) for k, v in enumerate(tbl)) * 2 / n
    amp, phase = math.hypot(c, s), math.atan2(s, c)
    errs = [tbl[k] - (DC_BIAS + amp * math.sin(2 * math.pi * k / n + phase))
            for k in range(n)]
    return amp, max(abs(e) for e in errs), math.sqrt(sum(e * e for e in errs) / n)


def _check_sounder_tables(raw: bytes, lo: int = 0, hi: int | None = None) -> list[str]:
    """Re-derive the sample rate from the SOUNDER wavetable lengths.

    Each table holds exactly ONE cycle of the frequency its name states, so
    fs = named_frequency * table_length. Each is verified to actually be a sine.
    Addresses reported are absolute flash offsets.
    """
    anchor = raw.find(SOUNDER_TONE_ANCHOR, lo, hi)
    if anchor < 0:
        return ["    sine wavetables not found in this image"]
    base = anchor - SOUNDER_TONE_ANCHOR_BACK
    out = [f"    tone block located at 0x{base:06X} "
           f"(anchor '80 bf da bf 80 41 26 41 80 da 80 26' @0x{anchor:06X})"]
    for delta, length, freq in SOUNDER_TONE_TABLES:
        addr = base + delta
        tbl = raw[addr:addr + length]
        if len(tbl) != length:
            out.append(f"    0x{addr:06X} unreadable")
            continue
        amp, maxerr, rmserr = _sine_fit(tbl)
        implied = freq * length
        verdict = "OK" if (maxerr <= 9.0 and rmserr < 1.5
                           and 85 < amp < 95 and abs(implied - SAMPLE_RATE) < 1) else "MISMATCH"
        out.append(f"    0x{addr:06X}  n={length:3d}  named {freq:7.1f} Hz  "
                   f"-> fs = {implied:6.0f} Hz   sine fit amp={amp:.1f} "
                   f"rms_err={rmserr:.2f} max_err={maxerr:.1f}   {verdict}")
    bad = base + SOUNDER_TONE_BAD_INDEX
    ctx = raw[bad - 3:bad + 4]
    out.append(f"    known ROM typo: index {SOUNDER_TONE_BAD_INDEX} @0x{bad:06X} "
               f"stores 0x{raw[bad]:02X}, the sine wants 0x92; the run reads "
               f"{ctx.hex(' ')} (monotone except that byte)")
    return out


def _scan_for_adpcm_tables(raw: bytes, lo: int, hi: int) -> list[str]:
    """Look for the IMA/DVI step and index tables. Absence rules ADPCM out."""
    seg = raw[lo:hi]
    found = []
    step_head_16 = struct.pack("<8h", 7, 8, 9, 10, 11, 12, 13, 14)
    step_head_8 = bytes([7, 8, 9, 10, 11, 12, 13, 14])
    idx_8 = bytes([0xFF, 0xFF, 0xFF, 0xFF, 2, 4, 6, 8])
    idx_32 = struct.pack("<8i", -1, -1, -1, -1, 2, 4, 6, 8)
    for label, pat in (("IMA step table (u16)", step_head_16),
                       ("IMA step table (u8)", step_head_8),
                       ("IMA index table (s8)", idx_8),
                       ("IMA index table (s32)", idx_32)):
        pos = seg.find(pat)
        found.append(f"    {label:<24} {'FOUND @0x%06X' % (lo + pos) if pos >= 0 else 'not present'}")
    return found


def _parse_header(record: bytes) -> dict:
    """Parse the 0x40-byte record header (self-test only; the GUI has its own)."""
    if len(record) < HEADER_SIZE:
        return {"magic": 0, "size": len(record), "crc16": 0,
                "build_version": 0, "resource_id": 0, "name": "",
                "uncompressed_size": 0, "word08_hi": 0}
    magic, size = struct.unpack_from("<II", record, 0x00)
    word08, = struct.unpack_from("<I", record, 0x08)
    build_version, resource_id = struct.unpack_from("<HH", record, 0x0C)
    raw_name = record[0x10:0x3C]
    end = raw_name.find(b"\0")
    (usize,) = struct.unpack_from("<I", record, 0x3C)
    return {
        "magic": magic, "size": size,
        "crc16": word08 & 0xFFFF,
        # NOT "load_to_ram": the high half is 0x0001 for every class-0x1 record,
        # 0x8000 for bitmaps/fonts, 0x0000 for code tasks. Meaning unverified.
        "word08_hi": word08 >> 16,
        "build_version": build_version, "resource_id": resource_id,
        "name": raw_name[:end if end >= 0 else len(raw_name)].decode("latin1"),
        "uncompressed_size": usize,
    }


def _resource_from(img, entry) -> Resource:
    """Build a Resource the way the GUI does, so the self-test is honest.

    In particular `kind` comes from `kind_for_id`, NOT hardcoded to 'audio' --
    otherwise the sniff-separation figure below would be measuring nothing.
    """
    from .types import kind_for_id

    raw = bytes(img.data[entry.flash_start:entry.flash_start + entry.size])
    hdr = _parse_header(raw)
    return Resource(
        index=entry.index, resource_id=entry.resource_id,
        kind=kind_for_id(entry.resource_id),
        name=hdr["name"] or entry.name, flash_start=entry.flash_start,
        size=entry.size, payload=raw[HEADER_SIZE:], header=hdr, raw=raw,
    )


def _robustness_suite() -> tuple[int, int, list[str]]:
    """Every malformed input we can think of must give DecodeError, not a crash.

    The GUI catches ValueError specifically and shows the message; anything else
    reaches the "decoder crashed" path, so this is what keeps it out of there.
    """
    good = b"\x80" * 16 + bytes(range(0x60, 0xA0)) + b"\x80" * 16
    payload_zlib = zlib.compress(good, 6)

    def R(payload, rid=0x1001, hdr=None, size=None, name="<fuzz>"):
        h = {"uncompressed_size": 0} if hdr is None else hdr
        return Resource(index=-1, resource_id=rid, kind="audio", name=name,
                        flash_start=0, size=(len(good) + HEADER_SIZE
                                             if size is None else size),
                        payload=payload, header=h, raw=b"")

    # (label, resource, expect) where expect is "ok" or "DecodeError"
    cases = [
        ("normal payload", R(good), "ok"),
        ("bytearray payload", R(bytearray(good)), "ok"),
        ("memoryview payload", R(memoryview(good)), "ok"),
        ("whole record handed in", R(struct.pack("<I", MAGIC) + bytes(0x3C) + good),
         "ok"),
        ("zlib payload, +0x3C correct",
         R(payload_zlib, hdr={"uncompressed_size": len(good)}), "ok"),
        ("header is not a dict", R(good, hdr=None), "ok"),
        ("header is a list", R(good, hdr=[]), "ok"),
        ("size field lies low", R(good, size=4), "ok"),
        ("size field lies high", R(good, size=1 << 20), "ok"),
        ("empty payload", R(b""), "DecodeError"),
        ("payload None", R(None), "DecodeError"),
        ("4-byte payload", R(b"\x80\x80\x80\x80"), "DecodeError"),
        ("payload is a str", R("not bytes"), "DecodeError"),
        ("payload is an int", R(7), "DecodeError"),
        ("compressed flag, no zlib",
         R(good, hdr={"uncompressed_size": 99}), "DecodeError"),
        ("zlib flag, corrupt stream",
         R(b"\x78\x9c" + b"\xff" * 40, hdr={"uncompressed_size": 99}),
         "DecodeError"),
        ("zlib flag, wrong inflated size",
         R(payload_zlib, hdr={"uncompressed_size": 5}), "DecodeError"),
        ("absurdly long payload",
         R(b"\x80" * (MAX_FRAMES + 1)), "DecodeError"),
        ("truncated record", R(good[:20], size=4096), "ok"),
        ("all-zero payload (max negative)", R(bytes(64)), "ok"),
        ("all-0xFF payload (max positive)", R(b"\xff" * 64), "ok"),
    ]

    passed, failed, notes = 0, 0, []
    for label, res, expect in cases:
        # sniff must NEVER raise, whatever we feed it
        try:
            conf = sniff(res)
            assert 0.0 <= conf <= 1.0, f"sniff returned {conf}"
        except Exception as exc:                               # noqa: BLE001
            failed += 1
            notes.append(f"    FAIL sniff({label}) raised {type(exc).__name__}: {exc}")
            continue
        try:
            aud = decode(res)
        except DecodeError as exc:
            if expect == "DecodeError":
                passed += 1
                notes.append(f"    ok   {label:<34} -> DecodeError: {str(exc)[:52]}")
            else:
                failed += 1
                notes.append(f"    FAIL {label:<34} -> unexpected DecodeError: {exc}")
            continue
        except Exception as exc:                               # noqa: BLE001
            failed += 1
            notes.append(f"    FAIL {label:<34} -> {type(exc).__name__} "
                         f"(must be DecodeError): {exc}")
            continue
        if expect != "ok":
            failed += 1
            notes.append(f"    FAIL {label:<34} -> decoded, expected DecodeError")
            continue
        # a successful decode must survive the rest of the pipeline too
        try:
            wav = to_wav(aud)
            assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
            m = measure(aud)
            p = pitch(aud)
            describe(aud, m, p)
        except Exception as exc:                               # noqa: BLE001
            failed += 1
            notes.append(f"    FAIL {label:<34} -> decoded but downstream "
                         f"{type(exc).__name__}: {exc}")
            continue
        passed += 1
        notes.append(f"    ok   {label:<34} -> {aud.frames} frames, "
                     f"{aud.duration:.4f}s, {len(wav)} B WAV")

    # measure()/pitch()/to_wav() on hand-built oddities
    odd = [
        ("8-bit DecodedAudio", DecodedAudio(8000, 1, 1, bytes([0, 10, 246, 0] * 200))),
        ("stereo DecodedAudio", DecodedAudio(8000, 2, 2, bytes(4000))),
        ("odd-length pcm", DecodedAudio(8000, 1, 2, bytes(1001))),
        ("one-frame clip", DecodedAudio(8000, 1, 2, b"\x00\x10")),
    ]
    for label, aud in odd:
        try:
            to_wav(aud)
            measure(aud)
            pitch(aud)
            describe(aud)
            passed += 1
            notes.append(f"    ok   {label:<34} -> survived measure/pitch/to_wav")
        except DecodeError as exc:
            passed += 1
            notes.append(f"    ok   {label:<34} -> DecodeError: {str(exc)[:50]}")
        except Exception as exc:                               # noqa: BLE001
            failed += 1
            notes.append(f"    FAIL {label:<34} -> {type(exc).__name__}: {exc}")
    return passed, failed, notes


def _main() -> int:
    from s2build.container import Image

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    images = [
        ("GC2 1.19.4", "GC2_cp1_arm7_PRODUCTION_18616_V1.19.4_en-US.bin"),
        ("GC2e 1.24", "GC2e_cp1_arm7_PRODUCTION_18620_V1.24_en-US.bin"),
        ("GC2 1.19.3.1", "cp1_arm7_PRODUCTION_17455_V1.19.3.1_en-US.bin"),
    ]
    outdir = os.path.join(root, "analysis", "audio")
    os.makedirs(outdir, exist_ok=True)

    print("=" * 78)
    print("=== ROBUSTNESS: malformed input must give DecodeError, never a crash")
    print("=" * 78)
    rpass, rfail, rnotes = _robustness_suite()
    for line in rnotes:
        print(line)
    print(f"   robustness: {rpass} passed, {rfail} failed")

    grand_ok = grand_fail = 0
    payload_by_name: dict[str, bytes] = {}
    ident_ok = ident_bad = 0

    for label, fname in images:
        path = os.path.join(root, "orig", fname)
        if not os.path.exists(path):
            print(f"\n=== {label}: MISSING {path}")
            continue
        with open(path, "rb") as fh:
            blob = fh.read()
        img = Image(blob)

        print(f"\n{'=' * 78}\n=== {label}  ({fname})\n{'=' * 78}")

        sounder = next((e for e in img.entries() if e.name == "SOUNDER"), None)
        if sounder is not None:
            span = (sounder.flash_start, sounder.flash_start + sounder.size)
            print(f"\n-- SOUNDER task = record {sounder.index}, "
                  f"0x{span[0]:X}..0x{span[1]:X}")
            print("-- sample rate from the SOUNDER sine wavetable lengths")
            for line in _check_sounder_tables(blob, *span):
                print(line)
            print("-- ADPCM codec-table scan over the SOUNDER task")
            for line in _scan_for_adpcm_tables(blob, *span):
                print(line)
            print("-- sounder_init's compile-time constants (traced, not hardcoded)")
            per = sounder_periods(blob, *span)
            want = {"PWM_PERIOD": PWM_PERIOD, "SAMPLING_PERIOD": SAMPLING_PERIOD,
                    "PWM_PERIOD_LPM": PWM_PERIOD_LPM,
                    "SAMPLING_PERIOD_LPM": SAMPLING_PERIOD_LPM}
            for k, expect in want.items():
                if k not in per:
                    print(f"    {k:<22} NOT RECOVERED")
                    continue
                val, s_addr, code = per[k]
                print(f"    {k:<22} = {val:5d} (0x{val:X})   string@0x{s_addr:06X} "
                      f"printf@0x{code:06X}   "
                      f"{'OK' if val == expect else 'MISMATCH exp %d' % expect}")
            if "SAMPLING_PERIOD" in per and "PWM_PERIOD" in per:
                r = per["SAMPLING_PERIOD"][0] / per["PWM_PERIOD"][0]
                print(f"    SAMPLING_PERIOD / PWM_PERIOD = {r:.2f} "
                      f"-> {PWM_OVERSAMPLE}x oversampled PWM DAC "
                      f"({'OK' if abs(r - PWM_OVERSAMPLE) < 0.1 else 'MISMATCH'})")
            print("-- the PCM sample push, located by instruction pattern")
            for addr, lut, reg in sounder_sample_push(blob, *span):
                print(f"    0x{addr:06X}  mov r4,#0x80 (silence) ... ldrh from the "
                      f"256-entry u16 LUT @0x{lut:08X} -> PWM duty reg 0x{reg:08X}")

        resources = []
        for e in img.entries():
            if (e.resource_id >> 12) & 0xF != 0x1:
                continue
            resources.append(_resource_from(img, e))

        print(f"\n-- decoding {len(resources)} class-0x1 records")
        ok, fails = [], []
        by_name = {}
        for res in resources:
            conf = sniff(res)
            try:
                aud = decode(res)
            except ValueError as exc:
                fails.append((res.name, str(exc)))
                continue
            if conf < 0.5:
                fails.append((res.name, f"sniff too low ({conf:.2f})"))
                continue
            ok.append((res, aud))
            by_name[res.name] = (res, aud)

        total_secs = sum(a.duration for _, a in ok)
        print(f"   decoded {len(ok)}/{len(resources)}, failed {len(fails)}, "
              f"{total_secs:.1f} s of audio total")
        for name, why in fails[:10]:
            print(f"     FAIL {name}: {why}")
        grand_ok += len(ok)
        grand_fail += len(fails)

        # ---- header-field survey (what is and is not in the header) ----------
        usz = {r.header["uncompressed_size"] for r in resources}
        tails = {bytes(r.raw[0x20:0x3C]) for r in resources}
        w08hi = {r.header["word08_hi"] for r in resources}
        crc_ok = sum(1 for r in resources if r.crc_ok())
        size_ok = sum(1 for r in resources if r.size == len(r.payload) + HEADER_SIZE)
        print(f"   header +0x3C uncompressed_size: {sorted(usz)} "
              f"({'all raw' if usz == {0} else 'SOME COMPRESSED'})")
        print(f"   header +0x20..+0x3C: {len(tails)} distinct value(s), "
              f"{'all zero' if tails == {bytes(0x1C)} else 'NOT all zero'}")
        print(f"   header +0x08 high half: {sorted(hex(v) for v in w08hi)} "
              f"(unk_word08_hi; the CRC is the low half)")
        print(f"   CRC-16/X-25 residue 0: {crc_ok}/{len(resources)};  "
              f"size == payload+0x40: {size_ok}/{len(resources)}")

        # ---- pause_* records: the sample rate stated in plain language -------
        print("\n-- sample rate from the self-describing `pause_NNN` records")
        for res, aud in sorted(ok, key=lambda t: t[0].name):
            if not res.name.startswith("pause_"):
                continue
            data, _ = _pcm_bytes(res)
            ms = int(res.name.split("_")[1])
            silent = set(data) == {DC_BIAS}
            print(f"    {res.name:<12} id 0x{res.resource_id:04X}  "
                  f"record 0x{res.size:04X}  payload {len(data):5d} B  "
                  f"all 0x80={silent!s:<5} -> {len(data)/ms*1000:.0f} samples/s "
                  f"({'OK' if silent and len(data) == ms * 8 else 'MISMATCH'})")

        # ---- corpus-wide statistics + the competing readings ------------------
        cat = b"".join(bytes(r.payload) for r, _ in ok)
        hist = [0] * 256
        for b in cat:
            hist[b] += 1
        n = len(cat) or 1
        mean = sum(i * hist[i] for i in range(256)) / n
        sd = math.sqrt(sum((i - mean) ** 2 * hist[i] for i in range(256)) / n)
        rails = sum(hist[:8]) + sum(hist[248:])
        print(f"\n-- byte histogram over all {n} payload bytes")
        print(f"    mean {mean:.2f} (0x80 = 128), sd {sd:.2f}, "
              f"mode 0x{max(range(256), key=lambda i: hist[i]):02X}, "
              f"0x80 count {hist[128]} ({100*hist[128]/n:.1f}%)")
        print(f"    within 8 counts of a rail: {rails} ({100*rails/n:.3f}%) "
              f"-> properly levelled, not clipped")

        print("-- competing payload boundaries (records starting with eight 0x80)")
        for off in (0x20, 0x30, 0x3C, 0x40, 0x44):
            silent = sum(1 for r in resources if bytes(r.raw[off:off + 8]) == b"\x80" * 8)
            mark = "  <- adopted" if off == HEADER_SIZE else ""
            print(f"    +0x{off:02X}: {silent:3d}/{len(resources)}{mark}")

        print("-- competing sample encodings (whole-corpus mean; 0 is correct)")
        sub = cat[:400000]
        m_u8 = sum(cat) / n - DC_BIAS
        m_s8 = sum(b - 256 if b > 127 else b for b in cat) / n
        n16 = len(cat) // 2
        m_16 = sum(struct.unpack("<%dh" % n16, cat[:n16 * 2])) / max(1, n16)
        d_u8 = sum(abs(sub[i + 1] - sub[i]) for i in range(len(sub) - 1)) / max(1, len(sub) - 1)
        s8 = [(b - 256 if b > 127 else b) for b in sub]
        d_s8 = sum(abs(s8[i + 1] - s8[i]) for i in range(len(s8) - 1)) / max(1, len(s8) - 1)
        print(f"    u8 bias 128 : mean {m_u8:+9.3f} of +/-128    mean|delta| "
              f"{d_u8:6.2f}   <- adopted")
        print(f"    s8 two's-c  : mean {m_s8:+9.3f} of +/-128    mean|delta| "
              f"{d_s8:6.2f}")
        print(f"    s16 LE      : mean {m_16:+9.1f} of +/-32768")
        print(f"    uniform noise reference: mean|delta| 85.3")
        print(f"    mu-law/A-law: silence codes are 0xFF/0x7F/0xD5; the pause_* "
              f"records are 100% 0x80 -> excluded")

        # ---- DTMF frequency ruler ------------------------------------------
        if label.startswith("GC2 1.19.4"):
            print("\n-- sample rate from DTMF spectra (independent of the code)")
            errs = []
            for name in sorted(DTMF_PAIRS):
                if name not in by_name:
                    continue
                _, aud = by_name[name]
                nn = aud.frames
                samples = struct.unpack("<%dh" % nn, aud.pcm)
                lo_bin, hi_bin = _dft_peaks(samples)
                f_lo, f_hi = DTMF_PAIRS[name]
                fs_lo = f_lo * nn / lo_bin
                fs_hi = f_hi * nn / hi_bin
                errs += [fs_lo, fs_hi]
                print(f"    {name:<11} N={nn} bins {lo_bin:3d},{hi_bin:3d}  "
                      f"({f_lo}/{f_hi} Hz) -> fs {fs_lo:7.1f} / {fs_hi:7.1f}")
            if errs:
                print(f"    mean implied fs = {sum(errs)/len(errs):.1f} Hz "
                      f"(bin spacing {SAMPLE_RATE/808:.1f} Hz); "
                      f"declared {SAMPLE_RATE} Hz")

        # ---- measured proof that it is speech -------------------------------
        print("\n-- measurements (speech vs noise)")
        probes = ["abort", "access", "fire_detector", "repeat", "emergency",
                  "alarm", "one", "chime_5", "dtmf_5", "pause_250"]
        print(f"    {'name':<16}{'bytes':>7}{'dur s':>8}{'peak':>7}{'rms':>7}"
              f"{'crest':>7}{'zcr':>7}{'envdyn':>8}{'sil%':>6}{'F0 Hz':>8}"
              f"{'periodic':>9}  verdict")
        for name in probes:
            if name not in by_name:
                continue
            res, aud = by_name[name]
            m = measure(aud)
            p = pitch(aud)
            print(f"    {name:<16}{m['frames']:>7}{m['duration']:>8.3f}"
                  f"{m['peak']:>7.3f}{m['rms']:>7.3f}{m['crest_db']:>7.1f}"
                  f"{m['zcr']:>7.3f}{m['env_dynamic']:>8.2f}"
                  f"{100*m['env_silent_frac']:>6.0f}{p['f0']:>8.1f}"
                  f"{p['periodicity']:>9.3f}  {describe(aud, m, p)}")
            if name == "abort":
                bars = "".join(" .:-=+*#%@"[min(9, int(v * 40))] for v in m["envelope"])
                print(f"      20 ms RMS envelope: |{bars}|")

        # White-noise control decoded through the SAME path, so the numbers above
        # can be read against a known-wrong result rather than against intuition.
        rnd, ctrl = 12345, bytearray()
        for _ in range(4000):
            rnd = (1103515245 * rnd + 12345) & 0x7FFFFFFF
            ctrl.append((rnd >> 16) & 0xFF)
        noise = decode(Resource(-1, 0x1000, "audio", "<white noise control>", 0,
                                len(ctrl) + HEADER_SIZE, bytes(ctrl),
                                {"uncompressed_size": 0}))
        m = measure(noise)
        p = pitch(noise)
        print(f"    {'CONTROL: noise':<16}{m['frames']:>7}{m['duration']:>8.3f}"
              f"{m['peak']:>7.3f}{m['rms']:>7.3f}{m['crest_db']:>7.1f}"
              f"{m['zcr']:>7.3f}{m['env_dynamic']:>8.2f}"
              f"{100*m['env_silent_frac']:>6.0f}{p['f0']:>8.1f}"
              f"{p['periodicity']:>9.3f}  {describe(noise, m, p)}")

        # ---- sniff separation against every non-class-0x1 record -------------
        others = []
        for e in img.entries():
            if (e.resource_id >> 12) & 0xF == 0x1:
                continue
            others.append(_resource_from(img, e))
        mine = sorted((sniff(r), r.name) for r in resources)
        theirs = sorted(((sniff(r), r.name) for r in others), reverse=True)
        print(f"\n-- sniff separation ({len(resources)} class-0x1 vs "
              f"{len(others)} others)")
        print(f"    lowest  class-0x1 : " +
              ", ".join(f"{s:.3f} {n}" for s, n in mine[:3]))
        print(f"    highest non-0x1   : " +
              ", ".join(f"{s:.3f} {n}" for s, n in theirs[:3]))
        print(f"    margin {min(m[0] for m in mine) - theirs[0][0]:+.3f}")

        # ---- write the WAVs --------------------------------------------------
        sub_dir = os.path.join(outdir, label.replace(" ", "_").replace(".", "_"))
        os.makedirs(sub_dir, exist_ok=True)
        written = 0
        for res, aud in ok:
            safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in res.name)
            with open(os.path.join(sub_dir, f"{res.resource_id:04X}_{safe}.wav"),
                      "wb") as fh:
                fh.write(to_wav(aud))
            written += 1
        print(f"\n   wrote {written} WAVs to {sub_dir}")

        # ---- re-open every WAV with the stdlib `wave` module ------------------
        import wave
        bad = 0
        for res, aud in ok:
            safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in res.name)
            fp = os.path.join(sub_dir, f"{res.resource_id:04X}_{safe}.wav")
            try:
                with wave.open(fp, "rb") as wf:
                    if (wf.getframerate(), wf.getnchannels(), wf.getsampwidth(),
                            wf.getnframes()) != (SAMPLE_RATE, CHANNELS, 2, aud.frames):
                        bad += 1
            except Exception:                                  # noqa: BLE001
                bad += 1
        print(f"   re-opened with stdlib `wave`: {written - bad}/{written} are "
              f"{SAMPLE_RATE} Hz mono 16-bit with the expected frame count")

        # ---- cross-image byte identity ---------------------------------------
        for res, _ in ok:
            key = f"{res.resource_id:04X}"
            prev = payload_by_name.get(key)
            if prev is None:
                payload_by_name[key] = bytes(res.payload)
            elif prev == bytes(res.payload):
                ident_ok += 1
            else:
                ident_bad += 1

        # ---- whole-corpus duration sanity ------------------------------------
        words = [(a.duration, r.name) for r, a in ok
                 if not r.name.startswith(("dtmf_", "chime", "siren", "co_siren",
                                           "pause_"))]
        words.sort()
        if words:
            in_range = sum(1 for d, _ in words if 0.15 <= d <= 1.5)
            print(f"   single-word duration: min {words[0][0]:.3f}s ({words[0][1]}), "
                  f"max {words[-1][0]:.3f}s ({words[-1][1]}), "
                  f"{in_range}/{len(words)} within 0.15-1.5 s")

        # ---- whole-corpus speech proof (first image only; it is O(n*lags)) ---
        if not label.startswith("GC2 1.19.4"):
            continue
        print("   whole-corpus speech check (every record, no cherry-picking):")
        zcrs, pitched, f0s, flat = [], 0, [], []
        for res, aud in ok:
            m = measure(aud)
            p = pitch(aud)
            zcrs.append(m["zcr"])
            if p["periodicity"] >= 0.70:
                pitched += 1
                if 100.0 < p["f0"] < 300.0:
                    f0s.append(p["f0"])
            else:
                flat.append(res.name)
        f0s.sort()
        nf = len(f0s)
        print(f"     mean ZCR {sum(zcrs)/len(zcrs):.3f} "
              f"(white noise / wrong codec ~= 0.500)")
        print(f"     periodicity >= 0.70 in {pitched}/{len(ok)} records")
        if nf:
            print(f"     F0 median {f0s[nf//2]:.1f} Hz, "
                  f"IQR {f0s[nf//4]:.1f}-{f0s[(3*nf)//4]:.1f} Hz over {nf} clips "
                  f"-> one consistent speaker")
        print(f"     non-periodic ({len(flat)}): {', '.join(sorted(flat))}")

    print(f"\n{'=' * 78}")
    print(f"COVERAGE: {grand_ok} decoded, {grand_fail} failed across all images")
    print(f"ROBUSTNESS: {rpass} malformed-input cases passed, {rfail} failed")
    print(f"CROSS-IMAGE: {ident_ok} payloads byte-identical to the first image, "
          f"{ident_bad} differ")
    return 0 if (grand_fail == 0 and rfail == 0 and ident_bad == 0) else 1


if __name__ == "__main__":
    raise SystemExit(_main())
