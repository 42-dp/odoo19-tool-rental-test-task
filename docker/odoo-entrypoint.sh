#!/bin/sh
set -eu

: "${ODOO_ADMIN_PASSWORD:?Set ODOO_ADMIN_PASSWORD}"
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
: "${POSTGRES_USER:?Set POSTGRES_USER}"
: "${ODOO_DB_NAME:?Set ODOO_DB_NAME}"
: "${ODOO_DEFAULT_COUNTRY:=UA}"
: "${ODOO_DEFAULT_LANGUAGE:=uk_UA}"

python3 -c '
import os
from pathlib import Path

source = Path("/etc/odoo/odoo.conf.template").read_text()
values = {
    "__ODOO_ADMIN_PASSWORD__": os.environ["ODOO_ADMIN_PASSWORD"],
    "__DB_HOST__": os.environ.get("HOST", "db"),
    "__DB_USER__": os.environ["POSTGRES_USER"],
    "__DB_PASSWORD__": os.environ["POSTGRES_PASSWORD"],
    "__DB_NAME__": os.environ["ODOO_DB_NAME"],
}
for placeholder, value in values.items():
    source = source.replace(placeholder, value)
target = Path("/tmp/odoo.conf")
target.write_text(source)
target.chmod(0o600)
'
# The official Odoo entrypoint drops privileges to the `odoo` user before
# starting the server, so the generated config must be readable by that user.
chown odoo:odoo /tmp/odoo.conf
export ODOO_RC=/tmp/odoo.conf

# Initialize only a missing or empty database. Odoo's db init command applies
# the country and language before tool-rental/demo records are created. Never
# force-reset an existing database that already contains Odoo or user tables.
database_state="$(python3 -c '
import os
import psycopg2

connection_options = {
    "host": os.environ.get("HOST", "db"),
    "user": os.environ["POSTGRES_USER"],
    "password": os.environ["POSTGRES_PASSWORD"],
    "port": 5432,
}
with psycopg2.connect(dbname="postgres", **connection_options) as connection:
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [os.environ["ODOO_DB_NAME"]])
        database_exists = cursor.fetchone() is not None

if not database_exists:
    print("missing")
else:
    with psycopg2.connect(dbname=os.environ["ODOO_DB_NAME"], **connection_options) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s)", ["public.res_users"])
            odoo_initialized = cursor.fetchone()[0] is not None
            cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = %s)", ["public"])
            has_tables = cursor.fetchone()[0]
    print("initialized" if odoo_initialized else "other" if has_tables else "empty")
')"

if [ "$database_state" = "other" ]; then
    echo "Refusing to initialize $ODOO_DB_NAME: it contains tables but is not an Odoo database." >&2
    exit 1
fi

if [ "$database_state" = "missing" ] || [ "$database_state" = "empty" ]; then
    if [ "${INSTALL_DEMO_DATA:-false}" = "true" ]; then
        /entrypoint.sh odoo db init "$ODOO_DB_NAME" --force --with-demo \
            --country "$ODOO_DEFAULT_COUNTRY" --language "$ODOO_DEFAULT_LANGUAGE"
    else
        /entrypoint.sh odoo db init "$ODOO_DB_NAME" --force \
            --country "$ODOO_DEFAULT_COUNTRY" --language "$ODOO_DEFAULT_LANGUAGE"
    fi
fi

if [ "${INSTALL_DEMO_DATA:-false}" = "true" ]; then
    exec /entrypoint.sh odoo --config=/tmp/odoo.conf --with-demo "$@"
else
    exec /entrypoint.sh odoo --config=/tmp/odoo.conf --without-demo "$@"
fi
