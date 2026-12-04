"""sr_f06 · 夹具「槽温未通却开办场次」复现事故（落库边界·乙路径影子匣）。

事故指纹：己班煮茧槽温未接通却拿旧温开办。
口径（择乙，不并用甲）：未接通的开办先写影子开办匣 cook_shadow_openings，
正式区 cook_sessions 在服务端原子升正前保持原样、不增行。
"""
from __future__ import annotations

import pytest

from backend import store


# 事故夹具：槽温探针未接通（linked=0），却残留昨班旧温 96.5℃。
STALE_TEMP_C = 96.5


@pytest.fixture()
def unlinked_bath_with_stale_temp(client):
    """夹具「槽温未通却开办场次」：未接通 + 旧温在册。"""
    app_mod = _app_module(client)
    db_conn = app_mod._CONN
    db_conn.execute(
        "UPDATE stub_cook_bath SET linked=0, last_temp_c=?, updated_at=? WHERE id=1",
        (STALE_TEMP_C, "2026-12-03T22:00:00+00:00"),
    )
    db_conn.commit()
    # 茧批 2 在种子里已锁，满足除槽温外的全部开场前置。
    return {"client": client, "stale_temp_c": STALE_TEMP_C, "batch_id": 2}


def _app_module(client):
    import app as app_mod

    return app_mod


def _open_payload(code: str) -> dict:
    return {
        "session_code": code,
        "batch_id": 2,
        "bath_lane": "西槽",
        "target_cycles": 3,
        "note": "己班·槽温未通却开办场次",
    }


def test_unlinked_open_goes_shadow_and_never_adds_formal_row(client, auth, unlinked_bath_with_stale_temp):
    """失败测（落库红）：未接通仍增正式场次——红于影子匣与 202 尚不存在。"""
    before = client.get("/api/cook-sessions", headers=auth).json()
    r = client.post("/api/cook-sessions", headers=auth, json=_open_payload("煮-己-影子01"))
    # 乙路径：未接通不报错式开办，而是收入影子开办匣，HTTP 202。
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "影子待接通"
    assert body["shadow"] is True
    # 正式场次栏保持原样。
    after = client.get("/api/cook-sessions", headers=auth).json()
    assert len(after) == len(before)
    assert all(row["session_code"] != "煮-己-影子01" for row in after)
    # 影子匣可断言地留痕，并封存了当时的未接通证据（不得用旧温顶替）。
    app_mod = _app_module(client)
    shadows = store.fetchall(app_mod._CONN, "SELECT * FROM cook_shadow_openings")
    assert len(shadows) == 1
    row = shadows[0]
    assert row["session_code"] == "煮-己-影子01"
    assert row["status"] == "影子待接通"
    assert row["promoted_session_id"] is None
    assert row["bath_linked_snapshot"] == 0
    assert row["stale_temp_c"] == STALE_TEMP_C
    assert row["link_receipt_token"] in (None, "")


def test_shadow_promotes_atomically_only_after_link_receipt(client, auth, unlinked_bath_with_stale_temp):
    """接通回执齐全后服务端原子升正：升正前正式区零增行，升正后恰好一行且带回执。"""
    r = client.post("/api/cook-sessions", headers=auth, json=_open_payload("煮-己-影子02"))
    assert r.status_code == 202, r.text

    # 未接通时请求升正必须被拒，正式区仍不增行。
    blocked = client.post("/api/cook-sessions/promote-pending", headers=auth)
    assert blocked.status_code == 400
    assert "未接通" in blocked.json()["detail"]
    assert store.fetchall(_app_module(client)._CONN, "SELECT * FROM cook_sessions") == []

    # 接通并给出有效实时温（非旧温），产生接通回执。
    linked = client.patch(
        "/api/stubs/bath",
        headers=auth,
        json={"linked": True, "last_temp_c": 97.1},
    )
    assert linked.status_code == 200
    receipt = linked.json()
    assert receipt["linked"] == 1
    assert receipt["link_receipt_token"]
    assert receipt["link_receipt_at"]

    promoted = client.post("/api/cook-sessions/promote-pending", headers=auth)
    assert promoted.status_code == 200, promoted.text
    items = promoted.json()["promoted"]
    assert len(items) == 1
    formal = items[0]
    assert formal["session_code"] == "煮-己-影子02"

    app_mod = _app_module(client)
    formal_rows = store.fetchall(app_mod._CONN, "SELECT * FROM cook_sessions")
    assert len(formal_rows) == 1
    assert formal_rows[0]["session_code"] == "煮-己-影子02"
    shadow = store.fetchone(
        app_mod._CONN, "SELECT * FROM cook_shadow_openings WHERE session_code=?", ("煮-己-影子02",)
    )
    assert shadow["status"] == "已升正"
    assert shadow["promoted_session_id"] == formal_rows[0]["id"]
    # 升正必须绑定当下接通回执，而非昨班旧温。
    assert shadow["link_receipt_token"] == receipt["link_receipt_token"]
    assert shadow["promoted_temp_c"] == 97.1
    assert shadow["stale_temp_c"] == STALE_TEMP_C
    cycles = store.fetchall(
        app_mod._CONN,
        "SELECT * FROM cook_cycles WHERE session_id=?",
        (formal_rows[0]["id"],),
    )
    assert len(cycles) == 3
