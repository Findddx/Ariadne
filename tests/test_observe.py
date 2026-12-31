"""Synthetic fixtures for the metadata-only delivery observer."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ariadne.observe import prepare_folder, snapshot, validate


class ObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "private"
        self.dir = prepare_folder(self.home, "P", "T")

    def observe(self, names):
        return snapshot(self.home, "P", "T", names)

    def test_prepare_only_in_bound_location(self):
        self.assertEqual(
            self.dir, self.home / "graph" / "projects" / "P" / "cases" / "T" / "deliveries"
        )
        self.assertTrue(self.dir.is_dir())
        self.assertEqual(self.dir, prepare_folder(self.home, "P", "T"))
        for project, scope in (("../x", "T"), ("P", "T/sub"), ("CON", "T"), ("P", "COM1")):
            with self.subTest(project=project, scope=scope):
                with self.assertRaises(ValueError):
                    prepare_folder(self.home, project, scope)
                with self.assertRaises(ValueError):
                    snapshot(self.home, project, scope, ["ok.txt"])
        with self.assertRaises(ValueError):
            prepare_folder(self.home / ".." / "bad", "P", "T")

    def test_validation_accepts_only_unambiguous_leaf_names(self):
        names = ["报告（补充）.pdf", "A 1.2.txt", "demo-draft_1.csv"]
        self.assertEqual(validate(names), names)
        self.assertIsNot(validate(names), names)
        self.assertEqual(len(validate([f"{i}.txt" for i in range(100)])), 100)
        for bad in (None, "x", [], ("x",), [False], [""], ["a"] * 2, ["a", "A"],
                    ["A", "Ａ"], [f"{i}.txt" for i in range(101)], ["束" * 86]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate(bad)
        for bad in ("../report", r"..\file", "/x", r"C:\x.pdf", r"\\host\folder", "a:b",
                    "nul.csv", "LPT1.doc.pdf", "cOm¹.txt", "prn .txt", "ＡＵＸ.txt",
                    "a\x00b", "secret\n", ".env", "a..b", " x", "x ", "x.", "*.txt"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.observe([bad])

    def test_nonempty_metadata_is_stable_order_independent_and_not_content(self):
        part = self.dir / "交付.pdf"
        part.write_bytes(b"opaque")
        (self.dir / "empty.txt").touch()
        names = ["missing.txt", "交付.pdf", "empty.txt"]
        first = self.observe(names)
        self.assertEqual(first, self.observe(names[::-1]))
        self.assertEqual(json.loads(first), {
            "交付.pdf": [6, part.stat().st_mtime_ns], "empty.txt": None, "missing.txt": None
        })
        part.write_bytes(b"more bytes")
        self.assertNotEqual(self.observe(names), first)

    def test_never_opens_contents_or_lists_unrelated_entries(self):
        planned = self.dir / "report.pdf"
        planned.write_bytes(b"opaque")
        unrelated = self.dir / "unlisted.txt"
        original = Path.lstat

        def restricted_stat(path):
            if path == unrelated:
                raise AssertionError("examined a file outside the allowlist")
            return original(path)

        with (patch.object(Path, "lstat", restricted_stat),
              patch.object(Path, "open", side_effect=AssertionError("opened contents")),
              patch("builtins.open", side_effect=AssertionError("opened contents")),
              patch("os.open", side_effect=AssertionError("opened contents")),
              patch("os.scandir", side_effect=AssertionError("scanned directory")),
              patch("os.listdir", side_effect=AssertionError("listed directory"))):
            self.assertEqual(json.loads(self.observe([planned.name]))[planned.name][0], 6)

    def test_missing_or_disappearing_folder_cannot_be_mistaken_for_missing_files(self):
        self.dir.rmdir()
        with self.assertRaises(FileNotFoundError):
            self.observe(["one.txt"])
        self.assertFalse(self.dir.exists())
        self.dir.mkdir()
        original = Path.lstat

        def disappear(path):
            if path == self.dir / "one.txt":
                self.dir.rmdir()
            return original(path)

        with patch.object(Path, "lstat", disappear), self.assertRaises(FileNotFoundError):
            self.observe(["one.txt"])
        self.assertFalse(self.dir.exists())

    def test_permission_failures_propagate(self):
        original = Path.lstat

        def denied(path):
            if path == self.dir / "blocked.txt":
                raise PermissionError("模拟无权读取元数据")
            return original(path)

        with patch.object(Path, "lstat", denied), self.assertRaises(PermissionError):
            self.observe(["blocked.txt"])

    def test_reject_directory_and_hardlink_even_when_empty(self):
        (self.dir / "folder").mkdir()
        (self.dir / "first").touch()
        os.link(self.dir / "first", self.dir / "second")
        for name in ("folder", "first", "second"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.observe([name])

    def test_reject_file_link_and_linked_ancestor(self):
        try:
            (self.dir / "link.txt").symlink_to(self.home / "missing.txt")
        except OSError as exc:
            self.skipTest(f"系统不允许建立测试用链接 {exc.errno}")
        with self.assertRaises(ValueError):
            self.observe(["link.txt"])
        alias = self.home.parent / "alias"
        alias.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(ValueError):
            snapshot(alias, "P", "T", ["one.txt"])
        with self.assertRaises(ValueError):
            prepare_folder(alias, "P", "T")
