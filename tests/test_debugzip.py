from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from threadharbor.debugzip import DebugZipError, extraction_dir_for, safe_extract_zip, summarize_extraction


class DebugZipTests(unittest.TestCase):
    def test_extracts_normal_zip_and_summarizes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_path = root / "debug.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("logs/app.log", "hello")
                zf.writestr("meta.txt", "ok")
            dest = (root / "out").resolve()
            extracted = safe_extract_zip(zip_path, dest)
            self.assertEqual(sorted(p.relative_to(dest).as_posix() for p in extracted), ["logs/app.log", "meta.txt"])
            self.assertEqual((dest / "logs" / "app.log").read_text(), "hello")
            summary = summarize_extraction(extracted, dest, limit=1)
            self.assertIn("bytes", summary)
            self.assertIn("more file", summary)

    def test_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_path = root / "evil.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("../evil.txt", "owned")
            with self.assertRaises(DebugZipError):
                safe_extract_zip(zip_path, root / "out")
            self.assertFalse((root / "evil.txt").exists())

    def test_rejects_symlink_member(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_path = root / "link.zip"
            info = zipfile.ZipInfo("link")
            info.external_attr = (0o120777 << 16)
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr(info, "target")
            with self.assertRaises(DebugZipError):
                safe_extract_zip(zip_path, root / "out")

    def test_extraction_dir_for_matches_legacy_layout(self):
        self.assertEqual(
            extraction_dir_for(Path("debug-logs"), "C1", "123.456", "F1"),
            Path("debug-logs") / "C1" / "123_456" / "F1",
        )


if __name__ == "__main__":
    unittest.main()
