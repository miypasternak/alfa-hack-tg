"""Офлайн-оценка рекомендаций на истории платформы.

  python -m shturman.recs_eval

Протокол (leave-last-out): у каждого пользователя с двумя и более курсами прячем последний по времени
курс и предсказываем его по предыдущим. Все статистики (популярность, совместное прохождение,
результативность) считаются только по «обучающей» части — без подглядывания в ответ. Оцениваются
только случаи, где спрятанный курс можно рекомендовать (не закрытый).

Сравниваются: популярные курсы, совпадение по теме, действующие рекомендации платформы
(RecommendedItems) и наш гибрид. Метрики: HitRate@5, Precision@3, NDCG@5, MRR, покрытие каталога.
Холодный старт: (а) пользователь без истории — угадываем первый курс; (б) история из одного курса.
Плюс таблица демо-персон: один вопрос — разные подборки.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import Counter, defaultdict
from datetime import datetime

import numpy as np
import yaml

from .core.db import connect, make_pool
from .core.settings import ROOT, get_settings, setup_logging

K_HIT, K_PREC, K_NDCG = 5, 3, 5


# ── данные ─────────────────────────────────────────────────────────────────
def load_history(conn) -> tuple[dict[str, list[str]], dict[str, dict], list[str]]:
    courses = {r["source_id"]: dict(r) for r in conn.execute(
        """SELECT source_id::text AS source_id, uid, title, access, recommendable, topics
           FROM kb.items WHERE item_type = 'course'""")}
    rows = conn.execute(
        """SELECT "UserId"::text AS u, "CourseId"::text AS c, min(coalesce("StudyingStartDate", "Created")) AS t,
                  min("Id"::text) AS id
           FROM "CourseUserBindings" WHERE NOT "IsDeleted" GROUP BY 1, 2 ORDER BY 1, 3, 4""").fetchall()
    history: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        if r["c"] in courses:
            history[r["u"]].append(courses[r["c"]]["uid"])
    by_uid = {c["uid"]: c for c in courses.values()}
    candidates = [c["uid"] for c in courses.values() if c["recommendable"]]
    return history, by_uid, candidates


def load_card_vectors(conn, uids: list[str]) -> dict[str, np.ndarray]:
    out = {}
    for r in conn.execute("SELECT item_uid, embedding::text AS e FROM kb.chunks WHERE kind = 'card' AND item_uid = ANY(%s)",
                          (uids,)):
        v = np.array(json.loads(r["e"]), dtype=np.float32)
        out[r["item_uid"]] = v / (np.linalg.norm(v) or 1)
    return out


def load_platform_links(conn) -> dict[str, list[str]]:
    links: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute("""SELECT l.from_uid, l.to_uid FROM kb.item_links l
                             JOIN kb.items t ON t.uid = l.to_uid AND t.item_type = 'course'
                             WHERE l.kind = 'recommended' ORDER BY l.weight DESC"""):
        links[r["from_uid"]].append(r["to_uid"])
    return links


# ── модели ─────────────────────────────────────────────────────────────────
class Train:
    """Статистики только по обучающей части истории."""

    def __init__(self, histories: list[list[str]]):
        self.pop = Counter(c for h in histories for c in set(h))
        self.n_users = max(len(histories), 1)
        self.co: dict[str, Counter] = defaultdict(Counter)
        self.after: Counter = Counter()
        for h in histories:
            uniq = list(dict.fromkeys(h))
            for i, a in enumerate(uniq):
                if i < len(uniq) - 1:
                    self.after[a] += 1
                for b in uniq:
                    if a != b:
                        self.co[a][b] += 1
        self.max_pop = max(self.pop.values(), default=1)

    def lift(self, a: str, b: str) -> float:
        both = self.co[a][b]
        if both < 2 or not self.pop[a] or not self.pop[b]:
            return 0.0
        return (both / self.pop[a]) / (self.pop[b] / self.n_users)

    def transition(self, c: str) -> float:
        return self.after[c] / self.pop[c] if self.pop[c] >= 10 else 0.0


def rank_popular(train: Train, cands: list[str], hist: list[str], **_) -> list[str]:
    return sorted((c for c in cands if c not in hist), key=lambda c: -train.pop[c])


def rank_topic(train: Train, cands: list[str], hist: list[str], meta: dict, **_) -> list[str]:
    hist_topics = [set(meta[h]["topics"] or []) for h in hist]

    def score(c: str) -> float:
        t = set(meta[c]["topics"] or [])
        jac = max((len(t & ht) / len(t | ht) for ht in hist_topics if t | ht), default=0.0)
        return jac + 0.01 * train.pop[c] / train.max_pop
    return sorted((c for c in cands if c not in hist), key=lambda c: -score(c))


def rank_platform(train: Train, cands: list[str], hist: list[str], links: dict, **_) -> list[str]:
    linked: list[str] = []
    for h in reversed(hist):
        for c in links.get(h, []):
            if c in cands and c not in hist and c not in linked:
                linked.append(c)
    rest = [c for c in rank_popular(train, cands, hist) if c not in linked]
    return linked + rest  # где связей нет — добираем популярными (иначе метрика заведомо нулевая)


def hybrid_features(train: Train, cands: list[str], hist: list[str], meta: dict, vectors: dict) -> dict[str, dict]:
    """Признаки гибрида для каждого курса-кандидата."""
    hist_topics = [set(meta[h]["topics"] or []) for h in hist]
    hv = [vectors[h] for h in hist if h in vectors]
    out = {}
    for c in cands:
        if c in hist:
            continue
        t = set(meta[c]["topics"] or [])
        out[c] = {
            # «после курса A берут курс B»: условная вероятность, а не lift — lift завышает редкие курсы
            "cooc": max((train.co[h][c] / train.pop[h] for h in hist if train.pop[h]), default=0.0),
            "topic": max((len(t & ht) / len(t | ht) for ht in hist_topics if t | ht), default=0.0),
            "content": max((float(vectors[c] @ v) for v in hv), default=0.0) if c in vectors else 0.0,
            "pop": math.log1p(train.pop[c]) / math.log1p(train.max_pop),
            "outcome": min(1.0, 3 * train.transition(c)),
        }
    return out


HYBRID_WEIGHTS = {"cooc": 0.4, "topic": 0.3, "content": 0.1, "pop": 0.15, "outcome": 0.05}


def rank_hybrid(train: Train, cands: list[str], hist: list[str], meta: dict, vectors: dict,
                weights: dict | None = None, **_) -> list[str]:
    """Наш гибрид: совместное прохождение + темы + близость описаний + популярность + результативность."""
    w = weights or HYBRID_WEIGHTS
    feats = hybrid_features(train, cands, hist, meta, vectors)
    return sorted(feats, key=lambda c: -sum(w[k] * v for k, v in feats[c].items()))


def tune_hybrid(history, meta, cands, vectors) -> tuple[dict, float]:
    """Подбор весов на валидации: прячем ПРЕДпоследний курс (последний не участвует вовсе)."""
    cand_set = set(cands)
    users = [list(dict.fromkeys(h)) for h in history.values() if len(dict.fromkeys(h)) >= 3]
    train = Train([h[:-2] for h in users] + [list(dict.fromkeys(h))[:-1] for h in history.values()
                                             if len(dict.fromkeys(h)) == 2]
                  + [h for h in history.values() if len(dict.fromkeys(h)) == 1])
    cases = [(h[:-2], h[-2]) for h in users if h[-2] in cand_set]
    grid = [0.0, 0.1, 0.2, 0.4]
    best, best_score = dict(HYBRID_WEIGHTS), -1.0
    feats = [(hybrid_features(train, cands, hist, meta, vectors), target) for hist, target in cases]
    for wc in grid:
        for wt in grid:
            for wv in grid:
                for wp in grid:
                    for wo in (0.0, 0.1):
                        w = {"cooc": wc, "topic": wt, "content": wv, "pop": wp, "outcome": wo}
                        if not any(w.values()):
                            continue
                        ranked = [(sorted(f, key=lambda c: -sum(w[k] * v for k, v in f[c].items())), target)
                                  for f, target in feats]
                        score = metrics(ranked, len(cands))[f"NDCG@{K_NDCG}"]
                        if score > best_score:
                            best, best_score = w, score
    return best, best_score


METHODS = {"Популярные": rank_popular, "По теме": rank_topic, "Рекомендации платформы": rank_platform,
           "Наш гибрид": rank_hybrid}


# ── метрики ────────────────────────────────────────────────────────────────
def metrics(ranked_lists: list[tuple[list[str], str]], n_cands: int) -> dict[str, float]:
    hit = prec = ndcg = mrr = 0.0
    shown: set[str] = set()
    for ranked, target in ranked_lists:
        shown.update(ranked[:K_HIT])
        if target in ranked:
            pos = ranked.index(target)
            mrr += 1 / (pos + 1)
            hit += pos < K_HIT
            prec += (pos < K_PREC) / K_PREC
            ndcg += 1 / math.log2(pos + 2) if pos < K_NDCG else 0
    n = max(len(ranked_lists), 1)
    return {"cases": len(ranked_lists), f"HitRate@{K_HIT}": round(hit / n, 3), f"Precision@{K_PREC}": round(prec / n, 3),
            f"NDCG@{K_NDCG}": round(ndcg / n, 3), "MRR": round(mrr / n, 3),
            f"Coverage@{K_HIT}": round(len(shown) / max(n_cands, 1), 3)}


def evaluate(history, meta, cands, vectors, links) -> dict:
    cand_set = set(cands)
    multi = {u: h for u, h in history.items() if len(dict.fromkeys(h)) >= 2}
    train_hist = [list(dict.fromkeys(h))[:-1] for h in multi.values()] + \
                 [h for u, h in history.items() if u not in multi]
    train = Train(train_hist)
    cases = []
    for h in multi.values():
        uniq = list(dict.fromkeys(h))
        if uniq[-1] in cand_set:
            cases.append((uniq[:-1], uniq[-1]))
    weights, val_ndcg = tune_hybrid(history, meta, cands, vectors)
    results = {}
    for name, fn in METHODS.items():
        ranked = [(fn(train, cands, hist, meta=meta, links=links, vectors=vectors, weights=weights), target)
                  for hist, target in cases]
        results[name] = {
            "all": metrics(ranked, len(cands)),
            "history=1": metrics([r for r, (h, _) in zip(ranked, cases) if len(h) == 1], len(cands)),
            "history≥2": metrics([r for r, (h, _) in zip(ranked, cases) if len(h) >= 2], len(cands)),
        }
    return {"leave_last_out": results, "hybrid_weights": weights, "validation_ndcg": round(val_ndcg, 3),
            "excluded_closed_targets": sum(
        1 for h in multi.values() if list(dict.fromkeys(h))[-1] not in cand_set)}


def evaluate_cold_start(history, cands) -> dict:
    """Пользователь без истории: угадываем его первый курс. Обучаемся на первой половине пользователей."""
    users = sorted(history)
    half = len(users) // 2
    train_users, test_users = users[:half], users[half:]
    cand_set = set(cands)
    overall = Counter(c for u in train_users for c in set(history[u]))
    first = Counter(history[u][0] for u in train_users)
    lists = {"Популярные в целом": [c for c, _ in overall.most_common() if c in cand_set],
             "Стартовая подборка (первые курсы новичков)": [c for c, _ in first.most_common() if c in cand_set]}
    out = {}
    for name, ranked in lists.items():
        cases = [(ranked, history[u][0]) for u in test_users if history[u][0] in cand_set]
        out[name] = metrics(cases, len(cands))
    return out


# ── персоны ────────────────────────────────────────────────────────────────
async def personas_table() -> list[dict]:
    from .dialog.core import AssistantCore, UserRef
    from .store import repo
    from .store.migrate import migrate

    data = yaml.safe_load((ROOT / "eval" / "profiles.yaml").read_text(encoding="utf-8"))
    pool = make_pool()
    with pool.connection() as conn:
        migrate(conn)
    core = AssistantCore(pool, get_settings(), None)
    tag = datetime.now().strftime("%H%M%S")
    rows = []
    for persona in data["personas"]:
        for q in data["questions"]:
            ref = UserRef("persona", f"{persona['id']}-{tag}-{q[:20]}")
            with pool.connection() as conn:
                uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
                for slot, value in (persona.get("profile") or {}).items():
                    repo.save_slot(conn, uid, slot, str(value), "explicit")
            answer = None
            async for ev in core.handle_message(ref, q):
                if ev.answer:
                    answer = ev.answer
            recs = [f"{m.reason}: {m.title}" + (f" ({m.why})" if m.why else "") for m in answer.materials]
            rows.append({"persona": persona["name"], "question": q, "kind": answer.kind,
                         "clarify": answer.text if answer.kind == "clarify" else "",
                         "recommendations": recs})
    pool.close()
    return rows


# ── вывод ──────────────────────────────────────────────────────────────────
def render(report: dict) -> str:
    md = [f"# Офлайн-оценка рекомендаций — {report['created']}\n",
          "Протокол: leave-last-out по `CourseUserBindings` — у пользователей с 2+ курсами прячем последний "
          "и предсказываем его по предыдущим; статистики считаются только по обучающей части. "
          f"Случаев: {report['eval']['leave_last_out']['Наш гибрид']['all']['cases']} "
          f"(ещё {report['eval']['excluded_closed_targets']} исключены: спрятанный курс закрыт для рекомендаций).\n",
          f"Веса гибрида подобраны на валидации (спрятан предпоследний курс, последний не используется): "
          f"`{report['eval']['hybrid_weights']}`, NDCG@{K_NDCG} на валидации — {report['eval']['validation_ndcg']}.\n"]
    keys = [f"HitRate@{K_HIT}", f"Precision@{K_PREC}", f"NDCG@{K_NDCG}", "MRR", f"Coverage@{K_HIT}"]
    for segment in ("all", "history=1", "history≥2"):
        title = {"all": "Все случаи", "history=1": "История из одного курса (почти холодный старт)",
                 "history≥2": "История из двух и более курсов"}[segment]
        md.append(f"\n## {title}\n\n| Метод | " + " | ".join(keys) + " |\n|:---|" + "---:|" * len(keys))
        for name, res in report["eval"]["leave_last_out"].items():
            m = res[segment]
            md.append(f"| {name} | " + " | ".join(f"{m[k]:.3f}" for k in keys) + " |")
    md.append("\n## Холодный старт: пользователь без истории\n\n| Подборка | " + " | ".join(keys) +
              " |\n|:---|" + "---:|" * len(keys))
    for name, m in report["cold_start"].items():
        md.append(f"| {name} | " + " | ".join(f"{m[k]:.3f}" for k in keys) + " |")
    if report.get("personas"):
        md.append("\n## Персонализация: один вопрос — разные подборки\n")
        for q in dict.fromkeys(r["question"] for r in report["personas"]):
            md.append(f"\n### «{q}»\n\n| Персона | Что предложено |\n|:---|:---|")
            for r in report["personas"]:
                if r["question"] == q:
                    what = f"уточнение: {r['clarify']}" if r["clarify"] else ("<br>".join(r["recommendations"]) or "—")
                    md.append(f"| {r['persona']} | {what} |")
    return "\n".join(md) + "\n"


def main() -> None:
    setup_logging()
    parser = argparse.ArgumentParser(description="Офлайн-оценка рекомендаций")
    parser.add_argument("--no-personas", action="store_true", help="без таблицы персон")
    args = parser.parse_args()
    with connect() as conn:
        history, meta, cands = load_history(conn)
        vectors = load_card_vectors(conn, list(meta))
        links = load_platform_links(conn)
    report = {"created": datetime.now().strftime("%Y-%m-%d %H:%M"),
              "eval": evaluate(history, meta, cands, vectors, links),
              "cold_start": evaluate_cold_start(history, cands)}
    if not args.no_personas:
        report["personas"] = asyncio.run(personas_table())
    md = render(report)
    out = ROOT / "eval" / "results"
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (out / f"recs_{stamp}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / f"recs_{stamp}.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"Сохранено: eval/results/recs_{stamp}.md")


if __name__ == "__main__":
    main()
