"""Минимальный разбор MP4/M4V/MOV: индекс «время -> байтовый офсет» из moov/sidx."""

from __future__ import annotations

import struct
from typing import Awaitable, Callable, Iterator

MAX_MOOV_BYTES = 24 * 1024 * 1024


def _iter_boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int, int]]:
    """Перебирает атомы MP4: (type4, box_start, data_start, box_end)."""
    pos = start
    while pos + 8 <= end:
        size = struct.unpack_from(">I", data, pos)[0]
        box_type = data[pos + 4 : pos + 8]
        hdr_len = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            hdr_len = 16
        elif size == 0:
            size = end - pos
        if size < hdr_len:
            return
        box_end = pos + size
        if box_end > end:
            return
        yield box_type, pos, pos + hdr_len, box_end
        pos = box_end


def _parse_mdhd_timescale(data: bytes, start: int, end: int) -> int:
    if start + 4 > end:
        return 0
    version = data[start]
    if version == 1:
        if start + 24 > end:
            return 0
        return struct.unpack_from(">I", data, start + 20)[0]
    if start + 16 > end:
        return 0
    return struct.unpack_from(">I", data, start + 12)[0]


def _parse_hdlr_subtype(data: bytes, start: int, end: int) -> bytes:
    if start + 12 > end:
        return b""
    return data[start + 8 : start + 12]


