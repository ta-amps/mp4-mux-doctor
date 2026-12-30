"""Pure-Python ISO/IEC 14496-12 (ISO BMFF) MP4 binary box parser.

Reads container layout (ftyp, moov, mdat, free, skip, wide) and track timing
tables (mvhd, tkhd, elst, mdhd, hdlr, stsd, stts, ctts, stsz, stss) directly
from disk using only the Python standard library -- no ffprobe required.
"""

from __future__ import annotations

import os
import struct
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Tuple


class BMFFParseError(ValueError):
    """Raised when a file is not a valid or complete ISO BMFF container."""


@dataclass
class BoxInfo:
    box_type: str
    offset: int
    size: int
    header_size: int
    extended_type: Optional[str] = None

    @property
    def payload_offset(self) -> int:
        return self.offset + self.header_size

    @property
    def payload_size(self) -> int:
        return self.size - self.header_size

    @property
    def end_offset(self) -> int:
        return self.offset + self.size


@dataclass
class EditListEntry:
    segment_duration: int
    media_time: int
    media_rate_int: int
    media_rate_frac: int


@dataclass
class STTSStats:
    entry_count: int = 0
    sample_count: int = 0
    total_ticks: int = 0
    duration_sec: float = 0.0
    unique_deltas: int = 0
    min_delta: Optional[int] = None
    max_delta: Optional[int] = None
    mode_delta: Optional[int] = None
    delta_ratio: float = 1.0
    jitter_ms: float = 0.0
    avg_fps: float = 0.0
    tail_only_variance: bool = False
    entries_preview: List[Tuple[int, int]] = field(default_factory=list)


@dataclass
class CTTSStats:
    present: bool = False
    version: int = 0
    entry_count: int = 0
    sample_count: int = 0
    min_offset: Optional[int] = None
    max_offset: Optional[int] = None
    max_offset_ms: float = 0.0
    has_negative_offsets: bool = False


@dataclass
class TrackInfo:
    track_id: int = 0
    handler_type: str = ""
    handler_name: str = ""
    codec: str = ""
    language: str = "und"
    tkhd_duration: int = 0
    tkhd_duration_sec: float = 0.0
    mdhd_timescale: int = 0
    mdhd_duration: int = 0
    mdhd_duration_sec: float = 0.0
    width: float = 0.0
    height: float = 0.0
    sample_width: int = 0
    sample_height: int = 0
    channels: int = 0
    sample_rate: int = 0
    stts: STTSStats = field(default_factory=STTSStats)
    ctts: CTTSStats = field(default_factory=CTTSStats)
    sample_count_stsz: int = 0
    payload_bytes: int = 0
    avg_bitrate_kbps: float = 0.0
    sync_sample_count: int = 0
    max_gop_frames: Optional[int] = None
    edit_list: List[EditListEntry] = field(default_factory=list)
    elst_duration_sec: Optional[float] = None


@dataclass
class MP4Inspection:
    file_path: str
    file_size: int
    major_brand: str = ""
    minor_version: int = 0
    compatible_brands: List[str] = field(default_factory=list)
    top_level_boxes: List[BoxInfo] = field(default_factory=list)
    moov_offset: Optional[int] = None
    moov_size: Optional[int] = None
    mdat_offset: Optional[int] = None
    mdat_size: Optional[int] = None
    mdat_count: int = 0
    is_faststart: bool = False
    mvhd_version: int = 0
    mvhd_timescale: int = 0
    mvhd_duration: int = 0
    mvhd_duration_sec: float = 0.0
    tracks: List[TrackInfo] = field(default_factory=list)

    @property
    def video_tracks(self) -> List[TrackInfo]:
        return [t for t in self.tracks if t.handler_type == "vide"]

    @property
    def audio_tracks(self) -> List[TrackInfo]:
        return [t for t in self.tracks if t.handler_type == "soun"]

    def to_dict(self) -> Dict[str, object]:
        data = asdict(self)
        data["video_track_count"] = len(self.video_tracks)
        data["audio_track_count"] = len(self.audio_tracks)
        return data


def _read_exact(fh: BinaryIO, n: int, context: str) -> bytes:
    buf = fh.read(n)
    if len(buf) != n:
        raise BMFFParseError(f"Unexpected EOF while reading {context}: expected {n} bytes, got {len(buf)}")
    return buf


