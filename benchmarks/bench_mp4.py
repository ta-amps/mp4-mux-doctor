#!/usr/bin/env python3
"""Reproducible live benchmark for mp4-mux-doctor using dynamically generated FFmpeg & BMFF fixtures."""

from __future__ import annotations

import json
import platform
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mp4_mux_doctor.audit import AuditPolicy, audit_mp4
from mp4_mux_doctor.bmff import inspect_mp4
from mp4_mux_doctor.loudness import find_ffmpeg, measure_loudness
from mp4_mux_doctor.remux import remux_faststart


def _ffmpeg(args: List[str]) -> None:
    ff = find_ffmpeg()
    p = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y"] + args, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr)


def _ffmpeg_version() -> str:
    ff = find_ffmpeg()
    p = subprocess.run([ff, "-version"], capture_output=True, text=True)
    return p.stdout.splitlines()[0] if p.stdout else "unknown"


def _make_vfr_synthetic_mp4(path: Path) -> None:
    def box(t: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), t) + payload

    def fbox(t: bytes, v: int, f: int, body: bytes) -> bytes:
        return box(t, struct.pack(">I", (v << 24) | f) + body)

    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp41")
    mvhd = fbox(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, 1000, 4000) + b"\x00" * 80)
    tkhd = fbox(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, 1, 0, 4000) + b"\x00" * 52 + struct.pack(">II", 320 << 16, 180 << 16))
    mdhd = fbox(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 24000, 96000, 0x55C4, 0))
    hdlr = fbox(b"hdlr", 0, 0, b"\x00\x00\x00\x00vide" + b"\x00" * 12 + b"VideoHandler\x00")
    stsd = fbox(b"stsd", 0, 0, struct.pack(">I", 1) + box(b"avc1", b"\x00" * 24 + struct.pack(">HH", 320, 180) + b"\x00" * 20))
    # 60 frames @ 1000 ticks (24fps), 24 frames @ 500 ticks (48fps), 16 frames @ 1500 ticks (16fps) = 96000 ticks (4.000s)
    stts = fbox(b"stts", 0, 0, struct.pack(">IIIIIII", 3, 60, 1000, 24, 500, 16, 1500))
    stsz = fbox(b"stsz", 0, 0, struct.pack(">II", 512, 100))
    trak_v = box(b"trak", tkhd + box(b"mdia", mdhd + hdlr + box(b"minf", box(b"stbl", stsd + stts + stsz))))

    tkhd_a = fbox(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, 2, 0, 4000) + b"\x00" * 60)
    mdhd_a = fbox(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 48000, 192000, 0x55C4, 0))
    hdlr_a = fbox(b"hdlr", 0, 0, b"\x00\x00\x00\x00soun" + b"\x00" * 12 + b"SoundHandler\x00")
    stsd_a = fbox(b"stsd", 0, 0, struct.pack(">I", 1) + box(b"mp4a", b"\x00" * 16 + struct.pack(">HHHH", 2, 16, 0, 0) + struct.pack(">I", 48000 << 16)))
    stts_a = fbox(b"stts", 0, 0, struct.pack(">III", 1, 188, 1024))
    stsz_a = fbox(b"stsz", 0, 0, struct.pack(">II", 256, 188))
    trak_a = box(b"trak", tkhd_a + box(b"mdia", mdhd_a + hdlr_a + box(b"minf", box(b"stbl", stsd_a + stts_a + stsz_a))))

    moov = box(b"moov", mvhd + trak_v + trak_a)
    mdat = box(b"mdat", b"\x00" * 2048)
    path.write_bytes(ftyp + moov + mdat)


