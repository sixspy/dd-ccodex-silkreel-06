"""sr_f06 · 争用失败测：争用键「槽温开办锁」双成须红。

两个可写工号并发开办煮茧场次，同一把槽温开办锁只许一成：
落败方必须 409，正式区 cook_sessions 不得双增行。
"""
from __future__ import annotations

import threading

import pytest

from backend import identity, mutex, store
from tests.sr_f06_stub_bath import STALE_TEMP_C

LOCK_NAME = "槽温开办锁"


@pytest.fixture(autouse=True)
def _reset_contention_gate():
    """每个用例前清掉进程内争用闸残留，杜绝跨用例污染。"""
    mutex.reset_gate()
    yield
    mutex.reset_gate()


@pytest.fixture()
def second_writer(client):
    """第二个可写工号（工号口令库卷不动，仅测试库内追加演练账号）。"""
    import app as app_mod

    app_mod._CONN.execute(
        "INSERT OR IGNORE INTO staff_accounts(login_name, pass_hash, display, role_code) "
        "VALUES (?,?,?,?)",
        ("reeler2", identity.hash_pass("silk-demo"), "缫丝工二岗", "reeler"),
    )
    app_mod._CONN.commit()
    token = client.post(
        "/api/login", json={"login_name": "reeler2", "password": "silk-demo"}
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _link_bath(client, auth):
    r = client.patch(
        "/api/stubs/bath", headers=auth, json={"linked": True, "last_temp_c": 97.0}
    )
    assert r.status_code == 200


def test_concurrent_open_only_one_wins_the_bath_lock(client, auth, second_writer):
    """双请求并发：槽温开办锁不得双成。"""
    _link_bath(client, auth)
    results: list[tuple[str, int]] = []
    barrier = threading.Barrier(2)

    def worker(headers: dict, code: str):
        barrier.wait()
        r = client.post(
            "/api/cook-sessions",
            headers=headers,
            json={
                "session_code": code,
                "batch_id": 2,
                "bath_lane": "西槽",
                "target_cycles": 3,
                "note": "并发争用",
            },
        )
        results.append((code, r.status_code))

    t1 = threading.Thread(target=worker, args=(auth, "煮-并发-甲"))
    t2 = threading.Thread(target=worker, args=(second_writer, "煮-并发-乙"))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    statuses = sorted(status for _, status in results)
    assert len(results) == 2
    # 恰一成（200）一败（409）；双成即红。
    assert statuses == [200, 409], results

    import app as app_mod

    formal = store.fetchall(app_mod._CONN, "SELECT * FROM cook_sessions")
    assert len(formal) == 1
    winners = [c for c, s in results if s == 200]
    assert formal[0]["session_code"] == winners[0]

    # 争用痕迹可断言：同键一 won 一 lost。
    traces = store.fetchall(
        app_mod._CONN,
        "SELECT * FROM mutex_traces WHERE lock_name=? ORDER BY id",
        (LOCK_NAME,),
    )
    outcomes = sorted(t["outcome"] for t in traces)
    assert outcomes == ["lost", "won"]
    holders = store.fetchall(
        app_mod._CONN, "SELECT * FROM mutex_holders WHERE lock_name=?", (LOCK_NAME,)
    )
    # 收场后锁必须释放，不留僵锁。
    assert holders == []


def test_unlinked_concurrent_open_does_not_bypass_lock(client, auth, second_writer):
    """未接通走影子匣时同样受槽温开办锁约束，影子匣也不得双成。"""
    import app as app_mod

    app_mod._CONN.execute(
        "UPDATE stub_cook_bath SET linked=0, last_temp_c=?, updated_at=? WHERE id=1",
        (STALE_TEMP_C, "2026-12-03T22:00:00+00:00"),
    )
    app_mod._CONN.commit()
    results: list[tuple[str, int]] = []
    barrier = threading.Barrier(2)

    def worker(headers: dict, code: str):
        barrier.wait()
        r = client.post(
            "/api/cook-sessions",
            headers=headers,
            json={
                "session_code": code,
                "batch_id": 2,
                "bath_lane": "西槽",
                "target_cycles": 2,
                "note": "未接通并发",
            },
        )
        results.append((code, r.status_code))

    t1 = threading.Thread(target=worker, args=(auth, "煮-影竞-甲"))
    t2 = threading.Thread(target=worker, args=(second_writer, "煮-影竞-乙"))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    statuses = sorted(s for _, s in results)
    assert statuses == [202, 409], results
    shadows = store.fetchall(app_mod._CONN, "SELECT * FROM cook_shadow_openings")
    assert len(shadows) == 1
    assert store.fetchall(app_mod._CONN, "SELECT * FROM cook_sessions") == []
