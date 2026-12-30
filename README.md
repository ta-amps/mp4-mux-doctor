# mp4-mux-doctor

Pure-Python 3.9+ standard-library **ISO BMFF (`moov`/`mdat`/`mvhd`/`mdhd`/`stts`/`ctts`/`elst`/`stss`) container inspector**, **production MP4 delivery auditor**, **EBU R128 loudness / True Peak checker**, and **zero-reencode `+faststart` stream-copy remuxer** (MIT-licensed, free `$0`).

Designed for automated video pipelines (short-form vertical video, podcast video, headless FFmpeg batch renders, and CI QA gates) where bundled `ffmpeg` binaries often ship without a working `ffprobe` shim—or where exit-code-`0` FFmpeg encodes silently ship broken containers.

## What Defects It Catches (Without `ffprobe`)

| Defect Code | Container / Signal Check | Default Policy Threshold | Why It Breaks Production |
| --- | --- | --- | --- |
| `MOOV_AFTER_MDAT` | Top-level ISO BMFF atom layout (`moov` vs `mdat` byte offset) | `moov_offset < mdat_offset` (`faststart`) | Forces web/mobile players to seek to EOF (99%+ into the file) before first-frame decode |
| `VFR_STTS_VARIANCE` | Video `stts` (Time-to-Sample) unique tick deltas & max/min ratio | `delta_ratio <= 1.02x` (strict CFR) | Breaks NLE timeline lock, causes progressive A/V lip-sync drift |
| `AV_DURATION_MISMATCH` | Presentation (`elst`/edit-list) & raw `stts` video vs audio duration | `<= 40.0 ms` drift | Catches 1-frame last-sample truncation (e.g., `23.959s` video vs `24.000s` audio = `41.0 ms` at `24 fps`) |
| `MISSING_VIDEO_TRACK` / `MISSING_AUDIO_TRACK` | `moov/trak/mdia/hdlr` handler types (`vide` / `soun`) | Both tracks required by default | Catches silent `-an` or dropped-stream renders before upload |
| `LOUDNESS_OUT_OF_RANGE` | `ffmpeg -vn -filter_complex ebur128=peak=true` integrated `I` | `-14.0 LUFS ± 1.5 LU` | Catches quiet `-20.0 LUFS` mixes or over-compressed masters |
| `TRUE_PEAK_EXCEEDED` | `ffmpeg ebur128=peak=true` oversampled True Peak | `<= -1.0 dBTP` | Prevents inter-sample AAC clipping & platform loudness rejection |
| `NEGATIVE_CTTS_OFFSETS` | Signed v1 `ctts` composition time offsets | Warning on `min_offset < 0` | Flags B-frame negative composition offsets for legacy decoder checks |

## Installation & Quickstart

Zero third-party Python dependencies (`Python >= 3.9` stdlib). Optional `ffmpeg` binary (discovered automatically via `MP4_MUX_DOCTOR_FFMPEG`, `PATH`, or `~/bin/ffmpeg`) is only required for `loudness`, `audit --loudness`, and `remux`.

```bash
# Run directly from source (no install required)
python3 -m mp4_mux_doctor inspect video.mp4 --json

# Audit container structure + EBU R128 loudness (exits 0 on pass, 2 on defect)
python3 -m mp4_mux_doctor audit video.mp4 --loudness --target-lufs -14.0 --lufs-tol 1.5 --max-tp -1.0 --max-drift-ms 40.0

# Zero-reencode stream-copy repair moving moov ahead of mdat atomically
python3 -m mp4_mux_doctor remux broken.mp4 fixed.mp4 --faststart --json

# Standalone EBU R128 integrated loudness & True Peak measurement
python3 -m mp4_mux_doctor loudness fixed.mp4 --json
```

Or install in editable mode for the `mp4-mux-doctor` console entry point:

```bash
pip install -e .
```

## Verified Benchmarks & Test Results (2026-12-30)

All measurements below were captured live on **2026-12-30** on **Python 3.9.6** with **FFmpeg 7.1** using dynamically generated synthetic MP4 fixtures (zero committed `.mp4` binaries):

```bash
python3 -B -m unittest discover -s tests -v
python3 -B benchmarks/bench_mp4.py
```

