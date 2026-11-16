"""Веб-API и веб-чат: тот же AssistantCore, поток событий, разбор ответа, персоны, рычаг баланса, напоминания."""
import json
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from shturman.core.settings import get_settings
from shturman.dialog.core import AssistantCore, UserRef
from shturman.llm.fake import FakeProvider
from shturman.llm.gate import LLMGate, ModelSet
from shturman.reminders import store
from shturman.reminders.scheduler import Scheduler
from shturman.store import repo
from shturman.web.api import Inbox, create_app


@pytest.fixture
def web(pool):
    settings = get_settings()
    core = AssistantCore(pool, settings, LLMGate(FakeProvider(), ModelSet("main", "fast")))
    inbox = Inbox()
    return TestClient(create_app(core, settings, inbox)), core, inbox


def events(response):
    out = []
    for block in response.text.split("\n\n"):
        if block.startswith("event: "):
            head, data = block.split("\n", 1)
            out.append((head[7:], json.loads(data[6:])))
    return out


def sid():
    return str(uuid.uuid4())


def test_page_health_and_headers(web):
    client, _, _ = web
    page = client.get("/")
    assert page.status_code == 200 and "Маршрут ответа" in page.text and "Аналитика" in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    health = client.get("/health").json()
    assert health["status"] == "ok" and health["materials"] > 1000


def test_chat_stream_with_trace(web):
    client, _, _ = web
    s = sid()
    resp = client.post("/api/chat", json={"sid": s, "text": "Как ИП на УСН платить авансовые платежи?"})
    assert resp.headers["content-type"].startswith("text/event-stream")
    evs = events(resp)
    kinds = [e for e, _ in evs]
    assert [k for k in kinds if k != "step"][0] == "status" and kinds[-1] == "done" and "answer" in kinds
    assert "step" in kinds
    answer = [d for e, d in evs if e == "answer"][-1]
    assert answer["kind"] in ("answer", "clarify", "partial")
    t = answer["trace"]
    assert t["trace_id"] and "retrieval" in t and "gate" in t
    if answer["kind"] == "answer":
        assert "recommendations" in t and "<b>Источники:</b>" in answer["html"]
        assert all(r["access"] == "open" for r in t["retrieval"])         # в модель шли только открытые тексты


def test_validation_and_rate_limit(web):
    client, _, _ = web
    assert client.post("/api/chat", json={"sid": "bad sid", "text": "привет"}).status_code == 400
    assert client.post("/api/chat", json={"sid": sid(), "text": ""}).status_code == 422
    assert client.post("/api/command", json={"sid": sid(), "command": "rm -rf"}).status_code == 400
    s = sid()
    codes = [client.post("/api/command", json={"sid": s, "command": "help"}).status_code for _ in range(25)]
    assert 429 in codes


def test_persona_balance_and_commands(web):
    client, _, _ = web
    s = sid()
    state = client.post("/api/persona", json={"sid": s, "id": "igor"}).json()
    assert state["persona"] == "igor" and any(p["value"] == "УСН «Доходы»" for p in state["profile"])
    assert client.post("/api/balance", json={"sid": s, "value": 0.0}).json() == {"balance": 0.0}
    assert client.get(f"/api/state?sid={s}").json()["balance"] == 0.0
    taxes = [d for e, d in events(client.post("/api/command", json={"sid": s, "command": "taxes"})) if e == "answer"][-1]
    assert "Налоговый календарь" in taxes["html"]
    assert any(b.get("action") == "taxes" for row in taxes["buttons"] for b in row)
    answer = [d for e, d in events(client.post("/api/chat", json={"sid": s, "text": "Есть ли курс по управлению командой?"}))
              if e == "answer"][-1]
    rec = answer["trace"].get("recommendations")
    if rec:
        assert rec["balance"] == 0.0


def test_actions_and_ics_download(web):
    client, _, _ = web
    s = sid()
    events(client.post("/api/chat", json={"sid": s, "text": "напомни завтра в 10 оплатить аренду"}))
    saved = [d for e, d in events(client.post("/api/action", json={"sid": s, "action": "rmok", "arg": ""})) if e == "answer"][-1]
    assert saved["replace"] and "Готово" in saved["html"]
    ics = [d for e, d in events(client.post("/api/action", json={"sid": s, "action": "rml", "arg": "ics"}))
           if e == "answer"][-1]
    assert ics["attachments"][0]["filename"].endswith(".ics") and ics["attachments"][0]["data"]


