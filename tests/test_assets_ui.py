import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
import time
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import Qt, QUrl, QCoreApplication, QEvent, QProcess, QTimer
from PySide6.QtWidgets import QApplication, QAbstractItemView

from ui.assets_manager import AssetsManagerDialog


class AssetsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.image_path = self.root / "cursor.png"
        Image.new("RGBA", (48, 32), "pink").save(self.image_path)
        with wave.open(str(self.root / "hit.wav"), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\x00\x00" * 800)
        self.dialog = AssetsManagerDialog(self.root)

    def tearDown(self):
        self.dialog.reject()
        self.dialog.deleteLater()
        # These tests have no app.exec() loop to dispatch deferred destruction.
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.dialog = None
        self.temp.cleanup()

    def test_image_selection_keeps_pixmap_and_table_cannot_edit_paths(self):
        self.dialog.img_table.selectRow(0)
        self.assertFalse(self.dialog.img_preview.pixmap().isNull())
        self.assertEqual(self.dialog.img_table.editTriggers(), QAbstractItemView.NoEditTriggers)
        self.dialog.img_table.item(0, 2).setText("../../outside.png")
        self.assertEqual(self.dialog._selected_path(self.dialog.img_table), self.image_path)

    def test_filtering_selected_image_clears_selection_and_preview(self):
        self.dialog.img_table.selectRow(0)
        self.dialog.img_search.setText("no such image")
        self.assertIsNone(self.dialog._selected_path(self.dialog.img_table))
        self.assertTrue(self.dialog.img_preview.pixmap().isNull())
        self.assertFalse(self.dialog.btn_img_replace.isEnabled())

    def test_initial_volume_matches_slider_and_close_releases_audio(self):
        if self.dialog.player is None:
            self.skipTest("QtMultimedia unavailable")
        self.assertAlmostEqual(self.dialog.audio_output.volume(), 0.25)
        self.dialog.aud_table.selectRow(0)
        self.assertFalse(self.dialog.player.source().isEmpty())
        self.dialog.accept()
        self.assertEqual(self.dialog.player.source(), QUrl())

    def test_replace_refreshes_preview_and_emits_change(self):
        self.dialog.img_table.selectRow(0)
        replacement = self.root / "new-image.png"
        Image.new("RGBA", (14, 22), "blue").save(replacement)
        changes = []
        self.dialog.assets_changed.connect(lambda: changes.append(True))
        with patch("ui.assets_manager.QFileDialog.getOpenFileName", return_value=(str(replacement), "")):
            self.dialog._replace_image()
        self.assertEqual(changes, [True])
        self.assertEqual(self.dialog._original_pixmap.width(), 14)
        self.assertEqual(self.dialog._original_pixmap.height(), 22)
        self.assertEqual(self.dialog._selected_path(self.dialog.img_table), self.image_path)

    def _start_flac(self):
        self.dialog.tabs.setCurrentIndex(1)
        self.dialog.aud_table.selectRow(0)
        source = self.root / "incoming.flac"
        source.write_bytes(b"fixture")
        self.changes = []
        self.dialog.assets_changed.connect(lambda: self.changes.append(True))
        self.proc_calls = []
        start = QProcess.start

        def fake_start(process, program, args):
            self.proc_calls.append((program, args))
            # A real asynchronous child, no codec or media service required.
            script = ("import sys, time, wave; time.sleep(0.15); "
                      "w = wave.open(sys.argv[1], 'wb'); "
                      "w.setparams((1, 2, 8000, 0, 'NONE', '')); "
                      "w.writeframes(bytes(240)); w.close()")
            start(process, sys.executable, ["-I", "-c", script, args[-1]])

        with patch("ui.assets_manager.QFileDialog.getOpenFileName", return_value=(str(source), "")), \
             patch.object(QProcess, "start", fake_start), \
             patch("core.assets_ops.subprocess.run", side_effect=AssertionError("blocking converter")) as sync, \
             patch("ui.assets_manager.QMessageBox.critical"):
            self.dialog.btn_aud_replace.click()
            sync.assert_not_called()
        self.assertEqual(self.proc_calls[0][0], "ffmpeg")
        self.assertEqual(self.changes, [])

    def _wait_for_conversion(self):
        deadline = time.monotonic() + 5
        while self.dialog._conversion is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertIsNone(self.dialog._conversion)
        self.assertFalse(Path(self.proc_calls[0][1][-1]).exists())

    def test_flac_conversion_keeps_events_running_and_backs_up(self):
        original = (self.root / "hit.wav").read_bytes()
        self._start_flac()
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(len(self.changes)))
        with patch("ui.assets_manager.QMessageBox.critical") as error:
            self._wait_for_conversion()
            error.assert_not_called()
        self.assertEqual(ticks, [0])
        self.assertEqual(self.changes, [True])
        self.assertNotEqual((self.root / "hit.wav").read_bytes(), original)
        self.assertEqual(next((self.root / "__conflicts_backup").rglob("hit.wav")).read_bytes(), original)

    def test_close_during_conversion_leaves_audio_intact(self):
        original = (self.root / "hit.wav").read_bytes()
        self._start_flac()
        self.dialog.reject()
        self._wait_for_conversion()
        self.assertFalse(self.changes)
        self.assertEqual((self.root / "hit.wav").read_bytes(), original)

    def test_changed_selection_cannot_commit_stale_audio(self):
        original = (self.root / "hit.wav").read_bytes()
        self._start_flac()
        self.dialog.aud_table.clearSelection()
        with patch("ui.assets_manager.QMessageBox.critical") as error:
            self._wait_for_conversion()
            error.assert_called_once()
        self.assertFalse(self.changes)
        self.assertEqual((self.root / "hit.wav").read_bytes(), original)


    def test_unavailable_converter_preserves_original(self):
        self.dialog.tabs.setCurrentIndex(1)
        self.dialog.aud_table.selectRow(0)
        original = (self.root / "hit.wav").read_bytes()
        source = self.root / "incoming.flac"
        source.write_bytes(b"fixture")
        start = QProcess.start
        self.proc_calls = []

        def unavailable(process, program, args):
            self.proc_calls.append((program, args))
            start(process, str(self.root / "missing-ffmpeg"), args)

        with patch("ui.assets_manager.QFileDialog.getOpenFileName", return_value=(str(source), "")), \
             patch.object(QProcess, "start", unavailable), \
             patch("ui.assets_manager.QMessageBox.critical") as error:
            self.dialog.btn_aud_replace.click()
            self._wait_for_conversion()
            error.assert_called_once()
        self.assertTrue(self.dialog.aud_tab.isEnabled())
        self.assertEqual((self.root / "hit.wav").read_bytes(), original)

    def test_timeout_preserves_original(self):
        original = (self.root / "hit.wav").read_bytes()
        self._start_flac()
        with patch("ui.assets_manager.QMessageBox.critical") as error:
            self.dialog._conversion.findChild(QTimer).timeout.emit()
            self._wait_for_conversion()
            error.assert_called_once()
        self.assertEqual(self.changes, [])
        self.assertEqual((self.root / "hit.wav").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
