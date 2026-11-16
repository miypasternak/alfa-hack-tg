#!/usr/bin/env bash
# Проверка стенда снаружи: веб-чат отвечает потоком, заголовки безопасности на месте, база не торчит наружу.
#   bash deploy/smoke.sh                 — проверить http://localhost (на самом сервере)
#   bash deploy/smoke.sh https://домен   — проверить по адресу
set -uo pipefail
BASE="${1:-http://localhost}"
ok=0; fail=0
pass() { echo "  ✓ $1"; ok=$((ok + 1)); }
bad()  { echo "  ✗ $1"; fail=$((fail + 1)); }

echo "Стенд: $BASE"
health="$(curl -fsS -m 10 "$BASE/health" 2>/dev/null)" && pass "health: $health" || bad "/health не отвечает"
echo "$health" | grep -q '"llm":null' && bad "LLM не подключена — запустите doctor" || true

page_headers="$(curl -fsSI -m 10 "$BASE/" 2>/dev/null)"
echo "$page_headers" | grep -qi "content-security-policy" && pass "страница и заголовки безопасности" || bad "страница / или заголовки"

sid="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || echo 0123456789abcdef0123456789abcdef)"
stream="$(curl -sS -N -m 120 -X POST "$BASE/api/chat" -H 'Content-Type: application/json' \
          -d "{\"sid\":\"$sid\",\"text\":\"Как открыть ИП онлайн?\"}" 2>/dev/null)"
echo "$stream" | grep -q "^event: answer" && pass "ответ в веб-чате пришёл потоком" || bad "нет ответа от /api/chat"
echo "$stream" | grep -q '"kind": "answer"' && pass "ответ по материалам (со ссылками на источники)" || echo "  • ответ не типа answer — посмотрите его в браузере"

if command -v ss >/dev/null; then
  ss -ltn | grep -qE ':(5432|8080)\s' && bad "порт базы или приложения открыт на хосте" || pass "база и приложение наружу не открыты"
fi

echo "Итог: $ok ок, $fail ошибок"
[ "$fail" -eq 0 ]