def _decode_fourcc(raw: bytes) -> str:
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _decode_iso639(bits: int) -> str:
    c1 = ((bits >> 10) & 0x1F) + 0x60
    c2 = ((bits >> 5) & 0x1F) + 0x60
    c3 = (bits & 0x1F) + 0x60
    chars = []
    for c in (c1, c2, c3):
        if 0x61 <= c <= 0x7A:
            chars.append(chr(c))
        else:
            return "und"
    return "".join(chars)


def iter_boxes(fh: BinaryIO, start: int, end: int) -> List[BoxInfo]:
    """Iterate direct child ISO BMFF boxes within [start, end)."""
    boxes: List[BoxInfo] = []
    pos = start
    while pos < end:
        remaining = end - pos
        if remaining < 8:
            raise BMFFParseError(f"Truncated box header at offset {pos}: only {remaining} bytes left")
        fh.seek(pos)
        header = _read_exact(fh, 8, f"box header at {pos}")
        size32, raw_type = struct.unpack(">I4s", header)
        header_size = 8
        if size32 == 1:
            if remaining < 16:
                raise BMFFParseError(f"Truncated 64-bit largesize box at offset {pos}")
            size = struct.unpack(">Q", _read_exact(fh, 8, f"largesize at {pos}"))[0]
            header_size = 16
        elif size32 == 0:
            size = end - pos
        else:
            size = size32

        ext_type: Optional[str] = None
        if raw_type == b"uuid":
            if pos + header_size + 16 > end:
                raise BMFFParseError(f"Truncated uuid box header at offset {pos}")
            ext_type = _read_exact(fh, 16, f"uuid at {pos}").hex()
            header_size += 16

        if size < header_size:
            raise BMFFParseError(
                f"Invalid box '{_decode_fourcc(raw_type)}' at offset {pos}: size {size} < header {header_size}"
            )
        if pos + size > end:
            raise BMFFParseError(
                f"Box '{_decode_fourcc(raw_type)}' at offset {pos} extends past container end ({pos + size} > {end})"
            )

        boxes.append(
            BoxInfo(
                box_type=_decode_fourcc(raw_type),
                offset=pos,
                size=size,
                header_size=header_size,
                extended_type=ext_type,
            )
        )
        pos += size
    return boxes


def _parse_ftyp(fh: BinaryIO, box: BoxInfo) -> Tuple[str, int, List[str]]:
    if box.payload_size < 8:
        raise BMFFParseError(f"ftyp payload too small ({box.payload_size} bytes)")
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "ftyp")
    major = _decode_fourcc(data[0:4])
    minor = struct.unpack(">I", data[4:8])[0]
    compat: List[str] = []
    for off in range(8, len(data) - (len(data) - 8) % 4, 4):
        compat.append(_decode_fourcc(data[off : off + 4]))
    return major, minor, compat


def _parse_mvhd(fh: BinaryIO, box: BoxInfo) -> Tuple[int, int, int, float]:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "mvhd")
    if len(data) < 20:
        raise BMFFParseError("mvhd box truncated")
    version = data[0]
    if version == 0:
        if len(data) < 20:
            raise BMFFParseError("mvhd v0 truncated")
        timescale, duration = struct.unpack(">II", data[12:20])
    elif version == 1:
        if len(data) < 32:
            raise BMFFParseError("mvhd v1 truncated")
        timescale, duration = struct.unpack(">IQ", data[20:32])
    else:
        raise BMFFParseError(f"Unsupported mvhd version {version}")
    dur_sec = (duration / timescale) if timescale > 0 else 0.0
    return version, timescale, duration, dur_sec


def _parse_tkhd(fh: BinaryIO, box: BoxInfo, mvhd_timescale: int, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "tkhd")
    if len(data) < 4:
        raise BMFFParseError("tkhd truncated")
    version = data[0]
    if version == 0:
        if len(data) < 84:
            raise BMFFParseError("tkhd v0 truncated")
        track.track_id = struct.unpack(">I", data[12:16])[0]
        track.tkhd_duration = struct.unpack(">I", data[20:24])[0]
        w_fixed, h_fixed = struct.unpack(">II", data[76:84])
    elif version == 1:
        if len(data) < 96:
            raise BMFFParseError("tkhd v1 truncated")
        track.track_id = struct.unpack(">I", data[20:24])[0]
        track.tkhd_duration = struct.unpack(">Q", data[28:36])[0]
        w_fixed, h_fixed = struct.unpack(">II", data[88:96])
    else:
        raise BMFFParseError(f"Unsupported tkhd version {version}")
    track.tkhd_duration_sec = (track.tkhd_duration / mvhd_timescale) if mvhd_timescale > 0 else 0.0
    track.width = w_fixed / 65536.0
    track.height = h_fixed / 65536.0


