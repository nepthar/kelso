#!/bin/sh
# PROTOTYPE. The bundle's start step: write AdGuard Home's config with the
# admin password from the config secret, hashed with bcrypt. With no
# ADMIN_PASSWORD, the user list is empty (the no login copy).
set -eu
apk add -q --no-cache apache2-utils >/dev/null
if [ -n "${ADMIN_PASSWORD:-}" ]; then
  HASH=$(htpasswd -nbBC 10 "" "$ADMIN_PASSWORD" | tr -d ':\n')
  USERS="users:
  - name: admin
    password: $HASH"
else
  USERS="users: []"
fi
cat > /conf/AdGuardHome.yaml <<YAML
http:
  address: 0.0.0.0:3000
$USERS
dns:
  bind_hosts: [0.0.0.0]
  port: 53
  upstream_dns: [1.1.1.1]
schema_version: 29
YAML
echo "wrote AdGuardHome.yaml"
