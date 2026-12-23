#!/usr/bin/env bash
# Build the synthetic stand, wait until it is healthy, sign in, copy the database, clean up.
# Needs Docker with Compose on Linux. Refuses to touch an existing stand.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
[[ ! -e runtime ]] || { echo "staging/runtime already exists: check it and move it aside first." >&2; exit 1; }
compose() { docker compose --env-file runtime/.env "$@"; }
finish() {
  status=$?
  if [[ -f runtime/.env ]]; then
    [[ $status == 0 ]] || compose logs --no-color --tail 50 || true
    compose down --timeout 5 || true
  fi
  exit "$status"
}
trap finish EXIT
./prepare.sh
compose build --quiet
compose run --rm --no-deps workspace python -m saas_demo init --db /data/workspace.sqlite --allow-fixtures
compose up -d --no-build --wait --wait-timeout 60

origin=https://127.0.0.1:8443
call() {
  curl --silent --show-error --fail --max-time 10 --cacert runtime/tls/dev.crt \
    -H "Origin: $origin" -H 'Content-Type: application/json' "$@"
}
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
email=container@neuroday.test
challenge=$(call -d "{\"email\":\"$email\"}" "$origin/api/email/code" | field challenge)
code=$(cat runtime/mail/"$email"-*.txt)
linked=$(call -d "{\"email\":\"$email\",\"challenge\":\"$challenge\",\"code\":\"$code\"}" "$origin/api/email/verify" | field linked)
[[ $linked == True ]]
compose exec -T workspace python -m staging.backup backup /data/workspace.sqlite /data/copy.sqlite
compose exec -T workspace python -m staging.backup restore /data/copy.sqlite /data/restored.sqlite
[[ $(compose exec -T workspace id -u) == "$(id -u)" ]]
echo "PASS container: healthy, sign-in, backup and restore"
