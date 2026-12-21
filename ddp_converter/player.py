"""DDP verifier / player window."""
from __future__ import annotations

import mmap
import sys

from PySide6.QtCore import QTimer, Qt
from PySide6.QtMultimedia import QAudio as QtAudio, QAudioFormat, QAudioSink, QMediaDevices
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFileDialog, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QMainWindow, QPushButton, QSlider,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .audio import BYTES_PER_FRAME, FPS, SAMPLE_RATE
from .ddp import msf
from .reader import DDPInfo, read_ddp

CHUNK = BYTES_PER_FRAME * 15  # 0.2 s per push


class PlayerWindow(QMainWindow):
    def __init__(self, folder: str | None = None):
        super().__init__()
        self.setWindowTitle("DDP Player / Verifier")
        self.resize(900, 700)
        self.info: DDPInfo | None = None
        self.mm = None
        self.fh = None
        self.pos = 0  # byte offset in IMAGE.DAT
        self.sink = None
        self.io = None
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self.pump)

        root = QWidget()
        self.setCentralWidget(root)
        lay = QVBoxLayout(root)
        top = QHBoxLayout()
        self.open_btn = QPushButton("Open DDP folder...")
        self.open_btn.clicked.connect(lambda: self.choose())
        self.header = QLabel("No DDP loaded")
        top.addWidget(self.open_btn)
        top.addWidget(self.header, 1)
        lay.addLayout(top)

        self.checks = QListWidget()
        lay.addWidget(self.checks, 2)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["Trk", "Title", "Artist", "Start", "Length", "Pre-gap", "ISRC"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.cellDoubleClicked.connect(lambda r, _c: self.play_track(r))
        lay.addWidget(self.table, 2)

        self.seek = QSlider(Qt.Horizontal)
        self.seek.sliderReleased.connect(self.on_seek)
        self.time = QLabel("00:00:00 / 00:00:00")
        lay.addWidget(self.seek)
        lay.addWidget(self.time)

        row = QHBoxLayout()
        for text, fn in (("Play", self.play), ("Pause", self.pause), ("Stop", self.stop),
                         ("Prev track", lambda: self.step(-1)), ("Next track", lambda: self.step(1))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        lay.addLayout(row)
        if folder:
            self.load(folder)

    # ---- loading
    def choose(self):
        d = QFileDialog.getExistingDirectory(self, "Choose a [Album]_DDP folder")
        if d:
            self.load(d)

    def load(self, folder):
        self.stop()
        self.close_image()
        info = read_ddp(folder)
        self.info = info
        self.checks.clear()
        for ok, msg in info.checks:
            it = QListWidgetItem(("PASS  " if ok else "FAIL  ") + msg)
            it.setForeground(Qt.darkGreen if ok else Qt.red)
            self.checks.addItem(it)
        bad = sum(1 for ok, _ in info.checks if not ok)
        self.header.setText(f"{info.title}  |  UPC {info.upc or '-'}  |  {info.version}  |  "
                            f"{msf(max(info.total_frames, 0))}  |  "
                            + ("ALL CHECKS PASSED" if not bad else f"{bad} CHECK(S) FAILED"))
        self.table.setRowCount(len(info.tracks))
        for r, t in enumerate(info.tracks):
            for c, v in enumerate([f"{t.number:02d}", t.title, t.artist, msf(t.start), msf(t.length),
                                   msf(t.start - t.pregap_start), t.isrc]):
                self.table.setItem(r, c, QTableWidgetItem(v))
        import os
        if os.path.isfile(info.image_path) and os.path.getsize(info.image_path) > 0:
            self.fh = open(info.image_path, "rb")
            self.mm = mmap.mmap(self.fh.fileno(), 0, access=mmap.ACCESS_READ)
            self.seek.setRange(0, len(self.mm) // BYTES_PER_FRAME)
        self.pos = 0

    def close_image(self):
        if self.mm:
            self.mm.close()
        if self.fh:
            self.fh.close()
        self.mm = self.fh = None

    # ---- playback
    def ensure_sink(self):
        if self.sink:
            return
        fmt = QAudioFormat()
        fmt.setSampleRate(SAMPLE_RATE)
        fmt.setChannelCount(2)
        fmt.setSampleFormat(QAudioFormat.Int16)
        self.sink = QAudioSink(QMediaDevices.defaultAudioOutput(), fmt)
        self.sink.setBufferSize(BYTES_PER_FRAME * FPS)  # ~1 s

    def play(self):
        if not self.mm:
            return
        self.ensure_sink()
        if self.sink.state() == QtAudio.State.SuspendedState:
            self.sink.resume()
        elif self.sink.state() != QtAudio.State.ActiveState:
            self.io = self.sink.start()
        self.timer.start()

    def pause(self):
        if self.sink and self.sink.state() == QtAudio.State.ActiveState:
            self.sink.suspend()
            self.timer.stop()

    def stop(self):
        self.timer.stop()
        if self.sink:
            self.sink.stop()
        self.io = None
        self.pos = 0
        self.update_time()

    def pump(self):
        if not (self.io and self.mm):
            return
        free = self.sink.bytesFree()
        n = min(free, CHUNK, len(self.mm) - self.pos)
        n -= n % 4
        if n > 0:
            self.pos += self.io.write(self.mm[self.pos:self.pos + n])
        if self.pos >= len(self.mm):
            self.timer.stop()
        self.update_time()

    def seek_to_frame(self, frame):
        was = self.sink is not None and self.sink.state() == QtAudio.State.ActiveState
        if self.sink:
            self.sink.stop()
        self.io = None
        self.pos = max(0, min(frame * BYTES_PER_FRAME, len(self.mm) if self.mm else 0))
        if was:
            self.play()
        self.update_time()

    def on_seek(self):
        if self.mm:
            self.seek_to_frame(self.seek.value())

    def play_track(self, row):
        if self.info and 0 <= row < len(self.info.tracks):
            self.table.selectRow(row)
            self.seek_to_frame(self.info.tracks[row].start)
            self.play()

    def step(self, d):
        if not self.info or not self.info.tracks:
            return
        cur = self.current_track()
        self.play_track(max(0, min(len(self.info.tracks) - 1, cur + d)))

    def current_track(self):
        frame = self.pos // BYTES_PER_FRAME
        cur = 0
        for i, t in enumerate(self.info.tracks):
            if frame >= t.pregap_start:
                cur = i
        return cur

    def update_time(self):
        if not self.mm:
            return
        f = self.pos // BYTES_PER_FRAME
        self.seek.blockSignals(True)
        if not self.seek.isSliderDown():
            self.seek.setValue(f)
        self.seek.blockSignals(False)
        self.time.setText(f"{msf(f)} / {msf(len(self.mm) // BYTES_PER_FRAME)}")
        if self.info and self.info.tracks:
            self.table.selectRow(self.current_track())

    def closeEvent(self, e):
        self.stop()
        self.close_image()
        super().closeEvent(e)


def main():
    app = QApplication(sys.argv)
    w = PlayerWindow(sys.argv[1] if len(sys.argv) > 1 else None)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
