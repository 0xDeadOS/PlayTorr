"""Минимальный разбор Matroska: индекс «время -> байтовый офсет кластера» из Cues."""

from __future__ import annotations

from typing import Iterator

ID_EBML = 0x1A45DFA3
ID_SEGMENT = 0x18538067
ID_SEEKHEAD = 0x114D9B74
ID_SEEK = 0x4DBB
ID_SEEKID = 0x53AB
ID_SEEKPOS = 0x53AC
ID_INFO = 0x1549A966
ID_TIMESCALE = 0x2AD7B1
ID_CUES = 0x1C53BB6B
ID_CUEPOINT = 0xBB
ID_CUETIME = 0xB3
ID_CUETRACKPOS = 0xB7
ID_CUECLUSTERPOS = 0xF1
ID_CLUSTER = 0x1F43B675


def _read_vint(data: bytes, pos: int, keep_marker: bool) -> tuple[int, int, bool] | None:
    """Возвращает (значение, длина, unknown_size) или None, если данных не хватает."""
    if pos >= len(data):
        return None
    first = data[pos]
    length = 1
    mask = 0x80
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(data):
        return None
    value = first if keep_marker else first & (mask - 1)
    for i in range(1, length):
        value = (value << 8) | data[pos + i]
    unknown = (not keep_marker) and value == (1 << (7 * length)) - 1
    return value, length, unknown


def _iter_elements(data: bytes, start: int, end: int) -> Iterator[tuple[int, int, int]]:
    """Перебирает элементы: (id, начало данных, размер). Неизвестный размер -> до end."""
    pos = start
    while pos < end:
        eid = _read_vint(data, pos, True)
        if eid is None:
            return
        size = _read_vint(data, pos + eid[1], False)
        if size is None:
            return
        data_start = pos + eid[1] + size[1]
        data_size = (end - data_start) if size[2] else size[0]
        yield eid[0], data_start, data_size
        pos = data_start + data_size


def _uint(data: bytes, start: int, size: int) -> int:
    return int.from_bytes(data[start : start + size], "big")


def parse_seekhead_entries(data: bytes) -> list[tuple[int, int]]:
    """Разбирает элемент SeekHead (или его тело) и возвращает список (seek_id, seek_pos)."""
    entries: list[tuple[int, int]] = []
    scan_start = 0
    scan_end = len(data)
    for eid, ds, size in _iter_elements(data, 0, len(data)):
        if eid == ID_SEEKHEAD:
            scan_start = ds
            scan_end = min(len(data), ds + size)
            break
    for sid, sds, ssize in _iter_elements(data, scan_start, scan_end):
        if sid != ID_SEEK:
            continue
        seek_id = None
        seek_pos = None
        for cid, cds, csize in _iter_elements(data, sds, min(sds + ssize, scan_end)):
            if cid == ID_SEEKID:
                seek_id = _uint(data, cds, csize)
            elif cid == ID_SEEKPOS:
                seek_pos = _uint(data, cds, csize)
        if seek_id is not None and seek_pos is not None:
            entries.append((seek_id, seek_pos))
    return entries


def parse_info_timescale(data: bytes) -> int | None:
    """Разбирает элемент Info и возвращает TimecodeScale (или None)."""
    for eid, ds, size in _iter_elements(data, 0, len(data)):
        if eid == ID_INFO:
            for cid, cds, csize in _iter_elements(data, ds, min(len(data), ds + size)):
                if cid == ID_TIMESCALE:
                    val = _uint(data, cds, csize)
                    return val or None
    return None


