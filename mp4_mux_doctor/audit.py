"""Production MP4 delivery audit engine built on pure-Python ISO BMFF inspection and optional EBU R128 checks."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

from .bmff import MP4Inspection, TrackInfo, inspect_mp4
from .loudness import LoudnessReport, measure_loudness


@dataclass
class AuditPolicy:
    require_faststart: bool = True
    require_video: bool = True
    require_audio: bool = True
    require_cfr: bool = True
    max_vfr_delta_ratio: float = 1.02
    max_av_drift_ms: float = 40.0
    max_container_drift_ms: float = 50.0
    check_loudness: bool = False
    target_lufs: float = -14.0
    lufs_tolerance_lu: float = 1.5
    max_true_peak_dbtp: float = -1.0
    max_gop_frames: Optional[int] = None


@dataclass
class AuditFinding:
    code: str
    severity: str  # "error" or "warning"
    message: str
    measured: Optional[float] = None
    threshold: Optional[float] = None


@dataclass
class AuditReport:
    ok: bool
    file_path: str
    file_size: int
    findings: List[AuditFinding] = field(default_factory=list)
    inspection: Optional[MP4Inspection] = None
    loudness: Optional[LoudnessReport] = None
    av_drift_ms: Optional[float] = None
    stts_av_drift_ms: Optional[float] = None
    video_duration_sec: Optional[float] = None
    audio_duration_sec: Optional[float] = None

    @property
    def error_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "warning")

    def to_dict(self) -> Dict[str, object]:
        return {
            "ok": self.ok,
            "file_path": self.file_path,
            "file_size": self.file_size,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "av_drift_ms": self.av_drift_ms,
            "stts_av_drift_ms": self.stts_av_drift_ms,
            "video_duration_sec": self.video_duration_sec,
            "audio_duration_sec": self.audio_duration_sec,
            "findings": [asdict(f) for f in self.findings],
            "inspection": self.inspection.to_dict() if self.inspection else None,
            "loudness": self.loudness.to_dict() if self.loudness else None,
        }


def _presentation_duration(track: TrackInfo) -> float:
    """Return presentation duration (elst when present to account for AAC priming delay, else stts/mdhd)."""
    if track.elst_duration_sec is not None and track.elst_duration_sec > 0:
        return track.elst_duration_sec
    if track.stts.duration_sec > 0:
        return track.stts.duration_sec
    if track.mdhd_duration_sec > 0:
        return track.mdhd_duration_sec
    return track.tkhd_duration_sec


def _media_duration(track: TrackInfo) -> float:
    if track.stts.duration_sec > 0:
        return track.stts.duration_sec
    if track.mdhd_duration_sec > 0:
        return track.mdhd_duration_sec
    return track.tkhd_duration_sec


def audit_mp4(
    path: os.PathLike[str] | str,
    policy: Optional[AuditPolicy] = None,
    ffmpeg_bin: Optional[str] = None,
) -> AuditReport:
    """Audit an MP4 file for faststart, VFR stts variance, A/V duration drift, missing tracks, and optional EBU R128."""
    pol = policy or AuditPolicy()
    insp = inspect_mp4(path)
    findings: List[AuditFinding] = []

    # 1. Faststart check (moov before mdat)
    if pol.require_faststart and not insp.is_faststart:
        findings.append(
            AuditFinding(
                code="MOOV_AFTER_MDAT",
                severity="error",
                message=(
                    f"Container is not faststart: moov at byte {insp.moov_offset} comes after "
                    f"mdat at byte {insp.mdat_offset} (player must seek {insp.moov_offset} bytes to read index)."
                ),
                measured=float(insp.moov_offset or 0),
                threshold=float(insp.mdat_offset or 0),
            )
        )

    v_tracks = insp.video_tracks
    a_tracks = insp.audio_tracks

    # 2. Required tracks
    if pol.require_video and not v_tracks:
        findings.append(
            AuditFinding(
                code="MISSING_VIDEO_TRACK",
                severity="error",
                message="No 'vide' video track found in moov container.",
                measured=0.0,
                threshold=1.0,
            )
        )
    if pol.require_audio and not a_tracks:
        findings.append(
            AuditFinding(
                code="MISSING_AUDIO_TRACK",
                severity="error",
                message="No 'soun' audio track found in moov container.",
                measured=0.0,
                threshold=1.0,
            )
        )

    # 3. Video stts VFR tick variance & GOP checks
    primary_video: Optional[TrackInfo] = v_tracks[0] if v_tracks else None
    primary_audio: Optional[TrackInfo] = a_tracks[0] if a_tracks else None

    if primary_video is not None:
        stts = primary_video.stts
        if stts.sample_count == 0:
            findings.append(
                AuditFinding(
                    code="EMPTY_VIDEO_TRACK",
                    severity="error",
                    message=f"Video track {primary_video.track_id} contains 0 stts samples.",
                    measured=0.0,
                    threshold=1.0,
                )
            )
        elif pol.require_cfr and stts.unique_deltas > 1 and stts.delta_ratio > pol.max_vfr_delta_ratio:
            findings.append(
                AuditFinding(
                    code="VFR_STTS_VARIANCE",
                    severity="error",
                    message=(
                        f"Video track {primary_video.track_id} has variable stts frame ticks: "
                        f"{stts.unique_deltas} unique deltas (min={stts.min_delta}, max={stts.max_delta}, "
                        f"ratio={stts.delta_ratio:.3f}x > {pol.max_vfr_delta_ratio:.3f}x, jitter={stts.jitter_ms:.2f} ms)."
                    ),
                    measured=round(stts.delta_ratio, 6),
                    threshold=pol.max_vfr_delta_ratio,
                )
            )
        if pol.max_gop_frames is not None and primary_video.max_gop_frames is not None:
            if primary_video.max_gop_frames > pol.max_gop_frames:
                findings.append(
                    AuditFinding(
                        code="EXCESSIVE_GOP_INTERVAL",
                        severity="warning",
                        message=(
                            f"Video max GOP interval is {primary_video.max_gop_frames} frames "
                            f"(limit {pol.max_gop_frames})."
                        ),
                        measured=float(primary_video.max_gop_frames),
                        threshold=float(pol.max_gop_frames),
                    )
                )
        if primary_video.ctts.present and primary_video.ctts.has_negative_offsets:
            findings.append(
                AuditFinding(
                    code="NEGATIVE_CTTS_OFFSETS",
                    severity="warning",
                    message=(
                        f"Video track uses signed v1 ctts with negative offsets "
                        f"(min={primary_video.ctts.min_offset}, max={primary_video.ctts.max_offset})."
                    ),
                    measured=float(primary_video.ctts.min_offset or 0),
                    threshold=0.0,
                )
            )

    # 4. Audio-vs-Video track duration drift (e.g., 1-frame last-sample truncation: 23.959s vs 24.000s = 41.0 ms)
    v_dur = _presentation_duration(primary_video) if primary_video is not None else None
    a_dur = _presentation_duration(primary_audio) if primary_audio is not None else None
    v_media = _media_duration(primary_video) if primary_video is not None else None
    a_media = _media_duration(primary_audio) if primary_audio is not None else None
    av_drift_ms: Optional[float] = None
    stts_av_drift_ms: Optional[float] = None
    if v_media is not None and a_media is not None:
        stts_av_drift_ms = round(abs(v_media - a_media) * 1000.0, 3)
    if v_dur is not None and a_dur is not None:
        av_drift_ms = round(abs(v_dur - a_dur) * 1000.0, 3)
        if av_drift_ms > pol.max_av_drift_ms:
            findings.append(
                AuditFinding(
                    code="AV_DURATION_MISMATCH",
                    severity="error",
                    message=(
                        f"Video duration ({v_dur:.6f}s) vs audio duration ({a_dur:.6f}s) differs by "
                        f"{av_drift_ms:.3f} ms (raw stts drift {stts_av_drift_ms:.3f} ms, limit {pol.max_av_drift_ms:.1f} ms)."
                    ),
                    measured=av_drift_ms,
                    threshold=pol.max_av_drift_ms,
                )
            )

    # 5. Container mvhd vs longest track duration drift
    track_durs = [d for d in (v_dur, a_dur) if d is not None]
    if track_durs and insp.mvhd_duration_sec > 0:
        longest = max(track_durs)
        container_drift_ms = round(abs(insp.mvhd_duration_sec - longest) * 1000.0, 3)
        if container_drift_ms > pol.max_container_drift_ms:
            findings.append(
                AuditFinding(
                    code="CONTAINER_TRACK_DURATION_MISMATCH",
                    severity="warning",
                    message=(
                        f"mvhd duration ({insp.mvhd_duration_sec:.6f}s) differs from longest track "
                        f"({longest:.6f}s) by {container_drift_ms:.3f} ms."
                    ),
                    measured=container_drift_ms,
                    threshold=pol.max_container_drift_ms,
                )
            )

    # 6. Optional EBU R128 loudness & True Peak audit
    loudness_rep: Optional[LoudnessReport] = None
    if pol.check_loudness and a_tracks:
        loudness_rep = measure_loudness(path, ffmpeg_bin=ffmpeg_bin)
        lufs_diff = abs(loudness_rep.integrated_lufs - pol.target_lufs)
        if lufs_diff > pol.lufs_tolerance_lu:
            findings.append(
                AuditFinding(
                    code="LOUDNESS_OUT_OF_RANGE",
                    severity="error",
                    message=(
                        f"Integrated loudness {loudness_rep.integrated_lufs:.1f} LUFS is outside "
                        f"{pol.target_lufs:.1f} +/- {pol.lufs_tolerance_lu:.1f} LU target window "
                        f"(delta {loudness_rep.integrated_lufs - pol.target_lufs:+.1f} LU)."
                    ),
                    measured=loudness_rep.integrated_lufs,
                    threshold=pol.target_lufs,
                )
            )
        if loudness_rep.true_peak_dbtp > pol.max_true_peak_dbtp:
            findings.append(
                AuditFinding(
                    code="TRUE_PEAK_EXCEEDED",
                    severity="error",
                    message=(
                        f"True peak {loudness_rep.true_peak_dbtp:.1f} dBTP exceeds "
                        f"{pol.max_true_peak_dbtp:.1f} dBTP ceiling."
                    ),
                    measured=loudness_rep.true_peak_dbtp,
                    threshold=pol.max_true_peak_dbtp,
                )
            )

    ok = all(f.severity != "error" for f in findings)
    return AuditReport(
        ok=ok,
        file_path=insp.file_path,
        file_size=insp.file_size,
        findings=findings,
        inspection=insp,
        loudness=loudness_rep,
        av_drift_ms=av_drift_ms,
        stts_av_drift_ms=stts_av_drift_ms,
        video_duration_sec=round(v_dur, 6) if v_dur is not None else None,
        audio_duration_sec=round(a_dur, 6) if a_dur is not None else None,
    )
