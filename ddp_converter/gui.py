"""PySide6 GUI."""
from __future__ import annotations

import os
import sys
from typing import List

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from . import ddp
from .audio import FPS, MAX_MINUTES, AudioError, probe
from .metadata import (
    DEFAULT_PAUSE_FRAMES, MIN_FIRST_PAUSE_FRAMES, DiscMeta, Track, exceeds_limit, total_frames,
    validate_all,
)

COLS = ["File", "Title", "Artist", "ISRC", "Pause (s)", "Length"]
FILE_COL, TITLE_COL, ARTIST_COL, ISRC_COL, PAUSE_COL, LEN_COL = range(6)


class ExportWorker(QThread):
    progress = Signal(int, int, str)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, disc, tracks, out_parent, overwrite):
        super().__init__()
        self.args = (disc, tracks, out_parent, overwrite)

    def run(self):
        try:
            disc, tracks, parent, overwrite = self.args
            out = ddp.export_ddp(disc, tracks, parent, overwrite, self.progress.emit)
            self.finished_ok.emit(out)
        except Exception as exc:
            self.failed.emit(str(exc))


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("DDP Converter")
        self.resize(1000, 700)
        self.setAcceptDrops(True)
        self.tracks: List[Track] = []
        self._updating = False
        self.worker = None

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        box = QGroupBox("Disc Metadata")
        form = QFormLayout(box)
        self.album_title = QLineEdit()
        self.album_artist = QLineEdit()
        self.catalog_id = QLineEdit()
        self.upc = QLineEdit()
        self.upc.setPlaceholderText("optional, 12 or 13 digits")
        for label, w in (("Album Title *", self.album_title),
                         ("Album Artist *", self.album_artist),
                         ("Catalog ID *", self.catalog_id),
                         ("UPC/EAN", self.upc)):
            form.addRow(label, w)
            w.textChanged.connect(self.refresh_status)
        layout.addWidget(box)

        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.itemChanged.connect(self.on_item_changed)
        layout.addWidget(self.table, 1)

        row = QHBoxLayout()
        for text, fn in (("Add WAVs...", self.add_dialog), ("Move Up", lambda: self.move(-1)),
                         ("Move Down", lambda: self.move(1)), ("Remove", self.remove)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        layout.addLayout(row)

        self.runtime = QLabel()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.export_btn = QPushButton("Export DDP...")
        self.export_btn.clicked.connect(self.export)
        layout.addWidget(self.runtime)
        layout.addWidget(self.status)
        layout.addWidget(self.progress)
        layout.addWidget(self.export_btn)
        self.verify_btn = QPushButton("Verify / Play DDP...")
        self.verify_btn.clicked.connect(self.open_player)
        layout.addWidget(self.verify_btn)
        self.refresh_status()

    # ---- drag & drop / import
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        self.add_files([u.toLocalFile() for u in e.mimeData().urls()])

    def add_dialog(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Add WAV files", "", "WAV files (*.wav)")
        self.add_files(files)

    def add_files(self, paths):
        errors = []
        for p in paths:
            if not p.lower().endswith(".wav"):
                errors.append(f"{os.path.basename(p)}: not a .wav file")
                continue
            try:
                info = probe(p)
            except AudioError as exc:
                errors.append(str(exc))
                continue
            title = os.path.splitext(os.path.basename(p))[0]
            title = "".join(c for c in title if 32 <= ord(c) <= 126)
            self.tracks.append(Track(p, info.frames, title=title))
        self.rebuild_table()
        if errors:
            QMessageBox.warning(self, "Import problems", "\n".join(errors))

    def normalize_pauses(self):
        # The 2 s pre-gap belongs to track 1; a track that stops being first goes back to 0.
        first = self.tracks[0] if self.tracks else None
        prev = getattr(self, "_first_track", None)
        if prev is not None and prev is not first and prev in self.tracks \
                and prev.pause_frames == DEFAULT_PAUSE_FRAMES:
            prev.pause_frames = 0
        if first is not None and first.pause_frames < MIN_FIRST_PAUSE_FRAMES:
            first.pause_frames = DEFAULT_PAUSE_FRAMES
        self._first_track = first

    # ---- table
    def rebuild_table(self, select=None):
        self.normalize_pauses()
        self._updating = True
        self.table.setRowCount(len(self.tracks))
        for r, t in enumerate(self.tracks):
            vals = [os.path.basename(t.path), t.title, t.artist, t.isrc,
                    f"{t.pause_frames / FPS:g}", ddp.msf(t.frames)]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c in (FILE_COL, LEN_COL):
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(r, c, item)
        if select is not None and 0 <= select < len(self.tracks):
            self.table.selectRow(select)
        self._updating = False
        self.refresh_status()

    def on_item_changed(self, item):
        if self._updating:
            return
        t = self.tracks[item.row()]
        text = item.text()
        if item.column() == TITLE_COL:
            t.title = text
        elif item.column() == ARTIST_COL:
            t.artist = text
        elif item.column() == ISRC_COL:
            t.isrc = text.strip().upper()
        elif item.column() == PAUSE_COL:
            try:
                t.pause_frames = max(0, round(float(text) * FPS))
            except ValueError:
                pass
        self.refresh_status()

    def selected_row(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else -1

    def move(self, d):
        r = self.selected_row()
        n = r + d
        if r < 0 or not 0 <= n < len(self.tracks):
            return
        self.tracks[r], self.tracks[n] = self.tracks[n], self.tracks[r]
        self.rebuild_table(select=n)

    def remove(self):
        r = self.selected_row()
        if r >= 0:
            del self.tracks[r]
            self.rebuild_table()

    # ---- validation
    def disc(self):
        return DiscMeta(self.album_title.text(), self.album_artist.text(),
                        self.catalog_id.text(), self.upc.text())

    def refresh_status(self):
        if not hasattr(self, "export_btn"):
            return
        total = total_frames(self.tracks)
        text = f"Total runtime: {ddp.msf(total)} ({total} frames)"
        if exceeds_limit(self.tracks, MAX_MINUTES):
            text += f"  -  WARNING: exceeds {MAX_MINUTES} minutes"
            self.runtime.setStyleSheet("color: #c00; font-weight: bold")
        else:
            self.runtime.setStyleSheet("")
        self.runtime.setText(text)
        errs = validate_all(self.disc(), self.tracks)
        self.status.setText("\n".join(errs[:6]) + ("\n..." if len(errs) > 6 else "")
                            if errs else "Ready to export.")
        self.status.setStyleSheet("color: #c00" if errs else "color: #080")
        self.export_btn.setEnabled(not errs and self.worker is None)

    # ---- export
    def export(self):
        parent = QFileDialog.getExistingDirectory(self, "Choose output directory")
        if not parent:
            return
        disc = self.disc()
        out = os.path.join(parent, ddp.folder_name(disc.album_title))
        overwrite = False
        if os.path.exists(out):
            if QMessageBox.question(self, "Overwrite?", f"{out} exists. Replace its DDP files?") \
                    != QMessageBox.Yes:
                return
            overwrite = True
        self.progress.setVisible(True)
        self.progress.setRange(0, len(self.tracks))
        self.progress.setValue(0)
        self.worker = ExportWorker(disc, [Track(**t.__dict__) for t in self.tracks], parent, overwrite)
        self.worker.progress.connect(lambda i, n, name: (self.progress.setValue(i),
                                                         self.status.setText(f"Processing {name}...")))
        self.worker.finished_ok.connect(self.on_done)
        self.worker.failed.connect(self.on_failed)
        self.export_btn.setEnabled(False)
        self.worker.start()

    def _finish(self):
        self.worker = None
        self.progress.setVisible(False)
        self.refresh_status()

    def open_player(self, folder=None):
        from .player import PlayerWindow
        self.player = PlayerWindow(folder if isinstance(folder, str) else None)
        self.player.show()
        if not isinstance(folder, str):
            self.player.choose()

    def on_done(self, out):
        self._finish()
        self.status.setText(f"Exported to {out}")
        ddp.open_folder(out)
        self.open_player(out)

    def on_failed(self, msg):
        self._finish()
        QMessageBox.critical(self, "Export failed", msg)


def main():
    app = QApplication(sys.argv)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())
