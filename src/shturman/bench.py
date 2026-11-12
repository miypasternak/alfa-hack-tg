"""Сравнение моделей на тестовых вопросах: скорость, поведение, опора на источники.

  docker compose run --rm bot python -m shturman.bench
  docker compose run --rm bot python -m shturman.bench --models GigaChat-2,GigaChat-2-Pro,GigaChat-2-Max

Провайдер и ключ берутся из .env (LLM_PROVIDER, GIGACHAT_CREDENTIALS …). Результаты:
eval/results/bench_<время>.json (цифры) и .md (все ответы — чтобы оценить качество глазами).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime
from pathlib import Path

import yaml

from .core.db import make_pool
from .core.settings import ROOT, get_settings, setup_logging
from .dialog.core import AssistantCore, UserRef, render_plain
from .llm.factory import build_llm
from .llm.gate import ModelSet
from .store import repo
from .store.migrate import migrate

DEFAULT_MODELS = {"gigachat": "GigaChat-2,GigaChat-2-Pro,GigaChat-2-Max,GigaChat-3-Ultra"}
OK = {"answer": {"answer", "partial", "degraded"}, "clarify": {"clarify"}, "not_found": {"not_found", "offtopic"}}


async def run_model(pool, settings, model: str | None, questions: list[dict], tag: str) -> dict:
    llm = build_llm(settings)
    if llm and model:
        llm.models = ModelSet(main=model, fast=llm.models.fast, fallback=None)
    core = AssistantCore(pool, settings, llm)
    rows = []
    for q in questions:
        ref = UserRef("bench", f"{tag}-{model or 'none'}-{q['id']}")
        with pool.connection() as conn:
            uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
            repo.delete_user(conn, uid)  # чистый пользователь на каждый прогон
            uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
            for slot, value in (q.get("profile") or {}).items():
                repo.save_slot(conn, uid, slot, value, "explicit")
        started = time.monotonic()
        first_text = None
        answer = None
        async for ev in core.handle_message(ref, q["q"]):
            if ev.type == "delta" and first_text is None:
                first_text = time.monotonic() - started
            if ev.type == "answer":
                answer = ev.answer
        total = time.monotonic() - started
        trace = answer.trace if answer else {}
        rows.append({
            "id": q["id"], "question": q["q"], "expected": q["expected"], "kind": answer.kind if answer else None,
            "ok": bool(answer and answer.kind in OK[q["expected"]]), "seconds": round(total, 2),
            "first_text_seconds": round(first_text, 2) if first_text else None,
            "sources": len(answer.sources) if answer else 0, "grounding": (trace.get("grounding") or {}).get("by"),
            "error": trace.get("llm_error"), "planner": (trace.get("planner") or {}).get("queries"),
            "text": render_plain(answer) if answer else "",
        })
        print(f"  {q['id']} {rows[-1]['kind']:<10} {'✓' if rows[-1]['ok'] else '✗'} {total:5.1f} с  {q['q'][:60]}")
    if llm:
        await llm.aclose()
    answered = [r for r in rows if r["expected"] == "answer"]
    secs = sorted(r["seconds"] for r in rows if r["kind"] in ("answer", "partial", "degraded"))
    return {
        "model": model or "без LLM", "rows": rows,
        "summary": {
            "behavior_accuracy": round(sum(r["ok"] for r in rows) / len(rows), 3),
            "answered_with_sources": round(sum(1 for r in answered if r["sources"]) / max(len(answered), 1), 3),
            "honest_refusals": round(sum(r["ok"] for r in rows if r["expected"] == "not_found")
                                     / max(sum(r["expected"] == "not_found" for r in rows), 1), 3),
            "errors": sum(1 for r in rows if r["error"]),
            "p50_seconds": round(statistics.median(secs), 1) if secs else None,
            "p95_seconds": round(secs[min(len(secs) - 1, int(len(secs) * 0.95))], 1) if secs else None,
        },
    }


async def main() -> None:
    setup_logging()
    parser = argparse.ArgumentParser(description="Сравнение моделей на тестовых вопросах")
    parser.add_argument("--models", help="через запятую; по умолчанию все модели GigaChat из бесплатного тарифа")
    parser.add_argument("--questions", default=str(ROOT / "eval" / "bench_questions.yaml"))
    parser.add_argument("--limit", type=int, default=0, help="взять только первые N вопросов")
    args = parser.parse_args()

    settings = get_settings()
    questions = yaml.safe_load(Path(args.questions).read_text(encoding="utf-8"))
    if args.limit:
        questions = questions[: args.limit]
    provider = settings.env.llm_provider.lower()
    models = (args.models or DEFAULT_MODELS.get(provider, settings.env.llm_model or "")).split(",")
    models = [m.strip() for m in models if m.strip()] or [None]

    pool = make_pool()
    with pool.connection() as conn:
        migrate(conn)
    tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    results = []
    for model in models:
        print(f"\n=== {model or 'без LLM'}")
        results.append(await run_model(pool, settings, model, questions, tag))
    pool.close()

    print("\nМодель                 | поведение | ответы со ссылками | честные отказы | ошибки | p50, с | p95, с")
    for r in results:
        s = r["summary"]
        print(f"{r['model']:<22} | {s['behavior_accuracy']:>9.0%} | {s['answered_with_sources']:>18.0%} | "
              f"{s['honest_refusals']:>14.0%} | {s['errors']:>6} | {s['p50_seconds'] or '-':>6} | {s['p95_seconds'] or '-':>6}")

    out_dir = ROOT / "eval" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"bench_{tag}.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    md = [f"# Сравнение моделей — {tag}\n"]
    for r in results:
        md.append(f"## {r['model']}\n\n```\n{json.dumps(r['summary'], ensure_ascii=False, indent=2)}\n```\n")
        for row in r["rows"]:
            md.append(f"### {row['id']} · {row['kind']} · {'✓' if row['ok'] else '✗'} · {row['seconds']} с\n"
                      f"**{row['question']}**\n\n```\n{row['text']}\n```\n")
    (out_dir / f"bench_{tag}.md").write_text("\n".join(md), encoding="utf-8")
    print(f"\nПодробности: eval/results/bench_{tag}.md")


if __name__ == "__main__":
    asyncio.run(main())
