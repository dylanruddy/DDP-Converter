import hashlib
import os

import numpy as np
import pytest
import soundfile as sf

from ddp_converter import ddp
from ddp_converter.audio import BYTES_PER_FRAME, prepare, probe
from ddp_converter.metadata import DiscMeta, Track, validate_all


def make_wav(path, sr=48000, secs=1.0, subtype="PCM_24", channels=1):
    t = np.arange(int(sr * secs)) / sr
    x = 0.5 * np.sin(2 * np.pi * 440 * t)
    if channels == 2:
        x = np.stack([x, x], axis=1)
    sf.write(str(path), x, sr, subtype=subtype)
    return str(path)


def test_prepare_converts_and_aligns(tmp_path):
    p = make_wav(tmp_path / "a.wav")
    pcm = prepare(p)
    assert pcm.dtype == np.int16 and pcm.shape[1] == 2
    assert len(pcm) % 588 == 0
    assert probe(p).frames == len(pcm) // 588


def test_native_passthrough(tmp_path):
    p = make_wav(tmp_path / "n.wav", sr=44100, subtype="PCM_16", channels=2)
    assert np.array_equal(prepare(p)[:44100], sf.read(p, dtype="int16")[0])


def test_validation():
    errs = validate_all(DiscMeta(), [Track("x", 10, pause_frames=10)])
    assert any("Album Title" in e for e in errs)
    assert any("ISRC" in e for e in errs)
    assert any("pre-gap" in e for e in errs)
    good = DiscMeta("Alb", "Art", "CAT1", "123456789012")
    t = Track("x", 10, "T", "A", "USABC1234567", pause_frames=150)
    assert validate_all(good, [t]) == []
    t.title = "caf\u00e9"
    assert any("ASCII" in e for e in validate_all(good, [t]))


def test_export(tmp_path):
    t1 = Track(make_wav(tmp_path / "1.wav"), 0, "One", "Art", "USABC1234567", pause_frames=150)
    t2 = Track(make_wav(tmp_path / "2.wav", sr=44100, subtype="PCM_16", channels=2),
               0, "Two", "Art", "USABC1234568", pause_frames=75)
    for t in (t1, t2):
        t.frames = probe(t.path).frames
    out = ddp.export_ddp(DiscMeta("My Album!", "Art", "CAT1"), [t1, t2], str(tmp_path))
    assert os.path.basename(out) == "My_Album_DDP"
    for name in ddp.FILES + ["checksum.md5"]:
        assert os.path.isfile(os.path.join(out, name))
    total = t1.frames + t2.frames + 150 + 75
    assert os.path.getsize(os.path.join(out, "IMAGE.DAT")) == total * BYTES_PER_FRAME
    assert os.path.getsize(os.path.join(out, "DDPID")) == 128
    assert os.path.getsize(os.path.join(out, "PQDESCR")) % 64 == 0
    first = open(os.path.join(out, "checksum.md5")).readline().split()
    with open(os.path.join(out, "IMAGE.DAT"), "rb") as f:
        assert first[0] == hashlib.md5(f.read()).hexdigest()
    with pytest.raises(FileExistsError):
        ddp.export_ddp(DiscMeta("My Album!", "Art", "CAT1"), [t1, t2], str(tmp_path))


def test_reader_verifies_export(tmp_path):
    from ddp_converter.reader import read_ddp
    t = Track(make_wav(tmp_path / "1.wav"), 0, "One", "Art", "USABC1234567", pause_frames=150)
    t.frames = probe(t.path).frames
    out = ddp.export_ddp(DiscMeta("Alb", "Art", "CAT1"), [t], str(tmp_path))
    info = read_ddp(out)
    assert info.ok, [m for ok, m in info.checks if not ok]
    assert info.title == "Alb" and info.tracks[0].title == "One" and info.tracks[0].artist == "Art"
    assert info.tracks[0].start == 150 and info.tracks[0].length == t.frames
    with open(os.path.join(out, "IMAGE.DAT"), "ab") as f:
        f.write(b"x")
    assert not read_ddp(out).ok
