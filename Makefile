.PHONY: up down logs test

up:
	docker compose up -d

down:
	docker compose down

logs:
	docker compose logs -f --tail=200

test:
	@set -eu; \
	test_db="tool_rental_test_$$(date +%s)_$$$$"; \
	docker compose up -d db; \
	docker compose exec -T db sh -c 'createdb -U "$$POSTGRES_USER" "$$1"' sh "$$test_db"; \
	cleanup() { rc=$$?; docker compose exec -T db sh -c 'dropdb --if-exists -U "$$POSTGRES_USER" "$$1"' sh "$$test_db" || true; exit $$rc; }; \
	trap cleanup EXIT; \
	docker compose run --rm -e ODOO_DB_NAME="$$test_db" -e INSTALL_DEMO_DATA=false odoo --database="$$test_db" --db-filter="^$$test_db$$" --init=tool_rental --test-enable --test-tags=/tool_rental --stop-after-init --workers=0
