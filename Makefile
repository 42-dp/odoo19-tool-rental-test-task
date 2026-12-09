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
	cleanup() { rc=$$?; \
		if docker compose exec -T db sh -c 'dropdb --if-exists -U "$$POSTGRES_USER" "$$1"' sh "$$test_db"; then \
			docker compose run --rm --no-deps --entrypoint sh odoo -c 'case "$$1" in tool_rental_test_*) rm -rf -- "/var/lib/odoo/filestore/$$1" ;; *) echo "Refusing to clean unexpected filestore path: $$1" >&2; exit 1 ;; esac' sh "$$test_db" || true; \
		else \
			echo "Warning: test database cleanup failed; keeping its filestore to avoid data loss." >&2; \
		fi; \
		exit $$rc; \
	}; \
	trap cleanup EXIT; \
	docker compose run --rm -e ODOO_DB_NAME="$$test_db" -e INSTALL_DEMO_DATA=false odoo --database="$$test_db" --db-filter="^$$test_db$$" --init=tool_rental --test-enable --test-tags=/tool_rental --stop-after-init --workers=0
