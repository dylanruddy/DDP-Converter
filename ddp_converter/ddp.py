"""DDP 2.00 fileset writer (DDPID, DDPMS, IMAGE.DAT, PQDESCR).

All descriptor files are fixed-width ASCII records, space padded. DDPID and
DDPMS use 128-byte records, PQDESCR uses 64-byte records. Image LBA 0 is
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
FILES = ["IMAGE.DAT", "DDPID", "DDPMS", "PQDESCR", "PQ_Tracklist.txt"]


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


def build_ddpid(disc: DiscMeta) -> bytes:
    rec = (
        _field("DDP 2.00", 8)
        + _field(disc.upc.strip(), 13)
        + _field(disc.album_title.strip(), 48)
        + _field("DDPMS", 8)
    )
    return rec.ljust(DDPID_SIZE, b" ")


def build_ddpms(total: int) -> bytes:
    """Map stream: one entry for IMAGE.DAT (audio) and one for PQDESCR."""
    audio = (
        _field("VVVM", 4)
        + _field(_num(0, 8), 8)  # DSP: start LBA
        + _field(_num(total, 8), 8)  # DSL: length in frames
        + _field(_num(0, 8), 8)  # DSS: start offset in stream
        + _field("CDDA", 4)  # DSM: data mode
        + _field(_num(BYTES_PER_FRAME, 4), 4)  # block size
        + _field("IMAGE.DAT", 16)
    )
    pq = (
        _field("VVVM", 4)
        + _field(_num(0, 8), 8)
        + _field(_num(0, 8), 8)
        + _field(_num(0, 8), 8)
        + _field("PQ", 4)
        + _field(_num(PQ_SIZE, 4), 4)
        + _field("PQDESCR", 16)
    )
    return audio.ljust(DDPMS_SIZE, b" ") + pq.ljust(DDPMS_SIZE, b" ")


def build_pq(tracks: List[Track], starts: List[int], pregap_starts: List[int], total: int) -> bytes:
    """starts[i] = LBA of index 01; pregap_starts[i] = LBA of index 00."""
    entries = [(_field("PQ 2.00", 8) + _field(_num(len(tracks), 2), 2)).ljust(PQ_SIZE, b" ")]

    def entry(trk: str, idx: str, lba: int, isrc: str) -> bytes:
        rec = (
            _field(trk, 2)
            + _field(idx, 2)
            + _field(msf(lba).replace(":", ""), 6)
            + _field("00", 2)  # control: 2-ch audio, no pre-emphasis, copy prohibited
            + _field(isrc, 12)
            + _field(_num(lba, 8), 8)
        )
        return rec.ljust(PQ_SIZE, b" ")

    for i, t in enumerate(tracks):
        isrc = t.isrc.strip().upper()
        if t.pause_frames > 0:
            entries.append(entry(f"{i + 1:02d}", "00", pregap_starts[i], isrc))
        entries.append(entry(f"{i + 1:02d}", "01", starts[i], isrc))
    entries.append(entry("AA", "01", total, ""))
    return b"".join(entries)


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
    write("DDPMS", build_ddpms(total))
    write("PQDESCR", build_pq(tracks, starts, pregap_starts, total))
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