### Unit Test Suite
- **12/12 tests PASS** in **1.933 s** (`OK`): covers 64-bit `largesize` boxes, v0/v1 `mvhd` and `mdhd`, signed v1 `ctts`, `elst` edit-list priming trim, `stss` GOP intervals, VFR `stts` detection, corrupt/truncated container errors, all 6 live FFmpeg defect classes, atomic overwrite protection, zero-reencode `remux --faststart`, and CLI exit codes (`0` pass / `2` defect).

### Live Benchmark Measurements (`benchmarks/bench_mp4.py`, 2026-12-30)
- **Pure-Python ISO BMFF parser speed** (`24.0 s` `640x360` H.264/AAC MP4, `5,605,104` bytes, `50` iterations, zero `ffprobe` calls):
  - **Median parse latency**: **`1.47 ms`** (**`680.3` files/sec**)
- **Zero-reencode `remux --faststart` repair** (`5,605,104`-byte `24.0 s` non-faststart MP4):
  - **`moov` atom offset**: moved from byte **`5,591,671`** (after `mdat` at byte `40`) to byte **`32`** (ahead of `mdat` at byte **`13,473`**)
  - **Lossless stream parity**: **`0` byte file-size delta** (`5,605,104` → `5,605,104` bytes), **`576` → `576` video frames**, **`1,126` → `1,126` AAC audio frames**, **`0.0 ms` duration delta**
  - **Remux wall time**: **`67.215 ms`** (`67.2 ms`)
- **Clean master verification** (repaired `24.0 s` MP4):
  - **`0` findings (`ok=true`)**, **`-14.0 LUFS`** integrated loudness, **`-13.1 dBTP`** True Peak (`261.856 ms` audio-only `-vn` `ebur128` scan), **`0.0 ms`** A/V presentation drift
- **Planted Defect Detection Matrix (`6/6` caught, `100%`)**:
  - `MOOV_AFTER_MDAT`: caught `moov` at byte `5,591,671` vs `mdat` at byte `40`
  - `AV_DURATION_MISMATCH`: caught 1-frame last-sample truncation (`575` frames at `24 fps` = `23.959s` video vs `24.000s` audio → **`41.0 ms`** presentation drift and **`63.0 ms`** raw `stts` drift vs `40.0 ms` limit)
  - `VFR_STTS_VARIANCE`: caught **`3` unique `stts` deltas** (`500`/`1000`/`1500` ticks → **`3.0x`** delta ratio vs `1.02x` CFR threshold, **`41.67 ms`** frame jitter)
  - `LOUDNESS_OUT_OF_RANGE`: caught quiet **`-20.0 LUFS`** mix vs `-14.0 LUFS ± 1.5 LU` window
  - `TRUE_PEAK_EXCEEDED`: caught hot **`0.6 dBTP`** clipping mix vs `-1.0 dBTP` ceiling
  - `MISSING_AUDIO_TRACK`: caught video-only stream when audio is required

## Architecture

- [`mp4_mux_doctor/bmff.py`](mp4_mux_doctor/bmff.py): Spec-compliant pure-Python ISO/IEC 14496-12 box reader (`ftyp`, `moov`, `mdat`, 64-bit `largesize`, `uuid`, `mvhd` v0/v1, `tkhd` v0/v1, `elst` v0/v1, `mdhd` v0/v1, `hdlr`, `stsd`, `stts`, `ctts` v0/v1, `stsz`, `stss`).
- [`mp4_mux_doctor/audit.py`](mp4_mux_doctor/audit.py): Configurable `AuditPolicy` engine separating edit-list (`elst`) presentation duration from raw `stts` media duration so AAC `1024`-sample (`21.33 ms`) priming padding does not trigger false A/V drift alarms while 1-frame video truncation (`41.0 ms`) is caught reliably.
- [`mp4_mux_doctor/loudness.py`](mp4_mux_doctor/loudness.py): Portable `ffmpeg` discovery and audio-only (`-vn`) EBU R128 loudness (`I`, `LRA`, `True Peak`) parser.
- [`mp4_mux_doctor/remux.py`](mp4_mux_doctor/remux.py): Atomic temp-file `ffmpeg -c copy -movflags +faststart` remuxer with pure-Python BMFF before/after verification (`os.replace()` only after verification succeeds).
- [`mp4_mux_doctor/cli.py`](mp4_mux_doctor/cli.py): `inspect`, `audit`, `remux`, and `loudness` CLI subcommands.

## License

MIT License — Copyright (c) 2026 ta-amps.
