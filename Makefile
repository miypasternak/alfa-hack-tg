.PHONY: up down reset logs index stats ask search test bench golden prod prod-logs smoke

up:        ## Поднять всё: база, восстановление дампа, индексация, бот
	docker compose up --build

down:      ## Остановить
	docker compose down

reset:     ## Полный сброс: удалить базу и кэш моделей
	docker compose down -v

logs:
	docker compose logs -f bot

index:     ## Пересобрать индекс принудительно
	docker compose run --rm indexer python -m shturman.etl.indexer --force

stats:     ## Отчёт о построенном индексе
	docker compose run --rm indexer python -m shturman.cli stats

ask:       ## make ask Q="как платить налоги ИП на УСН"
	docker compose run --rm bot python -m shturman.cli ask "$(Q)"

search:    ## make search Q="авансовый платёж УСН"
	docker compose run --rm bot python -m shturman.cli search "$(Q)"

golden:    ## Оценка на эталонном наборе (eval/golden.yaml)
	docker compose run --rm bot python -m shturman.golden

prod:      ## Стенд на сервере: Caddy + приложение (docs/deploy.md)
	docker compose -f compose.yaml -f compose.prod.yaml up -d --build

prod-logs:
	docker compose -f compose.yaml -f compose.prod.yaml logs -f bot caddy

smoke:     ## Проверка стенда снаружи
	bash deploy/smoke.sh

bench:     ## Сравнение моделей GigaChat на тестовых вопросах
	docker compose run --rm bot python -m shturman.bench

test:
	docker compose run --rm bot python -m pytest -q
