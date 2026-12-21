"""Parse and verify a DDP fileset written by ddp.py."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import List, Tuple

from .audio import BYTES_PER_FRAME, FPS
from .ddp import DDPID_SIZE, DDPMS_SIZE, PQ_SIZE, _crc16, _md5, msf

ISRC_RE = re.compile(r"^[A-Z0-9]{12}$")


@dataclass
class PQTrack:
    number: int
    pregap_start: int  # LBA of index 00 (== start if no pause)
    start: int  # LBA of index 01
    end: int  # LBA where the next track's pregap / lead-out begins
    isrc: str
    title: str = ""
    artist: str = ""

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass
class DDPInfo:
    folder: str
    title: str = ""
    upc: str = ""
    version: str = ""
    artist: str = ""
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
    info.title = _s(raw[38:86])
    add(info.version == "DDP 2.00", f"DDPID version '{info.version}'")
    add(_s(raw[87:89]) == "CD", "DDPID disc type is CD")
    add(all(32 <= c < 127 for c in raw), "DDPID is ASCII only")

    # DDPMS
    ms = open(p("DDPMS"), "rb").read()
    add(len(ms) == 3 * DDPMS_SIZE, f"DDPMS is {len(ms)} bytes (expected {3 * DDPMS_SIZE})")
    a_, q_, c_ = ms[:DDPMS_SIZE], ms[DDPMS_SIZE:2 * DDPMS_SIZE], ms[2 * DDPMS_SIZE:3 * DDPMS_SIZE]
    add(_s(a_[0:4]) == "VVVM" and _s(q_[0:4]) == "VVVM", "DDPMS packets start with VVVM")
    declared = int(_s(a_[14:22])) if _s(a_[14:22]).isdigit() else -1
    info.total_frames = declared
    add(_s(a_[4:6]) == "D0" and _s(a_[38:40]) == "DA", "DDPMS audio packet is D0 / CD-DA")
    add(_s(a_[74:91]).endswith("IMAGE.DAT"), "DDPMS audio packet names IMAGE.DAT")
    add(_s(q_[4:6]) == "S0" and _s(q_[30:38]) == "PQ DESCR", "DDPMS PQ packet is S0 / PQ DESCR")
    add(_s(q_[74:91]).endswith("PQDESCR"), "DDPMS PQ packet names PQDESCR")
    add(_s(c_[4:6]) == "S0" and _s(c_[30:38]) == "CDTEXT" and _s(c_[74:91]).endswith("CDTEXT.BIN"),
        "DDPMS CD-Text packet is S0 / CDTEXT / CDTEXT.BIN")
    size = os.path.getsize(p("IMAGE.DAT"))
    add(size % BYTES_PER_FRAME == 0, "IMAGE.DAT is a whole number of 2352-byte frames")
    add(size // BYTES_PER_FRAME == declared,
        f"IMAGE.DAT has {size // BYTES_PER_FRAME} frames, DDPMS declares {declared}")

    # PQDESCR
    pq = open(p("PQDESCR"), "rb").read()
    add(len(pq) % PQ_SIZE == 0 and len(pq) >= 4 * PQ_SIZE, "PQDESCR is whole 64-byte packets")
    recs = [pq[i:i + PQ_SIZE] for i in range(0, len(pq) - PQ_SIZE + 1, PQ_SIZE)]
    add(all(r[0:4] == b"VVVS" for r in recs), "every PQ packet starts with VVVS")
    ents = []
    for r in recs:
        t = _s(r[8:16])
        lba = -1
        if t.isdigit() and len(t) == 8:
            lba = (int(t[0:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:6])) * FPS + int(t[6:8])
        ents.append((_s(r[4:6]), _s(r[6:8]), lba, _s(r[20:32]), _s(r[16:18]), _s(r[32:45])))
    add(all(e[2] >= 0 for e in ents), "PQ times are valid")
    add(all(e[4] == "01" for e in ents), "PQ control bits are valid (audio, no pre-emphasis)")
    add(bool(ents) and ents[0][0] == "00", "first PQ packet is the lead-in")
    leadout = [e for e in ents if e[0] == "AA"]
    add(len(leadout) == 2 and ents[-2:] == leadout, "PQDESCR ends with two lead-out packets")
    idx1 = [e for e in ents if e[1] == "01" and e[0] not in ("AA", "00")]
    add(len(idx1) > 0, f"PQDESCR has {len(idx1)} tracks")
    if leadout:
        add(leadout[0][2] == declared, f"Lead-out at {leadout[0][2]} matches image length {declared}")
        add(leadout[1][2] > leadout[0][2], "Second lead-out is after the first")
    starts = [e[2] for e in idx1]
    add(starts == sorted(starts) and len(set(starts)) == len(starts), "Track starts are strictly increasing")
    if idx1:
        add(idx1[0][2] >= 2 * FPS, f"Track 1 starts at {msf(idx1[0][2])} (needs >= 00:02:00)")
    isrcs = {}
    for e in ents:
        if e[0] not in ("00", "AA") and e[3]:
            isrcs.setdefault(e[0], e[3])
    for e in idx1:
        add(ISRC_RE.match(isrcs.get(e[0], "")) is not None, f"Track {e[0]} ISRC '{isrcs.get(e[0], '')}' is valid")

    idx0 = {e[0]: e[2] for e in ents if e[1] == "00" and e[0] != "00"}
    end_total = leadout[0][2] if leadout else declared
    for i, e in enumerate(idx1):
        nxt_gap = idx0.get(idx1[i + 1][0], idx1[i + 1][2]) if i + 1 < len(idx1) else end_total
        info.tracks.append(PQTrack(int(e[0]), idx0.get(e[0], e[2]), e[2], nxt_gap, isrcs.get(e[0], "")))
    if ents:
        info.upc = info.upc or ents[0][5]

    # CD-Text (titles / performers)
    texts = {}
    if os.path.isfile(p("CDTEXT.BIN")):
        cd = open(p("CDTEXT.BIN"), "rb").read()
        packs = [cd[i:i + 18] for i in range(0, len(cd) - 17, 18)]
        add(len(cd) % 18 == 0 and packs, "CDTEXT.BIN is whole 18-byte packs")
        add(all(_crc16(k[:16]) == int.from_bytes(k[16:], "big") for k in packs), "CDTEXT.BIN pack CRCs valid")
        add(len(packs) == int(_s(c_[14:22]) or 0), "CDTEXT.BIN pack count matches DDPMS")
        buf = {}
        for k in packs:
            if k[0] != 0x8F:
                buf[k[0]] = buf.get(k[0], b"") + k[4:16]
        for t, raw in buf.items():
            texts[t] = [x.decode("ascii", "replace") for x in raw.split(b"\0")]
        titles = texts.get(0x80, [])
        add(len(titles) > len(info.tracks) and all(titles[:len(info.tracks) + 1]),
            "CD-Text has an album title and a title for every track")
        info.title = titles[0] if titles else info.title
        info.artist = texts.get(0x81, [""])[0]
        for i, t in enumerate(info.tracks):
            t.title = titles[i + 1] if i + 1 < len(titles) else ""
            arts = texts.get(0x81, [])
            t.artist = arts[i + 1] if i + 1 < len(arts) else ""
    else:
        add(False, "CDTEXT.BIN present")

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
