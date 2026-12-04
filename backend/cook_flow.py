"""煮茧场次与循环。

落库口径（乙路径，不与甲路径并用）：
- 槽温未接通时的开办一律先写入影子开办匣 cook_shadow_openings，
  正式场次表 cook_sessions 在服务端原子升正前保持原样、不增行；
- 接通回执齐全后由 promote_pending 服务端原子迁入正式区；
- 槽温未接通不得以旧温顶替，旧温仅随影子匣快照留痕；
- 争用键「槽温开办锁」：任何开办（含影子写入）与升正均经同一把互斥锁。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import bath_stub, mutex, store
from backend.policy import PolicyError, assert_batch_locked
from backend.silk_rules import reel_rpm_for_lane, soak_minutes_for_grade, steam_setpoint

BATH_OPEN_LOCK = "槽温开办锁"
MIN_TEMP_C = 90.0


def list_sessions(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT s.*, b.batch_code, b.sort_grade, b.locked AS batch_locked
        FROM cook_sessions s
        JOIN cocoon_batches b ON b.id=s.batch_id
        ORDER BY s.id DESC
        """,
    )


def list_shadows(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT o.*, b.batch_code, b.sort_grade, b.locked AS batch_locked
        FROM cook_shadow_openings o
        JOIN cocoon_batches b ON b.id=o.batch_id
        ORDER BY o.id DESC
        """,
    )


def get_session(conn, session_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT s.*, b.batch_code, b.sort_grade, b.locked AS batch_locked
        FROM cook_sessions s
        JOIN cocoon_batches b ON b.id=s.batch_id
        WHERE s.id=?
        """,
        (session_id,),
    )


def _load_locked_batch(conn, batch_id: int) -> dict:
    batch = store.fetchone(conn, "SELECT * FROM cocoon_batches WHERE id=?", (batch_id,))
    if not batch:
        raise LookupError("茧批不存在")
    assert_batch_locked(batch)
    return batch