def run_benchmark() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # 24-second 640x360 CFR MP4 with moov-at-end (non-faststart)
        moov_end = tmp / "master_24s_moov_end.mp4"
        _ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=24",
                "-f", "lavfi", "-i", "aevalsrc=0.20*sin(2*PI*1000*t)|0.20*sin(2*PI*1000*t):s=48000:d=24",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                str(moov_end),
            ]
        )

        # Zero-reencode faststart remux
        fixed = tmp / "master_24s_faststart.mp4"
        remux_res = remux_faststart(moov_end, fixed, faststart=True)

        # Pure-Python BMFF inspection latency benchmark (50 iterations on 24s MP4)
        times_ms: List[float] = []
        for _ in range(50):
            t0 = time.perf_counter()
            inspect_mp4(fixed)
            times_ms.append((time.perf_counter() - t0) * 1000.0)
        median_parse_ms = round(statistics.median(times_ms), 3)
        parse_files_per_sec = round(1000.0 / median_parse_ms, 1) if median_parse_ms > 0 else 0.0

        # 1-frame last-sample truncation (575 video frames = 23.959s vs 24.000s audio)
        trunc_mp4 = tmp / "trunc_1frame.mp4"
        v_short = tmp / "v_575.mp4"
        a_full = tmp / "a_24s.m4a"
        _ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24",
                "-frames:v", "575",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(v_short),
            ]
        )
        _ffmpeg(
            [
                "-f", "lavfi", "-i", "aevalsrc=0.20*sin(2*PI*1000*t)|0.20*sin(2*PI*1000*t):s=48000:d=24",
                "-c:a", "aac", "-b:a", "128k",
                str(a_full),
            ]
        )
        _ffmpeg(
            [
                "-i", str(v_short),
                "-i", str(a_full),
                "-c", "copy",
                "-movflags", "+faststart",
                str(trunc_mp4),
            ]
        )

        # Quiet -20.0 LUFS fixture
        quiet_mp4 = tmp / "quiet_20lufs.mp4"
        _ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=4",
                "-f", "lavfi", "-i", "aevalsrc=0.10*sin(2*PI*1000*t)|0.10*sin(2*PI*1000*t):s=48000:d=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(quiet_mp4),
            ]
        )

        # Hot > -1.0 dBTP True Peak fixture
        hot_mp4 = tmp / "hot_tp.mp4"
        _ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=4",
                "-f", "lavfi", "-i", "aevalsrc=0.95*sin(2*PI*1000*t)|0.95*sin(2*PI*1000*t):s=48000:d=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(hot_mp4),
            ]
        )

        # Video-only missing audio fixture
        no_audio_mp4 = tmp / "video_only.mp4"
        _ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=2",
                "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(no_audio_mp4),
            ]
        )

        # VFR stts tick variance fixture
        vfr_mp4 = tmp / "vfr_stts.mp4"
        _make_vfr_synthetic_mp4(vfr_mp4)

        pol_full = AuditPolicy(check_loudness=True)
        rep_clean = audit_mp4(fixed, policy=pol_full)
        rep_moov = audit_mp4(moov_end, policy=AuditPolicy(check_loudness=False))
        rep_trunc = audit_mp4(trunc_mp4, policy=AuditPolicy(check_loudness=False))
        rep_quiet = audit_mp4(quiet_mp4, policy=pol_full)
        rep_hot = audit_mp4(hot_mp4, policy=pol_full)
        rep_no_audio = audit_mp4(no_audio_mp4, policy=AuditPolicy(check_loudness=False))
        rep_vfr = audit_mp4(vfr_mp4, policy=AuditPolicy(check_loudness=False))

        defect_cases = [
            ("moov_after_mdat", rep_moov, "MOOV_AFTER_MDAT"),
            ("one_frame_truncation", rep_trunc, "AV_DURATION_MISMATCH"),
            ("vfr_stts_variance", rep_vfr, "VFR_STTS_VARIANCE"),
            ("quiet_lufs", rep_quiet, "LOUDNESS_OUT_OF_RANGE"),
            ("hot_true_peak", rep_hot, "TRUE_PEAK_EXCEEDED"),
            ("missing_audio_track", rep_no_audio, "MISSING_AUDIO_TRACK"),
        ]
        caught = sum(1 for _, rep, code in defect_cases if (not rep.ok) and code in {f.code for f in rep.findings})

        return {
            "python_version": platform.python_version(),
            "ffmpeg_version": _ffmpeg_version(),
            "bmff_parser_benchmark": {
                "fixture_duration_sec": 24.0,
                "fixture_size_bytes": remux_res.after_bytes,
                "iterations": 50,
                "median_parse_ms": median_parse_ms,
                "throughput_files_per_sec": parse_files_per_sec,
            },
            "faststart_remux": remux_res.to_dict(),
            "clean_master_audit": {
                "ok": rep_clean.ok,
                "findings": len(rep_clean.findings),
                "integrated_lufs": rep_clean.loudness.integrated_lufs if rep_clean.loudness else None,
                "true_peak_dbtp": rep_clean.loudness.true_peak_dbtp if rep_clean.loudness else None,
                "loudness_elapsed_ms": rep_clean.loudness.elapsed_ms if rep_clean.loudness else None,
                "av_drift_ms": rep_clean.av_drift_ms,
            },
            "defect_detection_matrix": {
                "caught": caught,
                "total": len(defect_cases),
                "one_frame_video_sec": rep_trunc.video_duration_sec,
                "one_frame_audio_sec": rep_trunc.audio_duration_sec,
                "one_frame_drift_ms": rep_trunc.av_drift_ms,
                "one_frame_stts_drift_ms": rep_trunc.stts_av_drift_ms,
                "vfr_unique_deltas": rep_vfr.inspection.video_tracks[0].stts.unique_deltas,
                "vfr_delta_ratio": rep_vfr.inspection.video_tracks[0].stts.delta_ratio,
                "vfr_jitter_ms": round(rep_vfr.inspection.video_tracks[0].stts.jitter_ms, 2),
                "quiet_lufs": rep_quiet.loudness.integrated_lufs if rep_quiet.loudness else None,
                "hot_true_peak_dbtp": rep_hot.loudness.true_peak_dbtp if rep_hot.loudness else None,
            },
        }


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2))
