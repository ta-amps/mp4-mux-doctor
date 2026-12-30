"""Zero-reencode atomic FFmpeg stream-copy remuxing with pure-Python BMFF before/after verification."""

from __future__ import annotations

import os
import secrets
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Optional

from .bmff import inspect_mp4
from .loudness import find_ffmpeg


class RemuxError(RuntimeError):
    """Raised when stream-copy remuxing fails or output verification does not match expectations."""


@dataclass
class RemuxResult:
    input_path: str
    output_path: str
    faststart_requested: bool
    shortest_requested: bool
    before_faststart: bool
    after_faststart: bool
    faststart_fixed: bool
    before_moov_offset: Optional[int]
    after_moov_offset: Optional[int]
    before_mdat_offset: Optional[int]
    after_mdat_offset: Optional[int]
    before_bytes: int
    after_bytes: int
    byte_delta: int
    video_samples_before: int
    video_samples_after: int
    audio_samples_before: int
    audio_samples_after: int
    video_duration_before_sec: float
    video_duration_after_sec: float
    duration_delta_ms: float
    elapsed_ms: float

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


def remux_faststart(
    input_path: os.PathLike[str] | str,
    output_path: os.PathLike[str] | str,
    faststart: bool = True,
    shortest: bool = False,
    overwrite: bool = False,
    ffmpeg_bin: Optional[str] = None,
    timeout_s: float = 180.0,
) -> RemuxResult:
    """Stream-copy (-c copy) an MP4 atomically with optional +faststart and pure-Python BMFF verification."""
    src = Path(input_path).resolve()
    dst = Path(output_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Input MP4 not found: {src}")
    if dst.exists() and not overwrite:
        raise FileExistsError(f"Output path already exists (pass overwrite=True): {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)

    before = inspect_mp4(src)
    ffmpeg = find_ffmpeg(ffmpeg_bin)
    tmp_out = dst.parent / f".{dst.stem}.remux.{os.getpid()}.{secrets.token_hex(4)}.mp4"

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-map",
        "0",
        "-c",
        "copy",
    ]
    if shortest:
        cmd.append("-shortest")
    if faststart:
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(tmp_out))

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        if proc.returncode != 0:
            raise RemuxError(f"ffmpeg remux failed (rc={proc.returncode}): {proc.stderr.strip()}")
        after = inspect_mp4(tmp_out)
        if faststart and not after.is_faststart:
            raise RemuxError(
                f"Remuxed output failed faststart verification: moov={after.moov_offset}, mdat={after.mdat_offset}"
            )
        os.replace(tmp_out, dst)
    except Exception:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    bv = before.video_tracks[0] if before.video_tracks else None
    av = after.video_tracks[0] if after.video_tracks else None
    ba = before.audio_tracks[0] if before.audio_tracks else None
    aa = after.audio_tracks[0] if after.audio_tracks else None

    v_dur_b = bv.stts.duration_sec if bv else 0.0
    v_dur_a = av.stts.duration_sec if av else 0.0

    return RemuxResult(
        input_path=str(src),
        output_path=str(dst),
        faststart_requested=faststart,
        shortest_requested=shortest,
        before_faststart=before.is_faststart,
        after_faststart=after.is_faststart,
        faststart_fixed=(not before.is_faststart and after.is_faststart),
        before_moov_offset=before.moov_offset,
        after_moov_offset=after.moov_offset,
        before_mdat_offset=before.mdat_offset,
        after_mdat_offset=after.mdat_offset,
        before_bytes=before.file_size,
        after_bytes=after.file_size,
        byte_delta=after.file_size - before.file_size,
        video_samples_before=bv.stts.sample_count if bv else 0,
        video_samples_after=av.stts.sample_count if av else 0,
        audio_samples_before=ba.stts.sample_count if ba else 0,
        audio_samples_after=aa.stts.sample_count if aa else 0,
        video_duration_before_sec=round(v_dur_b, 6),
        video_duration_after_sec=round(v_dur_a, 6),
        duration_delta_ms=round((v_dur_a - v_dur_b) * 1000.0, 3),
        elapsed_ms=round(elapsed_ms, 3),
    )
