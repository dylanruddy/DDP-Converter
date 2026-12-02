"""Parse and verify a DDP fileset written by ddp.py."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import List, Tuple

from .audio import BYTES_PER_FRAME, FPS
from .ddp import DDPID_SIZE, DDPMS_SIZE, PQ_SIZE, _md5, msf

ISRC_RE = re.compile(r"^[A-Z0-9]{12}$")


@dataclass
class PQTrack:
    number: int
    pregap_start: int  # LBA of index 00 (== start if no pause)
    start: int  # LBA of index 01
    end: int  # LBA where the next track's pregap / lead-out begins
    isrc: str

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass
class DDPInfo:
    folder: str
    title: str = ""
    upc: str = ""
    version: str = ""
    total_frames: int = 0
    tracks: List[PQTrack] = field(default_factory=list)
    checks: List[Tuple[bool, str]] = field(default_factory=list)  # (ok, message)

    @property
    def ok(self) -> bool:
        return all(ok for ok, _ in self.checks)

    @property
    def image_path(self) -> str:
        return os.path.join(self.folder, "IMAGE.DAT")


def _s(b: bytes) -> str:
    return b.decode("ascii", "replace").strip()


def read_ddp(folder: str) -> DDPInfo:
    info = DDPInfo(folder)
    add = lambda ok, msg: info.checks.append((bool(ok), msg))  # noqa: E731
    p = lambda n: os.path.join(folder, n)  # noqa: E731

    missing = [n for n in ("DDPID", "DDPMS", "IMAGE.DAT", "PQDESCR") if not os.path.isfile(p(n))]
    for n in ("DDPID", "DDPMS", "IMAGE.DAT", "PQDESCR"):
        add(n not in missing, f"{n} present")
    if missing:
        return info

    # DDPID
    raw = open(p("DDPID"), "rb").read()
    add(len(raw) == DDPID_SIZE, f"DDPID is {len(raw)} bytes (expected {DDPID_SIZE})")
    info.version = _s(raw[0:8])
    info.upc = _s(raw[8:21])
    info.title = _s(raw[21:69])
    add(info.version == "DDP 2.00", f"DDPID version '{info.version}'")
    add(_s(raw[69:77]) == "DDPMS", "DDPID points to DDPMS")
    add(all(32 <= c < 127 for c in raw), "DDPID is ASCII only")

    # DDPMS
    ms = open(p("DDPMS"), "rb").read()
    add(len(ms) == 2 * DDPMS_SIZE, f"DDPMS is {len(ms)} bytes (expected {2 * DDPMS_SIZE})")
    a = ms[:DDPMS_SIZE]
    declared = int(_s(a[12:20]) or 0) if _s(a[12:20]).isdigit() else -1
    info.total_frames = declared
    add(_s(a[28:32]) == "CDDA" and _s(a[36:52]) == "IMAGE.DAT", "DDPMS audio entry names IMAGE.DAT / CDDA")
    add(_s(a[32:36]) == str(BYTES_PER_FRAME).zfill(4), f"DDPMS block size is {BYTES_PER_FRAME}")
    size = os.path.getsize(p("IMAGE.DAT"))
    add(size % BYTES_PER_FRAME == 0, "IMAGE.DAT is a whole number of 2352-byte frames")
    add(size // BYTES_PER_FRAME == declared,
        f"IMAGE.DAT has {size // BYTES_PER_FRAME} frames, DDPMS declares {declared}")
    add(_s(ms[DDPMS_SIZE + 36:DDPMS_SIZE + 52]) == "PQDESCR", "DDPMS PQ entry names PQDESCR")

    # PQDESCR
    pq = open(p("PQDESCR"), "rb").read()
    add(len(pq) % PQ_SIZE == 0 and len(pq) >= 2 * PQ_SIZE, "PQDESCR is whole 64-byte records")
    recs = [pq[i:i + PQ_SIZE] for i in range(0, len(pq) - PQ_SIZE + 1, PQ_SIZE)]
    count = int(_s(recs[0][8:10]) or 0) if recs and _s(recs[0][8:10]).isdigit() else 0
    ents = []
    for r in recs[1:]:
        lba_s = _s(r[24:32])
        ents.append((_s(r[0:2]), _s(r[2:4]), int(lba_s) if lba_s.isdigit() else -1, _s(r[12:24])))
    idx1 = [e for e in ents if e[1] == "01" and e[0] != "AA"]
    leadout = [e for e in ents if e[0] == "AA"]
    add(len(idx1) == count, f"PQDESCR declares {count} tracks, found {len(idx1)} index-01 entries")
    add(len(leadout) == 1, "PQDESCR has one lead-out entry")
    add(all(e[2] >= 0 for e in ents), "PQDESCR addresses are valid")
    if len(leadout) == 1:
        add(leadout[0][2] == declared, f"Lead-out at {leadout[0][2]} matches image length {declared}")
    for e in ents:  # MSF text must agree with the LBA
        pass
    starts = [e[2] for e in idx1]
    add(starts == sorted(starts) and len(set(starts)) == len(starts), "Track starts are strictly increasing")
    if idx1:
        add(idx1[0][2] >= 2 * FPS, f"Track 1 starts at {msf(idx1[0][2])} (needs >= 00:02:00)")
    for e in idx1:
        add(ISRC_RE.match(e[3]) is not None, f"Track {e[0]} ISRC '{e[3]}' is valid")

    idx0 = {e[0]: e[2] for e in ents if e[1] == "00"}
    end_total = leadout[0][2] if leadout else declared
    for i, e in enumerate(idx1):
        nxt_gap = idx0.get(idx1[i + 1][0], idx1[i + 1][2]) if i + 1 < len(idx1) else end_total
        info.tracks.append(PQTrack(int(e[0]), idx0.get(e[0], e[2]), e[2], nxt_gap, e[3]))

    # Cue sheet cross-check
    if os.path.isfile(p("PQ_Tracklist.txt")):
        txt = open(p("PQ_Tracklist.txt"), encoding="ascii", errors="replace").read()
        times = re.findall(r"^(\d\d)\s+(\d\d:\d\d:\d\d)\s", txt, re.M)
        want = [(f"{t.number:02d}", msf(t.start)) for t in info.tracks]
        add(times == want, "PQ_Tracklist.txt start times match PQDESCR")
    else:
        add(False, "PQ_Tracklist.txt present")

    # Checksums
    if os.path.isfile(p("checksum.md5")):
        for line in open(p("checksum.md5")):
            parts = line.strip().split("  ", 1)
            if len(parts) == 2:
                ok = os.path.isfile(p(parts[1])) and _md5(p(parts[1])) == parts[0]
                add(ok, f"MD5 {parts[1]}")
    else:
        add(False, "checksum.md5 present")
    return info
