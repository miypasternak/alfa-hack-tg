.PHONY: up down reset logs index stats ask search test

up:        ## Поднять всё: база, восстановление дампа, индексация
	docker compose up --build

down:      ## Остановить
	docker compose down

reset:     ## Полный сброс: удалить базу и кэш моделей
	docker compose down -v

logs:
	docker compose logs -f

index:     ## Пересобрать индекс принудительно
	docker compose run --rm indexer python -m shturman.etl.indexer --force

stats:     ## Отчёт о построенном индексе
	docker compose run --rm indexer python -m shturman.cli stats

ask:       ## make ask Q="как платить налоги ИП на УСН"
	docker compose run --rm indexer python -m shturman.cli ask "$(Q)"

search:    ## make search Q="авансовый платёж УСН"
	docker compose run --rm indexer python -m shturman.cli search "$(Q)"

test:
	docker compose run --rm -e RERANKER_MODEL=none indexer python -m pytest -q
