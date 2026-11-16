"""Быстрые правила диалога: приветствия, уточнения, «широкие» и составные вопросы."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

import yaml

from ..core.settings import ROOT
from .profile import SlotHit, normalize


def _rx(p: str) -> re.Pattern[str]:
    return re.compile(p, re.IGNORECASE | re.UNICODE)


_GREETING = _rx(r"^(привет\w*|здравствуй\w*|добр\w+ (день|вечер|утро)|доброго времени суток|хай|hello|hi|"
                r"салют|приветствую)[\s!.,)]*$")
_THANKS = _rx(r"^(спасибо|благодарю|спс|thx|thanks|понятно,? спасибо|ок,? спасибо)\b[\s\w!.,)]{0,25}$")
_QUESTION = _rx(r"\?|\b(как|что|где|когда|сколько|почему|зачем|какой|какая|какое|какие|каких|можно ли|"
                r"нужно ли|надо ли|чем|куда|кто|расскажи\w*|подскажи\w*|объясни\w*|помоги\w*|нужен|нужна|"
                r"нужно|хочу|ищу|дай\w*|покажи\w*|скока|скоко|скок|почём|почем|чё|шо|выведи\w*|перескажи\w*|"
                r"напиши\w*|посоветуй\w*|порекомендуй\w*|сравни\w*|составь\w*|перечисли\w*)\b")
_FOLLOWUP_START = _rx(r"^(а|и|но|а если|а как|а что|а для|а когда|а сколько|а где|ещё|еще|тогда|то есть)\b")
_FOLLOWUP_REF = _rx(r"\b(это|этого|этому|этим|этом|эти|этих|там|туда|тогда|такой|такие|такого|него|неё|нее|"
                    r"них|его|её|ее|их)\b")
_COMPLEX = _rx(r"\b(или|сравн\w*|выгоднее|лучше|хуже|отлича\w*|разниц\w*|плюсы и минусы|vs|либо)\b")
_QWORD = _rx(r"\b(как|что|где|когда|сколько|почему|зачем|какой|какая|какие|можно ли|нужно ли)\b")


def is_greeting(text: str) -> bool:
    return bool(_GREETING.match(text.strip()))


def is_thanks(text: str) -> bool:
    return bool(_THANKS.match(text.strip()))


def looks_like_question(text: str) -> bool:
    return bool(_QUESTION.search(text)) or len(text.split()) > 15


# Слова из предметной области: если ни одного нет, а в базе ничего не нашлось — вопрос не о бизнесе.
_BUSINESS = _rx(r"бизнес|предпринимат|компани|фирм|\bип\b|\bооо\b|самозанят|налог|взнос|бухгалт|отч[её]т|"
                r"декларац|касс|эквайринг|счет|сч[её]т|банк|кредит|займ|деньг|финанс|прибыл|выручк|доход|расход|"
                r"цен|клиент|покупател|продаж|продава|товар|услуг|магазин|маркетплейс|реклам|маркетинг|бренд|"
                r"сотрудник|работник|персонал|зарплат|найм|наём|уволь|отпуск|больничн|договор|документ|закон|"
                r"штраф|провер|лицензи|регистрац|зарегистр|франшиз|поставщик|опт|экспорт|импорт|вэд|таможн|"
                r"выставк|госзакуп|тендер|субсиди|грант|кафе|ресторан|салон|производств|логистик|доставк|склад|"
                r"аренд|помещени|сайт|соцсет|crm|1с|онлайн|интернет|стартап|инвест|кофейн|пекарн|аптек|офис|"
                r"визитк|логотип|бизнес-план|упаковк|ассортимент|прайс|скидк|акци\w* для|бренд|франчайз|"
                r"самозан|патент|усн|осно|аусн|ндс|ндфл|енп|енс|115-фз|эцп|электронн\w* подпис|маркировк|"
                r"честный знак|ozon|озон|wildberries|авито|яндекс|google|нейросет|\bии\b|ai\b|чат-бот|"
                r"заказчик|контрагент|подрядчик|юрлиц|юридическ|бухучет|учет|смет|инвентаризац|касс")


def is_business(text: str) -> bool:
    return bool(_BUSINESS.search(text.lower().replace("ё", "е")))


def is_followup(text: str) -> bool:
    words = text.split()
    return len(words) <= 6 and bool(_FOLLOWUP_START.search(text.strip()) or _FOLLOWUP_REF.search(text))


def is_complex(text: str) -> bool:
    """Сравнение, несколько вопросов или длинная формулировка с условиями — такой вопрос
    стоит разбить на части и искать по каждой."""
    if text.count("?") >= 2 or len(text.split()) > 22:
        return True
    if _COMPLEX.search(text):
        return True
    return " и " in text and len(_QWORD.findall(text)) >= 2


@dataclass(frozen=True)
class ClarifyRule:
    name: str
    slot: str
    question: str
    triggers: tuple[re.Pattern[str], ...]
    skip: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class BroadRule:
    pattern: re.Pattern[str]
    question: str
    options: tuple[tuple[str, str], ...]   # (подпись, уточнённый вопрос)


@lru_cache
def _config() -> tuple[tuple[ClarifyRule, ...], tuple[BroadRule, ...]]:
    data = yaml.safe_load((ROOT / "config" / "topic_slots.yaml").read_text(encoding="utf-8")) or {}
    rules = tuple(
        ClarifyRule(r["name"], r["slot"], r["question"], tuple(_rx(p) for p in r.get("triggers", [])),
                    tuple(_rx(p) for p in r.get("skip", [])))
        for r in data.get("rules", [])
    )
    broad = tuple(
        BroadRule(_rx(b["pattern"]), b["question"], tuple((o["label"], o["query"]) for o in b["options"]))
        for b in data.get("broad", [])
    )
    return rules, broad


def clarify_rule(question: str, profile: dict, mentioned: list[SlotHit]) -> ClarifyRule | None:
    """Правило уточнения, если ответ зависит от данных, которых нет ни в профиле, ни в вопросе."""
    low = normalize(question)
    known = set(profile) | {h.slot for h in mentioned}
    for rule in _config()[0]:
        if rule.slot in known:
            continue
        if any(p.search(low) for p in rule.triggers) and not any(p.search(low) for p in rule.skip):
            return rule
    return None


def broad_rule(question: str) -> BroadRule | None:
    low = normalize(question).strip()
    for rule in _config()[1]:
        if rule.pattern.search(low):
            return rule
    return None


_TAX_TOPIC = _rx(r"налог|взнос|отч[её]т|декларац|аванс|\bенп\b|\bенс\b|срок\w* уплат|бухгалтер")


def is_tax_topic(text: str) -> bool:
    return bool(_TAX_TOPIC.search(text))


_SPLIT = _rx(r"\s*(?:\?\s+|,?\s+и\s+(?=(?:как|какой|какая|какие|что|где|когда|сколько|чем|нужно|можно)\b))")


def split_question(text: str) -> list[str]:
    """Запасное разбиение составного вопроса без модели: «как открыть ИП и какой режим выбрать?»."""
    parts = [p.strip(" ?,.") for p in _SPLIT.split(text) if p and len(p.split()) >= 2]
    return parts[:3] if len(parts) > 1 else [text]


_PLAN = _rx(r"(составь|собери|сделай|построй|подбери|нужен|хочу|дай)\s+(мне\s+)?(учебн\w+\s+)?(план|маршрут)\w*|"
            r"\bплан обучения\b|\bучебн\w+ (план|маршрут)|\bмаршрут обучения\b")
_PLAN_TOPIC = _rx(r"\b(по|про|на тему)\s+(тем\w+\s+)?(.+)$")


def plan_topic_from(text: str) -> str | None:
    """Просьба составить учебный маршрут: тема ("" — тема не названа) или None, если это не просьба."""
    if not _PLAN.search(text):
        return None
    match = _PLAN_TOPIC.search(text)
    return match.group(3).strip(" ?.!«»\"") if match else ""
