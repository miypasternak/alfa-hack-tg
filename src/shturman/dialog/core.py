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
from ..llm.base import ChatMessage, LLMError
from ..llm.gate import LLMGate
from ..llm.pii import mask_pii
from ..retrieval.embedder import get_embedder
from ..retrieval.reranker import get_reranker
from ..guards.leak import LeakGuard
from ..recsys.catalog import Catalog
from ..recsys.plan import build_plan
from ..recsys.recommender import Recommender, other_niche, primary_topic
from ..reminders.flow import AWAITS as REMINDER_AWAITS, FLOW_ACTIONS as REMINDER_ACTIONS, ReminderFlow
from ..retrieval.search import Hit, Searcher
from ..store import repo
from ..store.tracking import track_answer
from . import texts
from .answering import (
    coverage_text,
    NO_ANSWER, build_answer_messages, build_plan_messages, cited, clean_answer, coverage,
    drop_invalid_citations, drop_personal_gaps, drop_unsupported_expansions, drop_profile_gaps, flag_past_figures, offer_expert, drop_unsupported, is_marker, is_no_answer, is_offtopic, is_partial, might_be_marker, overlap_grounded,
    parse_plan, question_roots, renumber_citations, title_match, title_overlap,
)
from .blocks import Answer, Button, Event, Material, SourceRef
from .links import allowed, official_for
from .profile import (
    CLARIFY_OPTIONS, SEARCH_TERMS, SLOT_LABELS, VALUE_LABELS, SlotHit, describe, extract_slots, fact_label,
    is_novice, label,
)
from .rules import (
    broad_rule, clarify_rule, is_business, is_complex, is_followup, is_greeting, is_tax_topic, is_thanks,
    looks_like_question, plan_topic_from, split_question,
)

log = logging.getLogger(__name__)

