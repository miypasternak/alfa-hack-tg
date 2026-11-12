.PHONY: up down reset logs index stats ask search test bench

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

bench:     ## Сравнение моделей GigaChat на тестовых вопросах
	docker compose run --rm bot python -m shturman.bench

test:
	docker compose run --rm bot python -m pytest -q