def parse_segment_head(data: bytes) -> dict | None:
    """Ищет начало данных Segment, TimecodeScale, Cues и ссылки на вторичные SeekHead/Info."""
    seg_start = None
    seg_end = len(data)
    for eid, ds, size in _iter_elements(data, 0, len(data)):
        if eid == ID_SEGMENT:
            seg_start = ds
            seg_end = len(data) if size <= 0 or ds + size > len(data) else ds + size
            break
    if seg_start is None:
        return None

    timescale = 1_000_000
    cues_rel: int | None = None
    seekhead_rels: list[int] = []
    info_rel: int | None = None
    has_info = False
    for eid, ds, size in _iter_elements(data, seg_start, seg_end):
        if eid == ID_CLUSTER:
            break
        if eid == ID_SEEKHEAD:
            sh_end = min(ds + size, len(data))
            for seek_id, seek_pos in parse_seekhead_entries(data[ds:sh_end]):
                if seek_id == ID_CUES:
                    cues_rel = seek_pos
                elif seek_id == ID_SEEKHEAD:
                    if seek_pos not in seekhead_rels:
                        seekhead_rels.append(seek_pos)
                elif seek_id == ID_INFO and info_rel is None:
                    info_rel = seek_pos
        elif eid == ID_INFO:
            has_info = True
            for cid, cds, csize in _iter_elements(data, ds, min(ds + size, len(data))):
                if cid == ID_TIMESCALE:
                    timescale = _uint(data, cds, csize) or timescale
    return {
        "segment_start": seg_start,
        "timescale": timescale,
        "cues_rel": cues_rel,
        "seekhead_rels": seekhead_rels,
        "info_rel": info_rel,
        "has_info": has_info,
    }


def find_cues_in_tail(data: bytes, tail_start_offset: int, segment_start: int) -> int | None:
    """Ищет элемент Cues (0x1C53BB6B) в хвосте файла и возвращает его абсолютный офсет."""
    sig = b"\x1c\x53\xbb\x6b"
    pos = 0
    while True:
        idx = data.find(sig, pos)
        if idx < 0:
            return None
        abs_off = tail_start_offset + idx
        if abs_off >= segment_start:
            hs = element_header_size(data[idx:])
            if hs is not None:
                hdr_len, body_len = hs
                if body_len > 0 and idx + hdr_len < len(data):
                    probe_end = min(len(data), idx + hdr_len + body_len)
                    # Убеждаемся, что внутри действительно есть хотя бы один валидный CuePoint
                    has_cuepoint = False
                    for pid, _pds, psize in _iter_elements(data, idx + hdr_len, probe_end):
                        if pid == ID_CUEPOINT and psize > 0:
                            has_cuepoint = True
                            break
                        break
                    if has_cuepoint:
                        return abs_off
        pos = idx + 1


def element_header_size(data: bytes) -> tuple[int, int] | None:
    """Для начала элемента возвращает (длина заголовка, размер данных)."""
    eid = _read_vint(data, 0, True)
    if eid is None:
        return None
    size = _read_vint(data, eid[1], False)
    if size is None or size[2]:
        return None
    return eid[1] + size[1], size[0]


def parse_cues(data: bytes, segment_start: int, timescale: int) -> list[tuple[float, int]]:
    """Возвращает отсортированный список (секунды, абсолютный офсет кластера в файле)."""
    out: dict[float, int] = {}
    for eid, ds, size in _iter_elements(data, 0, len(data)):
        if eid != ID_CUES:
            continue
        end = min(len(data), ds + size)
        for pid, pds, psize in _iter_elements(data, ds, end):
            if pid != ID_CUEPOINT:
                continue
            cue_time = None
            cluster_pos = None
            for cid, cds, csize in _iter_elements(data, pds, min(end, pds + psize)):
                if cid == ID_CUETIME:
                    cue_time = _uint(data, cds, csize)
                elif cid == ID_CUETRACKPOS and cluster_pos is None:
                    for tid, tds, tsize in _iter_elements(data, cds, min(end, cds + csize)):
                        if tid == ID_CUECLUSTERPOS:
                            cluster_pos = _uint(data, tds, tsize)
            if cue_time is not None and cluster_pos is not None:
                t = round(cue_time * timescale / 1e9, 3)
                out.setdefault(t, segment_start + cluster_pos)
    return sorted(out.items())
