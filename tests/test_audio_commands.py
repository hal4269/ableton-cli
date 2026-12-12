from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import soundfile

from ableton_cli.audio_analysis import analyze_file, compare_results, format_report
from ableton_cli.audio_capture import CAPTURE_TRACK_NAME, capture_audio
from ableton_cli.errors import AppError

SR = 44100
CAPTURE_REF = {"mode": "stable_ref", "stable_ref": "track:99"}


def _write(path: Path, audio: np.ndarray) -> Path:
    soundfile.write(str(path), audio.astype(np.float32), SR, subtype="FLOAT")
    return path


def _kicks(bpm: float, bars: int) -> np.ndarray:
    beat = 60.0 / bpm
    out = np.zeros(int(SR * beat * 4 * bars))
    k = np.arange(int(0.25 * SR))
    sweep = np.sin(2 * np.pi * np.cumsum(45 + 110 * np.exp(-k / SR * 30)) / SR)
    hit = 0.8 * sweep * np.exp(-k / SR * 9)
    for n in range(4 * bars):
        start = int(n * beat * SR)
        end = min(len(out), start + len(hit))
        out[start:end] += hit[: end - start]
    return out


def _tones(freqs: list[float], seconds: float, amplitude: float = 0.1) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return sum(amplitude * np.sin(2 * np.pi * f * t) for f in freqs)


def test_integrated_loudness_matches_bs1770_reference(tmp_path) -> None:
    # A full-scale 1 kHz sine in one channel measures -3.01 LUFS.
    sine = _tones([1000.0], 5.0, amplitude=1.0)
    path = _write(tmp_path / "sine.wav", np.stack([sine, np.zeros_like(sine)], axis=1))

    loudness = analyze_file(path)["loudness"]

    assert loudness["lufs"] == pytest.approx(-3.0, abs=0.1)
    assert loudness["sample_peak"] == pytest.approx(0.0, abs=0.1)


def test_tempo_bands_and_bar_grid_from_capture_metadata(tmp_path) -> None:
    kicks = _kicks(131.0, 8)
    path = _write(tmp_path / "kicks.wav", np.stack([kicks, kicks], axis=1))
    (tmp_path / "kicks.json").write_text(
        json.dumps({"tempo": 131.0, "signature": "4/4", "start_bar": 17, "bars": 8}),
        encoding="utf-8",
    )

    result = analyze_file(path, bars_per_row=4)

    assert result["tempo"]["estimated"] == pytest.approx(131.0, abs=0.5)
    assert (result["tempo"]["used"], result["tempo"]["source"]) == (131.0, "capture")
    assert [s["bars"] for s in result["sections"]] == ["17-20", "21-24"]
    assert max(result["bands"], key=result["bands"].get) in ("sub", "low")
    assert result["stereo"]["correlation"] == 1.0


def test_low_end_punch_drops_under_a_constant_sub(tmp_path) -> None:
    kicks = _kicks(130.0, 4)
    drone = kicks + _tones([50.0], len(kicks) / SR, amplitude=0.3)
    dry = analyze_file(_write(tmp_path / "dry.wav", np.stack([kicks, kicks], axis=1)))
    droned = analyze_file(_write(tmp_path / "drone.wav", np.stack([drone, drone], axis=1)))

    assert dry["low_end_punch"] > droned["low_end_punch"] + 6


def test_key_estimate_finds_a_minor(tmp_path) -> None:
    pad = _tones([110.0, 220.0, 261.63, 329.63, 440.0], 6.0)
    path = _write(tmp_path / "pad.wav", np.stack([pad, pad], axis=1))

    assert analyze_file(path, bpm=120.0)["key"][0]["key"] == "A minor"


def test_compare_against_itself_has_zero_differences(tmp_path) -> None:
    kicks = _kicks(128.0, 4)
    path = _write(tmp_path / "a.wav", np.stack([kicks, kicks * 0.5], axis=1))
    result = analyze_file(path)

    comparison = compare_results(result, analyze_file(path))
    result["comparison"] = comparison

    assert all(row["diff"] in (0, None) for row in comparison["rows"])
    assert "ref = " in format_report(result)


def test_analyze_rejects_missing_file(tmp_path) -> None:
    with pytest.raises(AppError) as error:
        analyze_file(tmp_path / "missing.wav")
    assert error.value.error_code.value == "INVALID_ARGUMENT"


def test_cli_audio_analyze_outputs_json_envelope(runner, cli_app, tmp_path) -> None:
    kicks = _kicks(130.0, 4)
    path = _write(tmp_path / "k.wav", np.stack([kicks, kicks], axis=1))

    result = runner.invoke(
        cli_app, ["--output", "json", "audio", "analyze", str(path), "--bpm", "130"]
    )

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "audio analyze"
    assert payload["result"]["tempo"]["used"] == 130.0
    assert len(payload["result"]["sections"]) == 1


