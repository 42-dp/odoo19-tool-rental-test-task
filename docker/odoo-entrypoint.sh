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
import re
from pathlib import Path

config_vars = {
    "ODOO_ADMIN_PASSWORD": os.environ["ODOO_ADMIN_PASSWORD"],
    "HOST": os.environ.get("HOST", "db"),
    "POSTGRES_USER": os.environ["POSTGRES_USER"],
    "POSTGRES_PASSWORD": os.environ["POSTGRES_PASSWORD"],
    "ODOO_DB_NAME": os.environ["ODOO_DB_NAME"],
}
for name, value in config_vars.items():
    if "\n" in value or "\r" in value:
        raise SystemExit(f"Invalid newline in {name}")

source = Path("/etc/odoo/odoo.conf.template").read_text()
values = {
    "__ODOO_ADMIN_PASSWORD__": config_vars["ODOO_ADMIN_PASSWORD"],
    "__DB_HOST__": config_vars["HOST"],
    "__DB_USER__": config_vars["POSTGRES_USER"],
    "__DB_PASSWORD__": config_vars["POSTGRES_PASSWORD"],
    "__DB_NAME__": config_vars["ODOO_DB_NAME"],
    "__DB_FILTER__": re.escape(config_vars["ODOO_DB_NAME"]),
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

# Inspect database and module state before deciding whether to initialize.
# Never force-reset an existing database that already contains Odoo or user tables.
db_status="$(python3 -c '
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
    print("missing:false")
else:
    with psycopg2.connect(dbname=os.environ["ODOO_DB_NAME"], **connection_options) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s)", ["public.res_users"])
            odoo_initialized = cursor.fetchone()[0] is not None
            cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = %s)", ["public"])
            has_tables = cursor.fetchone()[0]
            module_installed = False
            if odoo_initialized:
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM ir_module_module WHERE name = %s AND state = %s)",
                    ["tool_rental", "installed"],
                )
                module_installed = cursor.fetchone()[0]
    state = "initialized" if odoo_initialized else "other" if has_tables else "empty"
    installed_flag = "true" if module_installed else "false"
    print(f"{state}:{installed_flag}")
')"

database_state="${db_status%%:*}"
module_installed="${db_status#*:}"

if [ "$database_state" = "other" ]; then
    echo "Refusing to initialize $ODOO_DB_NAME: it contains tables but is not an Odoo database." >&2
    exit 1
fi

demo_flag="--without-demo"
if [ "${INSTALL_DEMO_DATA:-false}" = "true" ]; then
    demo_flag="--with-demo"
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

has_init=false
for arg in "$@"; do
    case "$arg" in
        -i|-i=*|--init|--init=*) has_init=true ;;
    esac
done

if [ "$has_init" = "false" ] && [ "$module_installed" = "false" ]; then
    /entrypoint.sh odoo --config=/tmp/odoo.conf "$demo_flag" \
        --database="$ODOO_DB_NAME" --init=tool_rental --stop-after-init --workers=0
fi

# Ensure wkhtmltopdf resolves assets via internal port 8069 instead of the external nginx URL.
python3 -c '
import os
import psycopg2

with psycopg2.connect(
    host=os.environ.get("HOST", "db"),
    user=os.environ["POSTGRES_USER"],
    password=os.environ["POSTGRES_PASSWORD"],
    dbname=os.environ["ODOO_DB_NAME"],
    port=5432,
) as connection:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", ["public.ir_config_parameter"])
        if cursor.fetchone()[0] is not None:
            cursor.execute(
                """
                INSERT INTO ir_config_parameter (key, value, create_date, write_date)
                VALUES (%s, %s, NOW(), NOW())
                ON CONFLICT (key) DO NOTHING
                """,
                ["report.url", "http://127.0.0.1:8069"],
            )
'

exec /entrypoint.sh odoo --config=/tmp/odoo.conf "$demo_flag" "$@"
