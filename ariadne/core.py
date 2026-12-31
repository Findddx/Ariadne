"""Trusted local control plane. Never expose this module as a generic RPC surface."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from .graph import Graph, prepare_home
from .hooks import queue, write
from .policy import Policy, Decision

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL,
  review INTEGER NOT NULL, fresh INTEGER NOT NULL, app_id TEXT, profile TEXT
);
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, actions TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, generation INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cases (
  id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
  title TEXT NOT NULL, chat_id TEXT UNIQUE, closed INTEGER NOT NULL DEFAULT 0,
  received INTEGER, expected INTEGER, checked INTEGER, revision INTEGER NOT NULL DEFAULT 0,
  due INTEGER, assigned TEXT, phase TEXT NOT NULL DEFAULT 'new'
);
CREATE INDEX IF NOT EXISTS ix_due ON cases(due) WHERE closed=0 AND due IS NOT NULL;
CREATE TABLE IF NOT EXISTS watches (
  scope TEXT PRIMARY KEY REFERENCES cases(id), names TEXT NOT NULL, sample TEXT,
  sampled_at INTEGER, state TEXT NOT NULL DEFAULT 'new'
);
CREATE TABLE IF NOT EXISTS hooks (
  seq INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, scope TEXT NOT NULL REFERENCES cases(id),
  kind TEXT NOT NULL, body TEXT NOT NULL, generation INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued', receipt TEXT, revision INTEGER, expires INTEGER
);
CREATE INDEX IF NOT EXISTS ix_ready ON hooks(state,seq);
CREATE INDEX IF NOT EXISTS ix_scope ON hooks(scope,state,seq);
CREATE TABLE IF NOT EXISTS work (
  event_id TEXT PRIMARY KEY, scope TEXT NOT NULL REFERENCES cases(id),
  actor TEXT NOT NULL, action TEXT NOT NULL, revision INTEGER NOT NULL, generation INTEGER NOT NULL,
  created INTEGER NOT NULL, level TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL,
  state TEXT NOT NULL, artifact TEXT, target TEXT, notice TEXT REFERENCES hooks(request_id)
);
CREATE INDEX IF NOT EXISTS ix_work_scope ON work(scope,revision);
"""


def valid_id(value):
    # Case-sensitive IDs must also be safe as individual directory names.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("标识只能含英文、数字、短横线或下划线，最长 64 个字符")
    return value


def _text(s, limit=80):
    if not isinstance(s, str) or not s.strip() or len(s) > limit or not s.isprintable():
        raise ValueError("请使用单行、非空的简短文本")
    return s


def _fields(row, required, optional=()):
    if type(row) is not dict or not set(required) <= set(row) <= set(required) | set(optional):
        raise ValueError("配置有缺项或未知字段，请对照 examples/start.json")


def _settings(spec):
    _fields(spec, ["owner", "review_minutes", "fresh_minutes", "people", "projects"], ["feishu"])
    valid_id(spec["owner"])
    review, fresh = spec["review_minutes"], spec["fresh_minutes"]
    if any(type(n) is not int or not 1 <= n <= 10080 for n in (review, fresh)) or review >= fresh:
        raise ValueError("复查时间必须早于资料过期时间，范围为 1 到 10080 分钟")
    if type(spec["people"]) is not list or type(spec["projects"]) is not list or not spec["projects"]:
        raise ValueError("需要同事名单和至少一个项目")
    if "feishu" in spec:
        _fields(spec["feishu"], ["app_id", "profile"])
        valid_id(spec["feishu"]["app_id"])
        if not spec["owner"].startswith("ou_") or not spec["feishu"]["app_id"].startswith("cli_"):
            raise ValueError("接入飞书时请设置所有者的 open_id 和应用 app_id")
        _text(spec["feishu"]["profile"])
    people = set()
    for entry in spec["people"]:
        _fields(entry, ["id", "name"], ["preferences"])
        pid = valid_id(entry["id"])
        if pid in people or pid.lower() == spec["owner"].lower():
            raise ValueError("人员重复或与本人身份冲突")
        people.add(pid)
    for project in spec["projects"]:
        _fields(project, ["id", "title", "members", "auto_actions"])
        valid_id(project["id"])
        _text(project["title"])
        if not isinstance(project["auto_actions"], list):
            raise ValueError("自动动作必须是列表")
        Policy(frozenset(project["auto_actions"]))
        if not isinstance(project["members"], dict) or not set(project["members"]) <= people:
            raise ValueError("项目成员必须先登记")
        if not set(project["members"].values()) <= {"member", "oncall"}:
            raise ValueError("项目角色仅支持 member 和 oncall")


