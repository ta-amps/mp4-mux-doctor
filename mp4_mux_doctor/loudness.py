"""Portable FFmpeg binary discovery and EBU R128 integrated loudness / True Peak measurement."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Optional


class FFmpegNotFoundError(FileNotFoundError):
    """Raised when no usable ffmpeg binary can be located."""


class LoudnessError(RuntimeError):
    """Raised when ffmpeg ebur128 analysis fails or emits unparseable output."""


@dataclass
class LoudnessReport:
    file_path: str
    integrated_lufs: float
    threshold_lufs: float
    lra_lu: float
    lra_low_lufs: Optional[float]
    lra_high_lufs: Optional[float]
    true_peak_dbtp: float
    elapsed_ms: float
    ffmpeg_path: str

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


def find_ffmpeg(override: Optional[str] = None) -> str:
    """Locate an executable ffmpeg binary via override, env var, PATH, or standard user/system dirs."""
    candidates = []
    if override:
        candidates.append(override)
    env_bin = os.environ.get("MP4_MUX_DOCTOR_FFMPEG")
    if env_bin:
        candidates.append(env_bin)

    which_hit = shutil.which("ffmpeg")
    if which_hit:
        candidates.append(which_hit)

    home = Path.home()
    candidates.extend(
        [
            str(home / "bin" / "ffmpeg"),
            str(home / ".local" / "bin" / "ffmpeg"),
            "/opt/homebrew/bin/ffmpeg",
            "/usr/local/bin/ffmpeg",
            "/usr/bin/ffmpeg",
        ]
    )

    for cand in candidates:
        p = Path(cand)
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)

    raise FFmpegNotFoundError(
        "Could not locate an executable 'ffmpeg' binary. Install ffmpeg on PATH or set MP4_MUX_DOCTOR_FFMPEG."
    )


_RE_SUMMARY = re.compile(r"Summary:\s*(.*)", re.DOTALL)
_RE_INTEGRATED = re.compile(r"Integrated loudness:\s*I:\s*([+-]?\d+(?:\.\d+)?|-inf)\s*LUFS\s*Threshold:\s*([+-]?\d+(?:\.\d+)?|-inf)\s*LUFS", re.DOTALL)
_RE_LRA = re.compile(
    r"Loudness range:\s*LRA:\s*([+-]?\d+(?:\.\d+)?)\s*LU(?:\s*Threshold:\s*[+-]?\d+(?:\.\d+)?\s*LUFS\s*LRA low:\s*([+-]?\d+(?:\.\d+)?)\s*LUFS\s*LRA high:\s*([+-]?\d+(?:\.\d+)?)\s*LUFS)?",
    re.DOTALL,
)
_RE_TRUE_PEAK = re.compile(r"True peak:\s*Peak:\s*([+-]?\d+(?:\.\d+)?|-inf)\s*dBFS", re.DOTALL)


def _parse_float(token: str) -> float:
    if token.strip().lower() == "-inf":
        return float("-inf")
    return float(token)


def measure_loudness(
    path: os.PathLike[str] | str,
    ffmpeg_bin: Optional[str] = None,
    timeout_s: float = 120.0,
) -> LoudnessReport:
    """Measure EBU R128 integrated loudness (LUFS), LRA (LU), and True Peak (dBTP) via ffmpeg ebur128."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"MP4 file not found: {file_path}")

    ffmpeg = find_ffmpeg(ffmpeg_bin)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-i",
        str(file_path),
        "-vn",
        "-sn",
        "-dn",
        "-filter_complex",
        "ebur128=peak=true",
        "-f",
        "null",
        "-",
    ]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        raise LoudnessError(f"ffmpeg ebur128 failed (rc={proc.returncode}): {proc.stderr[-400:].strip()}")

    m_sum = _RE_SUMMARY.search(proc.stderr)
    if not m_sum:
        raise LoudnessError("ffmpeg ebur128 output did not include a Summary block (file may lack audio)")
    summary_text = m_sum.group(1)

    m_i = _RE_INTEGRATED.search(summary_text)
    m_lra = _RE_LRA.search(summary_text)
    m_tp = _RE_TRUE_PEAK.search(summary_text)
    if not (m_i and m_lra and m_tp):
        raise LoudnessError(f"Unable to parse ebur128 summary metrics:\n{summary_text[:400]}")

    return LoudnessReport(
        file_path=str(file_path),
        integrated_lufs=_parse_float(m_i.group(1)),
        threshold_lufs=_parse_float(m_i.group(2)),
        lra_lu=_parse_float(m_lra.group(1)),
        lra_low_lufs=_parse_float(m_lra.group(2)) if m_lra.group(2) is not None else None,
        lra_high_lufs=_parse_float(m_lra.group(3)) if m_lra.group(3) is not None else None,
        true_peak_dbtp=_parse_float(m_tp.group(1)),
        elapsed_ms=round(elapsed_ms, 3),
        ffmpeg_path=Path(ffmpeg).name,
    )
