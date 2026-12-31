"""Owner-only people, projects and cases, with incremental Markdown views."""

import hashlib
import os
import re
import sqlite3
import stat
import tempfile
from pathlib import Path

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DEVICE = re.compile(r"con|nul|prn|aux|com[0-9]|lpt[0-9]", re.I)
_PAGE = 100
_MARKER = b"<!-- ariadne.graph v1 "
_NOTICE = "> 仅供本人查看。此页由程序维护，补充内容请另存为同目录的 notes.md。"

# Keep comparisons case-sensitive for identity, but reject aliases on Windows.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS g_people(
        person_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
        preferences TEXT NOT NULL, source TEXT NOT NULL,
        UNIQUE(person_id COLLATE NOCASE))""",
    """CREATE TABLE IF NOT EXISTS g_projects(
        project_id TEXT PRIMARY KEY, title TEXT NOT NULL,
        UNIQUE(project_id COLLATE NOCASE))""",
    """CREATE TABLE IF NOT EXISTS g_roles(
        person_id TEXT NOT NULL REFERENCES g_people,
        project_id TEXT NOT NULL REFERENCES g_projects,
        role TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)),
        PRIMARY KEY(person_id,project_id,role))""",
    """CREATE INDEX IF NOT EXISTS g_lookup
       ON g_roles(project_id,role,active,person_id)""",
    """CREATE TABLE IF NOT EXISTS g_cases(
        case_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES g_projects,
        title TEXT NOT NULL, UNIQUE(case_id COLLATE NOCASE), UNIQUE(project_id,case_id))""",
    """CREATE TABLE IF NOT EXISTS g_events(
        event_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, case_id TEXT NOT NULL,
        num INTEGER NOT NULL, kind TEXT NOT NULL, summary TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        FOREIGN KEY(project_id,case_id) REFERENCES g_cases(project_id,case_id),
        UNIQUE(project_id,num), UNIQUE(event_id COLLATE NOCASE))""",
    "CREATE INDEX IF NOT EXISTS g_case_history ON g_events(case_id,num)",
    """CREATE TABLE IF NOT EXISTS g_dirty(
        kind TEXT NOT NULL, ident TEXT NOT NULL, page INTEGER NOT NULL,
        PRIMARY KEY(kind,ident,page))""",
)


def _ids(*values: str) -> None:
    for value in values:
        if type(value) is not str or not _ID.fullmatch(value) or _DEVICE.fullmatch(value):
            raise ValueError("编号或角色格式无效，不能用作档案标识。")


def _text(value: str, *, optional: bool = False) -> str:
    if type(value) is not str or "\x00" in value or (not optional and not value.strip()):
        raise ValueError("档案字段须为有效文本。")
    return value


def _plain(value: str) -> str:
    # Display input as text, never as Markdown directives, HTML or links.
    text = " ".join(value.split())
    return re.sub(r"""[\\\x60*_{}\[\]()<>#|!&~:@=]""", lambda m: f"&#{ord(m[0])};", text)


def _check(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ):
        raise ValueError("档案路径禁止符号链接和目录联接。")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(path)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("仅允许独立的普通档案文件。")
    return True


def _directory(path: Path) -> None:
    # Never resolve() the input first. Inspect each component before descending.
    for part in (*reversed(path.parents), path):
        if not _check(part, directory=True):
            part.mkdir(mode=0o700)


def prepare_home(home: Path) -> Path:
    """Check the runtime path and SQLite sidecars before opening the database."""
    home = Path(home)
    if ".." in home.parts:
        raise ValueError("私密工作目录不可含上级路径。")
    home = home.absolute()
    _directory(home)
    for suffix in ("", "-wal", "-journal", "-shm"):
        _check(home / ("work.sqlite3" + suffix), directory=False)
    return home


def _seal(body: bytes) -> bytes:
    return _MARKER + hashlib.sha256(body).hexdigest().encode("ascii") + b" -->\n" + body


def _publish(path: Path, lines: list[str]) -> None:
    """Per-file replacement for a single writer in a private runtime tree."""
    _directory(path.parent)
    data = _seal(("\n".join([lines[0], "", _NOTICE, "", *lines[1:]]) + "\n").encode("utf-8"))
    exists = _check(path, directory=False)
    if exists:
        old = path.read_bytes()
        if data == old:
            return
        if old != _seal(old.partition(b"\n")[2]):
            raise FileExistsError(f"发现手写内容或修改，已保留原文件。请核对 {path}")
    fd, tmp = tempfile.mkstemp(prefix=".graph-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if _check(path, directory=False) != exists or (exists and path.read_bytes() != old):
            raise FileExistsError(f"文件在生成期间被改动，请核对 {path}")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Graph:
    """The caller owns the connection, transaction boundaries and render lock."""

    def __init__(self, root: Path, db: sqlite3.Connection):
        if ".." in root.parts:
            raise ValueError("私密工作目录不可含上级路径。")
        self.base = root.absolute() / "graph"
        self.db = db
        for statement in _SCHEMA:
            db.execute(statement)

    def _touch(self, kind: str, ident: str, page: int = 0) -> None:
        self.db.execute("INSERT OR IGNORE INTO g_dirty VALUES(?,?,?)", (kind, ident, page))

    def upsert_person(self, person_id: str, display_name: str, *,
                      preferences: str = "", source: str = "owner") -> None:
        _ids(person_id)
        values = (_text(display_name), _text(preferences, optional=True), _text(source))
        old = self.db.execute(
            "SELECT display_name,preferences,source FROM g_people WHERE person_id=?", (person_id,)
        ).fetchone()
        if old is not None and tuple(old) == values:
            return
        self.db.execute(
            """INSERT INTO g_people VALUES(?,?,?,?) ON CONFLICT(person_id COLLATE BINARY) DO UPDATE SET
               display_name=excluded.display_name, preferences=excluded.preferences,
               source=excluded.source""", (person_id, *values)
        )
        self._touch("person", person_id)
        if old is None or old[0] != display_name:
            self._touch("index", "all")
            for (project,) in self.db.execute(
                "SELECT DISTINCT project_id FROM g_roles WHERE person_id=?", (person_id,)
            ):
                self._touch("project", project)

    def upsert_project(self, project_id: str, title: str) -> None:
        _ids(project_id)
        changed = self.db.execute(
            """INSERT INTO g_projects VALUES(?,?) ON CONFLICT(project_id COLLATE BINARY) DO UPDATE SET
               title=excluded.title WHERE title<>excluded.title""", (project_id, _text(title))
        )
        if changed.rowcount:
            self._touch("index", "all")
            self._touch("project", project_id)
            self._touch("history", project_id)
            for (person,) in self.db.execute(
                "SELECT DISTINCT person_id FROM g_roles WHERE project_id=?", (project_id,)
            ):
                self._touch("person", person)

    def assign(self, person_id: str, project_id: str, role: str, *, active: bool = True) -> None:
        _ids(person_id, project_id, role)
        if type(active) is not bool:
            raise ValueError("角色是否有效必须明确为真或假。")
        changed = self.db.execute(
            """INSERT INTO g_roles VALUES(?,?,?,?) ON CONFLICT(person_id,project_id,role)
               DO UPDATE SET active=excluded.active WHERE active<>excluded.active""",
            (person_id, project_id, role, active)
        )
        if changed.rowcount:
            self._touch("person", person_id)
            self._touch("project", project_id)

    def is_member(self, person_id: str, project_id: str) -> bool:
        _ids(person_id, project_id)
        return self.db.execute(
            "SELECT 1 FROM g_roles WHERE person_id=? AND project_id=? AND active=1 LIMIT 1",
            (person_id, project_id)
        ).fetchone() is not None

    def members(self, project_id: str, role: str) -> list[str]:
        _ids(project_id, role)
        rows = self.db.execute(
            """SELECT person_id FROM g_roles WHERE project_id=? AND role=? AND active=1
               ORDER BY person_id""", (project_id, role)
        )
        return [row[0] for row in rows]

    def bind_case(self, project_id: str, case_id: str, title: str) -> None:
        _ids(project_id, case_id)
        current = self.db.execute(
            "SELECT project_id,title FROM g_cases WHERE case_id=?", (case_id,)
        ).fetchone()
        if current and current[0] != project_id:
            raise ValueError("事项已有所属项目，不能跨项目转移。")
        if current and current[1] == title:
            return
        changed = self.db.execute(
            """INSERT INTO g_cases VALUES(?,?,?) ON CONFLICT(case_id COLLATE BINARY)
               DO UPDATE SET title=excluded.title WHERE project_id=excluded.project_id""",
            (case_id, project_id, _text(title))
        )
        if not changed.rowcount:
            raise ValueError("事项已有所属项目，不能跨项目转移。")
        self._touch("project", project_id)
        self._touch("case", case_id)

    def record(self, project_id: str, case_id: str, event_id: str, kind: str, summary: str) -> None:
        _ids(project_id, case_id, event_id)
        fields = (project_id, case_id, _text(kind), _text(summary))
        old = self.db.execute(
            "SELECT project_id,case_id,kind,summary FROM g_events WHERE event_id=?", (event_id,)
        ).fetchone()
        if old is not None:
            if tuple(old) != fields:
                raise ValueError("同一事件编号对应的项目、事项或内容不一致。")
            return
        if not self.db.execute(
            "SELECT 1 FROM g_cases WHERE project_id=? AND case_id=?", (project_id, case_id)
        ).fetchone():
            raise ValueError("事项不属于指定项目，拒绝写入。")
        self.db.execute(
            """INSERT INTO g_events(event_id,project_id,case_id,kind,summary,num)
               SELECT ?,?,?,?,?,COALESCE(MAX(num),0)+1 FROM g_events WHERE project_id=?""",
            (event_id, *fields, project_id)
        )
        self._touch("case", case_id)
        self._touch("history", project_id)
        self._touch("page", project_id, self._count_pages(project_id))

    def render(self, *, full: bool = False) -> None:
        """Refresh only affected pages. Caller commits the cleared queue on success."""
        _directory(self.base)
        if full or not _check(self.base / "index.md", directory=False):
            self._touch("index", "all")
            for (person,) in self.db.execute("SELECT person_id FROM g_people"):
                self._touch("person", person)
            for (case,) in self.db.execute("SELECT case_id FROM g_cases"):
                self._touch("case", case)
            for (project,) in self.db.execute("SELECT project_id FROM g_projects"):
                self._touch("project", project)
                self._touch("history", project)
                for page in range(1, self._count_pages(project) + 1):
                    self._touch("page", project, page)

        pending = self.db.execute("SELECT kind,ident,page FROM g_dirty ORDER BY kind,ident,page").fetchall()
        for kind, ident, page in pending:
            _ids(ident)
            if kind == "person":
                self._person(ident)
            elif kind == "case":
                self._case(ident)
            elif kind == "project":
                self._project(ident)
            elif kind == "history":
                self._history(ident)
            elif kind == "page" and type(page) is int and page > 0:
                self._page(ident, page)
            elif kind == "index":
                self._index()
            else:
                raise ValueError("无法识别的档案刷新请求。")
        self.db.executemany("DELETE FROM g_dirty WHERE kind=? AND ident=? AND page=?", pending)

    def _index(self) -> None:
        lines = ["# 工作关系图谱", "## 人员"]
        for person, name in self.db.execute("SELECT person_id,display_name FROM g_people ORDER BY person_id"):
            _ids(person)
            lines.append(f"- [{_plain(name)}](people/{person}/profile.md) · {person}")
        lines += ["", "## 项目"]
        for project, title in self.db.execute("SELECT * FROM g_projects ORDER BY project_id"):
            _ids(project)
            lines.append(f"- [{_plain(title)}](projects/{project}/index.md) · {project}")
        _publish(self.base / "index.md", lines)

    def _person(self, person: str) -> None:
        name, preferences, source = self.db.execute(
            "SELECT display_name,preferences,source FROM g_people WHERE person_id=?", (person,)
        ).fetchone()
        folder = self.base / "people" / person
        _publish(folder / "profile.md", [
            f"# {_plain(name)}", f"人员编号 {person}", "", f"来源 {_plain(source)}",
            "", f"个人偏好 {_plain(preferences) or '未记录'}", "",
            "[工作项目](project/index.md) · [关系图谱](../../index.md)"
        ])
        lines = [f"# {_plain(name)}的工作项目", "[个人档案](../profile.md) · [关系图谱](../../../index.md)", ""]
        for project, title, role, active in self.db.execute(
            """SELECT project_id,title,role,active FROM g_roles JOIN g_projects USING(project_id)
               WHERE person_id=? ORDER BY active DESC,project_id,role""", (person,)
        ):
            _ids(project, role)
            lines.append(f"- [{_plain(title)}](../../../projects/{project}/index.md) · {project} · "
                         f"{role}（{'有效' if active else '已停用'}） · "
                         f"[历史](../../../projects/{project}/history.md)")
        _publish(folder / "project" / "index.md", lines)

    def _project(self, project: str) -> None:
        title, = self.db.execute("SELECT title FROM g_projects WHERE project_id=?", (project,)).fetchone()
        lines = [f"# {_plain(title)}", f"项目编号 {project} · [历史](history.md) · [关系图谱](../../index.md)",
                 "", "## 人员与职责"]
        for person, name, role, active in self.db.execute(
            """SELECT person_id,display_name,role,active FROM g_roles JOIN g_people USING(person_id)
               WHERE project_id=? ORDER BY active DESC,role,person_id""", (project,)
        ):
            _ids(person, role)
            lines.append(f"- [{_plain(name)}](../../people/{person}/profile.md) · {person} · "
                         f"{role}（{'有效' if active else '已停用'}）")
        lines += ["", "## 事项"]
        for case, name in self.db.execute(
            "SELECT case_id,title FROM g_cases WHERE project_id=? ORDER BY case_id", (project,)
        ):
            _ids(case)
            lines.append(f"- [{_plain(name)}](cases/{case}/index.md) · {case}")
        _publish(self.base / "projects" / project / "index.md", lines)

    def _case(self, case: str) -> None:
        project, title = self.db.execute(
            "SELECT project_id,title FROM g_cases WHERE case_id=?", (case,)
        ).fetchone()
        _ids(project)
        lines = [f"# {_plain(title)}", f"事项编号 {case} · [所属项目 {project}](../../index.md) · "
                 "[项目历史](../../history.md)", "", "## 事件（按录入顺序）"]
        for num, kind, recorded in self.db.execute(
            "SELECT num,kind,recorded_at FROM g_events WHERE case_id=? ORDER BY num", (case,)
        ):
            page = (num - 1) // _PAGE + 1
            lines.append(f"- [{num} · {_plain(kind)}](../../history/{page}.md#event-{num}) · {recorded}")
        _publish(self.base / "projects" / project / "cases" / case / "index.md", lines)

    def _count_pages(self, project: str) -> int:
        count, = self.db.execute(
            "SELECT COALESCE(MAX(num),0) FROM g_events WHERE project_id=?", (project,)
        ).fetchone()
        return (count + _PAGE - 1) // _PAGE

    def _history(self, project: str) -> None:
        lines = [f"# {project} 项目历史", "[项目目录](index.md)", "",
                 "按录入顺序编号，时间为 UTC，最新一页在前。", ""]
        for page in range(self._count_pages(project), 0, -1):
            lines.append(f"- [第 {page} 页](history/{page}.md)")
        _publish(self.base / "projects" / project / "history.md", lines)

    def _page(self, project: str, page: int) -> None:
        lines = [f"# {project} 项目历史 · 第 {page} 页",
                 "[历史目录](../history.md) · [项目目录](../index.md)"]
        for num, case, event, kind, summary, recorded in self.db.execute(
            """SELECT num,case_id,event_id,kind,summary,recorded_at FROM g_events
               WHERE project_id=? AND num>? AND num<=? ORDER BY num""",
            (project, (page - 1) * _PAGE, page * _PAGE)
        ):
            _ids(case, event)
            lines += ["", f"## event-{num}", "", f"[事项 {case}](../cases/{case}/index.md) · "
                      f"{_plain(kind)} · {recorded} · {event}", "", _plain(summary)]
        _publish(self.base / "projects" / project / "history" / f"{page}.md", lines)
