#!/usr/bin/env bash
# Одноразовое восстановление дампа «Альфа-Курса» в базу.
# Запускается в контейнере с PostgreSQL 17: дамп сделан pg_dump 17 (формат 1.16),
# pg_restore 16 и старше его не читает.
set -euo pipefail

export PGHOST="${POSTGRES_HOST:-db}" PGPORT="${POSTGRES_PORT:-5432}"
export PGUSER="${POSTGRES_USER:?}" PGPASSWORD="${POSTGRES_PASSWORD:?}" PGDATABASE="${POSTGRES_DB:?}"
export PGOPTIONS="-c client_min_messages=warning"
DATA_DIR="${DATA_DIR:-/data}"

psql -v ON_ERROR_STOP=1 -q -c 'CREATE EXTENSION IF NOT EXISTS vector' \
     -c 'CREATE SCHEMA IF NOT EXISTS kb' -c 'CREATE SCHEMA IF NOT EXISTS app'

if [ "$(psql -Atc "SELECT to_regclass('public.\"Articles\"') IS NOT NULL")" = "t" ]; then
  echo "[restore] Дамп уже восстановлен — пропускаю."
  exit 0
fi

if [ -n "${DUMP_FILE:-}" ]; then
  DUMP="$DATA_DIR/$DUMP_FILE"
else
  DUMP="$(find "$DATA_DIR" -maxdepth 1 -type f \( -name '*.backup' -o -name '*.dump' \) 2>/dev/null | sort | head -n 1 || true)"
fi

if [ -z "${DUMP:-}" ] || [ ! -f "$DUMP" ]; then
  cat >&2 <<MSG

[restore] ОШИБКА: не найден файл дампа.
  Положите выгрузку «Альфа-Курса» (*.backup) в каталог ./data рядом с compose.yaml
  и запустите снова:  docker compose up --build
  Если файлов несколько, укажите имя в .env:  DUMP_FILE=имя_файла.backup
  Подробнее — README.md, раздел «Быстрый старт».

MSG
  exit 1
fi

echo "[restore] Восстанавливаю $DUMP ..."
# --no-owner/--no-privileges: в дампе роли исходной базы, которых у нас нет.
# Отдельные предупреждения pg_restore не считаем провалом — результат проверяем по факту ниже.
pg_restore --no-owner --no-privileges -d "$PGDATABASE" "$DUMP" \
  || echo "[restore] pg_restore сообщил о предупреждениях (см. выше) — проверяю результат."

ARTICLES="$(psql -Atc "SELECT CASE WHEN to_regclass('public.\"Articles\"') IS NULL THEN 0 ELSE (SELECT count(*) FROM \"Articles\") END")"
if [ "${ARTICLES:-0}" -eq 0 ]; then
  echo "[restore] ОШИБКА: после восстановления таблица \"Articles\" пуста или отсутствует." >&2
  echo "          Проверьте, что файл — выгрузка «Альфа-Курса» в формате pg_dump (custom)." >&2
  exit 1
fi
echo "[restore] Готово: $ARTICLES статей, $(psql -Atc 'SELECT count(*) FROM "Courses"') курсов."