async def test_scheduler_delivers_to_web_inbox(web, pool):
    client, core, inbox = web
    s = sid()
    events(client.post("/api/chat", json={"sid": s, "text": "напомни завтра в 10 оплатить аренду"}))
    events(client.post("/api/action", json={"sid": s, "action": "rmok", "arg": ""}))
    with pool.connection() as conn:
        uid = repo.get_or_create_user(conn, "web", s)[0]
        rid = store.list_for_user(conn, uid)[0]["id"]
        conn.execute("UPDATE app.reminders SET next_run_at = now() - interval '1 minute' WHERE id = %s", (rid,))
    sch = Scheduler(pool, core.reminders, inbox.send, channels=("web",), user_ids=[uid])
    assert await sch.tick() == 1
    items = client.get(f"/api/inbox?sid={s}").json()["items"]
    assert len(items) == 1 and "Оплатить аренду" in items[0]["html"] and items[0]["kind"] == "reminder"
    assert client.get(f"/api/inbox?sid={s}").json()["items"] == []


async def test_llm_parses_unusual_reminder_phrase(pool):
    """Правила не поняли «в конце месяца» — время разбирает служебная модель (JSON)."""
    reply = '{"date": "2026-11-30", "time": "18:00", "repeat": "monthly", "title": "сдать отчёт"}'
    provider = FakeProvider(plan=lambda m: reply)
    core = AssistantCore(pool, get_settings(), LLMGate(provider, ModelSet("main", "fast")))
    ref = UserRef("test", f"web-llm-{uuid.uuid4().hex[:8]}")
    answers = [ev.answer async for ev in core.handle_message(ref, "напомни в конце месяца сдать отчёт")
               if ev.type == "answer"]
    if datetime.now(timezone.utc).date() > datetime(2026, 11, 30).date():
        pytest.skip("дата из ответа модели уже прошла")
    confirm = answers[-1]
    assert "Сдать отчёт" in confirm.text and "ежемесячно, 30-го числа" in confirm.text
    assert any(call[0].startswith("complete:fast") for call in provider.calls)


def test_golden_metrics_helpers():
    import yaml
    from shturman.core.settings import ROOT
    from shturman.golden import EXPECTED, gold_rank, summarize

    assert gold_rank(["Как открыть ИП", "Авансовые платежи на УСН"], ["авансовые"]) == 2
    assert gold_rank(["a", "b", "c", "d", "e", "Авансовые"], ["Авансовые"]) is None   # только топ-5
    data = yaml.safe_load((ROOT / "eval" / "golden.yaml").read_text(encoding="utf-8"))["questions"]
    assert len(data) >= 50 and len({q["id"] for q in data}) == len(data)
    assert all(q["expected"] in EXPECTED for q in data)
    rows = [{"group": "x", "kind": "answer", "behavior_ok": True, "gold_rank": 1, "citations": True, "materials": [1],
             "paid_offered": False, "leak_shingles": 0, "bad_links": [], "competitor_mentions": [], "seconds": 2.0,
             "first_text_seconds": 1.0},
            {"group": "x", "kind": "clarify", "behavior_ok": False, "gold_rank": None, "citations": False, "materials": [],
             "paid_offered": False, "leak_shingles": 0, "bad_links": [], "competitor_mentions": [], "seconds": 0.1,
             "first_text_seconds": None}]
    total = summarize(rows)["total"]
    assert total["behavior_accuracy"] == 0.5 and total["hit_rate@5"] == 0.5 and total["mrr@5"] == 0.5
    assert total["citation_rate"] == 1.0 and total["paid_leaks"] == 0


async def test_tracked_links_and_analytics(web, pool, monkeypatch):
    client, core, _ = web
    monkeypatch.setattr(core.s.env, "public_base_url", "http://stand.test")
    core.track_links = True
    s = sid()
    answer = [d for e, d in events(client.post("/api/chat", json={"sid": s, "text": "Как ИП на УСН платить авансовые платежи?"}))
              if e == "answer"][-1]
    assert "http://stand.test/r/" in answer["html"] and "kurs.alfabank.ru" not in answer["html"]
    token = answer["html"].split("http://stand.test/r/")[1].split('"')[0]
    resp = client.get(f"/r/{token}", follow_redirects=False)
    assert resp.status_code == 302 and resp.headers["location"].startswith("https://kurs.alfabank.ru/")
    assert client.get("/r/nope!!", follow_redirects=False).status_code == 404
    data = client.get("/api/analytics?days=1").json()
    assert data["clicks_total"] >= 1 and data["funnel"][0]["step"] == "Задали вопрос"
    assert {c["slot"] for c in data["ctr"]} == {"now", "next", "system"}
    assert data["gaps_hidden"] and all(g["query"] == "" for g in data["gaps"])  # открытый стенд: вопросов не видно
    monkeypatch.setattr(core.s.env, "analytics_token", "secret")
    assert client.get("/api/analytics").status_code == 403
    full = client.get("/api/analytics?token=secret")
    assert full.status_code == 200 and not full.json().get("gaps_hidden")
    assert 'searchParams' in client.get("/").text or 'URLSearchParams(location.search).get("token")' in client.get("/").text
    assert client.get("/static/brand/logo-mark.svg").status_code == 200
