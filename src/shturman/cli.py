"""Консольные команды для проверки поиска и ядра без Telegram.

  python -m shturman.cli search "авансовый платёж УСН"
  python -m shturman.cli ask "как платить налоги ИП на упрощёнке"
  python -m shturman.cli stats
"""
from __future__ import annotations

import argparse
import json

from .core.db import connect
from .core.settings import get_settings, setup_logging


def cmd_search(args: argparse.Namespace) -> None:
    from .retrieval.embedder import get_embedder
    from .retrieval.reranker import get_reranker
    from .retrieval.search import Searcher

    s = get_settings()
    with connect() as conn:
        searcher = Searcher(conn, s, get_embedder(s.env.embedding_model), get_reranker(s.env.reranker_model))
        hits = searcher.search(args.query, final_k=args.k, kinds=None if args.all else ["text"])
        for n, h in enumerate(hits, start=1):
            print(f"\n{n}. [{h.item_type}/{h.access}] {h.title}" + (f" › {h.section}" if h.section else ""))
            print(f"   {h.url}")
            print(f"   оценки: {h.scores}")
            print("   " + h.text[:300].replace("\n", " ") + ("…" if len(h.text) > 300 else ""))


def cmd_ask(args: argparse.Namespace) -> None:
    from .dialog.core import AssistantCore, render_plain

    with connect() as conn:
        answer = AssistantCore(conn, get_settings()).handle(args.query)
    print(render_plain(answer))
    if args.trace:
        print("\n--- трасса ---")
        print(json.dumps(answer.trace, ensure_ascii=False, indent=2, default=str))


def cmd_stats(_: argparse.Namespace) -> None:
    with connect() as conn:
        row = conn.execute("SELECT embedding_model, built_at, stats FROM kb.index_meta").fetchone()
    if not row:
        print("Индекс ещё не построен.")
        return
    print(f"Модель: {row['embedding_model']}; построен: {row['built_at']:%Y-%m-%d %H:%M}")
    print(json.dumps(row["stats"], ensure_ascii=False, indent=2))


def main() -> None:
    setup_logging()
    parser = argparse.ArgumentParser(prog="shturman.cli", description="Проверка поиска и ядра помощника")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("search", help="гибридный поиск: показать найденные фрагменты и оценки")
    p.add_argument("query")
    p.add_argument("-k", type=int, default=6)
    p.add_argument("--all", action="store_true", help="искать и по карточкам материалов")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("ask", help="ответ ядра помощника (режим без LLM)")
    p.add_argument("query")
    p.add_argument("--trace", action="store_true", help="показать трассу ответа")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("stats", help="отчёт о построенном индексе")
    p.set_defaults(func=cmd_stats)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
