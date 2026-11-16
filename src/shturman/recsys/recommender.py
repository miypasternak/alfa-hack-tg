"""Рекомендации в ответе: «лестница ценности» из трёх ступеней.

  Сейчас   — бесплатный инструмент для немедленного действия: шаблон, калькулятор;
  Дальше   — бесплатный курс или выпуск: системное углубление и регистрация на платформе;
  Системно — платный курс или подписка, только когда это разрешает рычаг баланса (commerce.py).

Кандидаты: карточки, найденные по вопросу; связи «что дальше» от материалов, на которые
сослался ответ (редакционные RecommendedItems, совместное прохождение курсов); курс, в который
входит найденный урок. Ранжирование — прозрачная формула из ТЗ, веса в config/settings.yaml.
Объяснение «почему вам» строится из признаков, а не придумывается моделью.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..dialog.answering import coverage_text, title_overlap
from ..dialog.blocks import Material
from ..dialog.profile import SEARCH_TERMS, label
from ..retrieval.search import Hit
from .catalog import Catalog, ItemMeta
from .commerce import CommerceDecision, decide

DEFAULT_WEIGHTS = {
    "relevance": 0.35, "stage_fit": 0.15, "format_fit": 0.15, "profile_fit": 0.10,
    "outcome": 0.10, "quality": 0.05, "popularity": 0.05, "novelty": 0.05,
}
_HOWTO = re.compile(r"\b(как (сделать|оформить|заполнить|составить|рассчитать|посчитать|подать|сдать|оплатить)|"
                    r"шаблон|бланк|образец|форм[ау]|договор|заявлени|рассчита|посчита|калькулятор)", re.I)
_LEARN = re.compile(r"\b(разобраться|научиться|изучить|с чего начать|подробн\w*|системн\w*|курс\w*|обучени\w*|"
                    r"основы|для начинающ\w*|новичк\w*)", re.I)
_TYPE_LABEL = {"document": "Шаблон", "calculator": "Калькулятор", "course": "Курс", "podcast": "Подкаст",
               "webinar": "Вебинар", "subscription": "Подписка", "article": "Статья"}
SLOT_TITLES = {"now": "Сейчас", "next": "Дальше", "system": "Системно"}
_COURSE_WORD = re.compile(r"\bкурс", re.I)


@dataclass
class Candidate:
    item: ItemMeta
    relevance: float
    origin: str                        # search | recommended | co_occurrence | course_of_lesson
    via: ItemMeta | None = None        # от какого материала пришла связь
    components: dict[str, float] = field(default_factory=dict)
    score: float = 0.0
    off_topic: bool = False            # тема материала не совпадает с темой ответа


@dataclass
class RecResult:
    materials: list[Material]
    trace: dict[str, Any]
    paid_shown: bool = False
    topic: str | None = None


class Recommender:
    def __init__(self, catalog: Catalog, weights: dict[str, float] | None = None, balance: float = 0.5):
        self.cat = catalog
        self.w = {**DEFAULT_WEIGHTS, **(weights or {})}
        self.balance = balance

    # ── кандидаты ─────────────────────────────────────────────────────────
    def candidates(self, question: str, cards: list[Hit], used: list[Hit]) -> dict[str, Candidate]:
        out: dict[str, Candidate] = {}

        def add(item: ItemMeta | None, relevance: float, origin: str, via: ItemMeta | None = None) -> None:
            if not item or not item.recommendable:
                return
            current = out.get(item.uid)
            if current is None or relevance > current.relevance:
                out[item.uid] = Candidate(item, relevance, origin, via)

        # 1. Карточки, найденные по вопросу: место в выдаче + совпадение слов + общее слово в названии.
        for rank, hit in enumerate(cards):
            item = self.cat.get(hit.item_uid)
            if item and item.item_type == "lesson":  # карточка урока ведёт к курсу
                item = self.cat.course_of(item)
            if not item:
                continue
            if _opposite(question, item.title):  # «открыть ИП» → не «Заявление о закрытии ИП»
                continue
            cov = coverage_text(question, f"{item.title} {item.card}")
            overlap = title_overlap(question, item.title)
            relevance = 0.35 / (1 + 0.5 * rank) + 0.4 * cov + 0.25 * min(overlap, 2) / 2
            # Одного общего корня мало («команда» ≠ «командировка»): нужно покрытие вопроса,
            # два общих слова в названии или высокое место в выдаче вместе с совпадением.
            if cov >= 0.5 or overlap >= 2 or (rank <= 2 and (cov >= 0.34 or overlap >= 1)):
                add(item, round(relevance, 3), "search")

        # 2. Связи от материалов, на которые опирается ответ.
        for hit in used:
            src = self.cat.get(hit.item_uid)
            if not src:
                continue
            if src.item_type == "lesson":  # урок бесплатного курса → сам курс
                add(self.cat.course_of(src), 0.6, "course_of_lesson", src)
            for link in self.cat.links.get(src.uid, []):
                target = self.cat.get(link.to_uid)
                if not target or link.kind == "next":
                    continue
                strength = min(link.weight, 1.0) if link.kind == "recommended" else min(link.weight / 5, 1.0)
                add(target, round(0.3 + 0.25 * strength, 3), link.kind, src)
        return out

    def _topics_of(self, uids: list[str]) -> set[str]:
        out: set[str] = set()
        for uid in uids:
            item = self.cat.get(uid)
            if item and item.item_type == "lesson":
                item = self.cat.course_of(item) or item
            if item:
                out |= {t for t in (canonical_topic(x) for x in item.topics) if t}
        return out

    # ── признаки ──────────────────────────────────────────────────────────
    def score(self, c: Candidate, question: str, profile: dict, state: dict) -> None:
        item = c.item
        stage = profile.get("business_stage", {}).get("value")
        novice = stage in ("idea", "startup")
        # этап: новичкам — курсы и статьи «без опыта», опытным — инструменты и материалы «с опытом»
        if stage is None:
            stage_fit = 0.5
        elif item.audience:
            stage_fit = 1.0 if (item.audience == "novice") == novice else 0.2
        elif novice:
            stage_fit = {"course": 0.8, "article": 0.8, "podcast": 0.6, "calculator": 0.5, "document": 0.5}.get(
                item.item_type, 0.5)
        else:
            stage_fit = {"document": 0.9, "calculator": 0.9, "course": 0.6, "podcast": 0.5}.get(item.item_type, 0.5)
        # формат: «как сделать» → инструмент, «разобраться» → курс
        if _HOWTO.search(question):
            format_fit = 1.0 if item.item_type in ("document", "calculator") else 0.3
        elif _LEARN.search(question):
            format_fit = 1.0 if item.item_type in ("course", "podcast", "subscription") else 0.4
        else:
            format_fit = 0.5
        # профиль: сфера и налоговый режим
        profile_fit = 0.5
        industry = profile.get("industry", {}).get("value")
        if industry and item.industries:
            profile_fit = 1.0 if industry in item.industries else 0.3
        regime = profile.get("tax_regime", {}).get("value")
        text = f"{item.title} {item.description}".lower()
        if regime and regime in SEARCH_TERMS:
            mine = SEARCH_TERMS[regime].split()[0].lower()
            others = {SEARCH_TERMS[r].split()[0].lower() for r in ("npd", "usn", "psn", "ausn", "osno")} - {mine}
            if mine in text:
                profile_fit = max(profile_fit, 1.0)
            elif any(o in text for o in others):
                profile_fit = min(profile_fit, 0.1)
        # результативность курса: доля завершивших и доля перешедших к следующему курсу
        outcome = 0.5
        if item.item_type == "course" and (item.completion_rate is not None or item.transition_rate is not None):
            outcome = min(1.0, 0.5 * (item.completion_rate or 0) * 3 + 0.5 * (item.transition_rate or 0) * 3)
        quality = 0.5 if item.rating_bayes is None else max(0.0, min(1.0, (item.rating_bayes - 3.5) / 1.5))
        shown = (state.get("shown") or {}).get(item.uid)
        novelty = 0.0 if shown is not None else 1.0
        c.components = {
            "relevance": round(c.relevance, 3), "stage_fit": round(stage_fit, 3), "format_fit": format_fit,
            "profile_fit": round(profile_fit, 3), "outcome": round(outcome, 3), "quality": round(quality, 3),
            "popularity": round(self.cat.popularity_score(item), 3), "novelty": novelty,
        }
        c.score = sum(self.w[k] * v for k, v in c.components.items())
        answers = int(state.get("answers", 0))
        if shown is not None and answers - int(shown) <= 3:
            c.score -= 0.3  # недавно уже показывали

    # ── объяснение ────────────────────────────────────────────────────────
    def explain(self, c: Candidate, profile: dict) -> str:
        item = c.item
        parts: list[str] = []
        if item.item_type == "document":
            parts.append("готовый шаблон — скачайте и заполните")
        elif item.item_type == "calculator":
            parts.append("посчитаете за минуту")
        elif item.item_type == "course":
            n = item.extra.get("lessons_count")
            free = "бесплатный курс" if item.access == "open" else "курс"
            parts.append(f"{free}{f', {n} уроков' if n else ''}")
        elif item.item_type == "podcast":
            parts.append("выпуск подкаста — можно слушать в дороге")
        if c.components.get("profile_fit", 0) >= 1.0:
            regime = profile.get("tax_regime", {}).get("value")
            industry = profile.get("industry", {}).get("value")
            if regime and SEARCH_TERMS.get(regime, "").split()[0].lower() in f"{item.title} {item.description}".lower():
                parts.append(f"про ваш режим — {label('tax_regime', regime)}")
            elif industry:
                parts.append("для вашей сферы")
        elif c.components.get("stage_fit", 0) >= 1.0 and item.audience == "novice":
            parts.append("для тех, кто начинает")
        if c.origin == "co_occurrence" and c.via:
            parts.append(f"его выбирают после «{_short(c.via.title)}»")
        elif c.origin == "course_of_lesson" and c.via:
            parts.append(f"в нём урок «{_short(c.via.title)}»")
        return "; ".join(parts[:2])

    # ── главный метод ─────────────────────────────────────────────────────
    def recommend(self, question: str, cards: list[Hit], used: list[Hit], profile: dict, state: dict,
                  topic: str | None, extra: list[Material] | None = None,
                  exclude: set[str] | None = None) -> RecResult:
        exclude = set(exclude or set()) | {h.item_uid for h in used}
        industry = str((profile.get("industry") or {}).get("value") or "")
        cands = {u: c for u, c in self.candidates(question, cards, used).items()
                 if u not in exclude and not _other_niche(c.item.title, f"{question} {industry}")}
        context = self._topics_of([h.item_uid for h in used]) | ({canonical_topic(topic)} if topic else set())
        context.discard(None)
        for c in cands.values():
            # Материал из другой темы, чем ответ («воинский учёт» к вопросу об управленческом учёте), — вниз:
            # совпадение слова не делает его полезным. Без тем у материала или ответа не штрафуем.
            item_topics = self._topics_of([c.item.uid])
            if context and item_topics and not (context & item_topics) and c.item.item_type != "subscription":
                c.relevance = round(c.relevance * 0.5, 3)
                c.off_topic = True
            self.score(c, question, profile, state)
        ranked = sorted(cands.values(), key=lambda c: c.score, reverse=True)
        free = [c for c in ranked if not c.item.is_paid_product and c.relevance >= 0.35]

        slots: dict[str, Candidate] = {}
        tool = next((c for c in free if c.item.item_type in ("document", "calculator")), None)
        if tool:
            slots["now"] = tool
        deeper = next((c for c in free if c.item.item_type in ("course", "podcast", "webinar")
                       and c.item.access == "open"), None)
        if deeper:
            slots["next"] = deeper

        balance = float(state.get("commerce_balance", self.balance))  # веб-панель может менять рычаг для сессии
        decision = decide(question, profile, state, topic, balance)
        product, product_note = None, ""
        if decision.allowed:
            product, product_note = self._choose_product(ranked, state, decision)
        if product:
            slots["system"] = product

        materials: list[Material] = list(extra or [])
        for slot in ("now", "next", "system"):
            c = slots.get(slot)
            if not c or any(m.item_uid == c.item.uid for m in materials):
                continue
            reason = product_note if slot == "system" and product_note else self.explain(c, profile)
            materials.append(Material(
                c.item.uid, c.item.item_type, c.item.title, c.item.url, c.item.access,
                reason=_TYPE_LABEL.get(c.item.item_type, ""), slot=slot, why=reason,
                price=self._price(c.item),
            ))
        trace = {
            "topic": topic, "balance": balance,
            "commerce": {"allowed": decision.allowed, "readiness": round(decision.readiness, 2),
                         "threshold": decision.threshold, "reason": decision.reason, "explicit": decision.explicit},
            "candidates": [{"uid": c.item.uid, "title": c.item.title, "type": c.item.item_type,
                            "access": c.item.access, "origin": c.origin, "score": round(c.score, 3), "off_topic": c.off_topic,
                            "components": c.components} for c in ranked[:8]],
            "slots": {s: c.item.uid for s, c in slots.items()},
        }
        return RecResult(materials[:3], trace, paid_shown="system" in slots, topic=topic)

    def _choose_product(self, ranked: list[Candidate], state: dict,
                        decision: CommerceDecision) -> tuple[Candidate | None, str]:
        """Узкая потребность → конкретный курс (или курс из подписки); широкая → подписка целиком."""
        paid = [c for c in ranked if c.item.is_paid_product and c.item.item_type != "subscription"
                and c.relevance >= 0.45]
        if decision.explicit and _COURSE_WORD.search(decision.question or ""):
            paid.sort(key=lambda c: c.item.item_type != "course")  # просили курс — сначала курсы
        if paid:
            best = paid[0]
            if best.item.access == "subscription":
                price = self.cat.subscription_price()
                note = "входит в подписку «Курс+»" + (f", от {price} ₽ в месяц" if price else "")
            else:
                outcomes = best.item.extra.get("outcomes") or []
                note = (f"{outcomes[0]}" if outcomes else self.explain(best, {})) or "углублённый курс"
            return best, note
        topics_seen = len(state.get("topics") or {})
        sub = self.cat.subscription()
        if sub and (topics_seen >= 3 or decision.explicit):
            included = self.cat.included_in_subscription()
            n_courses = sum(1 for i in included if i.item_type == "course")
            n_pods = sum(1 for i in included if i.item_type == "podcast")
            price = sub.cost
            note = f"{n_courses} курса и {n_pods} подкастов по разным темам" + (f", от {price} ₽ в месяц" if price else "")
            return Candidate(sub, 0.5, "breadth", components={"breadth": topics_seen}), note
        return None, ""

    @staticmethod
    def _price(item: ItemMeta) -> str:
        if item.access == "paid" and item.cost:
            return f"{item.cost:,} ₽".replace(",", " ")
        if item.access == "subscription":
            return "по подписке"
        return ""


# Справочник тем платформы содержит дубли («Продажи» трижды), латиницу внутри слов («Маркeтплейсы»)
# и пересекающиеся рубрики. Для подсчёта интереса сводим их к понятным группам.
_HOMOGLYPHS = str.maketrans("eopcaxyEOPCAXYKMHBT", "еорсахуЕОРСАХУКМНВТ")
_CANON = {
    "налоги": "Налоги", "налоги и законы": "Налоги", "финансы и учет": "Финансы", "финансы и учёт": "Финансы",
    "финансы": "Финансы", "законы": "Законы", "законы и государство": "Законы", "изменения в законах": "Законы",
    "безопасность": "Законы", "продажи": "Продажи", "продажи и переговоры": "Продажи", "работа с клиентами": "Продажи",
    "клиентский сервис": "Продажи", "маркетинг": "Маркетинг", "маркетинг и продажи": "Маркетинг",
    "маркетплейсы": "Маркетплейсы", "ретейл": "Торговля", "логистика": "Торговля",
    "первые шаги": "Старт бизнеса", "старт бизнеса": "Старт бизнеса", "идеи для бизнеса": "Старт бизнеса",
    "регистрация бизнеса": "Регистрация и формы бизнеса", "формы бизнеса": "Регистрация и формы бизнеса",
    "ип": "Регистрация и формы бизнеса", "ооо": "Регистрация и формы бизнеса",
    "самозанятость": "Регистрация и формы бизнеса",
    "управление командой": "Команда", "лидерство": "Команда", "управа": "Команда",
    "технологии": "Технологии", "ии и автоматизация": "Технологии", "it": "Технологии",
    "работа с документами": "Документы", "эквайринг и касса": "Финансы", "банковские продукты": "Финансы",
    "horeca": "Общепит", "услуги": "Услуги", "франчайзинг": "Франчайзинг", "бизнес за рубежом": "ВЭД",
}


_OPEN = re.compile(r"откр|регистр|зарегистр|начать|запуст|созда|при[её]м|нанять|наня|приня", re.IGNORECASE)
_CLOSE = re.compile(r"закр|ликвид|прекращ|снят\w* с уч[её]та|увол|расторж|банкрот", re.IGNORECASE)


# Материалы под узкую нишу: предлагаем, только если ниша есть в вопросе или профиле.
# «Маникюрная студия» не подходит к вопросу о студии дизайна интерьеров, хотя оба про «студию».
_NICHES = [
    (re.compile(r"маникюр", re.I), re.compile(r"маникюр|ногт|салон красоты|бьюти|beauty", re.I)),
    (re.compile(r"flowwow|букет", re.I), re.compile(r"flowwow|букет|цвет", re.I)),
    (re.compile(r"авито", re.I), re.compile(r"авито|объявлен", re.I)),
    (re.compile(r"кита", re.I), re.compile(r"кита|импорт|вэд|внешнеэконом", re.I)),
    (re.compile(r"госзакуп", re.I), re.compile(r"госзакуп|закупк|тендер|44-фз|223-фз", re.I)),
    (re.compile(r"маркетплейс|wildberries|ozon|озон|селлер", re.I),
     re.compile(r"маркетплейс|wildberries|\bwb\b|ozon|озон|селлер|ecom", re.I)),
    # «патент» в вопросах о налогах — это ПСН, а не изобретение
    (re.compile(r"изобрет", re.I), re.compile(r"изобрет|полезн\w* модел|интеллектуальн|роспатент", re.I)),
    (re.compile(r"\bLBO\b", re.I), re.compile(r"\blbo\b|выкуп|слияни|поглощ", re.I)),
]


def other_niche(title: str, context: str) -> bool:
    return any(t.search(title) and not q.search(context) for t, q in _NICHES)


_other_niche = other_niche


def _opposite(question: str, title: str) -> bool:
    """Вопрос об открытии, а материал о закрытии (и наоборот)."""
    q_open, q_close = bool(_OPEN.search(question)), bool(_CLOSE.search(question))
    t_open, t_close = bool(_OPEN.search(title)), bool(_CLOSE.search(title))
    # «Уведомление об открытии или закрытии счёта» к «как открыть ИП» тоже не подходит: в названии есть закрытие
    return (q_open and not q_close and t_close) or (q_close and not q_open and t_open and not t_close)


def canonical_topic(topic: str) -> str | None:
    raw = topic.strip().lower()
    key = topic.translate(_HOMOGLYPHS).strip().lower()
    if raw in ("cxc", "не про бизнес") or key in ("схс", "не про бизнес"):
        return None
    return _CANON.get(key, topic.translate(_HOMOGLYPHS).strip())


def primary_topic(hits: list[Hit], catalog: Catalog) -> str | None:
    """Главная тема вопроса — самая частая тема среди лучших найденных материалов."""
    counts: dict[str, float] = {}
    for rank, h in enumerate(hits[:4]):
        item = catalog.get(h.item_uid)
        if not item:
            continue
        for t in item.topics[:2]:
            canon = canonical_topic(t)
            if canon:
                counts[canon] = counts.get(canon, 0) + 1 / (1 + rank)
    return max(counts, key=counts.get) if counts else None


def _short(title: str, limit: int = 40) -> str:
    return title if len(title) <= limit else title[: limit - 1].rsplit(" ", 1)[0] + "…"