_TYPE_LABEL = {
    "article": "Статья", "document": "Шаблон", "calculator": "Калькулятор", "course": "Курс",
    "lesson": "Урок", "glossary": "Термин", "webinar": "Вебинар", "podcast": "Подкаст",
    "subscription": "Подписка",
}
_MATERIAL_TYPES = ["document", "calculator", "course", "webinar", "podcast", "subscription", "lesson"]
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
        self.catalog, self.leak_guard = _shared_data(pool)
        self.recommender = Recommender(self.catalog, settings.cfg("recommendations.weights", {}),
                                       balance=settings.env.commerce_balance)
        self.reranker = get_reranker(settings.env.reranker_model)
        self.reminders = ReminderFlow(self)
        self.lead_listeners: list[Callable[[dict], Any]] = []  # куда ещё отправить заявку эксперту
        self._background: set[asyncio.Task] = set()
        # одинаковый вопрос с теми же источниками и профилем не тратит лимит бесплатной модели
        self.answer_cache = AnswerCache(settings.env.answer_cache_ttl)
        # переходы по ссылкам учитываются, когда есть адрес стенда и веб-сервер, который их принимает
        self.track_links = bool(settings.env.public_base_url) and settings.env.app_mode in ("all", "web")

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

    async def _answer_in_general(self, messages: list, refusal: str) -> str | None:
        retry = messages + [ChatMessage("assistant", refusal.strip()), ChatMessage("user", texts.RETRY_GENERAL)]
        try:
            text = await self.llm.complete(retry, fast=False, temperature=0.2, max_tokens=900)
        except LLMError as exc:
            log.warning("повторный запрос к модели не удался: %s", exc)
            return None
        return None if not text.strip() or is_marker(clean_answer(text)) else text

    async def _notify_leads(self, lead: dict, timeout: float = 30.0) -> None:
        for listener in self.lead_listeners:
            try:
                await asyncio.wait_for(listener(lead), timeout)
            except Exception:  # сбой доставки не мешает пользователю: заявка видна в базе и в аналитике
                log.exception("не удалось отправить заявку %s экспертам", lead["id"])

    async def _track(self, uid: int, answer: Answer) -> None:
        """Ссылки ответа → через /r/<token>, чтобы видеть переходы (только на стенде с веб-сервером)."""
        if self.track_links and (answer.sources or answer.materials or answer.plan or answer.links):
            await self._db(track_answer, uid, answer, self.s.env.public_base_url)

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
        lines = [texts.PROFILE_HEAD if profile else texts.PROFILE_EMPTY]
        for slot in _EDITABLE_SLOTS:
            value = label(slot, profile[slot]["value"]) if slot in profile else texts.PROFILE_UNSET
            lines.append(f"• {SLOT_LABELS[slot]}: {value}")
        buttons = [Button(f"✏️ {SLOT_LABELS[s]}", "prof", s) for s in _EDITABLE_SLOTS]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if "tax_regime" in profile:
            rows.append([Button("📅 Налоговый календарь", "taxes", "show")])
        if profile:
            rows.append([Button("🗑 Удалить все мои данные", "forget")])
        yield await self._info(uid, "\n".join(lines), rows)

    async def plan_view(self, ref: UserRef) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        plan = await self._db(repo.load_plan, uid)
        if plan:
            yield await self._plan_answer(uid, plan)
            return
        state = await self._db(repo.load_session, uid)
        state["await"] = "plan_topic"
        await self._db(repo.save_session, uid, state)
        yield await self._info(uid, texts.PLAN_NONE)

    async def expert(self, ref: UserRef) -> AsyncIterator[Event]:
        async for ev in self.handle_action(ref, "exp", ""):
            yield ev

    async def reminders_view(self, ref: UserRef) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        async for ev in self.reminders.list_view(uid):
            yield ev

    async def taxes_view(self, ref: UserRef) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        profile = await self._db(repo.load_profile, uid)
        async for ev in self.reminders.taxes_view(uid, profile):
            yield ev

    async def settings_view(self, ref: UserRef) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        async for ev in self.reminders.settings_view(uid):
            yield ev

    async def demo_view(self, ref: UserRef) -> AsyncIterator[Event]:
        uid = await self._user(ref)
        async for ev in self.reminders.demo_view(uid):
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

        awaiting = state.pop("await", None)
        if awaiting == "expert_question":
            state["expert_question"] = masked
            await self._db(repo.save_session, uid, state)
            yield self._expert_confirm(masked)
            return
        if awaiting in REMINDER_AWAITS:
            events = [ev async for ev in self.reminders.on_await(uid, awaiting, masked, state)]
            if events:
                await self._db(repo.add_message, uid, "user", masked, "menu_input")
                for ev in events:
                    yield ev
                return
            # не ответ на открытое меню (человек передумал и спросил о другом) — обычная обработка
        if self.reminders.is_request(masked):
            async for ev in self.reminders.from_message(uid, masked, state):
                yield ev
            return
        plan_topic = masked if awaiting == "plan_topic" else plan_topic_from(masked)
        if plan_topic is not None:
            await self._db(repo.add_message, uid, "user", masked, "plan_request")
            if not plan_topic:
                state["await"] = "plan_topic"
                await self._db(repo.save_session, uid, state)
                yield await self._info(uid, texts.PLAN_ASK)
                return
            async for ev in self._make_plan(uid, plan_topic, profile, state):
                yield ev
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

        if action in REMINDER_ACTIONS:
            async for ev in self.reminders.action(uid, action, arg, state, profile):
                yield ev
            return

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

        if action == "nopaid":
            topic = state.get("paid_topic") or "_all"
            state.setdefault("paid_declined", {})[topic] = datetime.now(timezone.utc).isoformat()
            await self._db(repo.save_session, uid, state)
            await self._db(repo.add_event, uid, "paid_declined", {"topic": topic})
            yield await self._info(uid, texts.NO_PAID_DONE, kind="toast")
            return

        if action == "plan":
            if arg == "t" and state.get("nba_topic"):
                async for ev in self._make_plan(uid, state["nba_topic"], profile, state):
                    yield ev
                return
            if arg == "new":
                state["await"] = "plan_topic"
                await self._db(repo.save_session, uid, state)
                yield await self._info(uid, texts.PLAN_ASK)
                return
            async for ev in self.plan_view(ref):
                yield ev
            return

        if action == "pdone":
            plan = await self._db(repo.load_plan, uid)
            if not plan or not arg.isdigit() or int(arg) >= len(plan["steps"]):
                return
            plan["steps"][int(arg)]["done"] = True
            await self._db(repo.save_plan, uid, plan["topic"], plan["steps"])
            done = sum(s["done"] for s in plan["steps"])
            state["plan"] = {"topic": plan["topic"], "done": done, "total": len(plan["steps"])}
            await self._db(repo.save_session, uid, state)
            await self._db(repo.add_event, uid, "plan_step_done", {"step": int(arg), "done": done})
            yield await self._plan_answer(uid, plan)
            return

        if action == "rq":
            options = state.get("related_q") or []
            try:
                question = options[int(arg)]
            except (ValueError, IndexError):
                return
            async for ev in self.handle_message(ref, question):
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
            lead = {"id": lead_id, "question": question, "profile": describe(profile), "channel": ref.channel}
            if self.lead_listeners:
                # заявка уже в базе; чат экспертов уведомляется в фоне — пользователь не ждёт Telegram
                task = asyncio.create_task(self._notify_leads(lead))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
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
                self.answer_cache.forget(message_id)  # неудачный ответ больше не выдаётся из кэша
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
        yield _step("profile", describe(profile) or "профиль пуст")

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
        yield _step("clarify", "не нужно")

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
        yield _step("plan", f"запросов: {len(search_queries)}" + (" (служебная модель)" if trace.get("planner") else ""))

        # 3. Поиск.
        t0 = time.monotonic()
        hits, cards = await self._db(self._retrieve, search_queries, question)
        trace["search_ms"] = round((time.monotonic() - t0) * 1000)
        trace["retrieval"] = [_hit_trace(h) for h in hits]
        yield _step("search", f"фрагментов: {len(hits)}", trace["search_ms"])
        # Фрагменты из чужой ниши («патент на изобретение» к вопросу о патенте для кофейни) модели не показываем.
        niche_context = f"{question} {(profile.get('industry') or {}).get('value') or ''}"
        on_topic = [h for h in hits if not other_niche(h.title, niche_context)]
        if on_topic and len(on_topic) < len(hits):
            trace["niche_removed"] = [h.title for h in hits if h not in on_topic]
            hits = on_topic

        # 4. Шлюз уверенности (до обращения к модели).
        cov = max((coverage(q, hits) for q in queries), default=0.0)
        threshold = 0.34 if self.llm else 0.5
        trace["gate"] = {"coverage": round(cov, 3), "threshold": threshold, "hits": len(hits)}
        yield _step("gate", f"покрытие {cov:.2f} при пороге {threshold:.2f}", ok=bool(hits) and cov >= threshold)
        if not hits or cov < threshold:
            trace["decision"] = {"type": "not_found", "reason": "найденные фрагменты не покрывают вопрос"}
            yield await self._not_found(uid, question, hits, cards, state, trace, notes,
                                         offtopic=not is_business(question))
            return

        topic = primary_topic(hits, self.catalog)
        trace["topic"] = topic
        rec = {"question": question, "cards": cards, "hits": hits, "profile": profile, "topic": topic,
               "extra": extra_materials}
        if not self.llm:
            trace["decision"] = {"type": "degraded", "reason": "LLM не подключена"}
            yield await self._degraded(uid, question, hits, rec, state, trace, notes, texts.DEGRADED, started)
            return

        # 5. Ответ модели по найденным фрагментам.
        history = await self._db(repo.recent_dialog, uid, 4)
        history = [m for m in history if m["text"] != (original or question)]
        messages = build_answer_messages(question, hits, describe(profile), is_novice(profile), history,
                                         self.s.env.bot_name)
        yield Event("status", text=texts.QUEUE if self.llm.busy() else texts.FOUND.format(n=len(hits)))
        buf, shown = "", False
        t0 = time.monotonic()
        cache_key = _cache_key(messages)
        cached = self.answer_cache.get(cache_key)
        try:
            source = _replay(cached) if cached is not None else \
                self.llm.stream(messages, temperature=0.2, max_tokens=900)
            if cached is not None:
                trace["llm_cache"] = True
            async for piece in source:
                buf += piece
                if not shown:
                    if might_be_marker(buf) and len(buf.strip()) <= len(NO_ANSWER) + 2:
                        continue
                    if is_marker(buf):
                        continue
                    shown = True
                yield Event("delta", text=clean_answer(buf))
        except LLMError as exc:
            trace["llm_error"] = str(exc)[:300]
            trace["decision"] = {"type": "degraded", "reason": "сбой LLM"}
            log.warning("LLM недоступна: %s", exc)
            yield await self._degraded(uid, question, hits, rec, state, trace, notes, texts.DEGRADED_ERROR,
                                       started)
            return
        trace["llm_ms"] = round((time.monotonic() - t0) * 1000)
        trace["raw_answer"] = buf[:2000]
        if cached is None and buf.strip():
            self.answer_cache.put(cache_key, buf)
        trace["_cache_key"] = cache_key
        if is_no_answer(clean_answer(buf)) and cov >= threshold and is_business(question):
            # Поиск уверенно нашёл материалы, а модель отказалась («патент или УСН для кофейни»):
            # переспрашиваем один раз — общий ответ по материалам полезнее, чем «нет информации».
            retry = await self._answer_in_general(messages, buf)
            if retry:
                buf = retry
                trace["llm_retry_general"] = True
                trace["raw_answer"] = buf[:2000]
                self.answer_cache.put(cache_key, buf)
        yield _step("llm", self.llm.name + (" (из кэша)" if cached is not None else ""), trace["llm_ms"])
        if is_no_answer(clean_answer(buf)) and cov >= threshold and is_business(question):
            # Модель отказала дважды, а поиск уверен: показываем найденные по теме фрагменты с источниками —
            # честнее, чем «ничего нет» («какой режим выбрать для ИП, который шьёт одежду»).
            trace["decision"] = {"type": "degraded", "reason": "модель отказала, показаны найденные фрагменты"}
            yield await self._degraded(uid, question, hits, rec, state, trace, notes, texts.DEGRADED_REFUSED, started)
            return

        text = clean_answer(buf)
        text, profile_gaps = drop_profile_gaps(text, question, describe(profile))
        if profile_gaps:
            trace["profile_gaps_removed"] = profile_gaps
        text, personal_gaps = drop_personal_gaps(text)
        if personal_gaps:
            trace["personal_gaps_removed"] = personal_gaps
        text, expansions = drop_unsupported_expansions(text, " ".join(f"{h.title} {h.text}" for h in hits))
        if expansions:
            trace["expansions_removed"] = expansions
        text, past = flag_past_figures(text, datetime.now().year)
        if past:
            trace["past_year_figures"] = past
        text, unsupported = drop_unsupported(text)
        if unsupported:
            trace["unsupported_removed"] = unsupported
            if not is_partial(text) and text.strip():
                text = text.rstrip() + "\n\n" + texts.UNSUPPORTED_TAIL
        if is_offtopic(text):
            # «Виза для поездки на выставку», «курс по маркетингу на другой платформе» — вопрос о бизнесе,
            # хоть и не по материалам: честное «нет в материалах» с экспертом полезнее, чем «я не об этом».
            business = is_business(question)
            trace["decision"] = {"type": "not_found" if business else "offtopic",
                                 "reason": "модель: вне материалов" if business else "модель: вопрос не о бизнесе"}
            yield await self._not_found(uid, question, hits, cards, state, trace, notes, offtopic=not business)
            return
        if not text or is_no_answer(text):
            trace["decision"] = {"type": "not_found", "reason": "модель: в источниках нет ответа"}
            yield await self._not_found(uid, question, hits, cards, state, trace, notes,
                                        offtopic=not is_business(question))
            return
        text = drop_invalid_citations(text, len(hits))
        raw_refs = cited(text, len(hits))
        text, refs, tail_refs = renumber_citations(text, {n: h.item_uid for n, h in enumerate(hits, start=1)})
        if not refs and tail_refs:
            raw_refs = tail_refs  # ссылки были только строкой в конце: номера убраны, источники — списком
        grounded_by = "citations" if raw_refs else ("overlap" if overlap_grounded(text, hits) else None)
        trace["grounding"] = {"by": grounded_by, "citations": raw_refs, "inline": bool(refs)}
        if not grounded_by:
            trace["decision"] = {"type": "not_found", "reason": "ответ модели не опирается на источники"}
            yield await self._not_found(uid, question, hits, cards, state, trace, notes,
                                        offtopic=not is_business(question))
            return

        leaked = self.leak_guard.matches(text)
        trace["guards"] = {"citations_ok": bool(refs), "paid_leak_shingles": leaked}
        yield _step("guards", f"ссылок на источники: {len(raw_refs)}, совпадений с платным: {leaked}",
                    ok=leaked < self.leak_guard.threshold)
        if leaked >= self.leak_guard.threshold:
            log.warning("ответ совпал с закрытым текстом (%d фрагментов) — заменён", leaked)
            trace["decision"] = {"type": "guarded", "reason": "совпадение с текстом закрытого материала"}
            answer = Answer(kind="guarded", text=texts.LEAK_BLOCKED, notes=notes, trace=trace)
            self._apply_recs(answer, [], state, **rec)
            yield await self._finish(uid, question, answer, state, started)
            return

        sources = _numbered_sources(hits, refs) if refs else \
            _listed_sources(hits, raw_refs or list(range(1, min(3, len(hits)) + 1)))
        partial = is_partial(text)
        kind = "partial" if partial else "answer"
        trace["decision"] = {"type": kind}
        answer = Answer(kind=kind, text=text, notes=notes, sources=sources, trace=trace)
        used_hits = [hits[n - 1] for n in (refs or raw_refs or list(range(1, min(3, len(hits)) + 1)))]
        self._apply_recs(answer, used_hits, state, **rec)
        if partial:
            answer.text = offer_expert(answer.text)
            state["expert_question"] = question
            await self._db(repo.add_gap, uid, question, _topics(hits))
        yield await self._finish(uid, question, answer, state, started)

    async def _finish(self, uid: int, question: str, answer: Answer, state: dict, started: float) -> Event:
        answer.trace["total_ms"] = round((time.monotonic() - started) * 1000)
        state["last_question"] = question
        state["last_question_at"] = datetime.now(timezone.utc).isoformat()
        await self._db(repo.save_session, uid, state)
        cache_key = answer.trace.pop("_cache_key", None)
        answer.message_id = await self._db(repo.add_message, uid, "assistant", answer.text, answer.kind, answer.trace)
        if cache_key:
            self.answer_cache.bind(answer.message_id, cache_key)
        await self._track(uid, answer)
        await self._db(repo.add_event, uid, "answer_shown", {
            "kind": answer.kind, "message_id": answer.message_id,
            "materials": [m.item_uid for m in answer.materials], "sources": [s.item_uid for s in answer.sources],
        })
        recs = answer.trace.get("recommendations")
        if recs and answer.materials:
            await self._db(repo.add_event, uid, "reco_shown", {
                "message_id": answer.message_id, "topic": recs.get("topic"),
                "items": [{"uid": m.item_uid, "slot": m.slot, "access": m.access} for m in answer.materials],
            })
            if any(m.slot == "system" for m in answer.materials):
                await self._db(repo.add_event, uid, "paid_slot_shown", {
                    "message_id": answer.message_id, "readiness": recs["commerce"]["readiness"],
                    "balance": recs["balance"]})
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
        # «Близкие материалы» — только с общим значимым словом в названии: лучше без подборки, чем случайная.
        close = [m for m in self._materials(_as_cards(hits) + cards, exclude=set(), limit=10, allow_articles=True)
                 if title_match(question, m.title) and not other_niche(m.title, question)][:3]
        state["expert_question"] = question
        await self._db(repo.add_gap, uid, question, _topics(hits))
        hint = texts.NOT_FOUND_HINT if close else texts.NOT_FOUND_HINT_NO_MATERIALS
        answer = Answer(kind="not_found", text=f"{texts.NOT_FOUND}\n{hint}", notes=notes, trace=trace,
                        materials=close, materials_title="Близкие материалы", links=official_for(question))
        return await self._finish(uid, question, answer, state, started)

    async def _degraded(self, uid: int, question: str, hits: list[Hit], rec: dict, state: dict,
                        trace: dict, notes: list[str], text: str, started: float) -> Event:
        # Без модели некому решить, отвечают ли фрагменты на вопрос, поэтому показываем только те, у которых
        # в названии есть слова вопроса (для длинных вопросов — два слова): «курс биткоина» не получит 6-НДФЛ.
        need = 2 if len(question_roots(question)) >= 4 else 1
        relevant = [h for h in hits if title_overlap(question, f"{h.title} {h.section or ''}") >= need]
        if not relevant:
            trace["decision"] = {"type": "not_found", "reason": "без LLM: найденное не похоже на ответ"}
            return await self._not_found(uid, question, hits, rec["cards"], state, trace, notes,
                                         offtopic=not is_business(question))
        hits = relevant
        top: list[Hit] = []
        for h in hits:
            if h.item_uid not in {x.item_uid for x in top}:
                top.append(h)
        top = top[:3]
        excerpts = [{"n": n, "title": h.title, "section": h.section, "text": best_excerpt(question, h.text)}
                    for n, h in enumerate(top, start=1)]
        sources = [SourceRef(n, h.title, h.url, h.item_type, h.item_uid) for n, h in enumerate(top, start=1)]
        answer = Answer(kind="degraded", text=text, notes=notes, excerpts=excerpts, sources=sources, trace=trace)
        self._apply_recs(answer, top, state, **rec)
        return await self._finish(uid, question, answer, state, started)

    def _apply_recs(self, answer: Answer, used_hits: list[Hit], state: dict, *, question: str, cards: list[Hit],
                    hits: list[Hit], profile: dict, topic: str | None, extra: list[Material] | None) -> None:
        """Рекомендации, кнопка следующего шага и учёт показанного в сессии."""
        state["answers"] = int(state.get("answers", 0)) + 1
        if topic:
            topics = state.setdefault("topics", {})
            topics[topic] = topics.get(topic, 0) + 1
            if len(topics) > 12:
                for old in list(topics)[:-12]:
                    topics.pop(old)
        result = self.recommender.recommend(question, cards, used_hits, profile, state, topic, extra=extra,
                                            exclude={s.item_uid for s in answer.sources})
        answer.materials = result.materials
        answer.trace["recommendations"] = result.trace
        shown = state.setdefault("shown", {})
        for m in result.materials:
            shown[m.item_uid] = state["answers"]
        if len(shown) > 60:
            for old in sorted(shown, key=shown.get)[:-60]:
                shown.pop(old)
        rows: list[list[Button]] = []
        nba = self._next_action(question, hits, topic, state, cited={h.item_uid for h in used_hits})
        if is_tax_topic(question) and (nba is None or nba.action == "rq"):
            # вопрос о налогах → главный следующий шаг: сроки, которые касаются именно вас
            nba = Button("📅 Налоговый календарь", "taxes", "show")
        if nba:
            rows.append([nba])
        # «Напомнить изучить»: открытый рекомендованный материал, иначе главный источник ответа
        top = next(({"uid": m.item_uid, "title": m.title, "url": m.url, "type": m.item_type}
                    for m in result.materials if m.access == "open" and m.url), None) or \
            next(({"uid": s.item_uid, "title": s.title, "url": s.url, "type": s.item_type}
                  for s in answer.sources if s.url), None)
        if top:
            state["rm_material"] = dict(top, title=top["title"][:90])
            if nba and nba.action in ("taxes", "plan"):
                rows[-1].append(Button("⏰ Напомнить изучить", "rmm"))
            else:
                rows.append([Button("⏰ Напомнить изучить", "rmm")])
        if result.paid_shown:
            state["paid_last_answer"] = state["answers"]
            state["paid_topic"] = topic or "_all"
            rows.append([Button("🙅 Не предлагать курсы по этой теме", "nopaid")])
        answer.buttons = rows + answer.buttons

    def _next_action(self, question: str, hits: list[Hit], topic: str | None, state: dict,
                     cited: set[str] | None = None) -> Button | None:
        """Одна главная кнопка следующего шага (Next Best Action). Подсказка «❓ …» — только из материалов,
        на которые опирается ответ: иначе к вопросу о патенте на кофейню попадёт «патент на изобретение»."""
        if cited is not None:
            hits = [h for h in hits if h.item_uid in cited]
        plan = state.get("plan") or {}
        if plan and plan.get("topic") == topic and plan.get("done", 0) < plan.get("total", 0):
            return Button("➡️ Следующий шаг маршрута", "plan", "show")
        if topic and (state.get("topics") or {}).get(topic, 0) >= 2 and plan.get("topic") != topic:
            state["nba_topic"] = topic
            return Button(f"🧭 Маршрут по теме «{topic}»", "plan", "t")
        related = []
        for h in hits:
            section = (h.section or "").strip()
            if not section or len(section) > 60 or section in related:
                continue
            if re.match(r"^(как|что|когда|сколько|какие|какой|какая|зачем|почему|где|кто|можно|нужно|чем)\b",
                        section, re.IGNORECASE) and coverage_text(section, question) < 0.6:
                related.append(section)
        if related:
            state["related_q"] = related[:3]
            text = related[0] if related[0].endswith("?") else related[0] + "?"
            return Button(f"❓ {text}", "rq", "0")
        return None

    async def _make_plan(self, uid: int, topic: str, profile: dict, state: dict) -> AsyncIterator[Event]:
        yield Event("status", text=texts.SEARCHING)
        query = self._personalize(topic, profile, [])
        steps = await self._db(lambda conn: build_plan(self._searcher(conn), self.catalog, query))
        if len(steps) < 2:
            yield await self._info(uid, texts.PLAN_EMPTY)
            return
        topic_title = topic.strip().rstrip("?.!")[:60]
        await self._db(repo.save_plan, uid, topic_title, steps)
        state["plan"] = {"topic": topic_title, "done": 0, "total": len(steps)}
        await self._db(repo.save_session, uid, state)
        await self._db(repo.add_event, uid, "plan_created", {"topic": topic_title, "steps": len(steps)})
        yield await self._plan_answer(uid, {"topic": topic_title, "steps": steps})

    async def _plan_answer(self, uid: int, plan: dict) -> Event:
        steps = plan["steps"]
        done = sum(1 for s in steps if s.get("done"))
        text = texts.PLAN_HEAD.format(topic=plan["topic"]) + "\n" + texts.PLAN_PROGRESS.format(done=done,
                                                                                            total=len(steps))
        rows: list[list[Button]] = []
        nxt = next((i for i, s in enumerate(steps) if not s.get("done")), None)
        if nxt is None:
            text += "\n" + texts.PLAN_DONE_ALL
        else:
            rows.append([Button(f"✅ Шаг {nxt + 1} пройден", "pdone", str(nxt))])
        rows.append([Button("🔄 Новый маршрут", "plan", "new")])
        answer = Answer(kind="plan", text=text, plan=[dict(s) for s in steps], buttons=rows)
        answer.message_id = await self._db(repo.add_message, uid, "assistant", text, "plan")
        await self._track(uid, answer)
        return Event("answer", answer=answer)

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
        cards = searcher.search(" ".join(queries) if len(queries) > 1 else queries[0], final_k=12,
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
_SHARED: dict[str, tuple[Catalog, LeakGuard]] = {}


def _shared_data(pool) -> tuple[Catalog, LeakGuard]:
    """Каталог и проверка на утечку загружаются один раз на версию индекса (несколько ядер в процессе —
    тесты, скрипты — не грузят их заново)."""
    with pool.connection() as conn:
        row = conn.execute("SELECT fingerprint || built_at::text AS v FROM kb.index_meta WHERE id = 1").fetchone()
        key = row["v"] if row else "none"
        if key not in _SHARED:
            _SHARED.clear()
            _SHARED[key] = (Catalog.load(conn), LeakGuard.load(conn))
    return _SHARED[key]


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


def _numbered_sources(hits: list[Hit], refs: list[int]) -> list[SourceRef]:
    """Источники по новым сквозным номерам: refs[i] — исходный фрагмент для номера i + 1."""
    return [SourceRef(i, hits[n - 1].title, hits[n - 1].url, hits[n - 1].item_type, hits[n - 1].item_uid, refs=[i])
            for i, n in enumerate(refs, start=1)]


def _listed_sources(hits: list[Hit], refs: list[int]) -> list[SourceRef]:
    """Источники без номеров в тексте: по одному на материал, по порядку."""
    out: list[SourceRef] = []
    for n in refs:
        h = hits[n - 1]
        if all(s.item_uid != h.item_uid for s in out):
            out.append(SourceRef(len(out) + 1, h.title, h.url, h.item_type, h.item_uid, refs=[]))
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


class AnswerCache:
    """Ответы модели на одинаковые запросы (вопрос, источники, профиль, история) — на сутки, в памяти процесса.
    Проверки ссылок, утечек и рекомендации всё равно выполняются заново."""

    def __init__(self, ttl: int, limit: int = 500):
        self.ttl, self.limit = ttl, limit
        self.items: dict[str, tuple[float, str]] = {}
        self.by_message: dict[int, str] = {}

    def get(self, key: str) -> str | None:
        if self.ttl <= 0:
            return None
        hit = self.items.get(key)
        if not hit or time.monotonic() - hit[0] > self.ttl:
            self.items.pop(key, None)
            return None
        return hit[1]

    def put(self, key: str, text: str) -> None:
        if self.ttl <= 0:
            return
        if len(self.items) >= self.limit:
            self.items.pop(next(iter(self.items)))
        self.items[key] = (time.monotonic(), text)

    def bind(self, message_id: int | None, key: str) -> None:
        """Какой записи кэша соответствует показанное сообщение — чтобы 👎 мог её убрать."""
        if message_id is None or self.ttl <= 0:
            return
        if len(self.by_message) >= self.limit * 4:
            self.by_message.pop(next(iter(self.by_message)))
        self.by_message[message_id] = key

    def forget(self, message_id: int | None) -> None:
        key = self.by_message.pop(message_id, None) if message_id is not None else None
        if key:
            self.items.pop(key, None)


def _cache_key(messages: list) -> str:
    import hashlib
    raw = "\n".join(f"{m.role}:{m.content}" for m in messages)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _replay(text: str, chunk: int = 60):
    """Ответ из кэша печатается так же, как живой, только быстрее."""
    for i in range(0, len(text), chunk):
        yield text[i:i + chunk]
        await asyncio.sleep(0.02)


def _step(name: str, info: str = "", ms: int | None = None, ok: bool = True) -> Event:
    """Шаг построения ответа для живой цепочки в веб-панели (Telegram такие события пропускает)."""
    return Event("step", text=info, data={"step": name, "ms": ms, "ok": ok})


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
            extra = " · ".join(x for x in (m.why, m.price) if x)
            lines.append(f"  • {m.reason}: {m.title}" + (f" — {extra}" if extra else "") + f" — {m.url}")
    for i, s in enumerate(answer.plan, start=1):
        lines.append(f"  {'✅' if s.get('done') else '⬜'} {i}. {s['label']}: {s['title']} — {s['url']}")
    for link in answer.links:
        lines.append(f"  ↗ {link['title']} — {link['url']}")
    for row in answer.buttons:
        lines.append("  " + "  ".join(f"[{b.text}]" for b in row))
    return "\n".join(lines)
