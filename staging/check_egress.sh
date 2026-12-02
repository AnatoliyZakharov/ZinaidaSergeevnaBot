#!/usr/bin/env bash
# Run only from the selected staging host. Probe routes without credentials or payloads.
set -euo pipefail
for url in https://api.telegram.org/ https://github.com/ https://registry-1.docker.io/v2/ \
  https://www.googleapis.com/ https://sheets.googleapis.com/ https://tasks.googleapis.com/ \
  https://backend.mymeet.ai/ https://stt.api.cloud.yandex.net/ https://cloud-api.yandex.net/v1/telemost-api/conferences; do
  if code=$(curl --silent --show-error --noproxy '*' --output /dev/null --write-out '%{http_code}' \
      --connect-timeout 5 --max-time 10 "$url"); then
    printf '%s HTTP %s\n' "$url" "$code"
  else
    printf '%s connectivity/TLS check failed\n' "$url"
  fi
done
