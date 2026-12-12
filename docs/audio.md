# Audio: capture and analysis

`ableton-cli audio capture` records what Live plays to a WAV file; `ableton-cli audio analyze`
measures a WAV (a capture, a Live export or a reference track). Together they let an agent
check a mix by numbers: loudness, dynamics, frequency balance, stereo image, low end, tempo,
key and an energy curve over the arrangement.

## Install

Both commands need the optional `audio` extra (numpy, scipy, soundfile):

```bash
uv tool install --force --editable './ableton-cli[audio]'
```

Without it they fail with `CONFIG_INVALID` and this hint. The base CLI does not need them.

## `audio capture`

```bash
ableton-cli audio capture ./captures/full.wav                        # whole arrangement
ableton-cli audio capture ./captures/drop.wav --start-bar 33 --bars 16
ableton-cli audio capture ./captures/bass.wav --source Bass --bars 8 # one track
```

What it does, in order:

1. Stops the transport and presses "Back to Arrangement".
2. Appends a temporary audio track `Capture`: input `Resampling` (the main output) or the
   track named by `--source` (its `Post Mixer` signal: after its devices, volume and pan,
   without sends/returns), monitoring off, armed.
3. Moves the playhead to `--start-bar` and fires the track's empty first clip slot, which
   starts the transport and the recording together.
4. Polls the song position and stops at the end bar (`--bars`, default: the end of the last
   arrangement clip).
5. Deletes the temporary track (always, also after an error; it is found by its stable ref,
   so tracks added or removed meanwhile are left alone), waits until Live has released the
   recorded file and copies it to `<out>`.
6. Writes `<out>.json`: tempo, time signature, start bar, bars, source. `audio analyze`
   uses it for the bar grid.

Capabilities:

- Bit-exact digital recording of the main output or of any single track, at Live's sample
  rate and recording bit depth; no audio driver loopback or virtual cable involved, so it
  works with ASIO drivers too.
- Any bar range; tempo changes inside the range are followed (the stop is a song position).

Restrictions:

- **Real time**: 64 bars at 130 BPM take about two minutes. Live cannot render offline
  through its API (export is not in the API).
- **Changes the transport**: it stops playback, takes over the playhead and leaves it at the
  start bar. Don't play or edit in Live while it records.
- **Arrangement only**: Session clips that are playing stop overriding the Arrangement.
  To capture a Session jam, record it into the Arrangement first.
- **Return tracks** are only in a `Resampling` capture, not in a single-track capture.
- **Tail**: the file runs about 0.3 s past the end bar (polling and stop latency); the start
  is on the bar.
- **Metadata tempo** is the tempo at the start; with tempo automation the bar grid of
  `audio analyze` drifts.
- **Live keeps its own copy** of every recording in the set's `Samples/Recorded` folder (for
  an unsaved set: a temporary project under Live's recordings folder). Only `<out>` is
  managed by the CLI; clean Live's copies up with Live's "Collect All and Save" / "Manage
  Files" if needed.
- The output must be a `.wav` path.

## `audio analyze`

```bash
ableton-cli audio analyze ./captures/full.wav
ableton-cli audio analyze ./captures/full.wav --bars-per-row 4        # finer sections
ableton-cli audio analyze ./captures/full.wav --compare ./reference.wav
ableton-cli --output json audio analyze ./captures/full.wav           # for scripts
```

Offline, no Live connection. Reads WAV, AIFF, FLAC and OGG (libsndfile); not MP3.
Mono files are analysed as two identical channels.

| Reading | What it is | How to read it |
| --- | --- | --- |
| `loudness.lufs` | Integrated loudness, ITU-R BS.1770-4 with gating | Club masters roughly -9 to -6 LUFS; an unmastered mix lower |
| `loudness.short_term_max` | Loudest 3 s window | Peak section loudness |
| `loudness.true_peak` | dBTP, 4x oversampled | Above -1 dBTP risks inter-sample clipping after encoding |
| `loudness.sample_peak`, `rms` | dBFS | |
| `loudness.plr` | True peak minus LUFS | Below ~6 sounds squashed; 8-10 is open |
| `loudness.crest` | Sample peak minus RMS | Punch of transients |
| `loudness.clipped` | Samples at or above -0.01 dBFS | Should be 0 before the limiter |
| `bands.*` | Share of total power per band: sub 20-60, low 60-150, lowmid 150-500, mid 500-2k, himid 2-6k, high 6-20k Hz; dB, 0 = all of it | Compare between bands or against a reference |
| `centroid_hz` | Spectral centroid | Brightness; dark techno is low |
| `stereo.correlation` | L/R correlation | 1 = mono, near 0 = very wide, below 0 = phase problems |
| `stereo.side_vs_mid` | Side level relative to mid | Width; around -90 means mono |
| `stereo.low_correlation` | Correlation below 120 Hz | Should be close to 1 (mono low end) |
| `low_end_punch` | 95th vs 20th percentile of the < 100 Hz envelope, 10 ms frames | High = the kick stands out; low = constant sub or heavy ducking/limiting |
| `tempo` | `used` (argument, capture metadata or estimate) and `estimated` (spectral-flux autocorrelation, 80-180 BPM) | |
| `key` | Top three Krumhansl-Kessler matches with correlation `r` | An estimate: drums and noise blur it; relative major/minor are easily confused |
| `sections` | Per `--bars-per-row` bars: LUFS, peak, width and mean level per band | The energy curve of the arrangement; band levels compare down the table, not across files |
| `comparison` | With `--compare`: this, reference and difference per reading | Matching a reference track's balance |

Restrictions:

- The bar grid needs a tempo: from `<file>.json` (written by `audio capture`), `--bpm`, or
  else the estimate (bar numbers then approximate). `--start-bar` sets the first bar number.
- It measures the mix as a whole. To judge one instrument, capture it with `--source`.
- No source separation, transcription or audio-to-MIDI, and no perceptual judgement: the
  readings support listening, they don't replace it.
- Memory and time grow with length: a 7-minute track takes some seconds and a few hundred MB.
