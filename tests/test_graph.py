"""All fixtures are synthetic. No contacts, network calls or external files."""

import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from ariadne.graph import Graph, prepare_home


class GraphTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "private"
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.graph = Graph(self.root, self.db)
        self.base = self.root / "graph"
        self.profile = self.base / "people" / "Ada" / "profile.md"
        self.project = self.base / "projects" / "P"

    def seed(self):
        with self.db:
            self.graph.upsert_person("Ada", "小岚", preferences="短消息", source="本人")
            self.graph.upsert_project("P", "试验台")
            self.graph.assign("Ada", "P", "oncall")
            self.graph.bind_case("P", "T", "检查交付")
            self.graph.record("P", "T", "e0", "核验", "未发现附件")
        self.refresh()

    def refresh(self, **kwargs):
        with self.db:
            self.graph.render(**kwargs)

    def test_membership_and_revocation_are_scoped_to_each_role(self):
        self.seed()
        self.graph.upsert_person("Bao", "小岚")
        self.graph.assign("Bao", "P", "oncall")
        self.graph.assign("Ada", "P", "member")
        self.assertEqual(self.graph.members("P", "oncall"), ["Ada", "Bao"])
        self.graph.assign("Ada", "P", "oncall", active=False)
        self.assertTrue(self.graph.is_member("Ada", "P"))
        self.assertEqual(self.graph.members("P", "oncall"), ["Bao"])
        self.graph.assign("Ada", "P", "member", active=False)
        self.assertFalse(self.graph.is_member("Ada", "P"))
        self.assertFalse(self.graph.is_member("ada", "P"))
        self.assertFalse(self.graph.is_member("Ada", "Q"))
        with self.assertRaises(ValueError):
            self.graph.assign("Ada", "P", "member", active="false")
        with self.assertRaises(sqlite3.IntegrityError):
            self.graph.assign("Ghost", "P", "member")
        self.refresh()
        self.assertIn("已停用", (self.project / "index.md").read_text("utf-8"))

    def test_case_binding_and_conflicting_replay(self):
        self.seed()
        self.graph.upsert_project("Q", "另一个项目")
        with self.assertRaises(ValueError):
            self.graph.bind_case("Q", "T", "不应转移")
        with self.assertRaises(ValueError):
            self.graph.record("Q", "T", "e1", "检查", "不应写入")
        with self.assertRaises(ValueError):
            self.graph.record("P", "unknown", "e2", "检查", "未建档")
        self.graph.record("P", "T", "e0", "核验", "未发现附件")
        with self.assertRaises(ValueError):
            self.graph.record("P", "T", "e0", "核验", "现在有了")
        self.graph.record("P", "T", str(uuid4()), "核验", "附件齐全")
        self.assertEqual(self.db.execute("SELECT count(*) FROM g_events").fetchone()[0], 2)

    def test_untrusted_input_cannot_select_paths_or_add_links(self):
        self.seed()
        for bad in ["", "x" * 65, "a\n", "/tmp", "..", "_/x", "a\\z", "aux", "CoM1", "LPT9",
                    "NUL", "con.", "文", "a:b", "P\x00", None]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.graph.upsert_person(bad, "不合法")
        with self.assertRaises(sqlite3.IntegrityError):
            self.graph.upsert_person("ada", "不应覆盖")
        with self.assertRaises(ValueError):
            Graph(self.root / ".." / "out", self.db)
        self.graph.upsert_person("a" * 64, "同事")
        self.graph.record("P", "T", "e1", "[点击](bad)", "<img src=x>\n# 外部 ![图](bad)")
        self.refresh()
        text = (self.project / "history" / "1.md").read_text("utf-8")
        self.assertNotIn("<img", text)
        self.assertNotIn("](bad)", text)
        self.assertNotIn("\n# 外部", text)

    def test_owner_links_resolve_in_both_directions_and_names_refresh(self):
        self.seed()
        self.graph.upsert_person("Ada", "阿岚", preferences="请发摘要")
        self.graph.upsert_project("P", "演示项目")
        self.graph.bind_case("P", "T", "交付核验")
        self.refresh()
        self.assertIn("请发摘要", self.profile.read_text("utf-8"))
        projects = self.profile.parent / "project" / "index.md"
        self.assertIn("演示项目", projects.read_text("utf-8"))
        self.assertIn("阿岚", (self.project / "index.md").read_text("utf-8"))
        self.assertIn("交付核验", (self.project / "index.md").read_text("utf-8"))
        self.assertIn("未发现附件", (self.project / "history" / "1.md").read_text("utf-8"))
        for path in self.base.rglob("*.md"):
            body = path.read_text("utf-8")
            if path != self.profile:
                self.assertNotIn("请发摘要", body)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o077, 0)
            for link in re.findall(r"\]\(([^)]+)\)", body):
                target, _, anchor = link.partition("#")
                dest = (path.parent / target).resolve()
                self.assertTrue(dest.is_relative_to(self.base.resolve()))
                self.assertTrue(dest.is_file(), dest)
                if anchor:
                    self.assertIn("## " + anchor + "\n", dest.read_text("utf-8"))

    def test_caller_controls_transactions_including_pending_refreshes(self):
        self.seed()
        self.graph.upsert_project("Q", "新建")
        Graph(self.root, self.db)
        self.db.rollback()
        self.assertIsNone(self.db.execute("SELECT 1 FROM g_projects WHERE project_id='Q'").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM g_dirty").fetchone())
        self.graph.record("P", "T", "e2", "更正", "核验中")
        self.db.commit()
        self.graph.render()
        self.db.rollback()
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM g_dirty").fetchone())
        self.refresh()
        self.assertIsNone(self.db.execute("SELECT 1 FROM g_dirty").fetchone())

    def test_incremental_index_pagination_and_full_repair(self):
        self.seed()
        with self.db:
            for i in range(1, 100):
                self.graph.record("P", "T", f"e{i}", "进度", str(i))
        self.refresh()
        first = self.project / "history" / "1.md"
        original = first.read_bytes()
        with patch("ariadne.graph.os.replace", wraps=os.replace) as replace:
            self.graph.record("P", "T", "e100", "更正", "附件已补齐")
            self.refresh()
            destinations = {call.args[1] for call in replace.call_args_list}
            self.assertEqual(destinations, {
                self.project / "history" / "2.md", self.project / "history.md",
                self.project / "cases" / "T" / "index.md",
            })
            replace.reset_mock()
            self.graph.record("P", "T", "e100", "更正", "附件已补齐")
            self.refresh()
            replace.assert_not_called()
        self.assertEqual(original, first.read_bytes())
        first.unlink()
        self.refresh(full=True)
        self.assertEqual(original, first.read_bytes())

    def test_manual_notes_and_edits_never_overwritten(self):
        self.seed()
        notes = self.profile.with_name("notes.md")
        notes.write_text("手工偏好", encoding="utf-8")
        self.graph.upsert_person("Ada", "阿岚")
        self.refresh()
        self.assertEqual(notes.read_text("utf-8"), "手工偏好")
        with self.profile.open("a", encoding="utf-8") as stream:
            stream.write("请保留这段修改")
        self.graph.upsert_person("Ada", "岚岚")
        self.db.commit()
        with self.assertRaises(FileExistsError):
            self.refresh()
        self.assertTrue(self.profile.read_text("utf-8").endswith("请保留这段修改"))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM g_dirty").fetchone())

    def test_failed_replace_preserves_old_file_and_can_resume(self):
        self.seed()
        original = self.profile.read_bytes()
        self.graph.upsert_person("Ada", "小岚", preferences="新偏好")
        self.db.commit()
        with patch("ariadne.graph.os.replace", side_effect=OSError("模拟中断")):
            with self.assertRaises(OSError):
                self.refresh()
        self.assertEqual(original, self.profile.read_bytes())
        self.assertFalse(list(self.base.rglob(".graph-*")))
        self.refresh()
        self.assertIn("新偏好", self.profile.read_text("utf-8"))

    def test_reject_hardlinks(self):
        self.seed()
        other = self.root / "other"
        os.link(self.profile, other)
        with self.assertRaises(ValueError):
            self.refresh(full=True)
        self.assertEqual(other.read_bytes(), self.profile.read_bytes())

    def test_home_checks_database_and_its_sidecars_before_open(self):
        home = prepare_home(self.root / "session")
        self.assertEqual(home, (self.root / "session").absolute())
        self.assertTrue(home.is_dir())
        with self.assertRaises(ValueError):
            prepare_home(home / ".." / "out")
        original = self.root / "manual"
        original.write_text("手写资料", encoding="utf-8")
        for suffix in ("", "-wal", "-journal", "-shm"):
            with self.subTest(suffix=suffix):
                path = home / ("work.sqlite3" + suffix)
                os.link(original, path)
                with self.assertRaises(ValueError):
                    prepare_home(home)
                path.unlink()
        self.assertEqual(original.read_text("utf-8"), "手写资料")

    def test_reject_symlinked_parent(self):
        self.root.mkdir()
        elsewhere = self.root.parent / "elsewhere"
        elsewhere.mkdir()
        try:
            self.base.symlink_to(elsewhere, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"系统不允许创建测试用符号链接 {exc.errno}")
        with self.assertRaises(ValueError):
            self.refresh()
        with self.assertRaises(ValueError):
            prepare_home(self.base / "child")
        self.assertFalse(list(elsewhere.iterdir()))

    def test_windows_reparse_attribute(self):
        self.seed()
        original = Path.lstat

        def simulated_link(path):
            info = original(path)
            if path == self.project:
                return type("Reparse", (), dict(st_mode=info.st_mode, st_file_attributes=0x400))()
            return info

        with patch.object(Path, "lstat", simulated_link):
            with self.assertRaises(ValueError):
                self.refresh(full=True)
