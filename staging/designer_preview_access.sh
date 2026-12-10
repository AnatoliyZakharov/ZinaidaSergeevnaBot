#!/usr/bin/env bash
# Run only on the dedicated domain preview after review and CI.
set -euo pipefail
umask 077
[[ "$(hostname)" == zina-saas-01 && "$(id -u)" == 0 ]]
action=${1:?}
input=${2:?}
base=/home/staging-admin/neuroday-web-test
app=neuroday-web-test-workspace-1
proxy=neuroday-preview-caddy
users="$base/runtime/proxy/neuroday-users"
read -r revision domain < "$base/active-release"
[[ "$revision" =~ ^[0-9a-f]{40}$ && "$domain" == test.neuroday.online ]]
[[ "$(docker inspect --format '{{.Config.Image}} {{.State.Health.Status}}' "$app")" == "neuroday-web-test:$revision healthy" ]]
[[ "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$app")" == "$base/runtime/data" ]]
[[ "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/etc/caddy/neuroday-users"}}{{.Source}}{{end}}{{end}}' "$proxy")" == "$users" ]]
[[ -f "$users" && ! -L "$users" && "$(stat -c '%u:%a' "$users")" == 0:600 ]]
if docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$app" |
  cut -d= -f1 | grep -Eq '^(NEURODAY_(GOOGLE|INTEGRATIONS)|GOOGLE_|TELEGRAM_|MYMEET_|YANDEX_|SMTP_)'; then
  exit 1
fi
exec 9<>"$base/.release.lock"
flock -n 9
[[ -f "$input" && ! -L "$input" && "$(stat -c %a "$input")" == 600 ]]
export DESIGN_INPUT="$input"
export DESIGN_ACTION="$action"
proxy_user=$(python3 -c 'import json, os, re; d=json.load(open(os.environ["DESIGN_INPUT"])); u=d["proxy_user"]; assert re.fullmatch(r"design-review(?:-[a-z0-9]{1,24})?",u); assert d["email"]==u+"@example.test"; assert d["action"]==os.environ["DESIGN_ACTION"]; print(u)')
backup=$(mktemp)
cp -- "$users" "$backup"
trap 'rm -f -- "$backup"' EXIT
reload_proxy() {
  docker exec "$proxy" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || return 1
  if grep -Eq '^[[:space:]]*admin[[:space:]]+off[[:space:]]*$' "$base/runtime/proxy/Caddyfile"; then
    docker restart "$proxy" >/dev/null || return 1
  else
    docker exec "$proxy" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || return 1
  fi
  local code
  for _ in {1..8}; do
    code=$(curl -sS --max-time 3 --resolve "$domain:443:127.0.0.1"       -o /dev/null -w '%{http_code}' "https://$domain/" 2>/dev/null) || code=
    [[ "$code" != 401 ]] || return 0
    sleep 1
  done
  return 1
}
write_proxy() {
  # Caddy binds this individual file, so preserve its inode.
  cat "$1" > "$users"
  if ! reload_proxy; then
    cat "$backup" > "$users"
    reload_proxy || true
    echo "Proxy configuration was not accepted." >&2
    return 1
  fi
}
apply_app() {
  docker exec -i "$app" python -c "$(cat "$(dirname "$0")/designer_preview.py")" < "$input"
}
candidate=$(mktemp)
trap 'rm -f -- "$backup" "$candidate"' EXIT
case "$action" in
  provision)
    if awk -v user="$proxy_user" '$1==user{found=1} END{exit !found}' "$users"; then exit 1; fi
    hash=$(python3 -c 'import json, os; print(json.load(open(os.environ["DESIGN_INPUT"]))["proxy_password"])' |
      docker exec -i "$proxy" caddy hash-password)
    [[ "$hash" == '$2'* || "$hash" =~ ^[A-Za-z0-9+/=]+$ ]]
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    docker exec "$app" python -m staging.backup backup /data/workspace.sqlite "/data/pre-design-review-$stamp.sqlite"
    apply_app
    cat "$users" > "$candidate"
    printf '\n%s %s\n' "$proxy_user" "$hash" >> "$candidate"
    if ! write_proxy "$candidate"; then
      python3 -c 'import json,os; d=json.load(open(os.environ["DESIGN_INPUT"])); print(json.dumps({"action":"revoke","email":d["email"]}))' |
        docker exec -i "$app" python -c "$(cat "$(dirname "$0")/designer_preview.py")"
      exit 1
    fi
    ;;
  revoke)
    apply_app
    awk -v user="$proxy_user" '$1!=user' "$users" > "$candidate"
    write_proxy "$candidate"
    ;;
  *) exit 2 ;;
esac
