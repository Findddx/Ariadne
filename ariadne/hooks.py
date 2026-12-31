"""Durable, typed hooks. Only the owner-room transport can reach the network."""

from __future__ import annotations

from contextlib import contextmanager
import sqlite3
import time
from typing import Protocol
from uuid import uuid4


class NotSent(RuntimeError):
    """Transport can prove the remote write has not been attempted."""


class OwnerRooms(Protocol):
    def ensure_chat(self, case_id: str, title: str, request_id: str) -> str: ...
    def verify_chat(self, chat_id: str) -> bool: ...
    def send_owner(self, chat_id: str, text: str, request_id: str) -> str: ...


@contextmanager
def write(db: sqlite3.Connection):
    """Serialize the claim and its ledger entry, including across processes."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def queue(db, case_id, kind, text, generation, *, expires=None) -> str:
    """Queue a fixed update for the current case revision, or an independent chat."""
    if kind not in {"open", "update"}:
        raise ValueError("不支持的事件")
    if expires is not None and type(expires) is not int:
        raise ValueError("失效时间应为整数秒")
    request_id = str(uuid4())
    inserted = db.execute("""
        INSERT INTO hooks(request_id,scope,kind,body,generation,revision,expires)
        SELECT ?,id,?,?,?,CASE WHEN ?='update' THEN revision END,?
        FROM cases WHERE id=?
    """, (request_id, kind, text, generation, kind,
          expires if kind == "update" else None, case_id))
    if inserted.rowcount != 1:
        raise ValueError("找不到通知所属事项")
    return request_id


_VIEW = """
    SELECT h.*, c.chat_id, c.closed, c.revision AS current_revision,
           p.enabled, p.generation AS current_generation
    FROM hooks h JOIN cases c ON c.id=h.scope JOIN projects p ON p.id=c.project
