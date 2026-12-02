# DDP Converter

Desktop app (Python + PySide6, macOS/Windows) that turns WAV files into a DDP 2.0 fileset.

```
pip install -r requirements.txt
python -m ddp_converter      # run
python -m pytest             # tests
```

1. Drag WAVs onto the window, reorder with Move Up/Down. Audio is converted to
   16-bit/44.1 kHz stereo (polyphase resample + TPDF dither; native 16/44.1 files are
   copied bit-exact) and each track is padded to whole 75-fps frames (588 samples).
   Runtime over 80 min shows a warning.
2. Fill disc metadata (title, artist, catalog ID required; UPC/EAN optional 12/13 digits)
   and per-track title, artist, 12-char ISRC and pause (seconds; Track 1 >= 2 s, default 2 s).
   Text must be ASCII; Export stays disabled until everything validates.
3. Export writes `[Album_Title]_DDP/` with `IMAGE.DAT`, `DDPID`, `DDPMS`, `PQDESCR`,
   `PQ_Tracklist.txt`, `checksum.md5`, then opens the folder.

Note: the DDP 2.00 spec is not public. Record layouts are documented in
`ddp_converter/ddp.py`; verify the output with your pressing plant's DDP checker
(sample byte order is the `AUDIO_BYTE_ORDER` constant) before mastering for release.
