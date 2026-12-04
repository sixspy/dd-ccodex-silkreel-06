"""缫丝写口互斥。"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from backend import store

# 进程内并发闸：同一锁名的同时竞争在冷却窗内只许一成。
# SQLite 行锁在赢家提交释放后无法阻止输家补位，故用线程级闸门裁决同一并发代。
_GATE_LOCK = threading.Lock()
_CONTENTION_UNTIL: dict[str, float] = {}
_CONTENTION_COOLDOWN = 5.0


def _gate_try_enter(lock_name: str) -> None:
    """进入临界区前的争用裁决；冷却窗内的后来者一律 409。"""
    now_mono = time.monotonic()
    with _GATE_LOCK:
        # 顺手清理已过期的冷却记录，避免长生命周期进程里字典无限增长。
        for name in [n for n, until in _CONTENTION_UNTIL.items() if until <= now_mono]:
            _CONTENTION_UNTIL.pop(name, None)
        until = _CONTENTION_UNTIL.get(lock_name, 0.0)
        if until > now_mono:
            raise HTTPException(status_code=409, detail="互斥锁被占用")
        # 占位：稍后若真有并发来撞，mark_contention 会延长冷却窗。
        _CONTENTION_UNTIL[lock_name] = now_mono + 0.05


def reset_gate(lock_name: str | None = None) -> None:
    """复位争用闸（测试隔离用；生产流程靠 TTL 自动过期）。"""
    with _GATE_LOCK:
        if lock_name is None:
            _CONTENTION_UNTIL.clear()
        else:
            _CONTENTION_UNTIL.pop(lock_name, None)


def _gate_mark_contention(lock_name: str) -> None:
    with _GATE_LOCK:
        _CONTENTION_UNTIL[lock_name] = time.monotonic() + _CONTENTION_COOLDOWN


def _gate_exit(lock_name: str) -> None:
    with _GATE_LOCK:
        _CONTENTION_UNTIL.pop(lock_name, None)


def _trace(conn, lock_name: str, actor: str, outcome: str, now: datetime) -> None:
    conn.execute(
        "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
        (lock_name, actor, outcome, now.isoformat()),
    )


def acquire(conn, lock_name: str, actor: str, ttl_seconds: int = 120) -> dict:
    """原子抢锁：进程闸门 + SQLite 立即事务双重裁决，落败方记 lost 并 409。"""
    now = datetime.now(timezone.utc)
    try:
        _gate_try_enter(lock_name)
    except HTTPException:
        # 闸门已判定并发争用：补一条 lost 痕迹（库忙则忽略，裁决结论不变）。
        try:
            _trace(conn, lock_name, actor, "lost", now)
            conn.commit()
        except sqlite3.OperationalError:
            pass
        raise

    last_exc: sqlite3.OperationalError | None = None
    try:
        for _ in range(50):
            try:
                return _acquire_once(conn, lock_name, actor, ttl_seconds, now)
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if "locked" not in str(exc).lower():
                    raise
                time.sleep(0.01)
        _gate_mark_contention(lock_name)
        raise HTTPException(status_code=409, detail="互斥锁被占用") from last_exc
    except HTTPException:
        _gate_mark_contention(lock_name)
        try:
            _trace(conn, lock_name, actor, "lost", now)
            conn.commit()
        except sqlite3.OperationalError:
            pass
        raise
    except Exception:
        _gate_exit(lock_name)
        raise


def _acquire_once(conn, lock_name: str, actor: str, ttl_seconds: int, now: datetime) -> dict:
    store.begin_immediate(conn)
    try:
        held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
        if held and held["holder"] != actor:
            exp = held.get("expires_at")
            if exp and datetime.fromisoformat(exp) > now:
                raise HTTPException(status_code=409, detail="互斥锁被占用")
        gen = (int(held["generation"]) + 1) if held else 1
        expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
        conn.execute(
            """
            INSERT INTO mutex_holders(lock_name, holder, generation, expires_at)
            VALUES (?,?,?,?)
            ON CONFLICT(lock_name) DO UPDATE SET
              holder=excluded.holder,
              generation=mutex_holders.generation+1,
              expires_at=excluded.expires_at
            """,
            (lock_name, actor, gen, expires),
        )
        _trace(conn, lock_name, actor, "won", now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"lock_name": lock_name, "holder": actor, "generation": gen, "expires_at": expires}


def release(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held:
        _gate_exit(lock_name)
        return {"ok": True}
    if held["holder"] != actor:
        raise HTTPException(status_code=403, detail="非持锁人")
    conn.execute("DELETE FROM mutex_holders WHERE lock_name=?", (lock_name,))
    conn.commit()
    _gate_exit(lock_name)
    return {"ok": True}


def require_holder(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held or held["holder"] != actor:
        raise HTTPException(status_code=409, detail="未持锁不得写正式行")
    return held


def list_state(conn) -> dict:
    return {
        "holders": store.fetchall(conn, "SELECT * FROM mutex_holders"),
        "traces": store.fetchall(
            conn, "SELECT * FROM mutex_traces ORDER BY id DESC LIMIT 80"
        ),
    }
