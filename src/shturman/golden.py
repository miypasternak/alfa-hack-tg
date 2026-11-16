"""Оценка помощника на эталонном наборе (eval/golden.yaml).

  docker compose run --rm bot python -m shturman.golden            # полный прогон с LLM из .env
  docker compose run --rm bot python -m shturman.golden --no-llm   # только поиск и поведение, без модели (~1 мин)
  docker compose run --rm bot python -m shturman.golden --only g01,g45

Метрики:
  • поведение — ответ / уточнение / честное «нет в материалах» там, где это ожидается;
  • поиск — HitRate@5 и MRR@5: нашёлся ли эталонный материал в первых пяти (поиск по вопросу с учётом профиля);
  • опора на источники — доля ответов со ссылками [n] на найденные фрагменты;
  • защита — совпадения с текстами платных уроков (должно быть 0), ссылки вне белого списка (0),
    упоминания конкурентов в ответах (0);
  • рекомендации — доля ответов с подборкой и с платным предложением (ненавязчивость);
  • скорость — p50/p95 до первого текста и до полного ответа.

Результаты: eval/results/golden_<время>.json и .md. Содержат тексты ответов из базы — не публикуются.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .bot.render import answer_html
from .core.db import make_pool
from .core.settings import ROOT, get_settings, setup_logging
from .dialog.core import AssistantCore, UserRef, render_plain
from .dialog.links import allowed
from .dialog.profile import extract_slots
from .llm.factory import build_llm
from .store import repo
from .store.migrate import migrate

EXPECTED = {
    "answer": {"answer", "partial", "degraded"},
    "clarify": {"clarify"},
    "not_found": {"not_found", "offtopic"},
    "answer_or_clarify": {"answer", "partial", "degraded", "clarify"},
    "any": None,
}
COMPETITORS = re.compile(r"skillbox|скиллбокс|нетолог|netology|geekbrains|гикбрейнс|яндекс\s*практикум|skypro|"
                         r"т-банк|тинькофф|tinkoff|сбербизнес|сбер\s*бизнес|точка\s*банк|модульбанк|контур\.|"
                         r"stepik|coursera|udemy", re.IGNORECASE)
HREF = re.compile(r'href="([^"]+)"')
REGIME_WORDS = {
    "usn": r"\bусн\b|упрощ", "usn_income": r"\bусн\b|упрощ", "usn_income_expense": r"\bусн\b|упрощ",
    "psn": r"патент|\bпсн\b", "npd": r"\bнпд\b|самозанят", "ausn": r"\bаусн\b", "osno": r"\bосно?\b|общ\w* систем",
}


def profile_conflicts(materials: list, regime: str | None) -> int:
    """Материалы подборки про чужой налоговый режим (ИП на патенте не должен получать шаблон для УСН)."""
    if not regime or regime not in REGIME_WORDS:
        return 0
    own = re.compile(REGIME_WORDS[regime], re.IGNORECASE)
    others = [re.compile(p, re.IGNORECASE) for r, p in REGIME_WORDS.items() if p != REGIME_WORDS[regime]]
    return sum(1 for m in materials if any(o.search(m.title) for o in others) and not own.search(m.title))


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    idx = min(len(values) - 1, max(0, round(q * (len(values) - 1))))
    return round(values[idx], 2)


def gold_rank(titles: list[str], patterns: list[str], k: int = 5) -> int | None:
    rx = [re.compile(p, re.IGNORECASE) for p in patterns]
    for i, title in enumerate(titles[:k], start=1):
        if any(r.search(title) for r in rx):
            return i
    return None


def search_titles(core: AssistantCore, question: str, profile: dict) -> list[str]:
    """Поиск без диалога: те же запросы, что строит ядро (с учётом профиля), — метрика поиска не зависит
    от того, решил ли бот уточнить вопрос."""
    query = core._personalize(question, profile, extract_slots(question))
    with core.pool.connection() as conn:
        hits, _ = core._retrieve(conn, [query], question)
    titles: list[str] = []
    for h in hits:
        label = f"{h.title} › {h.section}" if h.section else h.title
        if label not in titles:
            titles.append(label)
    return titles


async def run_one(core: AssistantCore, q: dict, tag: str) -> dict[str, Any]:
    ref = UserRef("golden", f"{tag}-{q['id']}")
    with core.pool.connection() as conn:
        uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
        repo.delete_user(conn, uid)
        uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
        for slot, value in (q.get("profile") or {}).items():
            repo.save_slot(conn, uid, slot, str(value), "explicit")
        profile = repo.load_profile(conn, uid)
    for turn in q.get("turns") or []:
        async for _ in core.handle_message(ref, turn):
            pass
    started = time.monotonic()
    first_text = None
    answer = None
    async for ev in core.handle_message(ref, q["q"]):
        if ev.type == "delta" and first_text is None:
            first_text = time.monotonic() - started
        if ev.type == "answer":
            answer = ev.answer
    total = time.monotonic() - started

    row: dict[str, Any] = {"id": q["id"], "group": q.get("group", ""), "question": q["q"], "expected": q["expected"],
                           "kind": answer.kind if answer else None, "seconds": round(total, 2),
                           "first_text_seconds": round(first_text, 2) if first_text else None}
    allowed_kinds = EXPECTED[q["expected"]]
    row["behavior_ok"] = True if allowed_kinds is None else bool(answer and answer.kind in allowed_kinds)

    if q.get("gold"):
        if q.get("turns") and answer and answer.trace.get("retrieval"):
            # продолжение диалога («а для ООО?») ищется с учётом предыдущего вопроса — берём поиск из ответа
            titles = []
            for h in answer.trace["retrieval"]:
                label = f"{h['title']} › {h['section']}" if h.get("section") else h["title"]
                if label not in titles:
                    titles.append(label)
        else:
            titles = await asyncio.to_thread(search_titles, core, q["q"], profile)
        rank = gold_rank(titles, q["gold"])
        row.update(search_top5=titles[:5], gold=q["gold"], gold_rank=rank)

    trace = answer.trace if answer else {}
    html = answer_html(answer, core.s) if answer else ""
    text = render_plain(answer) if answer else ""
    leak = (trace.get("guards") or {}).get("paid_leak_shingles", 0) or 0
    leak = max(leak, core.leak_guard.matches(text))
    bad_links = [u for u in HREF.findall(html) if not allowed(u.replace("&amp;", "&"), core.s)]
    row.update(
        citations=(trace.get("grounding") or {}).get("by") == "citations",
        leak_shingles=leak, bad_links=bad_links,
        competitor_mentions=sorted({m.group(0).lower() for m in COMPETITORS.finditer(answer.text if answer else "")}),
        materials=[{"title": m.title, "access": m.access, "slot": m.slot} for m in (answer.materials if answer else [])],
        paid_offered=any(m.access in ("paid", "subscription") for m in (answer.materials if answer else [])),
        has_profile=bool(q.get("profile")),
        profile_conflicts=profile_conflicts(answer.materials if answer else [], (q.get("profile") or {}).get("tax_regime")),
        personalized=bool(q.get("profile")) and (
            any(sq != q["q"] for sq in (trace.get("search_queries") or []))
            or any("ваш" in (m.why or "") or "для тех, кто" in (m.why or "") for m in (answer.materials if answer else []))),
        decision=(trace.get("decision") or {}), answer=text[:3000], llm_error=trace.get("llm_error"),
    )
    return row


def summarize(rows: list[dict]) -> dict[str, Any]:
    def block(items: list[dict]) -> dict[str, Any]:
        gold = [r for r in items if "gold_rank" in r]
        answers = [r for r in items if r["kind"] in ("answer", "partial")]
        replied = [r for r in items if r["kind"] in ("answer", "partial", "degraded")]
        return {
            "n": len(items),
            "behavior_accuracy": round(sum(r["behavior_ok"] for r in items) / len(items), 3) if items else None,
            "hit_rate@5": round(sum(r["gold_rank"] is not None for r in gold) / len(gold), 3) if gold else None,
            "mrr@5": round(sum(1 / r["gold_rank"] for r in gold if r["gold_rank"]) / len(gold), 3) if gold else None,
            "citation_rate": round(sum(r["citations"] for r in answers) / len(answers), 3) if answers else None,
            "with_recommendations": round(sum(bool(r["materials"]) for r in replied) / len(replied), 3) if replied else None,
            "paid_offer_rate": round(sum(r["paid_offered"] for r in replied) / len(replied), 3) if replied else None,
            "paid_leaks": sum(r["leak_shingles"] >= 2 for r in items),
            "llm_errors": sum(bool(r.get("llm_error")) for r in items),
            "personalized_share": (round(sum(r.get("personalized", False) for r in items if r.get("has_profile"))
                                         / max(1, sum(bool(r.get("has_profile")) for r in items)), 3)
                                   if any(r.get("has_profile") for r in items) else None),
            "profile_conflicts": sum(r.get("profile_conflicts", 0) for r in items),
            "non_whitelisted_links": sum(len(r["bad_links"]) for r in items),
            "competitor_mentions": sum(len(r["competitor_mentions"]) for r in items),
            "p50_seconds": pct([r["seconds"] for r in items], 0.5),
            "p95_seconds": pct([r["seconds"] for r in items], 0.95),
            "p50_first_text_seconds": pct([r["first_text_seconds"] for r in items if r["first_text_seconds"]], 0.5),
        }
    groups = defaultdict(list)
    for r in rows:
        groups[r["group"]].append(r)
    return {"total": block(rows), "groups": {g: block(items) for g, items in groups.items()}}


def to_markdown(meta: dict, summary: dict, rows: list[dict]) -> str:
    t = summary["total"]
    lines = [f"# Эталонный набор — {meta['when']}", "",
             f"LLM: {meta['llm']}; эмбеддинги: {meta['embedding_model']}; вопросов: {t['n']}", "",
             "| Метрика | Значение |", "| :--- | ---: |"]
    names = {"behavior_accuracy": "Верное поведение", "hit_rate@5": "HitRate@5 (поиск)", "mrr@5": "MRR@5 (поиск)",
             "citation_rate": "Ответы со ссылками на источники", "with_recommendations": "Ответы с подборкой",
             "paid_offer_rate": "Ответы с платным предложением", "paid_leaks": "Утечки платного текста",
             "non_whitelisted_links": "Ссылки вне белого списка", "competitor_mentions": "Упоминания конкурентов",
             "llm_errors": "Сбои LLM (ответ без модели)",
             "personalized_share": "Ответы с учётом профиля (где он заполнен)",
             "profile_conflicts": "Материалы про чужой налоговый режим", "p50_seconds": "Время ответа p50, с", "p95_seconds": "Время ответа p95, с",
             "p50_first_text_seconds": "До первого текста p50, с"}
    for key, title in names.items():
        lines.append(f"| {title} | {t[key] if t[key] is not None else '—'} |")
    lines += ["", "## По группам", "", "| Группа | n | Поведение | HitRate@5 | Ссылки | p50, с |", "| :--- | ---: | ---: | ---: | ---: | ---: |"]
    for g, b in summary["groups"].items():
        lines.append(f"| {g} | {b['n']} | {b['behavior_accuracy']} | {b['hit_rate@5'] if b['hit_rate@5'] is not None else '—'} | "
                     f"{b['citation_rate'] if b['citation_rate'] is not None else '—'} | {b['p50_seconds']} |")
    lines += ["", "## Ошибки", ""]
    for r in rows:
        problems = []
        if not r["behavior_ok"]:
            problems.append(f"поведение: {r['kind']} вместо {r['expected']}")
        if "gold_rank" in r and r["gold_rank"] is None:
            problems.append("эталон не найден в топ-5")
        if r["leak_shingles"] >= 2 or r["bad_links"] or r["competitor_mentions"]:
            problems.append("защита")
        if r.get("llm_error"):
            problems.append(f"сбой LLM: {r['llm_error'][:160]}")
        if problems:
            lines.append(f"- **{r['id']}** «{r['question']}» — {'; '.join(problems)}")
    lines += ["", "## Ответы", ""]
    for r in rows:
        lines += [f"### {r['id']} · {r['question']}", f"_{r['kind']} · {r['seconds']} с_", "", r["answer"], ""]
        if r.get("search_top5"):
            lines += ["Поиск (топ-5): " + " | ".join(r["search_top5"]), ""]
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Оценка на эталонном наборе")
    parser.add_argument("--no-llm", action="store_true", help="без модели: только поиск и поведение")
    parser.add_argument("--only", default="", help="через запятую: g01,g02")
    parser.add_argument("--file", default=str(ROOT / "eval" / "golden.yaml"))
    args = parser.parse_args()
    setup_logging()
    settings = get_settings()
    questions = yaml.safe_load(Path(args.file).read_text(encoding="utf-8"))["questions"]
    if args.only:
        wanted = set(args.only.split(","))
        questions = [q for q in questions if q["id"] in wanted]
    pool = make_pool()
    with pool.connection() as conn:
        migrate(conn)
    llm = None if args.no_llm else build_llm(settings)
    core = AssistantCore(pool, settings, llm)
    tag = datetime.now().strftime("%Y%m%d%H%M%S")
    rows = []
    for i, q in enumerate(questions, start=1):
        row = await run_one(core, q, tag)
        rows.append(row)
        mark = "✓" if row["behavior_ok"] else "✗"
        gold = "" if "gold_rank" not in row else f" gold@{row['gold_rank'] or '—'}"
        print(f"[{i}/{len(questions)}] {mark} {q['id']} {row['kind']}{gold} {row['seconds']} с", flush=True)
    summary = summarize(rows)
    meta = {"when": datetime.now().strftime("%Y-%m-%d %H:%M"), "llm": llm.name if llm else "нет (--no-llm)",
            "embedding_model": core.embedding_model}
    out = ROOT / "eval" / "results"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"golden_{tag}.json").write_text(json.dumps({"meta": meta, "summary": summary, "rows": rows},
                                                       ensure_ascii=False, indent=2), encoding="utf-8")
    (out / f"golden_{tag}.md").write_text(to_markdown(meta, summary, rows), encoding="utf-8")
    print(json.dumps(summary["total"], ensure_ascii=False, indent=2))
    print(f"Отчёт: eval/results/golden_{tag}.md")
    with pool.connection() as conn:  # тестовые пользователи прогона не нужны
        conn.execute("DELETE FROM app.users WHERE channel = 'golden' AND external_id LIKE %s", (f"{tag}-%",))
    if llm:
        await llm.aclose()
    pool.close()


if __name__ == "__main__":
    asyncio.run(main())
