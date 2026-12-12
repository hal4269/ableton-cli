"""Offline analysis of a rendered or captured audio file (``audio analyze``).

Pure computation on a file: no Live connection. Needs the ``audio`` extra
(numpy, scipy, soundfile); a missing extra fails with CONFIG_INVALID.

Readings (dB unless noted):

- ``loudness``: integrated LUFS (ITU-R BS.1770-4, gated), max short-term LUFS
  (3 s windows, 1 s hop), true peak dBTP (4x oversampled), sample peak, RMS,
  ``plr`` = true peak - LUFS, ``crest`` = sample peak - RMS, ``clipped`` =
  samples at or above -0.01 dBFS.
- ``bands``: each band's share of the total power (0 = all of it).
- ``centroid_hz``: spectral centroid (brightness).
- ``stereo``: L/R correlation (1 = mono, < 0 = phase trouble), side level
  relative to mid, and the correlation below 120 Hz.
- ``low_end_punch``: 95th vs 20th percentile of the < 100 Hz envelope (10 ms
  frames); high = the kick stands out from the sub.
- ``tempo``: autocorrelation of spectral flux, searched 80-180 BPM.
- ``key``: Krumhansl-Kessler profiles against the chroma; an estimate.
- ``sections``: per row of ``bars_per_row`` bars: LUFS, peak, width and the
  mean level per band (comparable down the table, not across files).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import AppError, ErrorCode, ExitCode

BANDS: tuple[tuple[str, float, float], ...] = (
    ("sub", 20.0, 60.0),
    ("low", 60.0, 150.0),
    ("lowmid", 150.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("himid", 2000.0, 6000.0),
    ("high", 6000.0, 20000.0),
)
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
# Krumhansl-Kessler key profiles, index 0 = tonic.
MAJOR_PROFILE = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR_PROFILE = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)
SILENCE_DB = -120.0
CLIP_LEVEL = 0.9989  # -0.01 dBFS
SPECTRUM_FFT, SPECTRUM_HOP = 4096, 1024
ONSET_FFT, ONSET_HOP = 1024, 256
TEMPO_RANGE = (80.0, 180.0)
#: Default bar grid when the file has no capture metadata and no tempo is given.
DEFAULT_SIGNATURE = "4/4"

SUMMARY_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("LUFS integrated", ("loudness", "lufs")),
    ("LUFS short-term max", ("loudness", "short_term_max")),
    ("true peak dBTP", ("loudness", "true_peak")),
    ("RMS dBFS", ("loudness", "rms")),
    ("PLR", ("loudness", "plr")),
    ("crest", ("loudness", "crest")),
    ("clipped samples", ("loudness", "clipped")),
    *((f"band {name}", ("bands", name)) for name, _, _ in BANDS),
    ("centroid Hz", ("centroid_hz",)),
    ("stereo correlation", ("stereo", "correlation")),
    ("side vs mid", ("stereo", "side_vs_mid")),
    ("correlation < 120 Hz", ("stereo", "low_correlation")),
    ("low-end punch", ("low_end_punch",)),
    ("tempo estimated", ("tempo", "estimated")),
)


def _require_extra():  # noqa: ANN202
    try:
        import numpy
        import soundfile
        from scipy import signal
    except ImportError as exc:
        raise AppError(
            error_code=ErrorCode.CONFIG_INVALID,
            message=f"Audio analysis needs the 'audio' extra: {exc}",
            hint="Install it: uv tool install --force --editable '<clone>[audio]' "
            "(or pip install 'ableton-cli[audio]').",
            exit_code=ExitCode.CONFIG_INVALID,
        ) from exc
    return numpy, soundfile, signal


def capture_metadata_path(audio_path: Path) -> Path:
    """Sidecar JSON written by ``audio capture`` next to the WAV."""
    return audio_path.with_suffix(".json")


def _round(value: float, digits: int = 1) -> float:
    return round(float(value), digits)


def _db(np, power: float) -> float:  # noqa: ANN001
    return _round(10 * np.log10(power)) if power > 1e-12 else SILENCE_DB


def _amp_db(np, amplitude: float) -> float:  # noqa: ANN001
    return _round(20 * np.log10(max(float(amplitude), 1e-6)))


def load_audio(path: Path) -> tuple[Any, int]:
    """Returns (stereo float32 array of shape (n, 2), sample rate)."""
    np, soundfile, _ = _require_extra()
    if not path.is_file():
        raise AppError(
            error_code=ErrorCode.INVALID_ARGUMENT,
            message=f"Audio file not found: {path}",
            hint="Pass an existing WAV/AIFF/FLAC file.",
            exit_code=ExitCode.INVALID_ARGUMENT,
        )
    try:
        audio, sample_rate = soundfile.read(str(path), always_2d=True, dtype="float32")
    except RuntimeError as exc:
        raise AppError(
            error_code=ErrorCode.INVALID_ARGUMENT,
            message=f"Cannot read audio file {path}: {exc}",
            hint="Use a format libsndfile reads (WAV, AIFF, FLAC, OGG).",
            exit_code=ExitCode.INVALID_ARGUMENT,
        ) from exc
    if len(audio) < sample_rate:
        raise AppError(
            error_code=ErrorCode.INVALID_ARGUMENT,
            message=f"Audio file is shorter than one second: {path}",
            hint="Analyse at least a few bars.",
            exit_code=ExitCode.INVALID_ARGUMENT,
        )
    if audio.shape[1] == 1:
        audio = np.repeat(audio, 2, axis=1)
    return audio[:, :2], int(sample_rate)


# --- loudness (ITU-R BS.1770-4) ---------------------------------------------


def k_weight(audio, sample_rate: int):  # noqa: ANN001, ANN201
    """Applies the BS.1770 K-weighting filter (shelf + high-pass) per channel."""
    np, _, signal = _require_extra()
    k = np.tan(np.pi * 1681.974450955533 / sample_rate)
    vh = 10 ** (3.999843853973347 / 20)
    vb = vh**0.4996667741545416
    q = 0.7071752369554196
    a0 = 1 + k / q + k * k
    shelf_b = [
        (vh + vb * k / q + k * k) / a0,
        2 * (k * k - vh) / a0,
        (vh - vb * k / q + k * k) / a0,
    ]
    shelf_a = [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
    k = np.tan(np.pi * 38.13547087602444 / sample_rate)
    q = 0.5003270373238773
    a0 = 1 + k / q + k * k
    high_b = [1.0, -2.0, 1.0]
    high_a = [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
    weighted = signal.lfilter(shelf_b, shelf_a, audio, axis=0)
    return signal.lfilter(high_b, high_a, weighted, axis=0)


def _block_power(np, weighted, sample_rate: int, block_s: float, hop_s: float):  # noqa: ANN001, ANN202
    """Mean square (summed over channels) of each block."""
    block, hop = int(block_s * sample_rate), int(hop_s * sample_rate)
    squared = (weighted**2).sum(axis=1)
    cumulative = np.concatenate(([0.0], np.cumsum(squared)))
    starts = np.arange(0, max(1, len(squared) - block + 1), hop)
    ends = np.minimum(starts + block, len(squared))
    return (cumulative[ends] - cumulative[starts]) / (ends - starts)


def integrated_lufs(weighted, sample_rate: int) -> float:  # noqa: ANN001
    """Gated integrated loudness of K-weighted audio."""
    np, _, _ = _require_extra()
    power = _block_power(np, weighted, sample_rate, 0.4, 0.1)
    loudness = -0.691 + 10 * np.log10(np.maximum(power, 1e-20))
    above_absolute = power[loudness > -70.0]
    if len(above_absolute) == 0:
        return SILENCE_DB
    relative_gate = -0.691 + 10 * np.log10(above_absolute.mean()) - 10.0
    gated = power[(loudness > -70.0) & (loudness > relative_gate)]
    return _round(-0.691 + 10 * np.log10(gated.mean()))


def max_short_term_lufs(weighted, sample_rate: int) -> float:  # noqa: ANN001
    np, _, _ = _require_extra()
    power = _block_power(np, weighted, sample_rate, 3.0, 1.0)
    return _round(-0.691 + 10 * np.log10(max(float(power.max()), 1e-20)))


def true_peak(audio) -> float:  # noqa: ANN001
    """Max absolute sample after 4x polyphase oversampling, in chunks."""
    np, _, signal = _require_extra()
    chunk, pad = 1 << 18, 64
    peak = 0.0
    for start in range(0, len(audio), chunk):
        a, b = max(0, start - pad), min(len(audio), start + chunk + pad)
        upsampled = signal.resample_poly(audio[a:b], 4, 1, axis=0)
        peak = max(peak, float(np.abs(upsampled).max()))
    return peak


# --- spectrum, tempo, key ---------------------------------------------------


def _power_frames(np, mono, n_fft: int, hop: int, frames_per_chunk: int = 256):  # noqa: ANN001, ANN202
    """Yields (first_frame, power[frames, bins]) for a Hann-windowed STFT."""
    window = np.hanning(n_fft).astype(np.float32)
    padded = np.concatenate((mono, np.zeros(n_fft, dtype=mono.dtype)))
    frame_count = max(1, 1 + (len(mono) - 1) // hop)
    for first in range(0, frame_count, frames_per_chunk):
        count = min(frames_per_chunk, frame_count - first)
        index = (first + np.arange(count))[:, None] * hop + np.arange(n_fft)[None, :]
        spectrum = np.fft.rfft(padded[index] * window, axis=1)
        yield first, (spectrum.real**2 + spectrum.imag**2).astype(np.float32)


def spectrum_features(mono, sample_rate: int) -> dict[str, Any]:  # noqa: ANN001
    """Per-frame band power, total power per bin and chroma."""
    np, _, _ = _require_extra()
    freqs = np.fft.rfftfreq(SPECTRUM_FFT, 1 / sample_rate)
    band_masks = [(freqs >= lo) & (freqs < hi) for _, lo, hi in BANDS]
    frame_count = max(1, 1 + (len(mono) - 1) // SPECTRUM_HOP)
    band_frames = np.zeros((len(BANDS), frame_count))
    bin_power = np.zeros(len(freqs))
    for first, power in _power_frames(np, mono, SPECTRUM_FFT, SPECTRUM_HOP):
        for row, mask in enumerate(band_masks):
            band_frames[row, first : first + len(power)] = power[:, mask].sum(axis=1)
        bin_power += power.sum(axis=0)

    pitched = (freqs >= 40.0) & (freqs <= 5000.0)
    pitch_class = (np.round(12 * np.log2(freqs[pitched] / 440.0)).astype(int) + 9) % 12
    chroma = np.bincount(pitch_class, weights=np.sqrt(bin_power[pitched]), minlength=12)
    return {"freqs": freqs, "band_frames": band_frames, "bin_power": bin_power, "chroma": chroma}


def estimate_tempo(mono, sample_rate: int) -> float:  # noqa: ANN001
    """Tempo from the autocorrelation of positive spectral flux, with harmonics
    (lags x1, x2, x4) summed so that a bar-length pulse confirms the beat."""
    np, _, _ = _require_extra()
    flux_parts = []
    previous = None
    for _, power in _power_frames(np, mono, ONSET_FFT, ONSET_HOP):
        magnitude = np.log1p(np.sqrt(power))
        joined = magnitude if previous is None else np.vstack((previous[-1:], magnitude))
        flux_parts.append(np.maximum(np.diff(joined, axis=0), 0).sum(axis=1))
        previous = magnitude
    flux = np.concatenate(flux_parts)
    flux = flux - flux.mean()
    spectrum = np.fft.rfft(flux, n=2 * len(flux))
    autocorrelation = np.fft.irfft(spectrum.real**2 + spectrum.imag**2)[: len(flux)]
    frame_rate = sample_rate / ONSET_HOP
    candidates = np.arange(TEMPO_RANGE[0], TEMPO_RANGE[1], 0.05)
    lags = 60.0 * frame_rate / candidates
    score = sum(
        np.interp(multiple * lags, np.arange(len(autocorrelation)), autocorrelation)
        for multiple in (1, 2, 4)
    )
    return _round(candidates[int(np.argmax(score))])


def estimate_key(chroma) -> list[dict[str, Any]]:  # noqa: ANN001
    np, _, _ = _require_extra()
    scored = []
    for tonic in range(12):
        rolled = np.roll(chroma, -tonic)
        for mode, profile in (("minor", MINOR_PROFILE), ("major", MAJOR_PROFILE)):
            r = float(np.corrcoef(rolled, profile)[0, 1])
            scored.append((r, f"{NOTE_NAMES[tonic]} {mode}"))
    scored.sort(reverse=True)
    return [{"key": key, "r": _round(r, 2)} for r, key in scored[:3]]


# --- stereo and low end -----------------------------------------------------


def _lowpass(audio, sample_rate: int, hz: float):  # noqa: ANN001, ANN202
    _, _, signal = _require_extra()
    sos = signal.butter(4, hz, "low", fs=sample_rate, output="sos")
    return signal.sosfilt(sos, audio, axis=0)


def _correlation(np, left, right) -> float:  # noqa: ANN001
    denominator = float(np.sqrt((left**2).sum() * (right**2).sum()))
    return _round(float((left * right).sum()) / denominator, 2) if denominator else 1.0


def _side_vs_mid(np, audio) -> float:  # noqa: ANN001
    mid = (audio[:, 0] + audio[:, 1]) / 2
    side = (audio[:, 0] - audio[:, 1]) / 2
    return _round(_db(np, float((side**2).mean())) - _db(np, float((mid**2).mean())))


def low_end_punch(mono, sample_rate: int) -> float | None:  # noqa: ANN001
    np, _, _ = _require_extra()
    low = _lowpass(mono, sample_rate, 100.0)
    frame = int(sample_rate * 0.01)
    frames = low[: len(low) // frame * frame].reshape(-1, frame)
    rms = np.sqrt((frames**2).mean(axis=1))
    rms = rms[rms > 1e-5]
    if len(rms) < 10:
        return None
    return _round(20 * np.log10(np.percentile(rms, 95) / np.percentile(rms, 20)))


# --- report -----------------------------------------------------------------


def _bar_grid(
    metadata: dict[str, Any], bpm: float | None, start_bar: int | None, estimated: float
) -> dict[str, Any]:
    tempo = bpm or metadata.get("tempo") or estimated
    source = "argument" if bpm else "capture" if metadata.get("tempo") else "estimate"
    numerator, denominator = (
        int(x) for x in metadata.get("signature", DEFAULT_SIGNATURE).split("/")
    )
    return {
        "tempo": float(tempo),
        "source": source,
        "bar_seconds": numerator * 4 / denominator * 60 / float(tempo),
        "first_bar": start_bar or int(metadata.get("start_bar", 1)),
    }


def _sections(np, audio, weighted, sample_rate, spectrum, grid, bars_per_row):  # noqa: ANN001, ANN202
    sections = []
    row_seconds = grid["bar_seconds"] * bars_per_row
    duration = len(audio) / sample_rate
    band_frames = spectrum["band_frames"]
    for row, start in enumerate(np.arange(0.0, duration - 0.5, row_seconds)):
        a = int(start * sample_rate)
        b = int(min(len(audio), (start + row_seconds) * sample_rate))
        f0 = a // SPECTRUM_HOP
        f1 = max(f0 + 1, b // SPECTRUM_HOP)
        first = grid["first_bar"] + row * bars_per_row
        sections.append(
            {
                "bars": f"{first}-{first + bars_per_row - 1}",
                "lufs": integrated_lufs(weighted[a:b], sample_rate),
                "peak": _amp_db(np, np.abs(audio[a:b]).max()),
                "width": _side_vs_mid(np, audio[a:b]),
                **{
                    name: _db(np, float(band_frames[i, f0:f1].mean()) / SPECTRUM_FFT)
                    for i, (name, _, _) in enumerate(BANDS)
                },
            }
        )
    return sections


def analyze_file(
    path: Path,
    *,
    bpm: float | None = None,
    start_bar: int | None = None,
    bars_per_row: int = 8,
) -> dict[str, Any]:
    np, _, _ = _require_extra()
    audio, sample_rate = load_audio(path)
    mono = audio.mean(axis=1)
    metadata_path = capture_metadata_path(path)
    metadata = (
        json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.is_file() else {}
    )

    weighted = k_weight(audio.astype(np.float64), sample_rate)
    spectrum = spectrum_features(mono, sample_rate)
    freqs, bin_power = spectrum["freqs"], spectrum["bin_power"]
    total_power = float(bin_power.sum())
    sample_peak = float(np.abs(audio).max())
    peak_true = true_peak(audio)
    rms = _db(np, float((audio.astype(np.float64) ** 2).mean()))
    lufs = integrated_lufs(weighted, sample_rate)
    estimated = estimate_tempo(mono, sample_rate)
    grid = _bar_grid(metadata, bpm, start_bar, estimated)

    return {
        "file": str(path),
        "duration_s": _round(len(audio) / sample_rate),
        "sample_rate": sample_rate,
        "loudness": {
            "lufs": lufs,
            "short_term_max": max_short_term_lufs(weighted, sample_rate),
            "true_peak": _amp_db(np, peak_true),
            "sample_peak": _amp_db(np, sample_peak),
            "rms": rms,
            "plr": _round(_amp_db(np, peak_true) - lufs),
            "crest": _round(_amp_db(np, sample_peak) - rms),
            "clipped": int((np.abs(audio) >= CLIP_LEVEL).sum()),
        },
        "bands": {
            name: _db(np, float(bin_power[(freqs >= lo) & (freqs < hi)].sum()) / total_power)
            if total_power
            else SILENCE_DB
            for name, lo, hi in BANDS
        },
        "centroid_hz": int(round(float((freqs * bin_power).sum()) / total_power))
        if total_power
        else 0,
        "stereo": {
            "correlation": _correlation(np, audio[:, 0], audio[:, 1]),
            "side_vs_mid": _side_vs_mid(np, audio),
            "low_correlation": _correlation(np, *_lowpass(audio, sample_rate, 120.0).T),
        },
        "low_end_punch": low_end_punch(mono, sample_rate),
        "tempo": {"used": grid["tempo"], "source": grid["source"], "estimated": estimated},
        "key": estimate_key(spectrum["chroma"]),
        "capture": metadata or None,
        "sections": _sections(np, audio, weighted, sample_rate, spectrum, grid, bars_per_row),
    }


def summary_value(result: dict[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = result
    for key in path:
        value = value[key]
    return value


def compare_results(result: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    """Summary readings of both files and their difference (this - reference)."""
    rows = []
    for label, path in SUMMARY_FIELDS:
        a, b = summary_value(result, path), summary_value(reference, path)
        diff = _round(a - b) if a is not None and b is not None else None
        rows.append({"reading": label, "this": a, "reference": b, "diff": diff})
    return {"reference_file": reference["file"], "reference_key": reference["key"], "rows": rows}


def format_report(result: dict[str, Any]) -> str:
    tempo = result["tempo"]
    lines = [
        f"{result['file']}  {result['duration_s']} s  {result['sample_rate']} Hz  "
        f"tempo {tempo['used']:g} ({tempo['source']})",
        "key: " + ", ".join(f"{k['key']} (r {k['r']})" for k in result["key"]),
    ]
    comparison = result.get("comparison")
    if comparison:
        lines.append(
            f"{'':<24}{'this':>9}{'ref':>9}{'diff':>9}   ref = {comparison['reference_file']}"
        )
        for row in comparison["rows"]:
            diff = "" if row["diff"] is None else row["diff"]
            lines.append(
                f"  {row['reading']:<22}{row['this']!s:>9}{row['reference']!s:>9}{diff!s:>9}"
            )
        lines.append(f"ref key: {comparison['reference_key'][0]['key']}")
    else:
        for label, path in SUMMARY_FIELDS:
            lines.append(f"  {label:<22} {summary_value(result, path)}")
    columns = ["bars", "lufs", "peak", "width", *(name for name, _, _ in BANDS)]
    lines.append("")
    lines.append("sections (dB; band columns = mean band level, comparable down the table)")
    lines.append("  " + "".join(f"{c:>9}" for c in columns))
    for section in result["sections"]:
        lines.append("  " + "".join(f"{section[c]!s:>9}" for c in columns))
    return "\n".join(lines)
