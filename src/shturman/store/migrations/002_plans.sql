-- Учебный маршрут пользователя: шаги и отметки о прохождении.
CREATE TABLE app.learning_plans (
    user_id    bigint PRIMARY KEY REFERENCES app.users(id) ON DELETE CASCADE,
    topic      text NOT NULL,
    steps      jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
