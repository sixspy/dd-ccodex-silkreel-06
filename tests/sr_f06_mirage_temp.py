"""sr_f06 · 失败测乙：煮茧页把未通刷成可开假绿。

槽温未接通时，煮茧页不得呈现「可开办」的假绿：
1) 服务端闸口 /api/cook/open-gate 必须如实回 linked=False、can_open=False、
   警示语含「未接通」「旧温」，且旧温读数与接通回执分册（回执为空）；
2) 煮茧页 cook.html 必须带槽边警示位与禁用态开场按钮，不得只在静态页放绿灯。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COOK_HTML = ROOT / "frontend" / "cook.html"
APP_JS = ROOT / "frontend" / "assets" / "app.js"
STUBS_HTML = ROOT / "frontend" / "stubs.html"


def _force_unlinked(client):
    import app as app_mod

    app_mod._CONN.execute(
        "UPDATE stub_cook_bath SET linked=0, last_temp_c=96.5, updated_at=? WHERE id=1",
        ("2026-12-03T22:00:00+00:00",),
    )
    app_mod._CONN.commit()


def test_open_gate_reports_blocked_when_bath_unlinked(client, auth):
    """闸口试金石：未接通时 can_open 必须为 False，且回执分册不拿旧温充数。"""
    _force_unlinked(client)
    r = client.get("/api/cook/open-gate", headers=auth)
    assert r.status_code == 200, r.text
    gate = r.json()
    assert gate["bath"]["linked"] is False
    assert gate["bath"]["last_temp_c"] == 96.5
    assert gate["can_open"] is False
    # 旧温可读，但只是水温簿留痕，不得充当接通回执。
    assert not gate["bath"].get("link_receipt_token")
    assert "未接通" in gate["warning"]
    assert "旧温" in gate["warning"]
    assert gate["reason_code"] == "BATH_NOT_LINKED"


def test_open_gate_green_only_with_live_receipt(client, auth):
    """接通且实时温合格才许亮绿：回执必须存在。"""
    linked = client.patch(
        "/api/stubs/bath", headers=auth, json={"linked": True, "last_temp_c": 97.1}
    )
    assert linked.status_code == 200
    r = client.get("/api/cook/open-gate", headers=auth)
    gate = r.json()
    assert gate["bath"]["linked"] is True
    assert gate["can_open"] is True
    assert gate["bath"]["link_receipt_token"]
    assert gate["reason_code"] == "OK"


def test_cook_page_has_edge_warning_and_disabled_submit(client):
    """煮茧页静态结构：槽边警示位 + 禁用态按钮，禁止把未通刷成可开假绿。"""
    html = COOK_HTML.read_text(encoding="utf-8")
    assert 'id="bath-gate-warning"' in html
    assert 'id="cook-submit"' in html
    # 按钮默认禁用，由闸口核验通过后才解禁。
    assert "disabled" in html.split('id="cook-submit"', 1)[1].split(">", 1)[0]


def test_cook_page_js_drives_gate_instead_of_blind_submit():
    """前端脚本必须消费闸口：未通禁提交并刷警示，接通才解禁。"""
    js = APP_JS.read_text(encoding="utf-8")
    assert "/api/cook/open-gate" in js
    assert "bath-gate-warning" in js
    assert "cook-submit" in js
    # 不得在未接通时仍以旧温放行。
    assert "can_open" in js


def test_stubs_page_keeps_temperature_ledger_and_receipt_separate(client, auth):
    """外设空桩页（主闸页）：水温簿与接通回执分册呈现，未接通旧温明确标作废温。"""
    _force_unlinked(client)
    gate = client.get("/api/cook/open-gate", headers=auth).json()
    assert gate["bath"]["last_temp_c"] == 96.5
    assert not gate["bath"].get("link_receipt_token")
    html = STUBS_HTML.read_text(encoding="utf-8")
    assert 'id="bath-stub"' in html
