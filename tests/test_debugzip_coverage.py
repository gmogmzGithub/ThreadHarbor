"""Coverage tests for threadharbor/debugzip.py — fills the remaining gaps."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from threadharbor.debugzip import DebugZipError, safe_extract_zip, summarize_extraction


class DebugZipCoverageTests(unittest.TestCase):
    def test_bad_zip_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "bad.zip"
            bad.write_text("not a zip file")
            with self.assertRaises(DebugZipError) as ctx:
                safe_extract_zip(bad, root / "out")
            self.assertIn("not a valid zip", str(ctx.exception))

    def test_empty_zip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_path = root / "empty.zip"
            with zipfile.ZipFile(zip_path, "w"):
                pass
            result = safe_extract_zip(zip_path, root / "out")
            self.assertEqual(result, [])

    def test_zip_with_directory_entry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_path = root / "dirs.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.mkdir("subdir")
                zf.writestr("subdir/file.txt", "content")
            dest = root / "out"
            result = safe_extract_zip(zip_path, dest)
            filenames = [p.name for p in result]
            self.assertIn("file.txt", filenames)
            self.assertNotIn("subdir", filenames)

    def test_summarize_no_files(self):
        self.assertEqual(summarize_extraction([], Path("/tmp")), "No files extracted.")

    def test_summarize_file_not_exists(self):
        fake_path = Path("/nonexistent/file.txt")
        result = summarize_extraction([fake_path], Path("/nonexistent"))
        self.assertIn("0 bytes", result)

    def test_summarize_path_outside_base(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            file_path = root / "file.txt"
            file_path.write_text("hello")
            result = summarize_extraction([file_path], Path("/completely/different/base"))
            self.assertIn("bytes", result)


if __name__ == "__main__":
    unittest.main()
