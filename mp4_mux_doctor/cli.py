"""CLI entry point for mp4-mux-doctor (inspect, audit, remux, loudness)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from .audit import AuditPolicy, audit_mp4
from .bmff import inspect_mp4
from .loudness import measure_loudness
from .remux import remux_faststart


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mp4-mux-doctor",
        description="Pure-Python ISO BMFF MP4 container inspector, delivery auditor, loudness analyzer, and faststart remuxer.",
    )
    p.add_argument("--ffmpeg", default=None, help="Optional explicit path to ffmpeg binary")
    sub = p.add_subparsers(dest="command", required=True)

    sp_insp = sub.add_parser("inspect", help="Inspect MP4 ISO BMFF atoms purely in Python (no ffprobe)")
    sp_insp.add_argument("file", help="Path to MP4/M4A/MOV file")
    sp_insp.add_argument("--json", action="store_true", help="Emit JSON output")

    sp_aud = sub.add_parser("audit", help="Audit an MP4 against production faststart, CFR, A/V drift, and loudness rules")
    sp_aud.add_argument("file", help="Path to MP4 file")
    sp_aud.add_argument("--loudness", action="store_true", help="Run EBU R128 loudness and True Peak checks via ffmpeg")
    sp_aud.add_argument("--target-lufs", type=float, default=-14.0, help="Target integrated loudness in LUFS (default: -14.0)")
    sp_aud.add_argument("--lufs-tol", type=float, default=1.5, help="Allowed +/- LU window around target (default: 1.5)")
    sp_aud.add_argument("--max-tp", type=float, default=-1.0, help="Maximum True Peak ceiling in dBTP (default: -1.0)")
    sp_aud.add_argument("--max-drift-ms", type=float, default=40.0, help="Maximum allowed A/V duration drift in ms (default: 40.0)")
    sp_aud.add_argument("--max-vfr-ratio", type=float, default=1.02, help="Maximum stts max/min tick ratio for CFR (default: 1.02)")
    sp_aud.add_argument("--allow-vfr", action="store_true", help="Do not fail on variable stts frame ticks")
    sp_aud.add_argument("--no-require-faststart", action="store_true", help="Do not fail if moov follows mdat")
    sp_aud.add_argument("--no-require-audio", action="store_true", help="Allow video-only MP4 files")
    sp_aud.add_argument("--no-require-video", action="store_true", help="Allow audio-only MP4/M4A files")
    sp_aud.add_argument("--max-gop", type=int, default=None, help="Optional warning threshold for max GOP interval in frames")
    sp_aud.add_argument("--json", action="store_true", help="Emit JSON output")

    sp_remux = sub.add_parser("remux", help="Zero-reencode stream-copy remux with +faststart and BMFF verification")
    sp_remux.add_argument("input", help="Input MP4 file")
    sp_remux.add_argument("output", help="Output MP4 file")
    sp_remux.add_argument("--faststart", action="store_true", default=True, help="Move moov before mdat (default: enabled)")
    sp_remux.add_argument("--no-faststart", dest="faststart", action="store_false", help="Disable +faststart movflag")
    sp_remux.add_argument("--shortest", action="store_true", help="Pass -shortest to trim trailing track overhang")
    sp_remux.add_argument("--overwrite", action="store_true", help="Overwrite existing output path atomically")
    sp_remux.add_argument("--json", action="store_true", help="Emit JSON output")

    sp_loud = sub.add_parser("loudness", help="Measure EBU R128 integrated loudness (LUFS), LRA, and True Peak (dBTP)")
    sp_loud.add_argument("file", help="Path to MP4/M4A file")
    sp_loud.add_argument("--json", action="store_true", help="Emit JSON output")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "inspect":
            insp = inspect_mp4(args.file)
            if args.json:
                print(json.dumps(insp.to_dict(), indent=2))
            else:
                print(f"File: {insp.file_path} ({insp.file_size:,} bytes)")
                print(
                    f"Brand: {insp.major_brand} (compat: {', '.join(insp.compatible_brands)}) | "
                    f"faststart={insp.is_faststart} (moov@{insp.moov_offset}, mdat@{insp.mdat_offset})"
                )
                print(f"Movie header (mvhd v{insp.mvhd_version}): {insp.mvhd_duration_sec:.6f}s (timescale={insp.mvhd_timescale})")
                for tr in insp.tracks:
                    print(
                        f"  Track #{tr.track_id} [{tr.handler_type}/{tr.codec}]: "
                        f"stts_dur={tr.stts.duration_sec:.6f}s samples={tr.stts.sample_count} "
                        f"unique_deltas={tr.stts.unique_deltas} ratio={tr.stts.delta_ratio:.3f}x "
                        f"ctts={'yes' if tr.ctts.present else 'no'}"
                    )
            return 0

        if args.command == "audit":
            pol = AuditPolicy(
                require_faststart=not args.no_require_faststart,
                require_video=not args.no_require_video,
                require_audio=not args.no_require_audio,
                require_cfr=not args.allow_vfr,
                max_vfr_delta_ratio=args.max_vfr_ratio,
                max_av_drift_ms=args.max_drift_ms,
                check_loudness=args.loudness,
                target_lufs=args.target_lufs,
                lufs_tolerance_lu=args.lufs_tol,
                max_true_peak_dbtp=args.max_tp,
                max_gop_frames=args.max_gop,
            )
            rep = audit_mp4(args.file, policy=pol, ffmpeg_bin=args.ffmpeg)
            if args.json:
                print(json.dumps(rep.to_dict(), indent=2))
            else:
                status = "PASS" if rep.ok else "FAIL"
                print(f"[{status}] {rep.file_path} (errors={rep.error_count}, warnings={rep.warning_count})")
                for f in rep.findings:
                    print(f"  - {f.severity.upper()} {f.code}: {f.message}")
                if rep.loudness:
                    print(
                        f"  Loudness: I={rep.loudness.integrated_lufs:.1f} LUFS, "
                        f"LRA={rep.loudness.lra_lu:.1f} LU, TP={rep.loudness.true_peak_dbtp:.1f} dBTP"
                    )
            return 0 if rep.ok else 2

        if args.command == "remux":
            res = remux_faststart(
                args.input,
                args.output,
                faststart=args.faststart,
                shortest=args.shortest,
                overwrite=args.overwrite,
                ffmpeg_bin=args.ffmpeg,
            )
            if args.json:
                print(json.dumps(res.to_dict(), indent=2))
            else:
                print(
                    f"Remuxed {res.input_path} -> {res.output_path} in {res.elapsed_ms:.2f} ms | "
                    f"faststart {res.before_faststart} -> {res.after_faststart} "
                    f"(moov {res.before_moov_offset} -> {res.after_moov_offset}, "
                    f"bytes {res.before_bytes} -> {res.after_bytes}, "
                    f"video_samples={res.video_samples_before}->{res.video_samples_after})"
                )
            return 0

        if args.command == "loudness":
            rep = measure_loudness(args.file, ffmpeg_bin=args.ffmpeg)
            if args.json:
                print(json.dumps(rep.to_dict(), indent=2))
            else:
                print(
                    f"I={rep.integrated_lufs:.1f} LUFS | LRA={rep.lra_lu:.1f} LU | "
                    f"TruePeak={rep.true_peak_dbtp:.1f} dBTP ({rep.elapsed_ms:.1f} ms)"
                )
            return 0

    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 0
