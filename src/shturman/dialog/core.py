"""AssistantCore — «мозг» помощника. Не знает о Telegram: принимает текст и нажатия кнопок,
отдаёт поток событий (status → delta… → answer). Telegram-бот и веб-чат — тонкие адаптеры.

Как строится ответ:
  1. Маскирование персональных данных; извлечение данных профиля правилами («я ИП на УСН»).
  2. Уточнение кнопками, если ответ зависит от того, чего мы не знаем (режим, форма бизнеса),
     или вопрос слишком общий. Не больше двух уточнений подряд.
  3. Составной вопрос или короткое уточнение («а для ООО?») — служебная модель разбивает или
     переформулирует его в 1–3 поисковых запроса. Остальные вопросы идут в поиск как есть.
  4. Гибридный поиск по открытым текстам с учётом профиля.
  5. Шлюз уверенности: если найденное не покрывает вопрос — сценарий «нет ответа» без обращения к модели.
  6. Одно обращение к основной модели, ответ печатается по мере генерации. Код проверяет ссылки
     на источники; ответ без опоры на источники не показывается.
  7. Нет ответа — не тупик: близкие материалы, официальный источник, передача вопроса эксперту.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Callable

import psycopg

from ..core.settings import Settings
from ..llm.base import LLMError
from ..llm.gate import LLMGate
from ..llm.pii import mask_pii
from ..retrieval.embedder import get_embedder
from ..retrieval.reranker import get_reranker
from ..retrieval.search import Hit, Searcher
from ..store import repo
from . import texts
from .answering import (
    NO_ANSWER, build_answer_messages, build_plan_messages, cited, clean_answer, coverage,
    drop_invalid_citations, is_no_answer, is_partial, might_be_no_answer, overlap_grounded, parse_plan,
)
from .blocks import Answer, Button, Event, Material, SourceRef
from .links import allowed, official_for
from .profile import (
    CLARIFY_OPTIONS, SEARCH_TERMS, SLOT_LABELS, VALUE_LABELS, SlotHit, describe, extract_slots, fact_label,
    is_novice, label,
)
from .rules import (
    broad_rule, clarify_rule, is_business, is_complex, is_followup, is_greeting, is_tax_topic, is_thanks,
    looks_like_question, split_question,
)

log = logging.getLogger(__name__)

_TYPE_LABEL = {
    "article": "Статья", "document": "Шаблон", "calculator": "Калькулятор", "course": "Курс",
    "lesson": "Урок", "glossary": "Термин", "webinar": "Вебинар", "podcast": "Подкаст",
    "subscription": "Подписка",
}
_MATERIAL_TYPES = ["document", "calculator", "course", "webinar", "podcast", "subscription"]
_EDITABLE_SLOTS = ["business_stage", "legal_form", "tax_regime", "has_employees", "industry"]
_TAX_CALCULATOR_SLUG = "kalkulyator-sistem-nalogooblozheniya"
_FOLLOWUP_WINDOW = timedelta(minutes=30)
MAX_CLARIFY_STREAK = 2


@dataclass(frozen=True)
class UserRef:
    channel: str
    external_id: str


class AssistantCore:
    def __init__(self, pool, settings: Settings, llm: LLMGate | None = None):
        self.pool = pool
        self.s = settings
        self.llm = llm
        # Вопрос нужно кодировать той же моделью, которой построен индекс, — берём её из kb.index_meta.
        model = settings.env.embedding_model
        with pool.connection() as conn:
            row = conn.execute("SELECT embedding_model FROM kb.index_meta WHERE id = 1").fetchone()
        if row and row["embedding_model"] != model:
            log.warning("индекс построен моделью %s, а в настройках %s — использую модель индекса",
                        row["embedding_model"], model)
            model = row["embedding_model"]
        self.embedding_model = model
        self.embedder = get_embedder(model)
        self.reranker = get_reranker(settings.env.reranker_model)

    # ── инфраструктура ────────────────────────────────────────────────────
    async def _db(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        def run() -> Any:
            with self.pool.connection() as conn:
                return fn(conn, *args, **kwargs)
        return await asyncio.to_thread(run)

    async def _user(self, ref: UserRef, payload: str | None = None) -> int:
        uid, _ = await self._db(repo.get_or_create_user, ref.channel, ref.external_id, payload)
        return uid

    def _searcher(self, conn: psycopg.Connection) -> Searcher:
        return Searcher(conn, self.s, self.embedder, self.reranker)

    async def _info(self, uid: int, text: str, buttons: list[list[Button]] | None = None,
                    kind: str = "info", notes: list[str] | None = None) -> Event:
        answer = Answer(kind=kind, text=text, buttons=buttons or [], notes=notes or [])
        if kind != "toast":
            answer.message_id = await self._db(repo.add_message, uid, "assistant", text, kind)
        return Event("answer", answer=answer)

    async def mark_blocked(self, ref: UserRef) -> None:
        uid = await self._user(ref)
        await self._db(repo.mark_blocked, uid)
        await self._db(repo.add_event, uid, "bot_blocked", {})

    # ── команды ───────────────────────────────────────────────────────────
    async def start(self, ref: UserRef, payload: str | None = None) -> AsyncIterator[Event]:
        uid = await self._user(ref, payload)
        await self._db(repo.add_event, uid, "bot_started", {"payload": payload})
        rows = [[Button(VALUE_LABELS["business_stage"][v], "stage", v)] for v in CLARIFY_OPTIONS["business_stage"]]
        rows.append([Button("Пропустить", "stage", "skip")])
        yield await self._info(uid, texts.GREETING.format(bot=self.s.env.bot_name), rows)

    async def help(self, ref: UserRef) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        rows = [[Button(q, "ask", str(i))] for i, q in enumerate(texts.HELP_EXAMPLES)]
        yield await self._info(uid, texts.HELP, rows)

    async def profile_view(self, ref: UserRef) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        profile = await self._db(repo.load_profile, uid)
        edit_rows = [[Button(f"✏️ {SLOT_LABELS[s]}", "prof", s)] for s in _EDITABLE_SLOTS]
        if not profile:
            yield await self._info(uid, texts.PROFILE_EMPTY, edit_rows)
            return
        lines = [texts.PROFILE_HEAD]
        for slot in _EDITABLE_SLOTS:
            if slot in profile:
                source = texts.PROFILE_SOURCE.get(profile[slot]["source"], "")
                lines.append(f"• {SLOT_LABELS[slot]}: {label(slot, profile[slot]['value'])}"
                             + (f" ({source})" if source else ""))
        edit_rows.append([Button("🗑 Удалить все мои данные", "forget")])
        yield await self._info(uid, "\n".join(lines), edit_rows)

    async def expert(self, ref: UserRef) -> AsyncIterator[Event]:
        async for ev in self.handle_action(ref, "exp", ""):
            yield ev

    async def forget(self, ref: UserRef) -> AsyncIterator[Event]:
        async for ev in self.handle_action(ref, "forget", ""):
            yield ev

    # ── сообщение пользователя ────────────────────────────────────────────
    async def handle_message(self, ref: UserRef, text: str) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        raw = (text or "").strip()[:2000]
        masked = mask_pii(raw)
        state = await self._db(repo.load_session, uid)
        profile = await self._db(repo.load_profile, uid)

        if state.pop("await", None) == "expert_question":
            state["expert_question"] = masked
            await self._db(repo.save_session, uid, state)
            yield self._expert_confirm(masked)
            return

        mentioned = extract_slots(masked)
        if not looks_like_question(masked):
            # «ИП на АУСН без сотрудников» — утверждение о себе, даже без слов «я», «у меня»
            mentioned = [SlotHit(h.slot, h.value, True) for h in mentioned]
        remembered = await self._remember(uid, profile, mentioned)
        notes = [texts.REMEMBERED.format(facts=", ".join(remembered))] if remembered else []

        if is_greeting(masked):
            await self._db(repo.add_message, uid, "user", masked, "greeting")
            yield await self._info(uid, texts.GREETINGS_REPLY)
            return
        if is_thanks(masked):
            await self._db(repo.add_message, uid, "user", masked, "thanks")
            yield await self._info(uid, texts.THANKS_REPLY)
            return

        pending = state.get("pending")
        if pending and pending.get("slot") in {h.slot for h in mentioned}:
            # Пользователь ответил на уточнение текстом — продолжаем отложенный вопрос.
            question = pending["question"]
            state.pop("pending", None)
        elif remembered and not looks_like_question(masked):
            await self._db(repo.add_message, uid, "user", masked, "profile")
            if pending:  # ответ на уточнение другим слотом — всё равно продолжаем вопрос
                state.pop("pending", None)
                async for ev in self._answer_flow(uid, pending["question"], profile, state, notes=notes):
                    yield ev
                return
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.PROFILE_ONLY.format(facts=", ".join(remembered)))
            return
        else:
            question = masked
            state.pop("pending", None)
            state["streak"] = 0

        await self._db(repo.add_message, uid, "user", masked, "question")
        async for ev in self._answer_flow(uid, question, profile, state, mentioned=mentioned, notes=notes,
                                          original=masked):
            yield ev

    # ── кнопки ────────────────────────────────────────────────────────────
    async def handle_action(self, ref: UserRef, action: str, arg: str = "") -> AsyncIterator[Event]:
        uid = await self._user(ref)
        state = await self._db(repo.load_session, uid)
        profile = await self._db(repo.load_profile, uid)

        if action == "stage":
            if arg == "skip" or arg not in VALUE_LABELS["business_stage"]:
                yield await self._info(uid, texts.START_SKIPPED)
                return
            await self._db(repo.save_slot, uid, "business_stage", arg, "onboarding")
            yield await self._info(uid, texts.START_STAGE_SAVED.format(stage=label("business_stage", arg).lower()))
            return

        if action == "ask":
            try:
                question = texts.HELP_EXAMPLES[int(arg)]
            except (ValueError, IndexError):
                return
            async for ev in self.handle_message(ref, question):
                yield ev
            return

        if action == "slot":
            slot, _, value = arg.partition("=")
            if value not in VALUE_LABELS.get(slot, {}):
                return
            await self._db(repo.save_slot, uid, slot, value, "button")
            profile[slot] = {"value": value, "source": "button", "confidence": 1.0}
            await self._db(repo.add_event, uid, "clarify_answered", {"slot": slot, "value": value})
            pending = state.pop("pending", None)
            notes = [texts.REMEMBERED.format(facts=fact_label(slot, value))]
            if pending:
                async for ev in self._answer_flow(uid, pending["question"], profile, state, notes=notes):
                    yield ev
            else:
                yield await self._info(uid, notes[0])
            return

        if action in ("dk", "gen"):
            pending = state.pop("pending", None)
            if not pending:
                return
            extra: list[Material] = []
            notes = [texts.GENERAL_ANSWER_NOTE]
            if action == "dk" and pending.get("slot") == "tax_regime":
                notes = [texts.DONT_KNOW_REGIME]
                calc = await self._db(_find_item, "calculator", _TAX_CALCULATOR_SLUG)
                if calc:
                    extra.append(calc)
            await self._db(repo.add_event, uid, "clarify_skipped", {"slot": pending.get("slot"), "action": action})
            async for ev in self._answer_flow(uid, pending["question"], profile, state, notes=notes,
                                              general=True, extra_materials=extra):
                yield ev
            return

        if action == "opt":
            options = state.get("options") or []
            pending = state.pop("pending", None)
            if arg == "g" and pending:
                question = pending["question"]
            else:
                try:
                    question = options[int(arg)]
                except (ValueError, IndexError):
                    return
            state.pop("options", None)
            async for ev in self._answer_flow(uid, question, profile, state, general=True):
                yield ev
            return

        if action == "exp":
            question = state.get("expert_question") or state.get("last_question")
            if not question:
                state["await"] = "expert_question"
                await self._db(repo.save_session, uid, state)
                yield await self._info(uid, texts.EXPERT_ASK)
                return
            state["expert_question"] = question
            await self._db(repo.save_session, uid, state)
            yield self._expert_confirm(question)
            return

        if action == "expok":
            question = state.pop("expert_question", None)
            if not question:
                return
            categories = {slot: v["value"] for slot, v in profile.items()}
            lead_id = await self._db(repo.add_lead, uid, question, categories)
            await self._db(repo.add_event, uid, "lead_created", {"kind": "expert", "lead_id": lead_id})
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.EXPERT_DONE.format(lead_id=lead_id))
            return

        if action == "expno":
            state.pop("expert_question", None)
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.EXPERT_CANCELLED, kind="toast")
            return

        if action == "fb":
            value, _, mid = arg.partition(":")
            message_id = int(mid) if mid.isdigit() else None
            await self._db(repo.add_feedback, uid, message_id, 1 if value == "up" else -1)
            await self._db(repo.add_event, uid, "feedback_given", {"value": value, "message_id": message_id})
            if value == "up":
                yield await self._info(uid, texts.FEEDBACK_THANKS, kind="toast")
            else:
                rows = [[Button(t, "fbr", f"{code}:{mid}")] for code, t in texts.FEEDBACK_REASONS.items()]
                yield await self._info(uid, texts.FEEDBACK_ASK_REASON, rows)
            return

        if action == "fbr":
            code, _, mid = arg.partition(":")
            await self._db(repo.add_feedback, uid, int(mid) if mid.isdigit() else None, -1,
                           texts.FEEDBACK_REASONS.get(code, code))
            yield await self._info(uid, texts.FEEDBACK_THANKS, kind="toast")
            return

        if action == "prof":
            slot = arg
            if slot not in _EDITABLE_SLOTS:
                return
            rows = [[Button(text, "pset", f"{slot}={value}")] for value, text in VALUE_LABELS[slot].items()
                    if not (slot == "tax_regime" and value == "usn")]
            if slot in profile:
                rows.append([Button("Удалить", "pdel", slot)])
            yield await self._info(uid, texts.PROFILE_PICK.format(label=SLOT_LABELS[slot]), rows)
            return

        if action == "pset":
            slot, _, value = arg.partition("=")
            if slot not in _EDITABLE_SLOTS or value not in VALUE_LABELS[slot]:
                return
            await self._db(repo.save_slot, uid, slot, value, "button")
            yield await self._info(uid, texts.PROFILE_UPDATED.format(label=SLOT_LABELS[slot], value=label(slot, value)))
            return

        if action == "pdel":
            if arg in _EDITABLE_SLOTS:
                await self._db(repo.delete_slot, uid, arg)
                yield await self._info(uid, texts.PROFILE_DELETED.format(label=SLOT_LABELS[arg]))
            return

        if action == "forget":
            yield await self._info(uid, texts.FORGET_CONFIRM,
                                   [[Button("Да, удалить всё", "forgetok"), Button("Отмена", "forgetno")]])
            return

        if action == "forgetok":
            await self._db(repo.delete_user, uid)
            yield Event("answer", answer=Answer(kind="info", text=texts.FORGET_DONE))
            return

        if action == "forgetno":
            yield await self._info(uid, texts.EXPERT_CANCELLED, kind="toast")
            return

        log.warning("неизвестное действие %s:%s", action, arg)

    # ── построение ответа ─────────────────────────────────────────────────
    async def _answer_flow(self, uid: int, question: str, profile: dict, state: dict, *,
                           mentioned: list[SlotHit] | None = None, notes: list[str] | None = None,
                           general: bool = False, extra_materials: list[Material] | None = None,
                           original: str | None = None) -> AsyncIterator[Event]:
        started = time.monotonic()
        notes = list(notes or [])
        mentioned = mentioned if mentioned is not None else extract_slots(question)
        trace: dict[str, Any] = {
            "trace_id": uuid.uuid4().hex[:12], "question": question, "profile": describe(profile),
            "llm": self.llm.name if self.llm else None, "embedding_model": self.embedding_model,
        }
        streak = int(state.get("streak", 0))

        # 1. Уточнения: ответ зависит от неизвестного слота или вопрос слишком общий.
        if not general and streak < MAX_CLARIFY_STREAK:
            rule = clarify_rule(question, profile, mentioned)
            if rule:
                state["pending"] = {"question": question, "slot": rule.slot}
                state["streak"] = streak + 1
                await self._db(repo.save_session, uid, state)
                await self._db(repo.add_event, uid, "clarify_shown", {"slot": rule.slot})
                trace["decision"] = {"type": "clarify", "reason": f"нужен слот {rule.slot}", "rule": rule.name}
                yield await self._clarify_answer(uid, rule.question, rule.slot, notes, trace)
                return
            broad = broad_rule(question)
            if broad:
                state["pending"] = {"question": question, "slot": None}
                state["options"] = [q for _, q in broad.options]
                state["streak"] = streak + 1
                await self._db(repo.save_session, uid, state)
                await self._db(repo.add_event, uid, "clarify_shown", {"slot": "topic"})
                rows = [[Button(text, "opt", str(i))] for i, (text, _) in enumerate(broad.options)]
                rows.append([Button("Ответить в общем", "opt", "g")])
                trace["decision"] = {"type": "clarify", "reason": "слишком общий вопрос"}
                answer = Answer(kind="clarify", text=broad.question, notes=notes, buttons=rows, trace=trace)
                answer.message_id = await self._db(repo.add_message, uid, "assistant", broad.question, "clarify", trace)
                yield Event("answer", answer=answer)
                return
        state["streak"] = 0

        yield Event("status", text=texts.SEARCHING)

        # 2. Поисковые запросы: составной вопрос или уточнение к предыдущему — разбираем на части.
        previous = state.get("last_question") if _recent(state.get("last_question_at")) else None
        followup = bool(previous) and is_followup(question)
        queries = [question]
        if followup or is_complex(question):
            planned: list[str] = []
            if self.llm:
                yield Event("status", text=texts.THINKING_PLAN)
                try:
                    raw = await self.llm.complete(build_plan_messages(question, previous if followup else None),
                                                  fast=True, max_tokens=200)
                    planned = parse_plan(raw)
                    trace["planner"] = {"raw": raw[:300], "queries": planned}
                except LLMError as exc:
                    trace["planner"] = {"error": str(exc)[:200]}
            if planned:
                queries = planned
            elif followup:
                queries = [f"{previous} {question}"]
            else:
                queries = split_question(question)
        search_queries = [self._personalize(q, profile, mentioned) for q in queries]
        trace["queries"] = queries
        trace["search_queries"] = search_queries

        # 3. Поиск.
        t0 = time.monotonic()
        hits, cards = await self._db(self._retrieve, search_queries, question)
        trace["search_ms"] = round((time.monotonic() - t0) * 1000)
        trace["retrieval"] = [_hit_trace(h) for h in hits]

        # 4. Шлюз уверенности (до обращения к модели).
        cov = max((coverage(q, hits) for q in queries), default=0.0)
        threshold = 0.34 if self.llm else 0.5
        trace["gate"] = {"coverage": round(cov, 3), "threshold": threshold, "hits": len(hits)}
        if not hits or cov < threshold:
            trace["decision"] = {"type": "not_found", "reason": "найденные фрагменты не покрывают вопрос"}
            yield await self._not_found(uid, question, hits, cards, state, trace, notes,
                                         offtopic=not is_business(question))
            return

        materials = self._materials(cards, exclude=set(), extra=extra_materials)
        if not self.llm:
            trace["decision"] = {"type": "degraded", "reason": "LLM не подключена"}
            yield await self._degraded(uid, question, hits, materials, state, trace, notes, texts.DEGRADED, started)
            return

        # 5. Ответ модели по найденным фрагментам.
        history = await self._db(repo.recent_dialog, uid, 4)
        history = [m for m in history if m["text"] != (original or question)]
        messages = build_answer_messages(question, hits, describe(profile), is_novice(profile), history,
                                         self.s.env.bot_name)
        yield Event("status", text=texts.QUEUE if self.llm.busy() else texts.FOUND.format(n=len(hits)))
        buf, shown = "", False
        t0 = time.monotonic()
        try:
            async for piece in self.llm.stream(messages, temperature=0.2, max_tokens=900):
                buf += piece
                if not shown:
                    if might_be_no_answer(buf) and len(buf.strip()) <= len(NO_ANSWER) + 2:
                        continue
                    if is_no_answer(buf):
                        continue
                    shown = True
                yield Event("delta", text=clean_answer(buf))
        except LLMError as exc:
            trace["llm_error"] = str(exc)[:300]
            trace["decision"] = {"type": "degraded", "reason": "сбой LLM"}
            log.warning("LLM недоступна: %s", exc)
            yield await self._degraded(uid, question, hits, materials, state, trace, notes, texts.DEGRADED_ERROR,
                                       started)
            return
        trace["llm_ms"] = round((time.monotonic() - t0) * 1000)
        trace["raw_answer"] = buf[:2000]

        text = clean_answer(buf)
        if not text or is_no_answer(text):
            trace["decision"] = {"type": "not_found", "reason": "модель: в источниках нет ответа"}
            yield await self._not_found(uid, question, hits, cards, state, trace, notes)
            return
        text = drop_invalid_citations(text, len(hits))
        refs = cited(text, len(hits))
        grounded_by = "citations" if refs else ("overlap" if overlap_grounded(text, hits) else None)
        trace["grounding"] = {"by": grounded_by, "citations": refs}
        if not grounded_by:
            trace["decision"] = {"type": "not_found", "reason": "ответ модели не опирается на источники"}
            yield await self._not_found(uid, question, hits, cards, state, trace, notes)
            return

        sources = _source_refs(hits, refs or list(range(1, min(3, len(hits)) + 1)))
        partial = is_partial(text)
        kind = "partial" if partial else "answer"
        trace["decision"] = {"type": kind}
        used = {s.item_uid for s in sources}
        answer = Answer(kind=kind, text=text, notes=notes, sources=sources,
                        materials=[m for m in materials if m.item_uid not in used], trace=trace)
        if partial:
            answer.notes.append(texts.PARTIAL_NOTE)
            state["expert_question"] = question
            await self._db(repo.add_gap, uid, question, _topics(hits))
        yield await self._finish(uid, question, answer, state, started)

    async def _finish(self, uid: int, question: str, answer: Answer, state: dict, started: float) -> Event:
        answer.trace["total_ms"] = round((time.monotonic() - started) * 1000)
        state["last_question"] = question
        state["last_question_at"] = datetime.now(timezone.utc).isoformat()
        await self._db(repo.save_session, uid, state)
        answer.message_id = await self._db(repo.add_message, uid, "assistant", answer.text, answer.kind, answer.trace)
        await self._db(repo.add_event, uid, "answer_shown", {
            "kind": answer.kind, "message_id": answer.message_id,
            "materials": [m.item_uid for m in answer.materials], "sources": [s.item_uid for s in answer.sources],
        })
        rows: list[list[Button]] = []
        if answer.kind in ("not_found", "partial"):
            rows.append([Button("✉️ Передать вопрос эксперту", "exp")])
        if answer.kind in ("answer", "partial", "degraded"):
            rows.append([Button("👍 Полезно", "fb", f"up:{answer.message_id}"),
                         Button("👎 Не помогло", "fb", f"down:{answer.message_id}")])
        answer.buttons = answer.buttons + rows
        return Event("answer", answer=answer)

    async def _clarify_answer(self, uid: int, question: str, slot: str, notes: list[str], trace: dict) -> Event:
        values = CLARIFY_OPTIONS.get(slot, [])
        buttons = [Button(VALUE_LABELS[slot][v], "slot", f"{slot}={v}") for v in values]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        dont_know = "Ещё не решил" if slot == "legal_form" else "Не знаю"
        rows.append([Button(dont_know, "dk", slot), Button(texts.CLARIFY_DONT_KNOW, "gen", slot)])
        answer = Answer(kind="clarify", text=question, notes=notes, buttons=rows, trace=trace)
        answer.message_id = await self._db(repo.add_message, uid, "assistant", question, "clarify", trace)
        return Event("answer", answer=answer)

    async def _not_found(self, uid: int, question: str, hits: list[Hit], cards: list[Hit], state: dict,
                         trace: dict, notes: list[str], offtopic: bool = False) -> Event:
        started = time.monotonic()
        if offtopic:
            answer = Answer(kind="offtopic", text=texts.OFFTOPIC, notes=notes, trace=trace,
                            buttons=[[Button(q, "ask", str(i))] for i, q in enumerate(texts.HELP_EXAMPLES[:3])])
            return await self._finish(uid, question, answer, state, started)
        close = self._materials(_as_cards(hits) + cards, exclude=set(), limit=3, allow_articles=True)
        state["expert_question"] = question
        await self._db(repo.add_gap, uid, question, _topics(hits))
        answer = Answer(kind="not_found", text=f"{texts.NOT_FOUND}\n{texts.NOT_FOUND_HINT}", notes=notes, trace=trace,
                        materials=close, materials_title="Близкие материалы", links=official_for(question))
        return await self._finish(uid, question, answer, state, started)

    async def _degraded(self, uid: int, question: str, hits: list[Hit], materials: list[Material], state: dict,
                        trace: dict, notes: list[str], text: str, started: float) -> Event:
        top: list[Hit] = []
        for h in hits:
            if h.item_uid not in {x.item_uid for x in top}:
                top.append(h)
        top = top[:3]
        excerpts = [{"n": n, "title": h.title, "section": h.section, "text": best_excerpt(question, h.text)}
                    for n, h in enumerate(top, start=1)]
        sources = [SourceRef(n, h.title, h.url, h.item_type, h.item_uid) for n, h in enumerate(top, start=1)]
        used = {h.item_uid for h in top}
        answer = Answer(kind="degraded", text=text, notes=notes, excerpts=excerpts, sources=sources,
                        materials=[m for m in materials if m.item_uid not in used], trace=trace)
        return await self._finish(uid, question, answer, state, started)

    def _expert_confirm(self, question: str) -> Event:
        return Event("answer", answer=Answer(
            kind="info", text=texts.EXPERT_CONFIRM.format(question=question),
            buttons=[[Button("Отправить", "expok"), Button("Отмена", "expno")]],
        ))

    # ── поиск ─────────────────────────────────────────────────────────────
    def _retrieve(self, conn: psycopg.Connection, queries: list[str], question: str) -> tuple[list[Hit], list[Hit]]:
        searcher = self._searcher(conn)
        per_query = 6 if len(queries) == 1 else 4
        lists = [searcher.search(q, final_k=per_query, kinds=["text"], access=["open"]) for q in queries]
        merged: list[Hit] = []
        seen: set[int] = set()
        for rank in range(per_query):  # чередуем результаты частей, чтобы каждая часть была представлена
            for lst in lists:
                if rank < len(lst) and lst[rank].chunk_id not in seen:
                    merged.append(lst[rank])
                    seen.add(lst[rank].chunk_id)
        cards = searcher.search(" ".join(queries) if len(queries) > 1 else queries[0], final_k=5,
                                kinds=["card"], item_types=_MATERIAL_TYPES)
        return merged[:8], cards

    @staticmethod
    def _personalize(query: str, profile: dict, mentioned: list[SlotHit]) -> str:
        """Для вопросов о налогах и отчётности добавляем к поиску режим и форму бизнеса из профиля."""
        if not is_tax_topic(query):
            return query
        said = {h.slot for h in mentioned} | {h.slot for h in extract_slots(query)}
        extra = []
        for slot in ("tax_regime", "legal_form"):
            value = profile.get(slot, {}).get("value")
            if value and slot not in said and value in SEARCH_TERMS:
                term = SEARCH_TERMS[value]
                if term.lower() not in query.lower():
                    extra.append(term)
        return f"{query} {' '.join(extra)}" if extra else query

    def _materials(self, cards: list[Hit], exclude: set[str], extra: list[Material] | None = None,
                   limit: int = 3, allow_articles: bool = False) -> list[Material]:
        out: list[Material] = list(extra or [])
        for h in cards:
            if h.item_uid in exclude or not h.recommendable or not allowed(h.url, self.s):
                continue
            if h.item_type in ("glossary", "lesson") or (h.item_type == "article" and not allow_articles):
                continue
            if any(m.item_uid == h.item_uid for m in out):
                continue
            out.append(Material(h.item_uid, h.item_type, h.title, h.url, h.access,
                                reason=_TYPE_LABEL.get(h.item_type, h.item_type)))
        return out[:limit]

    async def _remember(self, uid: int, profile: dict, mentioned: list[SlotHit]) -> list[str]:
        """Сохраняет то, что пользователь сказал о себе. Явно сказанное ранее не перетирается догадкой."""
        facts = []
        for hit in mentioned:
            if not hit.explicit:
                continue
            current = profile.get(hit.slot)
            if current and current["value"] == hit.value:
                continue
            # «УСН» без объекта не заменяет уже известный конкретный объект УСН
            if hit.slot == "tax_regime" and hit.value == "usn" and current and current["value"].startswith("usn"):
                continue
            await self._db(repo.save_slot, uid, hit.slot, hit.value, "explicit")
            profile[hit.slot] = {"value": hit.value, "source": "explicit", "confidence": 1.0}
            facts.append(fact_label(hit.slot, hit.value))
        return facts


# ── вспомогательное ───────────────────────────────────────────────────────
def _find_item(conn: psycopg.Connection, item_type: str, slug: str) -> Material | None:
    row = conn.execute("SELECT uid, item_type, title, url, access FROM kb.items WHERE item_type = %s AND slug = %s",
                       (item_type, slug)).fetchone()
    if not row:
        return None
    return Material(row["uid"], row["item_type"], row["title"], row["url"], row["access"],
                    reason=_TYPE_LABEL.get(row["item_type"], ""))


def _recent(iso: str | None) -> bool:
    if not iso:
        return False
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(iso) < _FOLLOWUP_WINDOW
    except ValueError:
        return False


def _source_refs(hits: list[Hit], refs: list[int]) -> list[SourceRef]:
    """Источники ответа: по одному на материал, с номерами всех ссылок на него."""
    out: list[SourceRef] = []
    for n in refs:
        h = hits[n - 1]
        existing = next((s for s in out if s.item_uid == h.item_uid), None)
        if existing:
            existing.refs.append(n)
        else:
            out.append(SourceRef(n, h.title, h.url, h.item_type, h.item_uid, refs=[n]))
    return out


def _as_cards(hits: list[Hit]) -> list[Hit]:
    seen, out = set(), []
    for h in hits:
        if h.item_uid not in seen:
            seen.add(h.item_uid)
            out.append(h)
    return out


def _topics(hits: list[Hit]) -> list[str]:
    out: list[str] = []
    for h in hits:
        for t in h.topics or []:
            if t not in out:
                out.append(t)
    return out[:5]


def _hit_trace(h: Hit) -> dict[str, Any]:
    return {"chunk_id": h.chunk_id, "item_uid": h.item_uid, "item_type": h.item_type, "title": h.title,
            "section": h.section, "access": h.access, "scores": h.scores}


_WORD = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)


def _stems(text: str) -> set[str]:
    return {w[:5] for w in _WORD.findall(text.lower().replace("ё", "е")) if len(w) > 2}


def best_excerpt(query: str, text: str, limit: int = 320) -> str:
    """Самый близкий к вопросу абзац фрагмента, обрезанный по границе предложения."""
    q = _stems(query)
    paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
    if not paragraphs:
        return ""
    best = max(paragraphs, key=lambda p: (len(q & _stems(p)), -abs(len(p) - limit)))
    idx = paragraphs.index(best)
    out = best
    while len(out) < limit * 0.6 and idx + 1 < len(paragraphs):
        idx += 1
        out = f"{out} {paragraphs[idx]}"
    if len(out) > limit:
        cut = max(out.rfind(". ", 0, limit), out.rfind("; ", 0, limit))
        out = out[: cut + 1] if cut > limit * 0.5 else out[:limit].rsplit(" ", 1)[0] + "…"
    return out


def render_plain(answer: Answer) -> str:
    """Текстовое представление ответа (консоль, тесты, скрипт сравнения моделей)."""
    lines = [*answer.notes, answer.text] if answer.notes else [answer.text]
    for e in answer.excerpts:
        head = f"[{e['n']}] {e['title']}" + (f" › {e['section']}" if e["section"] else "")
        lines += ["", head, e["text"]]
    if answer.sources:
        lines += ["", "Источники:"] + [f"  {', '.join(map(str, s.refs or [s.n]))}. {s.title} — {s.url}"
                                       for s in answer.sources]
    if answer.materials:
        lines += ["", f"{answer.materials_title}:"]
        for m in answer.materials:
            mark = {"subscription": " (по подписке)", "paid": " (платно)"}.get(m.access, "")
            lines.append(f"  • {m.reason}: {m.title}{mark} — {m.url}")
    for link in answer.links:
        lines.append(f"  ↗ {link['title']} — {link['url']}")
    for row in answer.buttons:
        lines.append("  " + "  ".join(f"[{b.text}]" for b in row))
    return "\n".join(lines)
