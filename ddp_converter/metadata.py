"""Metadata model and validation."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List

from .audio import FPS

DEFAULT_PAUSE_FRAMES = 2 * FPS  # 150
MIN_FIRST_PAUSE_FRAMES = 2 * FPS  # Red Book: Track 1 pre-gap >= 2 s

ISRC_RE = re.compile(r"^[A-Z0-9]{12}$")
UPC_RE = re.compile(r"^(\d{12}|\d{13})$")


def is_ascii_text(s: str) -> bool:
    return all(32 <= ord(c) <= 126 for c in s)


@dataclass
class DiscMeta:
    album_title: str = ""
    album_artist: str = ""
    catalog_id: str = ""
    upc: str = ""


@dataclass
class Track:
    path: str
    frames: int
    title: str = ""
    artist: str = ""
    isrc: str = ""
    pause_frames: int = DEFAULT_PAUSE_FRAMES


def _text_errors(label: str, value: str, required: bool, max_len: int) -> List[str]:
    value = value.strip()
    if not value:
        return [f"{label} is required"] if required else []
    errs = []
    if not is_ascii_text(value):
        errs.append(f"{label} must be ASCII only")
    if len(value) > max_len:
        errs.append(f"{label} must be at most {max_len} characters")
    return errs


def validate_disc(d: DiscMeta) -> List[str]:
    errs = []
    errs += _text_errors("Album Title", d.album_title, True, 48)
    errs += _text_errors("Album Artist", d.album_artist, True, 48)
    errs += _text_errors("Catalog ID", d.catalog_id, True, 16)
    upc = d.upc.strip()
    if upc and not UPC_RE.match(upc):
        errs.append("UPC/EAN must be 12 or 13 digits")
    return errs


def validate_track(t: Track, index: int) -> List[str]:
    n = f"Track {index + 1}"
    errs = []
    errs += _text_errors(f"{n} title", t.title, True, 48)
    errs += _text_errors(f"{n} artist", t.artist, True, 48)
    isrc = t.isrc.strip().upper()
    if not isrc:
        errs.append(f"{n} ISRC is required")
    elif not ISRC_RE.match(isrc):
        errs.append(f"{n} ISRC must be 12 alphanumeric characters")
    if t.pause_frames < 0:
        errs.append(f"{n} pause cannot be negative")
    if index == 0 and t.pause_frames < MIN_FIRST_PAUSE_FRAMES:
        errs.append("Track 1 pre-gap must be at least 2 seconds (150 frames)")
    return errs


def validate_all(d: DiscMeta, tracks: List[Track]) -> List[str]:
    errs = validate_disc(d)
    if not tracks:
        errs.append("Add at least one track")
    if len(tracks) > 99:
        errs.append("A Red Book disc holds at most 99 tracks")
    for i, t in enumerate(tracks):
        errs += validate_track(t, i)
    seen = {}
    for i, t in enumerate(tracks):
        key = t.isrc.strip().upper()
        if key in seen and ISRC_RE.match(key):
            errs.append(f"Track {i + 1} ISRC duplicates track {seen[key] + 1}")
        seen.setdefault(key, i)
    return errs


def total_frames(tracks: List[Track]) -> int:
    return sum(t.frames + t.pause_frames for t in tracks)


def exceeds_limit(tracks: List[Track], minutes: int = 80) -> bool:
    return total_frames(tracks) > minutes * 60 * FPS
