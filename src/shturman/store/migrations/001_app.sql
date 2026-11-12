-- Данные помощника. Схема public (дамп) и kb (индекс) здесь не трогаются.
CREATE SCHEMA IF NOT EXISTS app;

CREATE TABLE app.users (
    id             bigserial PRIMARY KEY,
    channel        text NOT NULL,                 -- telegram | web | cli | test
    external_id    text NOT NULL,                 -- id пользователя в канале
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_seen_at   timestamptz NOT NULL DEFAULT now(),
    source_payload text,                          -- откуда пришёл (параметр /start)
    timezone       text NOT NULL DEFAULT 'Europe/Moscow',
    blocked_at     timestamptz,
    UNIQUE (channel, external_id)
);

-- Профиль: одно значение на слот, с источником и уверенностью.
CREATE TABLE app.profile_slots (
    user_id    bigint NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
    slot       text NOT NULL,
    value      text NOT NULL,
    source     text NOT NULL,                     -- onboarding | explicit | inferred | button
    confidence real NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, slot)
);

-- Состояние диалога: отложенный вопрос, число уточнений подряд, варианты кнопок и т. п.
CREATE TABLE app.sessions (
    user_id    bigint PRIMARY KEY REFERENCES app.users(id) ON DELETE CASCADE,
    state      jsonb NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Сообщения хранятся с замаскированными персональными данными.
CREATE TABLE app.messages (
    id         bigserial PRIMARY KEY,
    user_id    bigint NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
    role       text NOT NULL,                     -- user | assistant
    kind       text,                              -- answer | clarify | not_found | degraded | info …
    text       text NOT NULL,
    trace      jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON app.messages (user_id, created_at DESC);

CREATE TABLE app.feedback (
    id         bigserial PRIMARY KEY,
    message_id bigint REFERENCES app.messages(id) ON DELETE CASCADE,
    user_id    bigint NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
    value      smallint NOT NULL,                 -- 1 полезно, -1 не помогло
    reason     text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Заявки: вопрос эксперту, когда ответа в базе нет.
CREATE TABLE app.leads (
    id         bigserial PRIMARY KEY,
    user_id    bigint NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
    kind       text NOT NULL DEFAULT 'expert',
    question   text NOT NULL,                     -- замаскированный текст
    profile    jsonb NOT NULL DEFAULT '{}',       -- только категории профиля
    status     text NOT NULL DEFAULT 'new',
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Вопросы, на которые в базе не нашлось ответа: сигнал редакции платформы.
CREATE TABLE app.kb_gaps (
    id             bigserial PRIMARY KEY,
    user_id        bigint REFERENCES app.users(id) ON DELETE SET NULL,
    query          text NOT NULL,
    nearest_topics text[] NOT NULL DEFAULT '{}',
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- Продуктовые события для метрик.
CREATE TABLE app.events (
    id      bigserial PRIMARY KEY,
    user_id bigint REFERENCES app.users(id) ON DELETE CASCADE,
    name    text NOT NULL,
    props   jsonb NOT NULL DEFAULT '{}',
    ts      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON app.events (name, ts);
