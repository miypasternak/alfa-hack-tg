"""Баланс пользы и продажи: когда показывать платный продукт и какой.

Рычаг COMMERCE_BALANCE (0…1, по умолчанию 0,5 — пропорция 50/50 из ответов организаторов):
  0   — платное только по прямому запросу пользователя («есть курс?», «где научиться»);
  0,5 — платное, когда готовность пользователя ≥ 0,5, и не чаще раза в три ответа;
  1   — платное в каждом ответе, где есть релевантный продукт.
Готовность растёт от сигналов интереса и падает от отказа. Гипотеза для A/B: предложение
в момент подтверждённого интереса конвертирует лучше, чем реклама в каждом ответе.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_WANTS_COURSE = re.compile(
    r"\b(курс\w*|обучени\w*|научить\w*|изучить|разобраться|подробн\w*|системн\w*|углубл\w*|где учиться|"
    r"программ\w* обучени\w*|подписк\w*)\b", re.IGNORECASE)
_EXPLICIT = re.compile(r"(есть ли|посоветуй\w*|порекоменду\w*|какой|какие|нужен|хочу|ищу|где)\b.{0,25}\b(курс(?!\w*\s+(?:валют|доллар|евро|юан|рубл|биткоин|битко|крипт|акци|обмен))|обучени|подписк)",
                       re.IGNORECASE)
DECLINE_DAYS = 7


@dataclass
class CommerceDecision:
    allowed: bool
    readiness: float
    threshold: float
    reason: str
    explicit: bool
    question: str = ""


def readiness(question: str, profile: dict, state: dict, topic: str | None) -> tuple[float, list[str]]:
    signals: list[str] = []
    score = 0.0
    topic_count = (state.get("topics") or {}).get(topic or "", 0) if topic else 0
    if topic_count >= 2:
        score += 0.35
        signals.append(f"{topic_count}-й вопрос по теме")
    if topic_count >= 3:
        score += 0.15
    if _WANTS_COURSE.search(question):
        score += 0.3
        signals.append("хочет разобраться системно")
    stage = profile.get("business_stage", {}).get("value")
    if stage in ("operating", "scaling"):
        score += 0.15
        signals.append("бизнес уже работает")
    if len(profile) >= 2:
        score += 0.1
        signals.append("знаем профиль")
    if (state.get("plan") or {}).get("done"):
        score += 0.15
        signals.append("проходит учебный маршрут")
    if topic and declined(state, topic):
        score -= 0.6
        signals.append("отказался от платного по теме")
    return max(0.0, min(1.0, score)), signals


def declined(state: dict, topic: str) -> bool:
    when = (state.get("paid_declined") or {}).get(topic)
    if not when:
        return False
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(when) < timedelta(days=DECLINE_DAYS)
    except ValueError:
        return False


def decide(question: str, profile: dict, state: dict, topic: str | None, balance: float) -> CommerceDecision:
    balance = max(0.0, min(1.0, balance))
    ready, signals = readiness(question, profile, state, topic)
    explicit = bool(_EXPLICIT.search(question))
    result = _decide(question, state, topic, balance, ready, signals, explicit)
    result.question = question
    return result


def _decide(question: str, state: dict, topic: str | None, balance: float, ready: float, signals: list[str],
            explicit: bool) -> CommerceDecision:
    if topic and declined(state, topic) and not explicit:
        return CommerceDecision(False, ready, 1.0, "пользователь отказался от платного по этой теме", explicit)
    if explicit:
        return CommerceDecision(True, ready, 0.0, "пользователь сам спросил про обучение", True)
    if balance <= 0:
        return CommerceDecision(False, ready, 1.0, "рычаг = 0: только по прямому запросу", False)
    # частота: при 0,5 — не чаще раза в три ответа, при 1 — без ограничения
    gap = round(6 * (1 - balance))
    answers = int(state.get("answers", 0))
    last = state.get("paid_last_answer")
    if last is not None and answers - int(last) < gap:
        return CommerceDecision(False, ready, 1 - balance, f"платное было {answers - int(last)} ответ(а) назад", False)
    threshold = round(1 - balance, 2)
    if ready >= threshold:
        return CommerceDecision(True, ready, threshold, "; ".join(signals) or "рычаг допускает", False)
    return CommerceDecision(False, ready, threshold, "интерес пока не подтверждён", False)
