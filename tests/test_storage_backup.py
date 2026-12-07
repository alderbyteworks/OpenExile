import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from core import storage


class BackupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.source = storage.Paths.under(root / "source").ensure()
        self.target = storage.Paths.under(root / "target").ensure()
        self.archive = root / "backup.zip"

    def test_failed_move_preserves_all_originals(self):
        storage.export_backup(self.archive, paths=self.source)
        for name in ("a.txt", "b.txt"):
            (self.target.data / name).write_text(name)
        move = storage._move

        def fail_on_second_original(source, target):
            if source == self.target.data / "b.txt":
                raise OSError("cannot move second original")
            move(source, target)

        with patch.object(storage, "_move", side_effect=fail_on_second_original):
            with self.assertRaises(storage.BackupError) as raised:
                storage.import_backup(self.archive, paths=self.target, safety_backup=False)

        self.assertTrue(raised.exception.rolled_back)
        for name in ("a.txt", "b.txt"):
            self.assertEqual((self.target.data / name).read_text(), name)

    def test_late_failure_removes_replacements_and_restores_original(self):
        (self.source.data / "item").mkdir()
        (self.source.data / "item" / "new.txt").write_text("replacement")
        (self.target.data / "item").write_text("original")
        storage.export_backup(self.archive, paths=self.source)

        with patch.object(storage, "_verify_applied", side_effect=OSError("cannot verify")):
            with self.assertRaises(storage.BackupError) as raised:
                storage.import_backup(self.archive, paths=self.target, safety_backup=False)

        self.assertTrue(raised.exception.rolled_back)
        self.assertEqual((self.target.data / "item").read_text(), "original")

    def test_capture_grant_is_omitted_and_legacy_backups_still_restore(self):
        source_capture = self.source.data / "capture"
        source_capture.mkdir()
        (source_capture / "portal.json").write_text("old grant")
        (source_capture / "calibration.json").write_text("calibration")
        manifest = storage.export_backup(self.archive, paths=self.source)
        self.assertEqual([entry["path"] for entry in manifest.files],
                         ["files/capture/calibration.json"])

        with patch.object(storage, "_CAPTURE_GRANT", PurePosixPath("unused")):
            storage.export_backup(self.archive, paths=self.source)

        target_capture = self.target.data / "capture"
        target_capture.mkdir()
        (target_capture / "portal.json").write_text("local grant")
        result = storage.import_backup(self.archive, paths=self.target, safety_backup=False)
        self.assertEqual(result.files_restored, 1)
        self.assertEqual((target_capture / "portal.json").read_text(), "local grant")
        self.assertEqual((target_capture / "calibration.json").read_text(), "calibration")
