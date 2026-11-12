#!/bin/sh
# Если в смонтированный каталог certs/ положили сертификат — пересобираем набор при старте.
if ls /app/certs/*.cer /app/certs/*.crt /app/certs/*.pem >/dev/null 2>&1; then
  python /app/docker/install_ru_ca.py /app/ca-bundle.pem /app/certs >/dev/null 2>&1 || true
fi
exec "$@"