def _parse_elst(fh: BinaryIO, box: BoxInfo, mvhd_timescale: int, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "elst")
    if len(data) < 8:
        return
    version = data[0]
    entry_count = struct.unpack(">I", data[4:8])[0]
    entries: List[EditListEntry] = []
    pos = 8
    step = 20 if version == 1 else 12
    for _ in range(entry_count):
        if pos + step > len(data):
            break
        if version == 1:
            seg_dur, media_time, rate_i, rate_f = struct.unpack(">Qqhh", data[pos : pos + 20])
        else:
            seg_dur, media_time, rate_i, rate_f = struct.unpack(">Iihh", data[pos : pos + 12])
        entries.append(
            EditListEntry(
                segment_duration=seg_dur,
                media_time=media_time,
                media_rate_int=rate_i,
                media_rate_frac=rate_f,
            )
        )
        pos += step
    track.edit_list = entries
    if entries and mvhd_timescale > 0:
        active_ticks = sum(e.segment_duration for e in entries if e.media_time >= 0)
        track.elst_duration_sec = active_ticks / mvhd_timescale


def _parse_mdhd(fh: BinaryIO, box: BoxInfo, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "mdhd")
    if len(data) < 24:
        raise BMFFParseError("mdhd truncated")
    version = data[0]
    if version == 0:
        timescale, duration, lang_bits = struct.unpack(">IIH", data[12:22])
    elif version == 1:
        if len(data) < 36:
            raise BMFFParseError("mdhd v1 truncated")
        timescale, duration, lang_bits = struct.unpack(">IQH", data[20:34])
    else:
        raise BMFFParseError(f"Unsupported mdhd version {version}")
    track.mdhd_timescale = timescale
    track.mdhd_duration = duration
    track.mdhd_duration_sec = (duration / timescale) if timescale > 0 else 0.0
    track.language = _decode_iso639(lang_bits)


def _parse_hdlr(fh: BinaryIO, box: BoxInfo, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "hdlr")
    if len(data) < 24:
        raise BMFFParseError("hdlr truncated")
    track.handler_type = _decode_fourcc(data[8:12])
    raw_name = data[24:].rstrip(b"\x00")
    # QuickTime hdlr sometimes stores a 1-byte Pascal length prefix
    if raw_name and raw_name[0] == len(raw_name) - 1:
        raw_name = raw_name[1:]
    track.handler_name = raw_name.decode("utf-8", errors="replace").strip()


def _parse_stsd(fh: BinaryIO, box: BoxInfo, track: TrackInfo) -> None:
    if box.payload_size < 16:
        return
    fh.seek(box.payload_offset)
    hdr = _read_exact(fh, 8, "stsd header")
    entry_count = struct.unpack(">I", hdr[4:8])[0]
    if entry_count < 1:
        return
    entries = iter_boxes(fh, box.payload_offset + 8, box.end_offset)
    if not entries:
        return
    first = entries[0]
    track.codec = first.box_type.strip()
    fh.seek(first.offset)
    sample_data = _read_exact(fh, min(first.size, 64), "stsd sample entry")
    if track.handler_type == "vide" and len(sample_data) >= 36:
        track.sample_width, track.sample_height = struct.unpack(">HH", sample_data[32:36])
    elif track.handler_type == "soun" and len(sample_data) >= 36:
        track.channels = struct.unpack(">H", sample_data[24:26])[0]
        sr_fixed = struct.unpack(">I", sample_data[32:36])[0]
        track.sample_rate = sr_fixed >> 16


