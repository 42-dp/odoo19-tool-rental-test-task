#!/bin/sh
set -eu

: "${ODOO_ADMIN_PASSWORD:?Set ODOO_ADMIN_PASSWORD}"
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}"
: "${POSTGRES_USER:?Set POSTGRES_USER}"
: "${ODOO_DB_NAME:?Set ODOO_DB_NAME}"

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
if [ "${INSTALL_DEMO_DATA:-false}" = "true" ]; then
    exec /entrypoint.sh odoo --config=/tmp/odoo.conf --with-demo "$@"
else
    exec /entrypoint.sh odoo --config=/tmp/odoo.conf --without-demo "$@"
fi
