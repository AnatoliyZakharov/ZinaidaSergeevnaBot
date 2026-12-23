#!/usr/bin/env bash
# Run as the intended nonroot owner, from a user-controlled staging checkout.
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
[[ $(id -u) != 0 ]] || { echo "Run without sudo, as the staging operator." >&2; exit 1; }
for path in runtime runtime/data runtime/tls runtime/mail runtime/.env runtime/tls/dev.key runtime/tls/dev.crt; do
  [[ ! -L $path ]] || { echo "Refusing symbolic link: $path" >&2; exit 1; }
done
install -d -m 0700 runtime runtime/data runtime/tls runtime/mail
printf 'ZINA_UID=%s\nZINA_GID=%s\n' "$(id -u)" "$(id -g)" > runtime/.env
if [[ ! -e runtime/tls/dev.key && ! -e runtime/tls/dev.crt ]]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
    -keyout runtime/tls/dev.key -out runtime/tls/dev.crt \
    -subj '/CN=127.0.0.1' -addext 'subjectAltName=IP:127.0.0.1' >/dev/null 2>&1
elif [[ ! -f runtime/tls/dev.key || ! -f runtime/tls/dev.crt ]]; then
  echo 'Incomplete existing TLS pair. Move it aside before regeneration.' >&2
  exit 1
fi
chmod 600 runtime/.env runtime/tls/dev.key runtime/tls/dev.crt
openssl x509 -in runtime/tls/dev.crt -noout -fingerprint -sha256
