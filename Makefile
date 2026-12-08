.PHONY: up down logs test

up:
	docker compose up -d

down:
	docker compose down

logs:
	docker compose logs -f --tail=200

test:
	@set -eu; \
	docker compose up -d db; \
	cleanup() { rc=$$?; docker compose exec -T db sh -c 'dropdb --if-exists -U "$$POSTGRES_USER" tool_rental_test' || true; exit $$rc; }; \
	trap cleanup EXIT; \
	docker compose exec -T db sh -c 'dropdb --if-exists -U "$$POSTGRES_USER" tool_rental_test'; \
	docker compose run --rm -e INSTALL_DEMO_DATA=false odoo --database=tool_rental_test --db-filter='^tool_rental_test$$' --init=tool_rental --test-enable --test-tags=/tool_rental --stop-after-init --workers=0