def open_session(
    conn,
    *,
    session_code: str,
    batch_id: int,
    bath_lane: str,
    target_cycles: int,
    note: str,
    actor: str,
) -> dict:
    """开办煮茧场次。

    返回收据：接通且回执温合格 → 直接写正式行（200 语义，shadow=False）；
    未接通 → 写影子开办匣（shadow=True, status='影子待接通'），正式区零增行。
    全程持「槽温开办锁」，并发双成必有一方 409。
    """
    mutex.acquire(conn, BATH_OPEN_LOCK, actor)
    held = True
    try:
        batch = _load_locked_batch(conn, batch_id)
        bath = bath_stub.read(conn)
        linked = bool(bath.get("linked"))
        receipt = bath_stub.live_receipt(conn)
        live = bath_stub.pull_live(conn)
        now = datetime.now(timezone.utc).isoformat()

        if not linked or receipt is None:
            # 乙路径：未接通（含只剩昨班旧温）一律进影子匣，不得拿旧温顶替。
            try:
                cur = conn.execute(
                    """INSERT INTO cook_shadow_openings(
                         session_code, batch_id, bath_lane, target_cycles, note, operator,
                         status, bath_linked_snapshot, stale_temp_c,
                         link_receipt_token, created_at)
                       VALUES (?,?,?,?,?,?, '影子待接通', 0, ?, '', ?)""",
                    (
                        session_code,
                        batch_id,
                        bath_lane,
                        target_cycles,
                        note,
                        actor,
                        bath.get("last_temp_c"),
                        now,
                    ),
                )
                shadow_id = cur.lastrowid
                store.write_journal(
                    conn,
                    actor,
                    "cook.open.shadow",
                    f"shadow:{shadow_id}",
                    {
                        "session_code": session_code,
                        "bath_lane": bath_lane,
                        "reason": "槽温未接通，旧温不得顶替，入影子开办匣",
                        "stale_temp_c": bath.get("last_temp_c"),
                    },
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            row = store.fetchone(
                conn, "SELECT * FROM cook_shadow_openings WHERE id=?", (shadow_id,)
            )
            row["shadow"] = True
            return row

        if live is None or live < MIN_TEMP_C:
            raise PolicyError("槽温读数无效或偏低，禁止开场")

        try:
            row = _insert_formal_session(
                conn,
                batch=batch,
                session_code=session_code,
                bath_lane=bath_lane,
                target_cycles=target_cycles,
                note=note,
                actor=actor,
                now=now,
                receipt=receipt,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        row["shadow"] = False
        return row
    finally:
        if held:
            _safe_release(conn, actor)


def _safe_release(conn, actor: str) -> None:
    """抢锁失败等场景下当前 actor 未必持锁，释放失败不得掩盖原始异常。"""
    try:
        mutex.release(conn, BATH_OPEN_LOCK, actor)
    except Exception:
        pass


def _insert_formal_session(
    conn,
    *,
    batch: dict,
    session_code: str,
    bath_lane: str,
    target_cycles: int,
    note: str,
    actor: str,
    now: str,
    receipt: dict,
) -> dict:
    """写正式场次 + 循环（不含提交），由调用方统一掌握事务边界。"""
    cur = conn.execute(
        """INSERT INTO cook_sessions(
             session_code, batch_id, bath_lane, status, closed,
             target_cycles, operator, note, created_at)
           VALUES (?, ?, ?, '煮茧中', 0, ?, ?, ?, ?)""",
        (session_code, batch["id"], bath_lane, target_cycles, actor, note, now),
    )
    sid = cur.lastrowid
    grade = batch.get("sort_grade") or "次中"
    for cycle_no in range(1, target_cycles + 1):
        conn.execute(
            """INSERT INTO cook_cycles(session_id, cycle_no, soak_minutes, steam_c, reel_rpm, recorded_at)
               VALUES (?,?,?,?,?,?)""",
            (
                sid,
                cycle_no,
                soak_minutes_for_grade(grade, cycle_no),
                steam_setpoint(grade, cycle_no),
                reel_rpm_for_lane(bath_lane),
                now,
            ),
        )
    store.write_journal(
        conn,
        actor,
        "cook.open",
        f"session:{sid}",
        {
            "session_code": session_code,
            "bath_lane": bath_lane,
            "link_receipt_token": receipt["token"],
            "live_temp_c": receipt["temp_c"],
        },
    )
    return get_session(conn, sid)


def promote_pending(conn, actor: str) -> dict:
    """服务端原子迁入：仅当槽温当前接通且持有效回执，才把影子匣升正。

    每个影子开办在同一事务内完成 正式行插入 + 循环落账 + 影子状态翻转，
    任一步失败整体回滚，正式区与影子匣都不留半截状态。
    """
    mutex.acquire(conn, BATH_OPEN_LOCK, actor)
    held = True
    try:
        receipt = bath_stub.live_receipt(conn)
        if receipt is None:
            raise PolicyError("煮茧槽温未接通，无接通回执，禁止升正正式场次")
        live = bath_stub.pull_live(conn)
        if live is None or live < MIN_TEMP_C:
            raise PolicyError("槽温回执读数无效或偏低，禁止升正")

        pending = store.fetchall(
            conn,
            "SELECT * FROM cook_shadow_openings WHERE status='影子待接通' ORDER BY id",
        )
        promoted: list[dict] = []
        for shadow in pending:
            batch = store.fetchone(
                conn, "SELECT * FROM cocoon_batches WHERE id=?", (shadow["batch_id"],)
            )
            if not batch or not batch.get("locked"):
                continue
            now = datetime.now(timezone.utc).isoformat()
            # 单条影子升正：正式行 + 循环 + 影子翻转同事务，失败整体回滚。
            store.begin_immediate(conn)
            try:
                formal = _insert_formal_session(
                    conn,
                    batch=batch,
                    session_code=shadow["session_code"],
                    bath_lane=shadow["bath_lane"],
                    target_cycles=shadow["target_cycles"],
                    note=shadow["note"],
                    actor=actor,
                    now=now,
                    receipt=receipt,
                )
                conn.execute(
                    """UPDATE cook_shadow_openings
                       SET status='已升正', promoted_session_id=?, promoted_at=?,
                           link_receipt_token=?, promoted_temp_c=?
                       WHERE id=?""",
                    (
                        formal["id"],
                        now,
                        receipt["token"],
                        live,
                        shadow["id"],
                    ),
                )
                store.write_journal(
                    conn,
                    actor,
                    "cook.promote",
                    f"shadow:{shadow['id']}",
                    {
                        "session_id": formal["id"],
                        "session_code": shadow["session_code"],
                        "link_receipt_token": receipt["token"],
                    },
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            promoted.append(formal)
        return {"promoted": promoted, "receipt": receipt}
    finally:
        if held:
            _safe_release(conn, actor)


def open_gate(conn) -> dict:
    """煮茧页闸口试金石：如实反映接通态，禁止把未通刷成可开假绿。"""
    bath = bath_stub.read(conn)
    linked = bool(bath.get("linked"))
    receipt = bath_stub.live_receipt(conn)
    live = bath_stub.pull_live(conn)
    temp_ok = live is not None and live >= MIN_TEMP_C
    can_open = linked and receipt is not None and temp_ok
    if not linked or receipt is None:
        reason = "BATH_NOT_LINKED"
        warning = "煮茧槽温未接通，不得借旧温开办；场次栏须见接通回执后方可开办"
    elif not temp_ok:
        reason = "BATH_TEMP_INVALID"
        warning = f"槽温回执读数无效或低于 {MIN_TEMP_C}℃，禁止开办"
    else:
        reason = "OK"
        warning = ""
    return {
        "can_open": can_open,
        "reason_code": reason,
        "warning": warning,
        "bath": {
            "linked": linked,
            "last_temp_c": bath.get("last_temp_c"),
            "updated_at": bath.get("updated_at"),
            "link_receipt_token": bath.get("link_receipt_token") or "",
            "link_receipt_at": bath.get("link_receipt_at") or "",
        },
    }


def close_session(conn, session_id: int, actor: str) -> dict:
    row = get_session(conn, session_id)
    if not row:
        raise LookupError("场次不存在")
    if row["closed"]:
        raise PolicyError("场次已收锅")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE cook_sessions SET closed=1, closed_at=?, status='已收锅' WHERE id=?",
        (now, session_id),
    )
    store.write_journal(conn, actor, "cook.close", f"session:{session_id}", {})
    conn.commit()
    return get_session(conn, session_id)


def session_cycles(conn, session_id: int) -> list[dict]:
    return store.fetchall(
        conn,
        "SELECT * FROM cook_cycles WHERE session_id=? ORDER BY cycle_no",
        (session_id,),
    )


def session_board(conn) -> dict:
    rows = list_sessions(conn)
    open_n = sum(1 for r in rows if not r["closed"])
    shadows = list_shadows(conn)
    pending_shadow = sum(1 for r in shadows if r["status"] == "影子待接通")
    return {
        "open": open_n,
        "closed": len(rows) - open_n,
        "shadow_pending": pending_shadow,
        "rows": rows[:40],
        "shadows": shadows[:40],
    }
