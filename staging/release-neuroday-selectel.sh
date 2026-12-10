#!/usr/bin/env bash
# Run as staging-admin on Selectel from ~/neuroday-web-test.
set -euo pipefail
umask 077
release=${1:?Pass the full verified GitHub SHA}
[[ "$release" =~ ^[0-9a-f]{40}$ && "$(hostname)" == zina-saas-01 ]]
domain=${NEURODAY_DOMAIN:-}
operator=$(id -un)
if [[ "$operator" == root && "${2:-}" == --root-console ]]; then
  [[ "$domain" == test.neuroday.online ]]
  admin_home=$(getent passwd staging-admin | cut -d: -f6)
  [[ "$admin_home" == /home/staging-admin ]]
  cd "$admin_home/neuroday-web-test"
  [[ -f runtime/data/workspace.sqlite && -f active-release && -f .release.lock ]]
else
  [[ "$operator" == staging-admin && $# == 1 ]]
  cd "$HOME/neuroday-web-test"
fi
[[ -f "releases/$release/staging/compose.yml" ]]
exec 9>.release.lock
flock -n 9
if [[ ! -e runtime ]]; then
  "releases/$release/staging/prepare.sh"
  mv "releases/$release/staging/runtime" runtime
fi
if [[ "$operator" != root ]]; then
  install -d -m 700 runtime/mail
  sudo -v
fi
docker_admin() {
  if [[ "$operator" == root ]]; then
    env "$@"
  else
    sudo "$@"
  fi
}
compose() {
  local revision=$1 mode=$2
  shift 2
  local overlays=(-f "$PWD/releases/$revision/staging/compose.neuroday-selectel.yml")
  if [[ -n "$mode" ]]; then
    overlays+=(-f "$PWD/releases/$revision/staging/compose.neuroday-domain.yml")
  fi
  docker_admin "NEURODAY_DOMAIN=$mode" "NEURODAY_RELEASE=$revision" "NEURODAY_ROOT=$PWD" docker compose \
    -p neuroday-web-test --env-file "$PWD/runtime/.env" \
    -f "$PWD/releases/$revision/staging/compose.yml" "${overlays[@]}" "$@"
}
previous= previous_domain=
[[ ! -f active-release ]] || read -r previous previous_domain < active-release
[[ -z "$previous" || "$previous" =~ ^[0-9a-f]{40}$ ]]
if [[ -n "$domain" ]]; then
  [[ "$domain" == test.neuroday.online && "$previous_domain" == "$domain" ]]
  [[ -n "$previous" && "$previous" != "$release" && -f runtime/data/workspace.sqlite ]]
fi
if [[ -n "$previous" ]]; then
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  backup="/data/pre-update-$stamp.sqlite"
  recovered="/data/pre-update-$stamp-restored.sqlite"
  compose "$previous" "$previous_domain" config --quiet
  if [[ -n "$domain" ]]; then
    prior_container=$(compose "$previous" "$previous_domain" ps -q workspace)
    [[ -n "$prior_container" ]]
    prior_tag="neuroday-web-test:$previous"
    running_image=$(docker_admin docker inspect --type container --format '{{.Image}}' "$prior_container")
    rollback_image=$(docker_admin docker image inspect --format '{{.Id}}' "$prior_tag")
    [[ "$running_image" == "$rollback_image" ]]
  fi
  compose "$previous" "$previous_domain" exec -T workspace python -m staging.backup backup /data/workspace.sqlite "$backup"
  compose "$previous" "$previous_domain" exec -T workspace python -m staging.backup restore "$backup" "$recovered"
  compose "$previous" "$previous_domain" exec -T workspace python -c '
import os, sys
from demo_core import Workspace
from saas_demo import create_app

assert not any(name.startswith(("NEURODAY_GOOGLE_", "NEURODAY_INTEGRATIONS_", "GOOGLE_", "TELEGRAM_", "MYMEET_"))
               for name in os.environ)
domain = sys.argv[2]
create_app(Workspace(sys.argv[1]), "https://" + (domain or "127.0.0.1:8460"),
           private_preview=bool(domain))
' "$recovered" "$previous_domain"
fi
compose "$release" "$domain" build workspace
if [[ -n "$domain" ]]; then
  # Prove the existing image can reopen a copy initialized by the candidate.
  # Use an independently restored copy. The live path is never passed to either probe.
  for revision in "$release" "$previous"; do
    compose "$revision" "$domain" run --rm --no-deps -T --entrypoint python workspace -c '
import sys
from demo_core import Workspace
from saas_demo import create_app
from staging.backup import copy_workspace
from pathlib import Path
from tempfile import TemporaryDirectory

path = sys.argv[1]
if sys.argv[2] == "candidate":
    create_app(Workspace(path), "https://test.neuroday.online", private_preview=True)
else:
    # Preserve the candidate-mutated copy as evidence if the old build fails.
    with TemporaryDirectory() as temporary:
        copy = Path(temporary) / "workspace.sqlite"
        copy_workspace(path, copy)
        create_app(Workspace(copy), "https://test.neuroday.online", private_preview=True)
' "$recovered" "$([[ "$revision" == "$release" ]] && printf candidate || printf rollback)"
  done
fi
if [[ "$operator" != root ]]; then sudo -v; fi
if [[ ! -f runtime/data/workspace.sqlite ]]; then
  compose "$release" "$domain" run --rm --no-deps workspace python -m saas_demo init --db /data/workspace.sqlite
fi
if ! compose "$release" "$domain" up -d --no-build --wait --wait-timeout 90; then
  if [[ -n "$previous" ]]; then
    compose "$previous" "$previous_domain" up -d --no-build --wait --wait-timeout 90
  else
    compose "$release" "$domain" stop workspace
  fi
  exit 1
fi
printf '%s %s\n' "$release" "$domain" > active-release.new
if [[ "$operator" == root ]]; then chown --reference=active-release active-release.new; fi
mv active-release.new active-release
compose "$release" "$domain" ps
