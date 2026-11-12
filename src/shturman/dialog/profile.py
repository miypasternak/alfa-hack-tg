"""Профиль предпринимателя: слоты, подписи и извлечение из текста правилами.

Правила, а не модель: мгновенно, предсказуемо и без лишнего обращения к LLM (у бесплатного
GigaChat один поток). Значение сохраняется, только если пользователь говорит о себе
(«я ИП», «у меня кофейня»); упоминание в вопросе («как ИП платить налоги?») учитывается
лишь для текущего ответа.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

SLOT_LABELS = {
    "business_stage": "Этап бизнеса",
    "legal_form": "Форма бизнеса",
    "tax_regime": "Налоговый режим",
    "has_employees": "Сотрудники",
    "industry": "Сфера",
}

VALUE_LABELS: dict[str, dict[str, str]] = {
    "business_stage": {
        "idea": "Только планирую", "startup": "Недавно открыл бизнес",
        "operating": "Бизнес работает", "scaling": "Хочу расти",
    },
    "legal_form": {"none": "Ещё не оформлен", "npd": "Самозанятость", "ip": "ИП", "ooo": "ООО"},
    "tax_regime": {
        "npd": "Самозанятость (НПД)", "usn_income": "УСН «Доходы»",
        "usn_income_expense": "УСН «Доходы минус расходы»", "usn": "УСН", "psn": "Патент (ПСН)",
        "ausn": "АУСН", "osno": "ОСНО (общая система)",
    },
    "has_employees": {"yes": "Есть", "no": "Нет"},
    "industry": {
        "ECom": "Интернет-торговля и маркетплейсы", "Розница": "Розничная торговля", "Услуги": "Услуги",
        "HoReСa": "Общепит и гостиницы", "Строительство и недвижимость": "Строительство и недвижимость",
        "Транспорт и логистика": "Транспорт и логистика", "Производство": "Производство",
        "Оптовая торговля": "Оптовая торговля", "B2B": "Услуги для бизнеса",
    },
}

# Варианты кнопок при уточнении (порядок важен).
CLARIFY_OPTIONS = {
    "tax_regime": ["npd", "usn_income", "usn_income_expense", "psn", "ausn", "osno"],
    "legal_form": ["npd", "ip", "ooo"],
    "business_stage": ["idea", "startup", "operating", "scaling"],
}

# Слова, которыми режим упоминают в поиске (добавляются к запросу для персонализации).
SEARCH_TERMS = {
    "npd": "самозанятый НПД", "usn_income": "УСН доходы", "usn_income_expense": "УСН доходы минус расходы",
    "usn": "УСН", "psn": "патент ПСН", "ausn": "АУСН", "osno": "ОСНО", "ip": "ИП", "ooo": "ООО",
}


def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE | re.UNICODE)


_FIRST_PERSON = _rx(r"\b(я|меня|мой|моя|моё|мое|мои|мы|нас|наш|наша|наше|работаю|работаем|открыл|открыла|"
                    r"открыли|зарегистрировал|зарегистрировала|планирую|хочу|являюсь)\b")

_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    # налоговый режим: от частного к общему
    ("tax_regime", "usn_income_expense", _rx(r"доходы\s*(минус|-|−)\s*расходы|\bусн\s*15|упрощ\w*\s*15|\bд-р\b")),
    ("tax_regime", "usn_income", _rx(r"\bусн\s*[«\"]?доходы\b(?!\s*(минус|-|−))|\bусн\s*6\b|упрощ\w*\s*6\b|"
                                     r"упрощ\w*\s*[«\"]?доходы\b(?!\s*(минус|-|−))")),
    ("tax_regime", "ausn", _rx(r"\bаусн\b|автоупрощ")),
    ("tax_regime", "usn", _rx(r"\bусн\b|упрощ[её]нк|упрощ[её]нн\w* систем")),
    ("tax_regime", "psn", _rx(r"\bпсн\b|\bпатент\w*")),
    ("tax_regime", "npd", _rx(r"самозанят|\bнпд\b|налог\w* на профессиональн")),
    ("tax_regime", "osno", _rx(r"\bосно\b|\bосн\b|общ\w+ (систем|режим)")),
    # форма бизнеса
    ("legal_form", "ooo", _rx(r"\bооо\b|общество с ограниченной|\bюрлиц|\bюридическ\w+ лиц")),
    ("legal_form", "ip", _rx(r"\bип\b|\bипэшник|индивидуальн\w+ предпринимат")),
    ("legal_form", "npd", _rx(r"самозанят")),
    # этап
    ("business_stage", "idea", _rx(r"(хочу|планирую|думаю|собираюсь|мечтаю)\s+(открыть|начать|запустить|"
                                   r"зарегистрировать|стать)|с чего начать|ещё не открыл|еще не открыл")),
    ("business_stage", "startup", _rx(r"(только что|недавно|только)\s+(открыл|зарегистрировал|запустил|начал)|"
                                      r"первый год")),
    ("business_stage", "scaling", _rx(r"масштабир|расширить бизнес|втор\w+ (точк|магазин|филиал)|"
                                      r"открыть ещё одн|открыть еще одн")),
    # сотрудники
    ("has_employees", "no", _rx(r"без сотрудник|нет сотрудник|работаю один|работаю одна|сам на себя")),
    ("has_employees", "yes", _rx(r"(есть|у меня|у нас|работают|наняли|нанял)\s+\d*\s*(сотрудник|работник|"
                                 r"продав|официант|бариста|мастер)")),
    # сфера
    ("industry", "ECom", _rx(r"маркетплейс|wildberries|\bwb\b|\bozon\b|озон|интернет-магазин|"
                             r"яндекс маркет|\bавито\b")),
    ("industry", "HoReСa", _rx(r"кофейн|\bкафе\b|ресторан|общепит|\bбар\b|пекарн|столов|гостиниц|хостел|отел")),
    ("industry", "Услуги", _rx(r"салон|маникюр|парикмахер|барбершоп|ремонт (техники|квартир|обуви)|"
                               r"репетитор|фотограф|клининг|\bуслуг")),
    ("industry", "Розница", _rx(r"\bмагазин\b|розниц|торгую|продаю (одежд|обувь|продукт|цвет)")),
    ("industry", "Строительство и недвижимость", _rx(r"строительн|стройк|недвижимост|ремонтн\w+ бригад")),
    ("industry", "Транспорт и логистика", _rx(r"грузоперевоз|логистик|доставк\w+ (груз|товар)|такси")),
    ("industry", "Производство", _rx(r"производств|\bцех\b|фабрик")),
    ("industry", "Оптовая торговля", _rx(r"\bопт\b|оптов")),
]


@dataclass(frozen=True)
class SlotHit:
    slot: str
    value: str
    explicit: bool   # пользователь говорит о себе → сохраняем в профиль


def normalize(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def extract_slots(text: str) -> list[SlotHit]:
    """Все слоты, упомянутые в тексте. Для каждого слота — первое (самое частное) совпадение."""
    low = normalize(text)
    found: dict[str, SlotHit] = {}
    sentences = re.split(r"(?<=[.!?;\n])\s+", low)
    for slot, value, pattern in _RULES:
        if slot in found:
            continue
        for sentence in sentences:
            if pattern.search(sentence):
                found[slot] = SlotHit(slot, value, explicit=bool(_FIRST_PERSON.search(sentence)))
                break
    # «Самозанятый» — и режим, и форма; ИП тоже может быть на НПД, поэтому форму ИП не перетираем.
    if found.get("legal_form") and found["legal_form"].value == "npd" and found.get("tax_regime") \
            and found["tax_regime"].value != "npd":
        found.pop("legal_form")
    return list(found.values())


def label(slot: str, value: str) -> str:
    return VALUE_LABELS.get(slot, {}).get(value, value)


def fact_label(slot: str, value: str) -> str:
    """Подпись факта для фразы «Запомнил: …»."""
    if slot == "has_employees":
        return "есть сотрудники" if value == "yes" else "без сотрудников"
    if slot == "industry":
        return f"сфера — {label(slot, value).lower()}"
    if slot == "business_stage":
        return label(slot, value).lower()
    return label(slot, value)


def describe(profile: dict[str, dict]) -> str:
    """Профиль одной строкой для промпта и сообщений: только категории, без идентификаторов."""
    parts = []
    for slot in ("business_stage", "legal_form", "tax_regime", "has_employees", "industry"):
        if slot in profile:
            value = profile[slot]["value"]
            parts.append(fact_label(slot, value) if slot in ("has_employees", "industry") else label(slot, value))
    return ", ".join(parts)


def is_novice(profile: dict[str, dict]) -> bool:
    stage = profile.get("business_stage", {}).get("value")
    return stage in (None, "idea", "startup")