def _parse_stts(fh: BinaryIO, box: BoxInfo, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "stts")
    if len(data) < 8:
        raise BMFFParseError("stts truncated")
    entry_count = struct.unpack(">I", data[4:8])[0]
    needed = 8 + entry_count * 8
    if len(data) < needed:
        raise BMFFParseError(f"stts truncated: need {needed} bytes, got {len(data)}")

    counts_by_delta: Dict[int, int] = {}
    entries: List[Tuple[int, int]] = []
    total_samples = 0
    total_ticks = 0
    pos = 8
    for _ in range(entry_count):
        cnt, delta = struct.unpack(">II", data[pos : pos + 8])
        pos += 8
        if cnt == 0:
            continue
        entries.append((cnt, delta))
        total_samples += cnt
        total_ticks += cnt * delta
        counts_by_delta[delta] = counts_by_delta.get(delta, 0) + cnt

    stats = STTSStats(
        entry_count=entry_count,
        sample_count=total_samples,
        total_ticks=total_ticks,
        entries_preview=entries[:12],
    )
    ts = track.mdhd_timescale
    if ts > 0:
        stats.duration_sec = total_ticks / ts
        if stats.duration_sec > 0 and total_samples > 0:
            stats.avg_fps = total_samples / stats.duration_sec

    if counts_by_delta:
        deltas = list(counts_by_delta.keys())
        stats.unique_deltas = len(deltas)
        stats.min_delta = min(deltas)
        stats.max_delta = max(deltas)
        stats.mode_delta = max(counts_by_delta.items(), key=lambda kv: kv[1])[0]
        if stats.min_delta > 0:
            stats.delta_ratio = stats.max_delta / stats.min_delta
        else:
            stats.delta_ratio = float("inf") if stats.max_delta > 0 else 1.0
        if ts > 0:
            stats.jitter_ms = (stats.max_delta - stats.min_delta) / ts * 1000.0
        if stats.unique_deltas > 1 and len(entries) == 2 and entries[1][0] == 1:
            stats.tail_only_variance = True

    track.stts = stats


def _parse_ctts(fh: BinaryIO, box: BoxInfo, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "ctts")
    if len(data) < 8:
        raise BMFFParseError("ctts truncated")
    version = data[0]
    entry_count = struct.unpack(">I", data[4:8])[0]
    needed = 8 + entry_count * 8
    if len(data) < needed:
        raise BMFFParseError(f"ctts truncated: need {needed} bytes, got {len(data)}")

    fmt = ">Ii" if version == 1 else ">II"
    min_off: Optional[int] = None
    max_off: Optional[int] = None
    sample_count = 0
    pos = 8
    for _ in range(entry_count):
        cnt, off = struct.unpack(fmt, data[pos : pos + 8])
        pos += 8
        sample_count += cnt
        if min_off is None or off < min_off:
            min_off = off
        if max_off is None or off > max_off:
            max_off = off

    ts = track.mdhd_timescale
    max_ms = (max_off / ts * 1000.0) if (max_off is not None and ts > 0) else 0.0
    track.ctts = CTTSStats(
        present=True,
        version=version,
        entry_count=entry_count,
        sample_count=sample_count,
        min_offset=min_off,
        max_offset=max_off,
        max_offset_ms=max_ms,
        has_negative_offsets=(min_off is not None and min_off < 0),
    )


