#!/usr/bin/env bash
# Create the folders, test certificate and settings of a synthetic stand.
# Usage: prepare.sh [folder]; the default is staging/runtime.
set -euo pipefail
umask 077
[[ $(id -u) != 0 ]] || { echo "Run without sudo, as an ordinary user." >&2; exit 1; }
(($# <= 1)) || { echo "Pass one folder at most." >&2; exit 1; }
root=${1-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/runtime}
[[ $root == /* ]] || { echo "Pass an absolute path." >&2; exit 1; }
# Compose reads this path from .env and from "source:target": these characters would change its meaning.
[[ $root != *[$'\n\r\t"$#:\\`\'']* && $root != *" " ]] || { echo "Unsupported character in the path." >&2; exit 1; }
for path in "$root" "$root"/{data,tls,mail,.env,tls/dev.key,tls/dev.crt}; do
  [[ ! -L $path ]] || { echo "Refusing symbolic link: $path" >&2; exit 1; }
done
# Only a new or empty folder, or one that this script prepared before: never someone else's .env.
mark='# Neuroday Web synthetic stand'
if [[ -e $root ]]; then
  # An unreadable folder is not an empty one.
  if [[ ! -d $root ]] || ! content=$(ls -A -- "$root") ||
     { [[ -n $content ]] && ! grep -qxF -- "$mark" "$root/.env"; }; then
    echo "Not a stand folder, refusing to change it: $root" >&2
    exit 1
  fi
fi
install -d -m 0700 "$root" "$root/data" "$root/tls" "$root/mail"
printf '%s\nZINA_UID=%s\nZINA_GID=%s\nZINA_RUNTIME=%s\n' "$mark" "$(id -u)" "$(id -g)" "$root" > "$root/.env"
if [[ ! -e $root/tls/dev.key && ! -e $root/tls/dev.crt ]]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
    -keyout "$root/tls/dev.key" -out "$root/tls/dev.crt" \
    -subj '/CN=127.0.0.1' -addext 'subjectAltName=IP:127.0.0.1' >/dev/null 2>&1
elif [[ ! -f $root/tls/dev.key || ! -f $root/tls/dev.crt ]]; then
  echo 'Incomplete existing TLS pair. Move it aside before regeneration.' >&2
  exit 1
fi
chmod 600 "$root/.env" "$root/tls/dev.key" "$root/tls/dev.crt"