def _parse_stts(data: bytes, start: int, end: int) -> list[tuple[int, int]]:
    if start + 8 > end:
        return []
    count = struct.unpack_from(">I", data, start + 4)[0]
    out: list[tuple[int, int]] = []
    pos = start + 8
    limit = min(count, max(0, (end - pos) // 8))
    for _ in range(limit):
        sample_count, sample_delta = struct.unpack_from(">II", data, pos)
        out.append((sample_count, sample_delta))
        pos += 8
    return out


def _parse_stsc(data: bytes, start: int, end: int) -> list[tuple[int, int, int]]:
    if start + 8 > end:
        return []
    count = struct.unpack_from(">I", data, start + 4)[0]
    out: list[tuple[int, int, int]] = []
    pos = start + 8
    limit = min(count, max(0, (end - pos) // 12))
    for _ in range(limit):
        first_chunk, samples_per_chunk, desc_idx = struct.unpack_from(">III", data, pos)
        out.append((first_chunk, samples_per_chunk, desc_idx))
        pos += 12
    return out


def _parse_stsz(data: bytes, start: int, end: int) -> tuple[int, list[int]]:
    if start + 12 > end:
        return 0, []
    sample_size, count = struct.unpack_from(">II", data, start + 4)
    if sample_size > 0:
        return sample_size, []
    sizes: list[int] = []
    pos = start + 12
    limit = min(count, max(0, (end - pos) // 4))
    for _ in range(limit):
        sizes.append(struct.unpack_from(">I", data, pos)[0])
        pos += 4
    return 0, sizes


def _parse_chunk_offsets(data: bytes, start: int, end: int, is_64: bool) -> list[int]:
    if start + 8 > end:
        return []
    count = struct.unpack_from(">I", data, start + 4)[0]
    pos = start + 8
    step = 8 if is_64 else 4
    fmt = ">Q" if is_64 else ">I"
    limit = min(count, max(0, (end - pos) // step))
    out: list[int] = []
    for _ in range(limit):
        out.append(struct.unpack_from(fmt, data, pos)[0])
        pos += step
    return out


def _parse_stss(data: bytes, start: int, end: int) -> set[int]:
    if start + 8 > end:
        return set()
    count = struct.unpack_from(">I", data, start + 4)[0]
    pos = start + 8
    limit = min(count, max(0, (end - pos) // 4))
    return {struct.unpack_from(">I", data, pos + i * 4)[0] for i in range(limit)}


def parse_moov_bytes(moov_data: bytes, min_step_sec: float = 1.0) -> list[tuple[float, int]]:
    """Извлекает отсортированный список (время_сек, абсолютный_байт) из видеодорожки moov."""
    best_points: list[tuple[float, int]] = []

    for btype, _, ds, be in _iter_boxes(moov_data, 0, len(moov_data)):
        if btype != b"trak":
            continue
        mdia = None
        for tt, _, tds, tbe in _iter_boxes(moov_data, ds, be):
            if tt == b"mdia":
                mdia = (tds, tbe)
                break
        if mdia is None:
            continue

        timescale = 0
        handler = b""
        minf = None
        for mt, _, mds, mbe in _iter_boxes(moov_data, mdia[0], mdia[1]):
            if mt == b"mdhd":
                timescale = _parse_mdhd_timescale(moov_data, mds, mbe)
            elif mt == b"hdlr":
                handler = _parse_hdlr_subtype(moov_data, mds, mbe)
            elif mt == b"minf":
                minf = (mds, mbe)

        if handler != b"vide" or timescale <= 0 or minf is None:
            continue

        stbl = None
        for nt, _, nds, nbe in _iter_boxes(moov_data, minf[0], minf[1]):
            if nt == b"stbl":
                stbl = (nds, nbe)
                break
        if stbl is None:
            continue

        stts: list[tuple[int, int]] = []
        stsc: list[tuple[int, int, int]] = []
        const_size = 0
        sizes: list[int] = []
        offsets: list[int] = []
        keyframes: set[int] = set()

        for st, _, sds, sbe in _iter_boxes(moov_data, stbl[0], stbl[1]):
            if st == b"stts":
                stts = _parse_stts(moov_data, sds, sbe)
            elif st == b"stsc":
                stsc = _parse_stsc(moov_data, sds, sbe)
            elif st == b"stsz":
                const_size, sizes = _parse_stsz(moov_data, sds, sbe)
            elif st == b"stco":
                offsets = _parse_chunk_offsets(moov_data, sds, sbe, is_64=False)
            elif st == b"co64":
                offsets = _parse_chunk_offsets(moov_data, sds, sbe, is_64=True)
            elif st == b"stss":
                keyframes = _parse_stss(moov_data, sds, sbe)

        if not stts or not stsc or not offsets:
            continue

        # Строим таблицу времени для каждого сэмпла (1-indexed)
        sample_times: list[int] = []
        cur_t = 0
        for s_count, s_delta in stts:
            for _ in range(s_count):
                sample_times.append(cur_t)
                cur_t += s_delta
        total_samples = len(sample_times)
        if total_samples < 2:
            continue

        points: dict[float, int] = {}
        last_recorded = -min_step_sec - 1.0
        sample_idx = 0
        num_chunks = len(offsets)
        stsc_pos = 0

        for chunk_num in range(1, num_chunks + 1):
            while stsc_pos + 1 < len(stsc) and stsc[stsc_pos + 1][0] <= chunk_num:
                stsc_pos += 1
            spc = stsc[stsc_pos][1]
            cur_off = offsets[chunk_num - 1]
            for _ in range(spc):
                if sample_idx >= total_samples:
                    break
                s_num = sample_idx + 1
                t_sec = sample_times[sample_idx] / float(timescale)
                is_sync = (not keyframes) or (s_num in keyframes)
                if is_sync and (t_sec - last_recorded >= min_step_sec or sample_idx == 0):
                    points.setdefault(round(t_sec, 3), int(cur_off))
                    last_recorded = t_sec
                s_size = const_size if const_size > 0 else (sizes[sample_idx] if sample_idx < len(sizes) else 0)
                cur_off += s_size
                sample_idx += 1
            if sample_idx >= total_samples:
                break

        cand = sorted(points.items())
        if len(cand) > len(best_points):
            best_points = cand

    return best_points


def _parse_sidx(data: bytes, box_end: int) -> list[tuple[float, int]]:
    """Разбор fragmented MP4 sidx (Segment Index Box)."""
    if len(data) < 28:
        return []
    version = data[0]
    pos = 4 + 4  # version/flags + reference_ID
    timescale = struct.unpack_from(">I", data, pos)[0]
    pos += 4
    if timescale <= 0:
        return []
    if version == 0:
        earliest_pt, first_off = struct.unpack_from(">II", data, pos)
        pos += 8
    else:
        if pos + 16 > len(data):
            return []
        earliest_pt, first_off = struct.unpack_from(">QQ", data, pos)
        pos += 16
    pos += 2  # reserved
    if pos + 2 > len(data):
        return []
    ref_count = struct.unpack_from(">H", data, pos)[0]
    pos += 2

    cur_off = box_end + first_off
    cur_t = earliest_pt
    out: list[tuple[float, int]] = []
    for _ in range(ref_count):
        if pos + 12 > len(data):
            break
        w0, sub_dur, _ = struct.unpack_from(">III", data, pos)
        pos += 12
        ref_size = w0 & 0x7FFFFFFF
        ref_type = (w0 >> 31) & 1
        if ref_type == 0:
            out.append((round(cur_t / float(timescale), 3), int(cur_off)))
        cur_off += ref_size
        cur_t += sub_dur
    return out


async def parse_mp4_time_index(
    read_range: Callable[[int, int], Awaitable[bytes]],
    file_size: int,
) -> tuple[list[float], list[int]] | None:
    """Асинхронно ищет moov (или sidx) в MP4/M4V/MOV и строит индекс (times, offsets)."""
    if file_size < 16:
        return None
    pos = 0
    sidx_points: list[tuple[float, int]] = []

    for _ in range(64):
        if pos + 8 > file_size:
            break
        hdr = await read_range(pos, min(16, file_size - pos))
        if len(hdr) < 8:
            break
        size = struct.unpack_from(">I", hdr, 0)[0]
        box_type = hdr[4:8]
        hdr_len = 8
        if size == 1:
            if len(hdr) < 16:
                break
            size = struct.unpack_from(">Q", hdr, 8)[0]
            hdr_len = 16
        elif size == 0:
            size = file_size - pos
        if size < hdr_len or pos + size > file_size:
            break

        if box_type == b"moov":
            payload_len = size - hdr_len
            if 0 < payload_len <= MAX_MOOV_BYTES:
                moov_payload = await read_range(pos + hdr_len, payload_len)
                pts = parse_moov_bytes(moov_payload)
                if len(pts) >= 2:
                    return ([p[0] for p in pts], [p[1] for p in pts])
            break
        if box_type == b"sidx" and (size - hdr_len) <= 1024 * 1024:
            payload = await read_range(pos + hdr_len, size - hdr_len)
            sidx_points.extend(_parse_sidx(payload, pos + size))

        pos += size

    if len(sidx_points) >= 2:
        sidx_points.sort()
        return ([p[0] for p in sidx_points], [p[1] for p in sidx_points])
    return None