def _parse_stsz(fh: BinaryIO, box: BoxInfo, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "stsz")
    if len(data) < 12:
        return
    uniform_size, sample_count = struct.unpack(">II", data[4:12])
    track.sample_count_stsz = sample_count
    if uniform_size != 0:
        track.payload_bytes = uniform_size * sample_count
    else:
        available = min(sample_count, (len(data) - 12) // 4)
        total = 0
        pos = 12
        for _ in range(available):
            total += struct.unpack(">I", data[pos : pos + 4])[0]
            pos += 4
        track.payload_bytes = total


def _parse_stss(fh: BinaryIO, box: BoxInfo, track: TrackInfo) -> None:
    fh.seek(box.payload_offset)
    data = _read_exact(fh, box.payload_size, "stss")
    if len(data) < 8:
        return
    entry_count = struct.unpack(">I", data[4:8])[0]
    available = min(entry_count, (len(data) - 8) // 4)
    sync_indices = [
        struct.unpack(">I", data[8 + i * 4 : 12 + i * 4])[0] for i in range(available)
    ]
    track.sync_sample_count = len(sync_indices)
    if sync_indices:
        gaps = [sync_indices[i + 1] - sync_indices[i] for i in range(len(sync_indices) - 1)]
        total_samples = track.stts.sample_count or track.sample_count_stsz
        if total_samples > 0 and total_samples >= sync_indices[-1]:
            gaps.append(total_samples - sync_indices[-1] + 1)
        track.max_gop_frames = max(gaps) if gaps else sync_indices[0]


def _parse_trak(fh: BinaryIO, trak_box: BoxInfo, mvhd_timescale: int) -> TrackInfo:
    track = TrackInfo()
    for child in iter_boxes(fh, trak_box.payload_offset, trak_box.end_offset):
        if child.box_type == "tkhd":
            _parse_tkhd(fh, child, mvhd_timescale, track)
        elif child.box_type == "edts":
            for echild in iter_boxes(fh, child.payload_offset, child.end_offset):
                if echild.box_type == "elst":
                    _parse_elst(fh, echild, mvhd_timescale, track)
        elif child.box_type == "mdia":
            minf_box: Optional[BoxInfo] = None
            for mchild in iter_boxes(fh, child.payload_offset, child.end_offset):
                if mchild.box_type == "mdhd":
                    _parse_mdhd(fh, mchild, track)
                elif mchild.box_type == "hdlr":
                    _parse_hdlr(fh, mchild, track)
                elif mchild.box_type == "minf":
                    minf_box = mchild
            if minf_box is not None:
                for sub in iter_boxes(fh, minf_box.payload_offset, minf_box.end_offset):
                    if sub.box_type == "stbl":
                        stbl_children = iter_boxes(fh, sub.payload_offset, sub.end_offset)
                        # Parse stts and stsz before stss so total sample count is known
                        order = {"stsd": 0, "stts": 1, "ctts": 2, "stsz": 3, "stss": 4}
                        for sb in sorted(stbl_children, key=lambda b: order.get(b.box_type, 9)):
                            if sb.box_type == "stsd":
                                _parse_stsd(fh, sb, track)
                            elif sb.box_type == "stts":
                                _parse_stts(fh, sb, track)
                            elif sb.box_type == "ctts":
                                _parse_ctts(fh, sb, track)
                            elif sb.box_type == "stsz":
                                _parse_stsz(fh, sb, track)
                            elif sb.box_type == "stss":
                                _parse_stss(fh, sb, track)
    dur = track.stts.duration_sec or track.mdhd_duration_sec
    if dur > 0 and track.payload_bytes > 0:
        track.avg_bitrate_kbps = (track.payload_bytes * 8.0) / dur / 1000.0
    return track


def inspect_mp4(path: os.PathLike[str] | str) -> MP4Inspection:
    """Inspect an ISO BMFF / MP4 file purely in Python without calling ffprobe."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"MP4 file not found: {file_path}")
    file_size = file_path.stat().st_size
    if file_size < 16:
        raise BMFFParseError(f"File too small to be an MP4 container ({file_size} bytes)")

    result = MP4Inspection(file_path=str(file_path), file_size=file_size)
    with file_path.open("rb") as fh:
        top_boxes = iter_boxes(fh, 0, file_size)
        result.top_level_boxes = top_boxes
        if not any(b.box_type == "ftyp" for b in top_boxes):
            raise BMFFParseError("Missing required top-level 'ftyp' box")

        moov_box: Optional[BoxInfo] = None
        for box in top_boxes:
            if box.box_type == "ftyp" and not result.major_brand:
                result.major_brand, result.minor_version, result.compatible_brands = _parse_ftyp(fh, box)
            elif box.box_type == "moov" and moov_box is None:
                moov_box = box
                result.moov_offset = box.offset
                result.moov_size = box.size
            elif box.box_type == "mdat":
                result.mdat_count += 1
                if result.mdat_offset is None:
                    result.mdat_offset = box.offset
                result.mdat_size = (result.mdat_size or 0) + box.size

        if moov_box is None:
            raise BMFFParseError("Missing required top-level 'moov' box (truncated or unfinalized MP4)")

        if result.moov_offset is not None and result.mdat_offset is not None:
            result.is_faststart = result.moov_offset < result.mdat_offset
        elif result.moov_offset is not None and result.mdat_offset is None:
            result.is_faststart = True

        moov_children = iter_boxes(fh, moov_box.payload_offset, moov_box.end_offset)
        # Parse mvhd first so timescale is known for tkhd/elst
        for child in moov_children:
            if child.box_type == "mvhd":
                (
                    result.mvhd_version,
                    result.mvhd_timescale,
                    result.mvhd_duration,
                    result.mvhd_duration_sec,
                ) = _parse_mvhd(fh, child)
                break

        for child in moov_children:
            if child.box_type == "trak":
                result.tracks.append(_parse_trak(fh, child, result.mvhd_timescale))

    return result
