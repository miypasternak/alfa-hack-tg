-- Напоминания, налоговый календарь и настройки проактивности.
-- Планировщик берёт из базы всё, у чего next_run_at уже наступил: состояние переживает перезапуск
-- контейнера, а уникальный ключ доставки не даёт отправить одно и то же дважды.

ALTER TABLE app.users
    ADD COLUMN IF NOT EXISTS quiet_start    smallint NOT NULL DEFAULT 22,      -- тихие часы, местное время
    ADD COLUMN IF NOT EXISTS quiet_end      smallint NOT NULL DEFAULT 9,
    ADD COLUMN IF NOT EXISTS proactive_mode text NOT NULL DEFAULT 'mine';      -- mine | weekly | monthly | off

CREATE TABLE IF NOT EXISTS app.reminders (
    id              bigserial PRIMARY KEY,
    user_id         bigint NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
    kind            text NOT NULL,                  -- once | rrule | tax | digest
    title           text NOT NULL,                  -- о чём напомнить (с замаскированными ПДн)
    payload         jsonb NOT NULL DEFAULT '{}',    -- материал, код налогового события, demo …
    rrule           text,                           -- RRULE (RFC 5545) в местном времени пользователя
    start_at        timestamptz NOT NULL,           -- первое срабатывание
    next_run_at     timestamptz,                    -- ближайшее срабатывание; NULL — больше не будет
    status          text NOT NULL DEFAULT 'active', -- active | paused | done | off
    tax_event_code  text,
    ignored_streak  smallint NOT NULL DEFAULT 0,    -- сколько напоминаний подряд остались без реакции
    sent_count      integer NOT NULL DEFAULT 0,
    last_sent_at    timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS reminders_due ON app.reminders (next_run_at) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS reminders_user ON app.reminders (user_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS reminders_tax_once ON app.reminders (user_id, tax_event_code)
    WHERE kind = 'tax';
CREATE UNIQUE INDEX IF NOT EXISTS reminders_digest_once ON app.reminders (user_id) WHERE kind = 'digest';

CREATE TABLE IF NOT EXISTS app.reminder_deliveries (
    id           bigserial PRIMARY KEY,
    reminder_id  bigint NOT NULL REFERENCES app.reminders(id) ON DELETE CASCADE,
    user_id      bigint NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
    scheduled_at timestamptz NOT NULL,              -- на какое срабатывание (ключ идемпотентности)
    sent_at      timestamptz,
    status       text NOT NULL DEFAULT 'claimed',   -- claimed | sent | failed | skipped | merged
    message_id   bigint,                            -- id сообщения в канале (для правки кнопок)
    action       text,                              -- done | snooze | rarer | off — реакция пользователя
    acted_at     timestamptz,
    UNIQUE (reminder_id, scheduled_at)
);
CREATE INDEX IF NOT EXISTS deliveries_user_day ON app.reminder_deliveries (user_id, sent_at);
