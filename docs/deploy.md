# Стенд на сервере — к финальной защите

На онлайн-этапе развёрнутого стенда нет: решение проверяется локально, одной командой `docker compose up --build` (см. README). Эта инструкция — для финала, где бот @BizHackAI и веб-чат должны работать без нашего компьютера.

Проверено под сервер **2 vCPU / 4 ГБ / 60 ГБ, Debian 12**. Команды на сервере — в `ssh`, на своём компьютере — в PowerShell.

Что получится:
- Telegram-бот работает круглосуточно, без вашего компьютера и VPN;
- веб-чат с панелью «Под капотом» — по адресу `http://IP_СЕРВЕРА/`, а с доменом — по `https://домен/`;
- наружу открыты только порты 80 и 443 (Caddy). База и приложение доступны только внутри сети Docker: это условие организаторов о закрытом доступе к данным.

Индекс строим **у себя** и переносим готовым: на 2 ядрах его построение заняло бы несколько часов.

## 1. На своём компьютере: выгрузка базы с готовым индексом

В папке проекта, где бот уже работает (индекс построен):

```powershell
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --exclude-schema=app -f /tmp/with_index.backup'
docker compose cp db:/tmp/with_index.backup data\alfa_course_with_index.backup
```

В файл попадают дамп платформы и индекс (50–100 МБ). Схема `app` с вашими тестовыми диалогами не выгружается.

**Остановите локального бота перед запуском стенда:** один токен нельзя одновременно опрашивать с двух машин (Telegram отвечает ошибкой `Conflict: terminated by other getUpdates request`).

```powershell
docker compose stop bot
```

## 2. Подготовка сервера

```powershell
ssh root@IP_СЕРВЕРА
```

Дальше — на сервере:

```bash
# Docker и Compose
apt-get update && apt-get install -y ca-certificates curl unzip ufw
curl -fsSL https://get.docker.com | sh

# файл подкачки 2 ГБ — запас памяти на сборку образа и всплески нагрузки
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab

# брандмауэр: только SSH, HTTP и HTTPS
ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable

mkdir -p /opt/bizhackai
exit
```

## 3. Копирование проекта и базы

На своём компьютере, из папки, где лежит архив проекта:

```powershell
scp shturman_final.zip root@IP_СЕРВЕРА:/opt/bizhackai/
scp shturman\data\alfa_course_with_index.backup root@IP_СЕРВЕРА:/opt/bizhackai/
```

На сервере:

```bash
cd /opt/bizhackai && unzip -o shturman_final.zip && mv alfa_course_with_index.backup shturman/data/
cd shturman && cp env.example .env && nano .env
```

В `.env` заполните (сохранение в nano: Ctrl+O, Enter, Ctrl+X):

| Переменная | Значение |
| :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | токен бота |
| `POSTGRES_PASSWORD` | новый длинный пароль |
| `GIGACHAT_CREDENTIALS` | ключ GigaChat |
| `DUMP_FILE` | `alfa_course_with_index.backup` |
| `SITE_ADDRESS` | `:80` — доступ по IP; или домен, например `bizhack.example.ru`, — тогда HTTPS включится сам |
| `DEMO_MODE` | `1` на время защиты (команда `/demo`), иначе `0` |
| `PUBLIC_BASE_URL` | `http://IP_СЕРВЕРА` или `https://ваш.домен` — учёт переходов по ссылкам и кнопка «Под капотом» в боте (только с https) |
| `GIGACHAT_CREDENTIALS_BACKUP` | по желанию: ключ второго аккаунта GigaChat на случай лимита |

## 4. Запуск

```bash
docker compose -f compose.yaml -f compose.prod.yaml up -d --build
docker compose -f compose.yaml -f compose.prod.yaml logs -f bot
```

Первый запуск занимает 10–15 минут: сборка образа, восстановление базы и загрузка модели эмбеддингов (~500 МБ). Индексация пропускается, в логе будет «Индекс актуален». Готово, когда в логе появятся `бот @… запущен` и `веб-чат и панель «Под капотом»`. Выход из логов — Ctrl+C, стенд продолжит работать.

Проверка:

```bash
docker compose -f compose.yaml -f compose.prod.yaml run --rm bot python -m shturman.doctor   # база, GigaChat, Telegram
bash deploy/smoke.sh                                                                         # стенд снаружи
```

Откройте `http://IP_СЕРВЕРА/` и напишите боту `/start`.

## 5. Домен и HTTPS (по желанию)

1. В DNS домена создайте запись `A` → `IP_СЕРВЕРА`.
2. В `.env` укажите `SITE_ADDRESS=ваш.домен`.
3. `docker compose -f compose.yaml -f compose.prod.yaml up -d caddy` — Caddy сам получит сертификат Let's Encrypt.

## Обновление

```bash
cd /opt/bizhackai && unzip -o shturman_final.zip && cd shturman
docker compose -f compose.yaml -f compose.prod.yaml up -d --build
```

Данные (база, профили, напоминания) хранятся в томах Docker и при обновлении не теряются.

## Если что-то не так

| Признак | Что сделать |
| :--- | :--- |
| `Conflict: terminated by other getUpdates request` | Бот с этим токеном запущен где-то ещё — остановите его там |
| Бот отвечает «режим без LLM» | `doctor` покажет причину: ключ, сертификат или сеть до GigaChat |
| Не открывается `http://IP/` | `docker compose -f compose.yaml -f compose.prod.yaml ps` — у `caddy` и `bot` должно быть `running`/`healthy`; `ufw status` — открыты 80 и 443 |
| Мало памяти | `free -h`, `docker stats` — приложение занимает ~1,5 ГБ, база ~0,3 ГБ |
| Нужно начать с чистой базы | `docker compose -f compose.yaml -f compose.prod.yaml down -v` (удалит все данные стенда), затем запуск заново |