class Workspace:
    """One private database per owner. Command inputs are trusted local owner actions."""

    def __init__(self, home: Path, clock=time.time):
        self.home = prepare_home(Path(home))
        dbfile = self.home / "work.sqlite3"
        self.clock = lambda: int(clock())
        self.db = sqlite3.connect(dbfile, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.graph = Graph(self.home, self.db)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    @property
    def config(self):
        row = self.db.execute("SELECT * FROM settings WHERE id=1").fetchone()
        if not row:
            raise ValueError("请先运行 init 完成首次配置")
        return row

    def render(self):
        with write(self.db):
            self.graph.render()

    def init(self, spec):
        _settings(spec)
        channel = spec.get("feishu", {})
        with write(self.db):
            if self.db.execute("SELECT 1 FROM settings").fetchone():
                raise ValueError("已有配置，不覆盖授权或历史记录")
            self.db.execute("INSERT INTO settings VALUES (1,?,?,?,?,?)", (
                spec["owner"], spec["review_minutes"] * 60, spec["fresh_minutes"] * 60,
                channel.get("app_id"), channel.get("profile")))
            for person in spec["people"]:
                self.graph.upsert_person(person["id"], person["name"],
                                         preferences=person.get("preferences", ""))
            for project in spec["projects"]:
                key = project["id"]
                self.db.execute("INSERT INTO projects(id,actions) VALUES (?,?)",
                                (key, json.dumps(project["auto_actions"])))
                self.graph.upsert_project(key, project["title"])
                for actor, role in project["members"].items():
                    self.graph.assign(actor, key, role)
                # A project's default case shares its project ID. Independent events do not.
                self._open(key, key, project["title"])

    def _open(self, project, scope, title):
        valid_id(scope)
        _text(title)
        p = self.db.execute("SELECT * FROM projects WHERE id=?", (project,)).fetchone()
        if not p or not p["enabled"]:
            raise ValueError("项目不存在或已暂停")
        old = self.db.execute("SELECT project,title FROM cases WHERE id=?", (scope,)).fetchone()
        if old:
            if (old["project"], old["title"]) != (project, title):
                raise ValueError("该编号已绑定其他事项")
            return
        self.db.execute("INSERT INTO cases(id,project,title) VALUES (?,?,?)", (scope, project, title))
        self.graph.bind_case(project, scope, title)
        self.graph.record(project, scope, str(uuid4()), "opened", "已建立独立事项")
        # Do not send the local title or requester details as a group name.
        self._room(scope, p["generation"])

    def _room(self, scope, generation):
        queue(self.db, scope, "open", "Ariadne " + scope, generation)

    def _invalidate(self, project):
        self.db.execute("""UPDATE hooks SET state='suppressed' WHERE state IN ('queued','blocked') AND
            scope IN (SELECT id FROM cases WHERE project=?)""", (project,))
        self.db.execute("""UPDATE work SET state='cancelled' WHERE state IN ('waiting','prepared')
            AND scope IN (SELECT id FROM cases WHERE project=?)""", (project,))
        for c in self.db.execute("""SELECT c.id,p.generation FROM cases c JOIN projects p ON c.project=p.id
                WHERE c.project=? AND p.enabled=1 AND c.closed=0 AND c.chat_id IS NULL""", (project,)):
            self._room(c["id"], c["generation"])

    def role(self, project, person, role):
        """A change of membership invalidates queued work under the old authority."""
        if role not in {"member", "oncall", "off"}:
            raise ValueError("角色无效")
        with write(self.db):
            if not self.db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone() or not self.db.execute(
                    "SELECT 1 FROM g_people WHERE person_id=?", (person,)).fetchone():
                raise ValueError("请先登记项目和人员")
            active = [r for r in ("member", "oncall") if person in self.graph.members(project, r)]
            if active == ([] if role == "off" else [role]):
                return
            for old in active:
                self.graph.assign(person, project, old, active=False)
            if role != "off":
                self.graph.assign(person, project, role)
            self.db.execute("UPDATE projects SET generation=generation+1 WHERE id=?", (project,))
            self._invalidate(project)
            self._log(self._case(project), "role", f"{person} 的新角色为 {role}")
            if "oncall" in active or role == "oncall":
                scopes = self.db.execute("""SELECT id FROM cases WHERE project=? AND closed=0
                    AND received<expected""", (project,)).fetchall()
                for row in scopes:
                    self.db.execute("""UPDATE cases SET assigned=NULL,phase='pending',due=?
                        WHERE id=?""", (self.clock()+self.config["review"], row["id"]))
                    c = self._case(row["id"])
                    if c["enabled"]:
                        self._route(c)

    def open_case(self, project, scope, title):
        with write(self.db):
            self._open(project, scope, title)

    def register(self, person, name, preferences=""):
        with write(self.db):
            if valid_id(person).lower() == self.config["owner"].lower():
                raise ValueError("本人不能登记为同事")
            self.graph.upsert_person(person, _text(name), preferences=preferences)

    def add_project(self, project, title, actions):
        valid_id(project)
        _text(title)
        Policy(frozenset(actions))
        with write(self.db):
            self.db.execute("INSERT INTO projects(id,actions) VALUES (?,?)", (project, json.dumps(actions)))
            self.graph.upsert_project(project, title)
            self._open(project, project, title)

    def _case(self, scope):
        return self.db.execute("""
            SELECT c.*,p.enabled,p.actions,p.generation FROM cases c
            JOIN projects p ON c.project=p.id WHERE c.id=?
        """, (scope,)).fetchone()

    def _policy(self, c):
        return Policy(frozenset(json.loads(c["actions"])), enabled=bool(c["enabled"] and not c["closed"]))

    def set_enabled(self, project, enabled):
        if type(enabled) is not bool:
            raise ValueError("开关无效")
        with write(self.db):
            if not self.db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
                raise ValueError("项目不存在")
            changed = self.db.execute("""UPDATE projects SET enabled=?,generation=generation+1
                WHERE id=? AND enabled<>?""", (enabled, project, enabled))
            if not changed.rowcount:
                return
            self._invalidate(project)
            self._log(self._case(project), "switch", "已恢复" if enabled else "已暂停")
            if enabled:
                for row in self.db.execute("""SELECT id FROM cases WHERE project=? AND closed=0
                        AND received<expected AND assigned IS NULL""", (project,)).fetchall():
                    self._route(self._case(row["id"]))

    def _fresh(self, c):
        return c["checked"] is not None and 0 <= self.clock() - c["checked"] < self.config["fresh"]

    @staticmethod
    def _status(c):
        # A closed set of numeric fields. Never read files, graph notes, prompts or device data.
        return {"received": c["received"], "expected": c["expected"], "checked_at": c["checked"]}

    def status_for(self, scope, actor, *, verified=False):
        """Only for an authenticated private reply channel. No shared-room payloads."""
        if verified is not True or not self._valid_actor(actor):
            return None
        with write(self.db):
            c = self._case(scope)
            if not c or not self.graph.is_member(actor, c["project"]):
                return None
            result = self._policy(c).decide("status", member=True, verified=True, evidence=self._fresh(c))
            return self._status(c) if result.outcome == "execute" else None

    def _log(self, c, kind, summary):
        self.graph.record(c["project"], c["id"], str(uuid4()), kind, summary)

    @staticmethod
    def _valid_actor(actor):
        return (type(actor) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", actor)
                and not re.fullmatch(r"con|nul|prn|aux|com[0-9]|lpt[0-9]", actor, re.I))

    def _notify(self, c, text, *, expires=None):
        if "remind" not in json.loads(c["actions"]):
            return None
        return queue(self.db, c["id"], "update", text, c["generation"],
                     expires=expires if expires is not None else self.clock() + self.config["fresh"])

    def _save(self, c, key, actor, action, verdict, state, artifact=None, target=None, notice=None):
        self.db.execute("""INSERT INTO work VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            key, c["id"], actor, action, c["revision"], c["generation"], self.clock(),
            verdict.level, verdict.outcome, verdict.reason, state,
            json.dumps(artifact, ensure_ascii=False) if artifact is not None else None, target, notice))
        self._log(c, "decision", f"{action} · {verdict.level} · {verdict.reason}")

    def _act(self, c, key, actor, action):
        old = self.db.execute("SELECT * FROM work WHERE event_id=?", (key,)).fetchone()
        if old:
            if (old["scope"], old["actor"], old["action"]) != (c["id"], actor, action):
                return Decision("deny", "事件编号冲突。", "L4")
            return Decision("reconcile", "该事件已有记录，不能凭旧结果再次执行。", "L0")
        policy = self._policy(c)
        if action == "incident":
            people = self.graph.members(c["project"], "oncall")
            target = people[0] if len(people) == 1 else None
        else:
            target = actor if action == "status" else None
        evidence = self._fresh(c)
        if action == "incident":
            evidence = evidence and target is not None and c["received"] < c["expected"]
        verdict = policy.decide(action, member=True, verified=True, evidence=evidence)
        if verdict.outcome == "deny":
            return verdict
        artifact = notice = None
        state = "prepared"
        if verdict.outcome in ("ask", "owner_only"):
            state = "waiting"
            # Multiple requests for the same decision should not generate repeated questions.
            waiting = self.db.execute("""SELECT 1 FROM work WHERE scope=? AND action=? AND
                (revision=? OR action='promise') AND state='waiting' AND generation=? AND actor=?""",
                (c["id"], action, c["revision"], c["generation"], actor)).fetchone()
            if not waiting:
                notice = self._notify(c, verdict.reason, expires=(c["checked"] + self.config["fresh"]
                             if action == "compute" else None))
            else:
                state = "duplicate"
        elif verdict.outcome == "execute":
            counts = self._status(c)
            if action == "draft":
                artifact = f"已核对 {c['received']}/{c['expected']} 份，仍缺 {c['expected']-c['received']} 份。"
                state = "generated"
            elif action == "checklist":
                artifact = ["核对登记时间与数量", "追踪缺失项" if c["received"] < c["expected"] else "核对最终交付凭证"]
                state = "generated"
            elif action == "remind":
                self._notify(c, "请复查该事项的实际交付进度。")
                state = "queued"
            elif action in ("status", "incident"):
                # There is deliberately no live colleague connector in this release.
                artifact = counts
                state = "simulated"
        self._save(c, key, actor, action, verdict, state, artifact, target, notice)
        return verdict

    def request(self, scope, event_id, actor, action, *, verified=False):
        """Trusted adapter boundary. Only a fact established by the adapter may set verified."""
        refused = Decision("deny", "请求未获许可。", "L4")
        if verified is not True or not self._valid_actor(actor) or type(action) is not str:
            return refused
        valid_id(event_id)
        with write(self.db):
            c = self._case(scope)
            if not c or not c["enabled"] or c["closed"] or not self.graph.is_member(actor, c["project"]):
                return refused
            if action == "remind":  # only the scheduler may request a direct reminder
                return refused
            result = self._act(c, event_id, actor, action)
            return refused if result.outcome == "deny" else result

    def resolve(self, event_id, answer):
        """Owner decision on an exact recorded request, never a blanket grant."""
        with write(self.db):
            job = self.db.execute("SELECT * FROM work WHERE event_id=? AND state='waiting'",
                                  (event_id,)).fetchone()
            if not job:
                raise ValueError("未找到仍有效的待决请求")
            c = self._case(job["scope"])
            if (not c["enabled"] or c["closed"]
                    or (job["action"] != "promise" and c["revision"] != job["revision"])
                    or c["generation"] != job["generation"]
                    or not self.graph.is_member(job["actor"], c["project"])):
                raise ValueError("请求条件已改变")
            if answer == "decline":
                state, message = "declined", "本人拒绝本次请求"
            elif answer == "handled" and job["action"] == "promise":
                state, message = "handled", "本人登记已亲自处理，代理没有对外承诺"
            elif answer == "approve" and job["action"] == "compute":
                check = self._policy(c).decide("compute", member=True, verified=True,
                                                approved=True, evidence=self._fresh(c))
                if check.outcome != "execute" or not 0 <= self.clock() - job["created"] < self.config["fresh"]:
                    raise ValueError("本次核验已失效，无法批准")
                state, message = "simulated", "本人批准一次计算演练，未提交作业或调用设备"
            else:
                raise ValueError("该请求不支持这种处理方式")
            self.db.execute("UPDATE work SET state=? WHERE event_id=?", (state, event_id))
            self.db.execute("""UPDATE hooks SET expires=0,
                state=CASE WHEN state='sending' THEN state ELSE 'suppressed' END
                WHERE request_id=? AND state IN ('queued','blocked','sending')""", (job["notice"],))
            self._log(c, "resolved", f"{event_id} · {message}")
            return message

    def _route(self, c):
        result = self._act(c, str(uuid4()), self.config["owner"], "incident")
        if result.outcome == "execute":
            person = self.graph.members(c["project"], "oncall")[0]
            self.db.execute("UPDATE cases SET assigned=? WHERE id=?", (person, c["id"]))
            self._log(c, "routing", f"拟交给 {person}，未实际联系，尚无接手记录")
        else:
            self._notify(c, "有缺件，证据、分工或联系权限不足。已保留待办。")

    def _supersede(self, scope):
        self.db.execute("""UPDATE work SET state='superseded' WHERE scope=?
            AND action!='promise' AND state IN ('prepared','waiting')""", (scope,))
        # Personal commitments remain for the owner even when the count changes.
        self.db.execute("""UPDATE hooks SET revision=revision+1 WHERE scope=? AND kind='update'
            AND state IN ('queued','blocked','sending') AND request_id IN
            (SELECT notice FROM work WHERE scope=? AND state='waiting' AND action='promise')""",
                        (scope, scope))
        self.db.execute("""UPDATE hooks SET state='suppressed' WHERE scope=?
            AND kind='update' AND state IN ('queued','blocked') AND NOT EXISTS
            (SELECT 1 FROM work w WHERE w.notice=hooks.request_id AND w.state='waiting'
             AND w.action='promise')""", (scope,))

    def track(self, scope, names):
        """Only an owner can select the exact names and the local observation scope."""
        from .observe import prepare_folder, validate
        names = validate(names)
        with write(self.db):
            c = self._case(scope)
            if not c or c["closed"] or not c["enabled"]:
                raise ValueError("事项不可用")
            if self.db.execute("SELECT 1 FROM watches WHERE scope=?", (scope,)).fetchone():
                raise ValueError("已有跟踪清单，请先停止后再调整")
            folder = prepare_folder(self.home, c["project"], scope)
            self.db.execute("INSERT INTO watches(scope,names) VALUES(?,?)", (scope, json.dumps(names)))
            self._reset_observation(c, f"已指定 {len(names)} 个文件，等待两次稳定观测")
            return folder

    def _reset_observation(self, c, message):
        self._supersede(c["id"])
        self.db.execute("""UPDATE cases SET revision=revision+1,checked=NULL,received=NULL,
            expected=NULL,assigned=NULL,due=NULL,phase='new' WHERE id=?""", (c["id"],))
        self._log(c, "observation", message)

    def untrack(self, scope):
        with write(self.db):
            if not self._case(scope) or self._case(scope)["closed"]:
                raise ValueError("事项不可用")
            if not self.db.execute("DELETE FROM watches WHERE scope=?", (scope,)).rowcount:
                raise ValueError("该事项未启用文件观察")
            self._reset_observation(self._case(scope), "已停止观察，原文件保留，等待重新核验")

    def scan(self):
        """Two snapshots at least one second apart. Never inspect the contents."""
        from .observe import snapshot
        rows = self.db.execute("""SELECT w.scope FROM watches w JOIN cases c ON c.id=w.scope
            JOIN projects p ON p.id=c.project WHERE c.closed=0 AND p.enabled=1""").fetchall()
        changed = failed = 0
        for row in rows:
            scope = row["scope"]
            with write(self.db):
                c = self._case(scope)
                w = self.db.execute("SELECT * FROM watches WHERE scope=?", (scope,)).fetchone()
                if not w or not c["enabled"] or c["closed"]:
                    continue
                now = self.clock()
                names = json.loads(w["names"])
                try:
                    sample = snapshot(self.home, c["project"], scope, names)
                except (OSError, ValueError):
                    if w["state"] != "error":
                        self._reset_observation(c, "观察失败，原进度失效，未推断缺件")
                        self._notify(c, "无法安全核对交付目录，请检查本地记录。")
                        self.db.execute("UPDATE watches SET state='error',sample=NULL WHERE scope=?", (scope,))
                        failed += 1
                    continue
                if w["sample"] != sample or (w["state"] == "stable" and not self._fresh(c)):
                    self.db.execute("""UPDATE watches SET sample=?,sampled_at=?,state='checking'
                        WHERE scope=?""", (sample, now, scope))
                    if c["checked"] is not None or w["state"] == "error":
                        self._supersede(scope)
                        self.db.execute("UPDATE cases SET checked=NULL,revision=revision+1 WHERE id=?", (scope,))
                    continue
                if now <= w["sampled_at"]:
                    continue
                if w["state"] == "stable":
                    # Refresh evidence, without creating more drafts or notifications.
                    if now > c["checked"]:
                        self.db.execute("UPDATE cases SET checked=? WHERE id=?", (now, scope))
                    continue
                received = sum(entry is not None for entry in json.loads(sample).values())
                self._progress(scope, received, len(names), now)
                self.db.execute("UPDATE watches SET state='stable' WHERE scope=?", (scope,))
                changed += 1
        return {"observed": changed, "errors": failed}

    def accept(self, scope):
        """Explicit owner sign-off, distinct from counting files and from a handoff."""
        with write(self.db):
            c = self._case(scope)
            if not c or not c["enabled"] or c["closed"] or c["phase"] != "counted" or not self._fresh(c):
                raise ValueError("需要有效且数量齐全的核验记录")
            if self.db.execute("SELECT 1 FROM work WHERE scope=? AND state='waiting'", (scope,)).fetchone():
                raise ValueError("先处理该事项的待决请求")
            w = self.db.execute("SELECT * FROM watches WHERE scope=?", (scope,)).fetchone()
            if w:
                from .observe import snapshot
                if w["sample"] != snapshot(self.home, c["project"], scope, json.loads(w["names"])):
                    raise ValueError("文件已改变，请重新观察")
            self._supersede(scope)
            self.db.execute("UPDATE cases SET closed=1,phase='accepted_by_owner',due=NULL WHERE id=?", (scope,))
            self.db.execute("""UPDATE hooks SET state='suppressed' WHERE scope=?
                AND state IN ('queued','blocked')""", (scope,))
            self._log(c, "accepted_by_owner", "本人确认已验收，停止处理本事项")

    def progress(self, scope, received, expected, *, observed=None):
        """Owner supplies a verified count. This is not a claim of final delivery."""
        if type(received) is not int or type(expected) is not int or not 0 <= received <= expected <= 1000000 or not expected:
            raise ValueError("请检查已核验数量和应交数量")
        now = self.clock()
        at = now if observed is None else observed
        if type(at) is not int or not 0 <= at <= now:
            raise ValueError("核验时间无效")
        with write(self.db):
            if self.db.execute("SELECT 1 FROM watches WHERE scope=?", (scope,)).fetchone():
                raise ValueError("该事项由文件观察器维护，请先停止跟踪")
            self._progress(scope, received, expected, at)

    def _progress(self, scope, received, expected, at):
        now = self.clock()
        c = self._case(scope)
        if not c or not c["enabled"] or c["closed"]:
            raise ValueError("事项不可用")
        if c["checked"] is not None and at < c["checked"]:
            raise ValueError("不能用较早的核验记录覆盖当前记录")
        if (c["received"], c["expected"], c["checked"]) == (received, expected, at):
            return
        if self._fresh(c) and (c["received"], c["expected"]) == (received, expected):
            self.db.execute("UPDATE cases SET checked=? WHERE id=?", (at, scope))
            return
        missing = received < expected
        ongoing = missing and c["phase"] in ("pending", "reviewed", "accepted")
        phase = c["phase"] if ongoing else ("pending" if missing else "counted")
        due = c["due"] if ongoing else (now+self.config["review"] if missing else None)
        assigned = c["assigned"] if ongoing else None
        if ongoing and not assigned and phase == "reviewed":
            phase, due = "pending", now + self.config["review"]
        self._supersede(scope)
        self.db.execute("""UPDATE cases SET received=?,expected=?,checked=?,revision=revision+1,
            phase=?,due=?,assigned=? WHERE id=?""", (received, expected, at, phase, due, assigned, scope))
        c = self._case(scope)
        self._log(c, "progress", f"核验 {received}/{expected} 份，记录时间 {at} UTC 秒")
        for action in ("draft", "checklist"):
            if action in json.loads(c["actions"]):
                self._act(c, str(uuid4()), self.config["owner"], action)
        if missing and not assigned:
            self._route(c)
        if not missing and self._fresh(c):
            self._notify(c, "数量已核齐。最终交付仍需单独验收。",
                         expires=c["checked"] + self.config["fresh"])

    def acknowledge(self, scope, person):
        """The local owner records explicit handoff evidence, never inferred from a send."""
        with write(self.db):
            c = self._case(scope)
            if not c or not c["enabled"] or c["closed"] or c["assigned"] != person or c["phase"] not in ("pending", "reviewed"):
                raise ValueError("没有匹配的待接手事项")
            if self.graph.members(c["project"], "oncall") != [person]:
                raise ValueError("当班人员已变化")
            self.db.execute("UPDATE cases SET phase='accepted',due=? WHERE id=?",
                            (self.clock()+self.config["review"], scope))
            self.db.execute("""UPDATE hooks SET expires=0,
                state=CASE WHEN state='sending' THEN state ELSE 'suppressed' END
                WHERE scope=? AND kind='update' AND state IN ('queued','blocked','sending') AND NOT EXISTS
                (SELECT 1 FROM work w WHERE w.notice=hooks.request_id)""", (scope,))
            self._log(c, "accepted", "本人登记了接手确认，尚未验收")

    def tick(self):
        """Check overdue handoffs once per unresolved incident, including after restart."""
        count = 0
        with write(self.db):
            due = self.db.execute("""SELECT c.id FROM cases c JOIN projects p ON c.project=p.id
                WHERE p.enabled=1 AND c.closed=0 AND c.due IS NOT NULL AND c.due<=?
                ORDER BY c.due LIMIT 100""", (self.clock(),)).fetchall()
            for row in due:
                c = self._case(row["id"])
                message = ("已有接手记录，仍未核齐。" if c["phase"] == "accepted"
                           else "截至复查时间，仍缺接手确认。")
                if not self._fresh(c):
                    message += "核验记录已过期，先复查。"
                notice = self._notify(c, message)
                self._log(c, "review", message + (" 已排队提醒本人。" if notice else " 仅本地记录。"))
                self.db.execute("UPDATE cases SET phase='reviewed',due=NULL WHERE id=?", (c["id"],))
                count += 1
        return count