class _CaptureClient:
    """Fakes Live: the song position advances by one beat per poll."""

    def __init__(self, recorded: Path, clips_end: float = 32.0, fail_on_fire: bool = False):
        self.recorded = recorded
        self.clips_end = clips_end
        self.fail_on_fire = fail_on_fire
        self.calls: list[tuple] = []
        self.position = 0.0
        self.capture_index = 5
        self.insert_track_while_recording = False

    def _log(self, *call):  # noqa: ANN002, ANN202
        self.calls.append(call)
        return {}

    def song_info(self):  # noqa: ANN201
        self.position += 1.0
        return {
            "tempo": 125.0,
            "signature": {"numerator": 4, "denominator": 4},
            "current_time": self.position,
        }

    def arrangement_clip_list(self, track):  # noqa: ANN001, ANN201
        return {"clips": [{"start_time": 0.0, "length": self.clips_end}]}

    def create_audio_track(self, index):  # noqa: ANN001, ANN201
        self._log("create_audio_track", index)
        return {"index": self.capture_index}

    def tracks_list(self):  # noqa: ANN201
        names = [f"user:{i}" for i in range(self.capture_index)] + ["track:99"]
        return {"tracks": [{"index": i, "stable_ref": ref} for i, ref in enumerate(names)]}

    def transport_position_set(self, beats):  # noqa: ANN001, ANN201
        self.position = beats
        return self._log("transport_position_set", beats)

    def fire_clip(self, track, clip):  # noqa: ANN001, ANN201
        if self.fail_on_fire:
            raise RuntimeError("boom")
        if self.insert_track_while_recording:
            self.capture_index += 1
        return self._log("fire_clip", track, clip)

    def clip_file_path_get(self, track, clip):  # noqa: ANN001, ANN201
        return {"file_path": str(self.recorded)}

    def __getattr__(self, name):  # noqa: ANN001, ANN204
        return lambda *args: self._log(name, *args)


def _no_sleep(_seconds: float) -> None:
    return None


def test_capture_records_range_copies_file_and_deletes_track(tmp_path) -> None:
    recorded = _write(tmp_path / "live.wav", np.zeros((SR, 2)))
    client = _CaptureClient(recorded)
    out = tmp_path / "captures" / "drop.wav"

    result = capture_audio(
        client, out=out, start_bar=3, bars=2, source="Resampling", sleep=_no_sleep
    )

    names = [call[0] for call in client.calls]
    assert names.index("create_audio_track") < names.index("fire_clip") < names.index("stop_clip")
    assert ("set_track_name", CAPTURE_REF, CAPTURE_TRACK_NAME) in client.calls
    assert ("track_routing_input_set", CAPTURE_REF, "Resampling", None) in (client.calls)
    assert ("track_monitoring_set", CAPTURE_REF, "off") in client.calls
    assert ("transport_position_set", 8.0) in client.calls
    assert names[-2:] == ["tracks_delete", "transport_position_set"]
    assert out.read_bytes() == recorded.read_bytes()
    metadata = json.loads((tmp_path / "captures" / "drop.json").read_text(encoding="utf-8"))
    assert metadata == {
        "tempo": 125.0,
        "signature": "4/4",
        "start_bar": 3,
        "bars": 2,
        "source": "Resampling",
    }
    assert result["seconds"] == pytest.approx(3.8, abs=0.05)


def test_capture_defaults_to_arrangement_end_and_routes_track_source(tmp_path) -> None:
    recorded = _write(tmp_path / "live.wav", np.zeros((SR, 2)))
    client = _CaptureClient(recorded, clips_end=30.0)

    result = capture_audio(
        client, out=tmp_path / "bass.wav", start_bar=1, bars=None, source="Bass", sleep=_no_sleep
    )

    assert result["bars"] == 8  # 30 beats rounds up to 8 bars of 4/4
    assert ("track_routing_input_set", CAPTURE_REF, "Bass", "Post Mixer") in (client.calls)


def test_capture_deletes_track_when_recording_fails(tmp_path) -> None:
    client = _CaptureClient(tmp_path / "unused.wav", fail_on_fire=True)

    with pytest.raises(RuntimeError):
        capture_audio(
            client,
            out=tmp_path / "x.wav",
            start_bar=1,
            bars=1,
            source="Resampling",
            sleep=_no_sleep,
        )

    assert ("tracks_delete", 5) in client.calls
    assert not (tmp_path / "x.wav").exists()


def test_capture_deletes_its_own_track_after_the_user_inserts_one(tmp_path) -> None:
    recorded = _write(tmp_path / "live.wav", np.zeros((SR, 2)))
    client = _CaptureClient(recorded)
    client.insert_track_while_recording = True

    capture_audio(
        client, out=tmp_path / "x.wav", start_bar=1, bars=1, source="Resampling", sleep=_no_sleep
    )

    assert ("tracks_delete", 6) in client.calls
    assert ("stop_clip", 6, 0) in client.calls


def test_capture_rejects_non_wav_output(tmp_path) -> None:
    with pytest.raises(AppError):
        capture_audio(
            _CaptureClient(tmp_path / "x.wav"),
            out=tmp_path / "x.mp3",
            start_bar=1,
            bars=1,
            source="Resampling",
        )