"""


def _load(db, seq):
    row = db.execute(_VIEW + " WHERE h.seq=?", (seq,)).fetchone()
    if row is None:
        raise ValueError("没有这条通知记录")
    return row


def _stale(item, clock):
    if item["closed"] or not item["enabled"] or item["generation"] != item["current_generation"]:
        return True
    if item["kind"] == "open":
        return item["chat_id"] is not None
    return (
        item["kind"] != "update" or item["revision"] != item["current_revision"]
        or (item["expires"] is not None and clock() >= item["expires"])
    )


def _verified(transport, room):
    try:
        return bool(room) and transport.verify_chat(room) is True
    except Exception:
        # A read failure does not imply that a remote write occurred.
        return False


def _receipt(value):
    if (type(value) is not str or not 1 <= len(value) <= 256
            or not value.isprintable() or any(c.isspace() for c in value)):
        raise ValueError("缺少有效回执编号")
    return value


def _delivered(db, item, receipt):
    """Inside the final write transaction, preserve the one-case/one-room binding."""
    if item["kind"] == "open":
        other = db.execute("SELECT id FROM cases WHERE chat_id=?", (receipt,)).fetchone()
        if other or item["chat_id"] is not None:
            raise ValueError("会话或事项已绑定，不能覆盖")
        db.execute("UPDATE cases SET chat_id=? WHERE id=?", (receipt, item["scope"]))
    db.execute("UPDATE hooks SET state='delivered',receipt=? WHERE seq=?", (receipt, item["seq"]))


def dispatch(db, transport: OwnerRooms, limit=50, *, clock=time.time):
    """Do not replay an ambiguous effect or overtake an unresolved event."""
    totals = {"delivered": 0, "uncertain": 0, "suppressed": 0, "blocked": 0}
    for _ in range(limit):
        with write(db):
            item = db.execute(_VIEW + """
                WHERE h.state='queued' AND NOT EXISTS (
                    SELECT 1 FROM hooks b WHERE b.scope=h.scope AND b.seq<h.seq
                    AND b.state IN ('sending','uncertain','blocked'))
                ORDER BY h.seq LIMIT 1
            """).fetchone()
            if item is None:
                break
            seq = item["seq"]
            if _stale(item, clock):
                db.execute("UPDATE hooks SET state='suppressed' WHERE seq=?", (seq,))
                totals["suppressed"] += 1
                continue
            db.execute("UPDATE hooks SET state='sending' WHERE seq=?", (seq,))

        # Never hold a write lock across network calls. A crash leaves 'sending'.
        room = item["chat_id"]
        candidate_room = None

        def ready(seq=seq, room=room):
            current = _load(db, seq)
            return (current["state"] == "sending" and current["chat_id"] == room
                    and not _stale(current, clock))

        try:
            opening = item["kind"] == "open"
            if not opening and not _verified(transport, room):
                raise NotSent("未核实会话")
            if not ready():
                raise NotSent("授权或事项已变更")
            args = (item["scope"] if opening else room, item["body"], item["request_id"])
            # A live transport can recheck local authority after its own remote reads.
            method = "ensure_chat" if opening else "send_owner"
            if callable(getattr(type(transport), method + "_checked", None)):
                receipt = getattr(transport, method + "_checked")(*args, ready=ready)
            else:
                receipt = getattr(transport, method)(*args)
            _receipt(receipt)
            if opening:
                # Preserve a returned candidate on check failure. Do not bind it yet.
                candidate_room = receipt
                if not _verified(transport, receipt):
                    raise ValueError("新会话尚未核实")
            with write(db):
                current = _load(db, seq)
                if current["state"] != "sending":
                    raise ValueError("发送记录已变化")
                _delivered(db, current, receipt)
            totals["delivered"] += 1
        except NotSent:
            with write(db):
                current = _load(db, seq)
                stale = current["state"] == "suppressed" or _stale(current, clock)
                state = "suppressed" if stale else "blocked"
                db.execute("UPDATE hooks SET state=? WHERE seq=? AND state='sending'", (state, seq))
            totals[state] += 1
        except Exception:
            # Never include transport exception details in the local record.
            with write(db):
                db.execute("""UPDATE hooks SET state='uncertain',receipt=?
                    WHERE seq=? AND state='sending'""", (candidate_room, seq))
            totals["uncertain"] += 1
    return totals


def reconcile(db, transport: OwnerRooms, seq, resolution, *, receipt=None,
              sender_stopped=False, clock=time.time) -> str:
    """Trusted owner recovery. Never send here. Only an explicit absence allows retry."""
    if type(seq) is not int or seq <= 0:
        raise ValueError("需要有效的通知序号")
    item = _load(db, seq)
    state = item["state"]
    if state == "sending" and sender_stopped is not True:
        raise ValueError("先确认原发送进程已经停止，再核对远端结果")
    if state == "blocked":
        if resolution != "recheck":
            raise ValueError("发送前已阻止，只允许重新核验")
    elif state not in ("uncertain", "sending") or resolution not in ("absent", "delivered"):
        raise ValueError("只允许人工核对结果不明或中断的操作")

    # All remote reads take place before the transaction. A false result never
    # authorizes a write or a new attempt at creating a room.
    checked = True
    if item["kind"] == "open" and item["receipt"] is not None:
        if resolution != "delivered" or receipt != item["receipt"]:
            raise ValueError("已有待核实的建群回执，不能改绑或重新建群")
    if resolution == "delivered":
        _receipt(receipt)
        if item["kind"] == "open" and not _verified(transport, receipt):
            raise ValueError("会话成员或可见范围未通过核验，不能绑定")
    elif receipt is not None:
        raise ValueError("只有已送达的操作需要回执")
    elif resolution == "recheck" and item["kind"] == "update" and not _stale(item, clock):
        checked = _verified(transport, item["chat_id"])

    with write(db):
        current = _load(db, seq)
        if current["state"] != state or current["chat_id"] != item["chat_id"]:
            raise ValueError("核验期间记录发生变化，请重新检查")
        if resolution == "delivered":
            # Record the historical result even after expiry, without sending again.
            _delivered(db, current, receipt)
            return "delivered"
        result = "queued" if checked else "blocked"
        if _stale(current, clock):
            result = "suppressed"
        db.execute("UPDATE hooks SET state=? WHERE seq=?", (result, seq))
        return result
