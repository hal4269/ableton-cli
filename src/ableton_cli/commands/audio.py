from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from ..audio_analysis import analyze_file, compare_results, format_report
from ..audio_capture import RESAMPLING, capture_audio
from ..errors import AppError, ErrorCode, ExitCode
from ..runtime import execute_command, get_client
from ._validation import require_non_empty_string, require_positive_float

audio_app = typer.Typer(
    help="Record what Live plays and analyse audio files (needs the 'audio' extra)",
    no_args_is_help=True,
)


def _require_positive_int(name: str, value: int | None) -> int | None:
    if value is not None and value < 1:
        raise AppError(
            error_code=ErrorCode.INVALID_ARGUMENT,
            message=f"{name} must be >= 1, got {value}",
            hint=f"Pass {name} as a positive integer.",
            exit_code=ExitCode.INVALID_ARGUMENT,
        )
    return value


@audio_app.command("capture")
def audio_capture(
    ctx: typer.Context,
    out: Annotated[Path, typer.Argument(help="WAV file to write (plus <out>.json metadata)")],
    start_bar: Annotated[int, typer.Option("--start-bar", help="First bar, 1-based")] = 1,
    bars: Annotated[
        int | None,
        typer.Option("--bars", help="Number of bars (default: to the arrangement end)"),
    ] = None,
    source: Annotated[
        str,
        typer.Option("--source", help="'Resampling' (main output) or a track name"),
    ] = RESAMPLING,
) -> None:
    """Record the Arrangement in real time via a temporary audio track, then delete it."""

    def _run() -> dict[str, object]:
        valid_start = _require_positive_int("--start-bar", start_bar)
        valid_bars = _require_positive_int("--bars", bars)
        valid_source = require_non_empty_string(
            "source", source, hint="Pass 'Resampling' or a track name."
        )
        return capture_audio(
            get_client(ctx),
            out=out,
            start_bar=valid_start,
            bars=valid_bars,
            source=valid_source,
        )

    execute_command(
        ctx,
        command="audio capture",
        args={"out": str(out), "start_bar": start_bar, "bars": bars, "source": source},
        action=_run,
    )


@audio_app.command("analyze")
def audio_analyze(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="Audio file (WAV, AIFF, FLAC, OGG)")],
    compare: Annotated[
        Path | None,
        typer.Option("--compare", help="Reference file; adds a this/ref/diff table"),
    ] = None,
    bpm: Annotated[
        float | None,
        typer.Option("--bpm", help="Tempo for the bar grid (default: capture metadata)"),
    ] = None,
    start_bar: Annotated[
        int | None, typer.Option("--start-bar", help="Bar number at the file start")
    ] = None,
    bars_per_row: Annotated[int, typer.Option("--bars-per-row", help="Bars per section row")] = 8,
) -> None:
    """Loudness, dynamics, band balance, stereo, low end, tempo, key and sections."""

    def _run() -> dict[str, object]:
        valid_bpm = (
            None
            if bpm is None
            else require_positive_float("bpm", bpm, hint="Pass a tempo above 0.")
        )
        rows = _require_positive_int("--bars-per-row", bars_per_row)
        result = analyze_file(
            file,
            bpm=valid_bpm,
            start_bar=_require_positive_int("--start-bar", start_bar),
            bars_per_row=rows,
        )
        if compare is not None:
            reference = analyze_file(compare, bars_per_row=rows)
            result["comparison"] = compare_results(result, reference)
        return result

    execute_command(
        ctx,
        command="audio analyze",
        args={
            "file": str(file),
            "compare": None if compare is None else str(compare),
            "bpm": bpm,
            "start_bar": start_bar,
            "bars_per_row": bars_per_row,
        },
        action=_run,
        human_formatter=format_report,
    )


def register(app: typer.Typer) -> None:
    app.add_typer(audio_app, name="audio")
