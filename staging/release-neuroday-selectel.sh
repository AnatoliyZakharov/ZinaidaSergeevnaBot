#!/usr/bin/env bash
# Run as staging-admin on Selectel from ~/neuroday-web-test.
set -euo pipefail
umask 077
cd "$HOME/neuroday-web-test"
release=${1:?Pass the full verified GitHub SHA}
[[ "$release" =~ ^[0-9a-f]{40}$ ]]
[[ "$(hostname)" == zina-saas-01 && "$(id -un)" == staging-admin ]]
[[ -f "releases/$release/staging/compose.yml" ]]
exec 9>.release.lock
flock -n 9
if [[ ! -e runtime ]]; then
  "releases/$release/staging/prepare.sh"
  mv "releases/$release/staging/runtime" runtime
fi
install -d -m 700 runtime/mail
sudo -v
compose() {
  local revision=$1 mode=$2
  shift 2
  local overlays=(-f "$PWD/releases/$release/staging/compose.neuroday-selectel.yml")
  if [[ -n "$mode" ]]; then
    overlays+=(-f "$PWD/releases/$release/staging/compose.neuroday-domain.yml")
  fi
  sudo "NEURODAY_DOMAIN=$mode" "NEURODAY_RELEASE=$revision" "NEURODAY_ROOT=$PWD" docker compose \
    -p neuroday-web-test --env-file "$PWD/runtime/.env" \
    -f "$PWD/releases/$revision/staging/compose.yml" "${overlays[@]}" "$@"
}
domain=${NEURODAY_DOMAIN:-}
previous= previous_domain=
[[ ! -f active-release ]] || read -r previous previous_domain < active-release
[[ -z "$previous" || "$previous" =~ ^[0-9a-f]{40}$ ]]
if [[ -n "$previous" ]]; then
  backup="/data/pre-update-$(date -u +%Y%m%dT%H%M%SZ).sqlite"
  compose "$previous" "$previous_domain" exec -T workspace python -m staging.backup backup /data/workspace.sqlite "$backup"
fi
compose "$release" "$domain" build workspace
if [[ ! -f runtime/data/workspace.sqlite ]]; then
  compose "$release" "$domain" run --rm --no-deps workspace python -m saas_demo init --db /data/workspace.sqlite
fi
if ! compose "$release" "$domain" up -d --wait --wait-timeout 90; then
  if [[ -n "$previous" ]]; then
    compose "$previous" "$previous_domain" up -d --no-build --wait --wait-timeout 90
  else
    compose "$release" "$domain" stop workspace
  fi
  exit 1
fi
printf '%s %s\n' "$release" "$domain" > active-release.new
mv active-release.new active-release
compose "$release" "$domain" ps
