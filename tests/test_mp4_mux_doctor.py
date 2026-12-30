"""Comprehensive unittest suite for mp4-mux-doctor (pure-Python ISO BMFF parser + live FFmpeg fixtures)."""

from __future__ import annotations

import io
import json
import struct
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import List, Tuple

from mp4_mux_doctor.audit import AuditPolicy, audit_mp4
from mp4_mux_doctor.bmff import BMFFParseError, inspect_mp4
from mp4_mux_doctor.cli import main as cli_main
from mp4_mux_doctor.loudness import find_ffmpeg, measure_loudness
from mp4_mux_doctor.remux import remux_faststart


def _box(box_type: bytes, payload: bytes, largesize: bool = False) -> bytes:
    if largesize:
        return struct.pack(">I4sQ", 1, box_type, 16 + len(payload)) + payload
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _full_box(box_type: bytes, version: int, flags: int, body: bytes) -> bytes:
    vf = (version << 24) | (flags & 0xFFFFFF)
    return _box(box_type, struct.pack(">I", vf) + body)


def _build_synthetic_mp4(
    *,
    moov_first: bool = True,
    mvhd_v1: bool = False,
    mdhd_v1: bool = False,
    v_timescale: int = 24000,
    v_stts_entries: List[Tuple[int, int]] = None,
    v_ctts_v1_entries: List[Tuple[int, int]] = None,
    include_audio: bool = True,
    a_timescale: int = 48000,
    a_stts_entries: List[Tuple[int, int]] = None,
    use_largesize_mdat: bool = False,
) -> bytes:
    """Build a spec-valid minimal ISO BMFF container purely in Python for parser edge-case tests."""
    if v_stts_entries is None:
        v_stts_entries = [(48, 1000)]  # 2.000s at 24 fps
    if a_stts_entries is None:
        a_stts_entries = [(94, 1024)]  # 2.005333s at 48 kHz

    v_ticks = sum(c * d for c, d in v_stts_entries)
    a_ticks = sum(c * d for c, d in a_stts_entries) if include_audio else 0
    mvhd_ts = 1000
    v_sec = v_ticks / v_timescale
    a_sec = (a_ticks / a_timescale) if include_audio else 0.0
    mvhd_dur = int(round(max(v_sec, a_sec) * mvhd_ts))

    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2avc1mp41")

    if mvhd_v1:
        mvhd_body = struct.pack(">QQIQ", 0, 0, mvhd_ts, mvhd_dur) + (b"\x00" * 80)
        mvhd = _full_box(b"mvhd", 1, 0, mvhd_body)
    else:
        mvhd_body = struct.pack(">IIII", 0, 0, mvhd_ts, mvhd_dur) + (b"\x00" * 80)
        mvhd = _full_box(b"mvhd", 0, 0, mvhd_body)

    def _make_trak(
        track_id: int,
        handler: bytes,
        codec: bytes,
        timescale: int,
        stts_entries: List[Tuple[int, int]],
        ctts_v1: List[Tuple[int, int]] = None,
        width: int = 0,
        height: int = 0,
        channels: int = 0,
        sample_rate: int = 0,
    ) -> bytes:
        ticks = sum(c * d for c, d in stts_entries)
        tk_dur = int(round((ticks / timescale) * mvhd_ts))
        tkhd_body = (
            struct.pack(">IIIII", 0, 0, track_id, 0, tk_dur)
            + b"\x00" * 52
            + struct.pack(">II", width << 16, height << 16)
        )
        tkhd = _full_box(b"tkhd", 0, 3, tkhd_body)

        if mdhd_v1:
            mdhd_body = struct.pack(">QQIQH", 0, 0, timescale, ticks, 0x55C4) + b"\x00\x00"
            mdhd = _full_box(b"mdhd", 1, 0, mdhd_body)
        else:
            mdhd_body = struct.pack(">IIIIHH", 0, 0, timescale, ticks, 0x55C4, 0)
            mdhd = _full_box(b"mdhd", 0, 0, mdhd_body)

        hdlr = _full_box(b"hdlr", 0, 0, b"\x00\x00\x00\x00" + handler + b"\x00" * 12 + b"Handler\x00")

        if handler == b"vide":
            sample_entry_payload = b"\x00" * 24 + struct.pack(">HH", width, height) + b"\x00" * 20
        else:
            sample_entry_payload = (
                b"\x00" * 16 + struct.pack(">HHHH", channels, 16, 0, 0) + struct.pack(">I", sample_rate << 16)
            )
        stsd = _full_box(b"stsd", 0, 0, struct.pack(">I", 1) + _box(codec, sample_entry_payload))

        stts_payload = struct.pack(">I", len(stts_entries)) + b"".join(
            struct.pack(">II", c, d) for c, d in stts_entries
        )
        stts = _full_box(b"stts", 0, 0, stts_payload)

        stbl_children = [stsd, stts]
        if ctts_v1:
            ctts_payload = struct.pack(">I", len(ctts_v1)) + b"".join(
                struct.pack(">Ii", c, off) for c, off in ctts_v1
            )
            stbl_children.append(_full_box(b"ctts", 1, 0, ctts_payload))

        total_samples = sum(c for c, _ in stts_entries)
        stsz = _full_box(b"stsz", 0, 0, struct.pack(">II", 512, total_samples))
        stbl_children.append(stsz)
        if handler == b"vide":
            stss = _full_box(b"stss", 0, 0, struct.pack(">III", 2, 1, max(1, total_samples // 2)))
            stbl_children.append(stss)

        stbl = _box(b"stbl", b"".join(stbl_children))
        minf = _box(b"minf", stbl)
        mdia = _box(b"mdia", mdhd + hdlr + minf)
        return _box(b"trak", tkhd + mdia)

    traks = [
        _make_trak(
            1,
            b"vide",
            b"avc1",
            v_timescale,
            v_stts_entries,
            ctts_v1=v_ctts_v1_entries,
            width=320,
            height=180,
        )
    ]
    if include_audio:
        traks.append(
            _make_trak(
                2,
                b"soun",
                b"mp4a",
                a_timescale,
                a_stts_entries,
                channels=2,
                sample_rate=48000,
            )
        )

    moov = _box(b"moov", mvhd + b"".join(traks))
    mdat = _box(b"mdat", b"\x00" * 1024, largesize=use_largesize_mdat)
    return ftyp + (moov + mdat if moov_first else mdat + moov)


def _run_ffmpeg(args: List[str]) -> None:
    ffmpeg = find_ffmpeg()
    proc = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y"] + args, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr}")


class TestBMFFParser(unittest.TestCase):
    def test_synthetic_v1_boxes_largesize_and_negative_ctts(self) -> None:
        raw = _build_synthetic_mp4(
            moov_first=True,
            mvhd_v1=True,
            mdhd_v1=True,
            v_stts_entries=[(24, 1000), (24, 1000)],
            v_ctts_v1_entries=[(24, -1000), (24, 2000)],
            use_largesize_mdat=True,
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v1_test.mp4"
            p.write_bytes(raw)
            insp = inspect_mp4(p)
            self.assertEqual(insp.major_brand, "isom")
            self.assertTrue(insp.is_faststart)
            self.assertEqual(insp.mvhd_version, 1)
            self.assertAlmostEqual(insp.mvhd_duration_sec, 2.005, places=2)
            self.assertEqual(len(insp.video_tracks), 1)
            self.assertEqual(len(insp.audio_tracks), 1)
            vt = insp.video_tracks[0]
            self.assertEqual(vt.codec, "avc1")
            self.assertEqual(vt.sample_width, 320)
            self.assertEqual(vt.sample_height, 180)
            self.assertEqual(vt.stts.sample_count, 48)
            self.assertEqual(vt.stts.unique_deltas, 1)
            self.assertTrue(vt.ctts.present)
            self.assertEqual(vt.ctts.version, 1)
            self.assertTrue(vt.ctts.has_negative_offsets)
            self.assertEqual(vt.ctts.min_offset, -1000)
            self.assertEqual(vt.ctts.max_offset, 2000)

            rep = audit_mp4(p)
            self.assertTrue(rep.ok)
            self.assertTrue(any(f.code == "NEGATIVE_CTTS_OFFSETS" for f in rep.findings))

    def test_vfr_stts_variance_detected(self) -> None:
        raw = _build_synthetic_mp4(
            moov_first=True,
            v_timescale=24000,
            v_stts_entries=[(30, 1000), (15, 500), (10, 1500)],  # 3.0x ratio!
            a_stts_entries=[(103, 1024)],
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "vfr.mp4"
            p.write_bytes(raw)
            rep = audit_mp4(p)
            self.assertFalse(rep.ok)
            codes = {f.code for f in rep.findings}
            self.assertIn("VFR_STTS_VARIANCE", codes)
            vt = rep.inspection.video_tracks[0]
            self.assertEqual(vt.stts.unique_deltas, 3)
            self.assertAlmostEqual(vt.stts.delta_ratio, 3.0, places=3)

    def test_corrupt_and_truncated_files_raise(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tiny = Path(td) / "tiny.mp4"
            tiny.write_bytes(b"notmp4")
            with self.assertRaises(BMFFParseError):
                inspect_mp4(tiny)

            no_moov = Path(td) / "nomoov.mp4"
            no_moov.write_bytes(_box(b"ftyp", b"isom\x00\x00\x02\x00isom") + _box(b"mdat", b"\x00" * 32))
            with self.assertRaises(BMFFParseError):
                inspect_mp4(no_moov)


class TestLiveFFmpegPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmpdir.name)
        cls.ffmpeg = find_ffmpeg()

        # 1. Clean faststart CFR -14.0 LUFS master (4.000s @ 24fps, 96 frames)
        cls.clean_mp4 = cls.tmp / "clean_faststart.mp4"
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=4",
                "-f", "lavfi", "-i", "aevalsrc=0.20*sin(2*PI*1000*t)|0.20*sin(2*PI*1000*t):s=48000:d=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(cls.clean_mp4),
            ]
        )

        # 2. Non-faststart MP4 (moov after mdat -- default FFmpeg muxing)
        cls.moov_end_mp4 = cls.tmp / "moov_at_end.mp4"
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=4",
                "-f", "lavfi", "-i", "aevalsrc=0.20*sin(2*PI*1000*t)|0.20*sin(2*PI*1000*t):s=48000:d=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                str(cls.moov_end_mp4),
            ]
        )

        # 3. 1-frame last-sample truncation: 23.959s video (575 frames @ 24fps) vs 24.000s audio (41.0 ms drift)
        cls.drift_mp4 = cls.tmp / "one_frame_truncation.mp4"
        v_short = cls.tmp / "v_575.mp4"
        a_full = cls.tmp / "a_24s.m4a"
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24",
                "-frames:v", "575",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(v_short),
            ]
        )
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i", "aevalsrc=0.20*sin(2*PI*1000*t)|0.20*sin(2*PI*1000*t):s=48000:d=24",
                "-c:a", "aac", "-b:a", "128k",
                str(a_full),
            ]
        )
        _run_ffmpeg(
            [
                "-i", str(v_short),
                "-i", str(a_full),
                "-c", "copy",
                "-movflags", "+faststart",
                str(cls.drift_mp4),
            ]
        )

        # 4. Quiet -20.0 LUFS audio violation
        cls.quiet_mp4 = cls.tmp / "quiet_minus20_lufs.mp4"
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=4",
                "-f", "lavfi", "-i", "aevalsrc=0.10*sin(2*PI*1000*t)|0.10*sin(2*PI*1000*t):s=48000:d=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(cls.quiet_mp4),
            ]
        )

        # 5. Hot clipping > -1.0 dBTP True Peak violation
        cls.hot_mp4 = cls.tmp / "hot_truepeak.mp4"
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=4",
                "-f", "lavfi", "-i", "aevalsrc=0.95*sin(2*PI*1000*t)|0.95*sin(2*PI*1000*t):s=48000:d=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(cls.hot_mp4),
            ]
        )

        # 6. Missing audio track
        cls.no_audio_mp4 = cls.tmp / "video_only.mp4"
        _run_ffmpeg(
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=2",
                "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(cls.no_audio_mp4),
            ]
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_clean_faststart_master_passes_with_loudness(self) -> None:
        rep = audit_mp4(self.clean_mp4, policy=AuditPolicy(check_loudness=True))
        self.assertTrue(rep.ok, msg=f"Unexpected findings: {rep.findings}")
        self.assertTrue(rep.inspection.is_faststart)
        self.assertLess(rep.inspection.moov_offset, rep.inspection.mdat_offset)
        self.assertEqual(rep.inspection.video_tracks[0].stts.sample_count, 96)
        self.assertEqual(rep.inspection.video_tracks[0].stts.unique_deltas, 1)
        self.assertIsNotNone(rep.loudness)
        self.assertAlmostEqual(rep.loudness.integrated_lufs, -14.0, delta=1.5)
        self.assertLessEqual(rep.loudness.true_peak_dbtp, -1.0)

    def test_moov_after_mdat_detected_and_repaired_zero_reencode(self) -> None:
        before_rep = audit_mp4(self.moov_end_mp4)
        self.assertFalse(before_rep.ok)
        self.assertIn("MOOV_AFTER_MDAT", {f.code for f in before_rep.findings})
        self.assertGreater(before_rep.inspection.moov_offset, before_rep.inspection.mdat_offset)

        fixed_path = self.tmp / "repaired_faststart.mp4"
        remux_res = remux_faststart(self.moov_end_mp4, fixed_path, faststart=True)
        self.assertTrue(remux_res.faststart_fixed)
        self.assertFalse(remux_res.before_faststart)
        self.assertTrue(remux_res.after_faststart)
        self.assertLess(remux_res.after_moov_offset, remux_res.after_mdat_offset)
        self.assertEqual(remux_res.video_samples_before, remux_res.video_samples_after)
        self.assertEqual(remux_res.audio_samples_before, remux_res.audio_samples_after)
        self.assertEqual(remux_res.duration_delta_ms, 0.0)

        after_rep = audit_mp4(fixed_path, policy=AuditPolicy(check_loudness=True))
        self.assertTrue(after_rep.ok, msg=f"Repaired MP4 should pass: {after_rep.findings}")

    def test_one_frame_last_sample_truncation_detected(self) -> None:
        rep = audit_mp4(self.drift_mp4, policy=AuditPolicy(max_av_drift_ms=40.0))
        self.assertFalse(rep.ok)
        codes = {f.code for f in rep.findings}
        self.assertIn("AV_DURATION_MISMATCH", codes)
        self.assertAlmostEqual(rep.video_duration_sec, 23.959, places=3)
        self.assertAlmostEqual(rep.audio_duration_sec, 24.000, places=3)
        self.assertAlmostEqual(rep.inspection.video_tracks[0].stts.duration_sec, 575 / 24.0, places=6)
        self.assertGreater(rep.av_drift_ms, 40.0)
        self.assertGreater(rep.stts_av_drift_ms, 60.0)

    def test_remux_refuses_overwrite_unless_explicit(self) -> None:
        with self.assertRaises(FileExistsError):
            remux_faststart(self.moov_end_mp4, self.clean_mp4, overwrite=False)

    def test_gop_interval_warning_threshold(self) -> None:
        rep = audit_mp4(self.clean_mp4, policy=AuditPolicy(max_gop_frames=10))
        self.assertTrue(rep.ok)  # warning does not fail audit
        self.assertIn("EXCESSIVE_GOP_INTERVAL", {f.code for f in rep.findings})

    def test_elst_and_stss_metadata_parsed_from_live_ffmpeg(self) -> None:
        insp = inspect_mp4(self.clean_mp4)
        vt = insp.video_tracks[0]
        at = insp.audio_tracks[0]
        self.assertEqual(vt.codec, "avc1")
        self.assertEqual(at.codec, "mp4a")
        self.assertEqual(at.sample_rate, 48000)
        self.assertEqual(at.channels, 2)
        self.assertGreaterEqual(vt.sync_sample_count, 1)
        self.assertIsNotNone(at.elst_duration_sec)
        self.assertAlmostEqual(at.elst_duration_sec, 4.0, places=2)

    def test_quiet_lufs_and_hot_truepeak_detected(self) -> None:
        quiet_rep = audit_mp4(self.quiet_mp4, policy=AuditPolicy(check_loudness=True))
        self.assertFalse(quiet_rep.ok)
        self.assertIn("LOUDNESS_OUT_OF_RANGE", {f.code for f in quiet_rep.findings})
        self.assertLess(quiet_rep.loudness.integrated_lufs, -18.0)

        hot_rep = audit_mp4(self.hot_mp4, policy=AuditPolicy(check_loudness=True))
        self.assertFalse(hot_rep.ok)
        self.assertIn("TRUE_PEAK_EXCEEDED", {f.code for f in hot_rep.findings})
        self.assertGreater(hot_rep.loudness.true_peak_dbtp, -1.0)

    def test_missing_audio_track_detected_and_policy_override(self) -> None:
        rep = audit_mp4(self.no_audio_mp4)
        self.assertFalse(rep.ok)
        self.assertIn("MISSING_AUDIO_TRACK", {f.code for f in rep.findings})

        ok_rep = audit_mp4(self.no_audio_mp4, policy=AuditPolicy(require_audio=False))
        self.assertTrue(ok_rep.ok)

    def test_cli_subcommands_and_exit_codes(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["inspect", str(self.clean_mp4), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["is_faststart"])

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["audit", str(self.moov_end_mp4), "--json"])
        self.assertEqual(rc2, 2)
        audit_data = json.loads(buf2.getvalue())
        self.assertFalse(audit_data["ok"])

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli_main(["loudness", str(self.clean_mp4), "--json"])
        self.assertEqual(rc3, 0)
        loud_data = json.loads(buf3.getvalue())
        self.assertIn("integrated_lufs", loud_data)

        cli_out = self.tmp / "cli_remuxed.mp4"
        buf4 = io.StringIO()
        with redirect_stdout(buf4):
            rc4 = cli_main(["remux", str(self.moov_end_mp4), str(cli_out), "--faststart", "--json"])
        self.assertEqual(rc4, 0)
        rmx_data = json.loads(buf4.getvalue())
        self.assertTrue(rmx_data["faststart_fixed"])


if __name__ == "__main__":
    unittest.main()
