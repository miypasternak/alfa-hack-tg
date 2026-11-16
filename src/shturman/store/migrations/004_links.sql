-- Учёт переходов по ссылкам: каждая ссылка в ответе ведёт через /r/<token> на страницу платформы.
-- Так видно CTR рекомендаций и источников, даже если человек пришёл из Telegram.
CREATE TABLE IF NOT EXISTS app.links (
    token      text PRIMARY KEY,
    user_id    bigint REFERENCES app.users(id) ON DELETE CASCADE,
    message_id bigint,
    url        text NOT NULL,
    item_uid   text,
    kind       text NOT NULL,          -- source | material | plan | official | button
    slot       text,                   -- ступень рекомендации: now | next | system
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS links_user ON app.links (user_id);

CREATE TABLE IF NOT EXISTS app.clicks (
    id    bigserial PRIMARY KEY,
    token text NOT NULL REFERENCES app.links(token) ON DELETE CASCADE,
    ts    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS clicks_ts ON app.clicks (ts);
