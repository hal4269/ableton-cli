"""Record what Live plays to a WAV file (``audio capture``).

Composed from existing remote commands, so it needs no Remote Script change:

1. stop the transport, return to the Arrangement (``back_to_arranger``);
2. append a temporary audio track, input ``Resampling`` (the main output) or
   another track's ``Post Mixer`` signal, monitoring off, armed;
3. move the playhead to the start bar and fire the track's empty first slot,
   which starts the transport and the recording together;
4. poll the song position until the end bar, stop the slot and the transport;
5. always delete the track (found again by its stable ref, in case tracks were
   added or removed meanwhile), then copy the recorded file to the output path
   once Live has released it and write ``<out>.json`` (tempo, signature, bar
   range, source) next to it.

Recording runs in real time. Tempo changes during the range are followed (the
end is a song position, not a duration), but the metadata keeps the start tempo.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .audio_analysis import capture_metadata_path
from .errors import AppError, ErrorCode, ExitCode

RESAMPLING = "Resampling"
TRACK_INPUT_CHANNEL = "Post Mixer"
CAPTURE_TRACK_NAME = "Capture"
POLL_SECONDS = 0.05
FILE_SETTLE_TIMEOUT_S = 30.0


def _invalid(message: str, hint: str) -> AppError:
    return AppError(
        error_code=ErrorCode.INVALID_ARGUMENT,
        message=message,
        hint=hint,
        exit_code=ExitCode.INVALID_ARGUMENT,
    )


def _arrangement_end_beats(client: Any) -> float:
    clips = client.arrangement_clip_list(None)["clips"]
    if not clips:
        raise _invalid("The Arrangement is empty", "Pass --bars, or place clips first.")
    return max(float(c["start_time"]) + float(c["length"]) for c in clips)


def _current_index(client: Any, stable_ref: str) -> int:
    """Index of the capture track now: the user may add or remove tracks meanwhile."""
    for track in client.tracks_list()["tracks"]:
        if track["stable_ref"] == stable_ref:
            return int(track["index"])
    raise AppError(
        error_code=ErrorCode.INVALID_ARGUMENT,
        message=f"The capture track ({stable_ref}) is gone",
        hint="It was deleted while recording; nothing else was changed.",
        exit_code=ExitCode.INVALID_ARGUMENT,
    )


def _copy_when_ready(
    recorded: Path, out: Path, sleep: Callable[[float], None], clock: Callable[[], float]
) -> None:
    """Live finishes writing the WAV, and keeps it locked, shortly after the recording
    stops: wait until its size settles and it can be read."""
    deadline = clock() + FILE_SETTLE_TIMEOUT_S
    last_size = -1
    while clock() < deadline:
        size = recorded.stat().st_size if recorded.is_file() else -1
        if size > 0 and size == last_size:
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(recorded, out)
                return
            except PermissionError:
                pass
        last_size = size
        sleep(0.5)
    raise AppError(
        error_code=ErrorCode.TIMEOUT,
        message=f"The recorded file did not become readable: {recorded}",
        hint="Check Live's recording folder and disk space, then retry.",
        exit_code=ExitCode.TIMEOUT,
    )


def capture_audio(
    client: Any,
    *,
    out: Path,
    start_bar: int,
    bars: int | None,
    source: str,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    if out.suffix.lower() != ".wav":
        raise _invalid(f"Output must be a .wav file: {out}", "Pass a path ending in .wav.")

    info = client.song_info()
    tempo = float(info["tempo"])
    signature = info["signature"]
    beats_per_bar = signature["numerator"] * 4 / signature["denominator"]
    start = (start_bar - 1) * beats_per_bar
    if bars is None:
        bars = int(-(-(_arrangement_end_beats(client) - start) // beats_per_bar))
        if bars <= 0:
            raise _invalid(
                f"Bar {start_bar} is past the end of the Arrangement",
                "Pass a smaller --start-bar.",
            )
    end = start + bars * beats_per_bar

    client.transport_stop()
    client.back_to_arranger()
    track = int(client.create_audio_track(-1)["index"])
    stable_ref = client.tracks_list()["tracks"][track]["stable_ref"]
    ref = {"mode": "stable_ref", "stable_ref": stable_ref}
    try:
        client.set_track_name(ref, CAPTURE_TRACK_NAME)
        if source == RESAMPLING:
            client.track_routing_input_set(ref, RESAMPLING, None)
        else:
            client.track_routing_input_set(ref, source, TRACK_INPUT_CHANNEL)
        client.track_monitoring_set(ref, "off")
        client.track_arm_set(ref, True)
        client.transport_position_set(start)

        client.fire_clip(track, 0)
        while float(client.song_info()["current_time"]) < end:
            sleep(POLL_SECONDS)
        track = _current_index(client, stable_ref)
        client.stop_clip(track, 0)
        client.transport_stop()
        recorded = Path(client.clip_file_path_get(track, 0)["file_path"])
    finally:
        client.track_arm_set(ref, False)
        client.tracks_delete(_current_index(client, stable_ref))
        client.transport_position_set(start)
    _copy_when_ready(recorded, out, sleep, clock)

    metadata = {
        "tempo": tempo,
        "signature": f"{signature['numerator']}/{signature['denominator']}",
        "start_bar": start_bar,
        "bars": bars,
        "source": source,
    }
    metadata_path = capture_metadata_path(out)
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return {
        "file": str(out),
        "metadata_file": str(metadata_path),
        "recorded_from": str(recorded),
        "seconds": round(bars * beats_per_bar * 60 / tempo, 1),
        **metadata,
    }
