"""DDP 2.00 fileset writer (DDPID, DDPMS, IMAGE.DAT, PQDESCR).

All descriptor files are fixed-width ASCII records, space padded. DDPID and
DDPMS use 128-byte records, PQDESCR uses 64-byte "VVVS" packets. Image LBA 0 is
disc time 00:00:00, so the track 1 pre-gap is part of IMAGE.DAT and
index 01 of track 1 starts at LBA 150 or later.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from typing import Callable, List, Optional

from .audio import BYTES_PER_FRAME, FPS, prepare
from .metadata import DiscMeta, Track, validate_all

DDPID_SIZE = 128
DDPMS_SIZE = 128
PQ_SIZE = 64
# Byte order of 16-bit samples written to IMAGE.DAT ("little" = Red Book/WAV order).
AUDIO_BYTE_ORDER = "little"
FILES = ["IMAGE.DAT", "DDPID", "DDPMS", "PQDESCR", "CDTEXT.BIN", "PQ_Tracklist.txt"]


def _field(s: str, n: int) -> bytes:
    return s.encode("ascii")[:n].ljust(n, b" ")


def _num(v: int, n: int) -> str:
    return str(v).rjust(n, "0")


def msf(frames: int) -> str:
    m, rem = divmod(frames, 60 * FPS)
    s, f = divmod(rem, FPS)
    return f"{m:02d}:{s:02d}:{f:02d}"


def folder_name(album_title: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", album_title.strip()).strip("_") or "Album"
    return f"{safe}_DDP"


LEADOUT_FRAMES = 90 * FPS  # Red Book minimum lead-out (1:30)
CONTROL = "01"  # control nibble 0 (2-ch audio, no pre-emphasis, copy prohibited) + "1" normal


def ean13(upc: str) -> str:
    upc = upc.strip()
    return upc.rjust(13, "0") if upc else ""


def build_ddpid(disc: DiscMeta) -> bytes:
    """DDP 2.00 identifier, 128 bytes (layout follows the DDP 2.00 loader fields)."""
    rec = (
        _field("DDP 2.00", 8)
        + _field(ean13(disc.upc), 13)
        + _field("00000000", 8)  # map stream pointer
        + _field("00000003", 8)  # map stream length (128-byte packets)
        + _field("1", 1)  # media number
        + _field(disc.album_title.strip(), 48)  # master ID
        + _field("", 1)  # book specifier
        + _field("CD", 2)
        + _field("1", 1)  # number of sides
        + _field("1", 1)  # current side
        + _field("", 1)  # layers
        + _field("", 1)  # current layer
        + _field("00", 2)  # user text length
    )
    return rec.ljust(DDPID_SIZE, b" ")


def _map_packet(stream_type: str, length: int, sub: str, mode: str, ident: str) -> bytes:
    rec = (
        _field("VVVM", 4)
        + _field(stream_type, 2)
        + _field(_num(0, 8), 8)  # data stream pointer
        + _field(_num(length, 8), 8)  # data stream length in blocks
        + _field(_num(0, 8), 8)  # data stream start
        + _field(sub, 8)  # subcode descriptor
        + _field(mode, 2)  # CD mode
        + _field("0" if mode == "DA" else "", 1)  # source storage mode: user data only
        + _field("", 1)  # scrambled
        + _field(_num(0, 4), 4)  # pre-gap part 1
        + _field(_num(0, 4), 4)  # pre-gap part 2 / pause
        + _field(_num(0, 4), 4)  # post-gap
        + _field("1", 1)  # media number
        + _field("", 2)  # track
        + _field("", 2)  # index
        + _field("", 12)  # ISRC
        + _field("017", 3)
        + _field(ident, 17)
        + _field("", 1)  # new orange
        + _field(_num(0, 4), 4)
        + _field(_num(0, 8), 8)
        + _field(_num(0, 9), 9)
    )
    return rec.ljust(DDPMS_SIZE, b" ")


def build_ddpms(total: int, pq_records: int, text_packs: int) -> bytes:
    """Map stream: audio (IMAGE.DAT), PQ descriptor stream, then CD-Text stream."""
    return (
        _map_packet("D0", total, "", "DA", "IMAGE.DAT")
        + _map_packet("S0", pq_records, "PQ DESCR", "DA", "PQDESCR")
        + _map_packet("S0", text_packs, "CDTEXT", "DA", "CDTEXT.BIN")
    )


def _crc16(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc ^ 0xFFFF


def _text_packs(pack_type: int, strings: List[str], seq: int) -> List[bytes]:
    """Pack one CD-Text field (album string followed by one string per track)."""
    data = b"".join(x.encode("ascii") + b"\0" for x in strings)
    starts, pos = [], 0
    for x in strings:
        starts.append(pos)
        pos += len(x) + 1
    packs = []
    for off in range(0, len(data), 12):
        k = max(i for i, st in enumerate(starts) if st <= off)
        chunk = data[off:off + 12].ljust(12, b"\0")
        head = bytes([pack_type, k, seq + len(packs), min(off - starts[k], 15)])
        body = head + chunk
        packs.append(body + _crc16(body).to_bytes(2, "big"))
    return packs


def build_cdtext(disc: DiscMeta, tracks: List[Track]) -> tuple:
    """CD-Text lead-in stream (18-byte packs): titles, performers, UPC/ISRC, block size."""
    fields = [
        (0x80, [disc.album_title.strip()] + [t.title.strip() for t in tracks]),
        (0x81, [disc.album_artist.strip()] + [t.artist.strip() for t in tracks]),
        (0x8E, [ean13(disc.upc)] + [t.isrc.strip().upper() for t in tracks]),
    ]
    packs: List[bytes] = []
    counts = [0] * 16
    for ptype, strings in fields:
        new = _text_packs(ptype, strings, len(packs))
        counts[ptype - 0x80] = len(new)
        packs += new
    counts[15] = 3
    last_seq = len(packs) + 2
    info = bytes([1, 1, len(tracks), 0]) + bytes(counts) + bytes([last_seq] + [0] * 7)
    info += bytes([0x09] + [0] * 7)  # block 0 language: English
    for i in range(3):
        body = bytes([0x8F, i, len(packs), 0]) + info[i * 12:(i + 1) * 12]
        packs.append(body + _crc16(body).to_bytes(2, "big"))
    return b"".join(packs), len(packs)


def build_pq(
    disc: DiscMeta, tracks: List[Track], starts: List[int], pregap_starts: List[int], total: int
) -> bytes:
    """One lead-in, (index 00 + index 01) per track, two lead-out packets; no header."""
    out: List[bytes] = []

    def packet(trk: str, idx: str, lba: int, isrc: str = "", upc: str = "") -> None:
        t = msf(lba).replace(":", "")
        rec = (
            _field("VVVS", 4)
            + _field(trk, 2)
            + _field(idx, 2)
            + _field("00", 2)  # reserved hours
            + _field(t, 6)
            + _field(CONTROL, 2)
            + _field("", 2)  # reserved control byte
            + _field(isrc, 12)
            + _field(upc, 13)
            + _field("", 19)  # user text
        )
        out.append(rec)

    packet("00", "00", 0, upc=ean13(disc.upc))
    for i, t in enumerate(tracks):
        trk = f"{i + 1:02d}"
        first = True
        if t.pause_frames > 0:
            packet(trk, "00", pregap_starts[i], isrc=t.isrc.strip().upper())
            first = False
        packet(trk, "01", starts[i], isrc=t.isrc.strip().upper() if first else "")
    packet("AA", "01", total)
    packet("AA", "01", total + LEADOUT_FRAMES)
    assert all(len(r) == PQ_SIZE for r in out)
    return b"".join(out)


def build_tracklist(disc: DiscMeta, tracks: List[Track], starts: List[int], total: int) -> str:
    lines = [
        f"TITLE: {disc.album_title.strip()}",
        f"PERFORMER: {disc.album_artist.strip()}",
        f"CATALOG: {disc.catalog_id.strip()}",
    ]
    if disc.upc.strip():
        lines.append(f"UPC/EAN: {disc.upc.strip()}")
    lines += ["", "TRK  START(INDEX 01)  LENGTH    PAUSE     ISRC          ARTIST - TITLE"]
    for i, t in enumerate(tracks):
        lines.append(
            f"{i + 1:02d}   {msf(starts[i])}         {msf(t.frames)}  {msf(t.pause_frames)}  "
            f"{t.isrc.strip().upper()}  {t.artist.strip()} - {t.title.strip()}"
        )
    lines.append(f"AA   {msf(total)}         (lead-out)")
    lines.append(f"TOTAL: {msf(total)} ({total} frames)")
    return "\n".join(lines) + "\n"


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def export_ddp(
    disc: DiscMeta,
    tracks: List[Track],
    out_parent: str,
    overwrite: bool = False,
    progress: Optional[Callable[[int, int, str], None]] = None,
) -> str:
    """Write the fileset into ``out_parent/[Album_Title]_DDP`` and return that path."""
    errs = validate_all(disc, tracks)
    if errs:
        raise ValueError("Metadata incomplete:\n" + "\n".join(errs))

    out = os.path.join(out_parent, folder_name(disc.album_title))
    if os.path.exists(out):
        if not overwrite:
            raise FileExistsError(out)
        for name in FILES + ["checksum.md5"]:
            p = os.path.join(out, name)
            if os.path.isfile(p):
                os.remove(p)
    os.makedirs(out, exist_ok=True)

    starts: List[int] = []
    pregap_starts: List[int] = []
    cursor = 0
    n = len(tracks)
    with open(os.path.join(out, "IMAGE.DAT"), "wb") as img:
        for i, t in enumerate(tracks):
            if progress:
                progress(i, n, os.path.basename(t.path))
            pregap_starts.append(cursor)
            img.write(bytes(t.pause_frames * BYTES_PER_FRAME))
            cursor += t.pause_frames
            starts.append(cursor)
            pcm = prepare(t.path, seed=i)
            if len(pcm) // (BYTES_PER_FRAME // 4) != t.frames:
                t.frames = len(pcm) // (BYTES_PER_FRAME // 4)
            if AUDIO_BYTE_ORDER == "big":
                pcm = pcm.astype(">i2")
            else:
                pcm = pcm.astype("<i2")
            img.write(pcm.tobytes())
            cursor += t.frames
    total = cursor

    def write(name: str, data: bytes) -> None:
        with open(os.path.join(out, name), "wb") as f:
            f.write(data)

    write("DDPID", build_ddpid(disc))
    pq = build_pq(disc, tracks, starts, pregap_starts, total)
    cdtext, n_text = build_cdtext(disc, tracks)
    write("DDPMS", build_ddpms(total, len(pq) // PQ_SIZE, n_text))
    write("CDTEXT.BIN", cdtext)
    write("PQDESCR", pq)
    write("PQ_Tracklist.txt", build_tracklist(disc, tracks, starts, total).encode("ascii"))
    with open(os.path.join(out, "checksum.md5"), "w", newline="\n") as f:
        for name in FILES:
            f.write(f"{_md5(os.path.join(out, name))}  {name}\n")
    if progress:
        progress(n, n, "done")
    return out


def open_folder(path: str) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", path])
    elif sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", path])
