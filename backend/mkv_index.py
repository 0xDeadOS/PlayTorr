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


def parse_segment_head(data: bytes) -> dict | None:
    """Ищет начало данных Segment, TimecodeScale и позицию Cues (относительно Segment)."""
    seg_start = None
    for eid, ds, size in _iter_elements(data, 0, len(data)):
        if eid == ID_SEGMENT:
            seg_start = ds
            seg_end = len(data) if size <= 0 or ds + size > len(data) else ds + size
            break
    if seg_start is None:
        return None

    timescale = 1_000_000
    cues_rel: int | None = None
    for eid, ds, size in _iter_elements(data, seg_start, seg_end):
        if eid == ID_CLUSTER:
            break
        if eid == ID_SEEKHEAD:
            for sid, sds, ssize in _iter_elements(data, ds, min(ds + size, len(data))):
                if sid != ID_SEEK:
                    continue
                seek_id = None
                seek_pos = None
                for cid, cds, csize in _iter_elements(data, sds, min(sds + ssize, len(data))):
                    if cid == ID_SEEKID:
                        seek_id = _uint(data, cds, csize)
                    elif cid == ID_SEEKPOS:
                        seek_pos = _uint(data, cds, csize)
                if seek_id == ID_CUES and seek_pos is not None:
                    cues_rel = seek_pos
        elif eid == ID_INFO:
            for cid, cds, csize in _iter_elements(data, ds, min(ds + size, len(data))):
                if cid == ID_TIMESCALE:
                    timescale = _uint(data, cds, csize) or timescale
    return {"segment_start": seg_start, "timescale": timescale, "cues_rel": cues_rel}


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
