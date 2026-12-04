"""煮茧槽温探针空桩。

水温簿（last_temp_c）与接通回执（link_receipt_token/link_receipt_at）分册：
- 未接通时即便残留昨班旧温，也只作水温簿留痕，不产生任何接通回执；
- 接通写入时才签发回执；断连即刻吊销回执。
槽温未接通不得以旧温顶替。
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

from backend import store


def ensure(conn) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO stub_cook_bath(id, linked, last_temp_c, updated_at) VALUES (1,0,NULL,NULL)"
    )
    conn.commit()


def read(conn) -> dict:
    ensure(conn)
    row = store.fetchone(conn, "SELECT * FROM stub_cook_bath WHERE id=1")
    if not row:
        return {"linked": 0, "last_temp_c": None}
    row = dict(row)
    row.setdefault("link_receipt_token", "")
    row.setdefault("link_receipt_at", "")
    return row


def is_linked(conn) -> bool:
    return bool(read(conn).get("linked"))


def patch(conn, *, linked: bool | None = None, last_temp_c: float | None = None) -> dict:
    ensure(conn)
    row = read(conn)
    now = datetime.now(timezone.utc).isoformat()
    linked_v = int(linked) if linked is not None else int(row.get("linked", 0))
    temp = last_temp_c if last_temp_c is not None else row.get("last_temp_c")
    if linked is not None:
        if linked:
            # 接通：签发新回执（每次接通独立一册）。
            receipt_token = secrets.token_hex(12)
            receipt_at = now
        else:
            # 断连：吊销回执，旧温可留簿但不再具备任何接通效力。
            receipt_token = ""
            receipt_at = ""
    else:
        receipt_token = row.get("link_receipt_token") or ""
        receipt_at = row.get("link_receipt_at") or ""
    conn.execute(
        """UPDATE stub_cook_bath
           SET linked=?, last_temp_c=?, updated_at=?, link_receipt_token=?, link_receipt_at=?
           WHERE id=1""",
        (linked_v, temp, now, receipt_token, receipt_at),
    )
    conn.commit()
    return read(conn)


def pull_live(conn) -> float | None:
    """只在接通且持有有效回执时给出实时温；未接通一律 None，绝不回退旧温。"""
    row = read(conn)
    if not row.get("linked"):
        return None
    if not row.get("link_receipt_token"):
        return None
    return row.get("last_temp_c")


def live_receipt(conn) -> dict | None:
    """当前有效接通回执；未接通或回执被吊销时为 None。"""
    row = read(conn)
    token = row.get("link_receipt_token")
    if not row.get("linked") or not token:
        return None
    return {
        "token": token,
        "receipt_at": row.get("link_receipt_at"),
        "temp_c": row.get("last_temp_c"),
    }
