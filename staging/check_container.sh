#!/usr/bin/env bash
# Build the synthetic stand, wait until it is healthy, sign in, copy the database, clean up.
# Needs Docker with Compose on Linux. Uses its own project name and folder: other stands are not touched.
set -euo pipefail
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")"
# Exported variables win over --env-file: the caller's own stand must not get in.
unset ZINA_UID ZINA_GID ZINA_RUNTIME "${!COMPOSE_@}" "${!GIT_@}"
if (exec 3<>/dev/tcp/127.0.0.1/8443) 2>/dev/null; then
  echo "Port 8443 is busy: another stand is running." >&2
  exit 1
fi
# Bash 3.2 does not stop on a failed [[ ]] by itself.
fail() { echo "FAIL: $1" >&2; exit 1; }
root=
project="neuroday-check-$$-$RANDOM"
compose() { docker compose -f "$PWD/compose.yml" -p "$project" --env-file "$root/.env" "$@"; }
finish() {
  status=$?
  trap - EXIT
  trap '' INT TERM
  if [[ -n $root && -f $root/.env ]]; then
    [[ $status == 0 ]] || compose logs --no-color --tail 50 || true
    if ! compose down --timeout 5 --remove-orphans --rmi local; then
      echo "Cleanup failed: project $project, folder $root" >&2
      exit 1
    fi
  fi
  [[ -z $root ]] || rm -rf -- "$root"
  [[ $status != 0 ]] || echo "PASS container: build context, image, health, sign-in, backup, restore, old session, cleanup"
  exit "$status"
}
trap finish EXIT
root=$(mktemp -d "$PWD/runtime-check.XXXXXXXX")
python3 -I prepare.py "$root"
compose config --format json | python3 -I -c '
import json, os, sys
root = sys.argv[1]
service = json.load(sys.stdin)["services"]["workspace"]
assert service["user"] == f"{os.getuid()}:{os.getgid()}", "unexpected user"
assert {item["source"] for item in service["volumes"]} == {f"{root}/{name}" for name in ("data", "tls", "mail")}, "unexpected mounts"
' "$root"

# prepare.py has already compared the context folder with the commit. Look at both ends too:
# what Docker receives from it and what is in the image. CI leaves uncommitted files in the checkout.
listing() { LC_ALL=C sort > "$root/$1.txt"; [[ -s $root/$1.txt ]] || fail "empty list: $1"; }
only_committed() {
  local extra
  extra=$(LC_ALL=C comm -23 "$root/$1.txt" "$root/commit.txt")
  [[ -z $extra ]] || fail "not from the commit, but in the $1: $extra"
}
git -C .. -c core.quotePath=false ls-tree -r --name-only HEAD | listing commit
printf 'FROM scratch\nCOPY . /\n' > "$root/probe"
cp "$root/context/staging/Dockerfile.dockerignore" "$root/probe.dockerignore"
docker build --quiet -f "$root/probe" --output "type=local,dest=$root/received" "$root/context"
(cd "$root/received" && find . ! -type d | sed 's|^\./||') | listing received
only_committed received

compose build --quiet
compose run --rm --no-deps -T --entrypoint find workspace /app ! -type d | sed 's|^/app/||' | listing image
only_committed image
compose run --rm --no-deps workspace python -m saas_demo init --db /data/workspace.sqlite --allow-fixtures
compose up -d --no-build --wait --wait-timeout 60

origin=https://127.0.0.1:8443
call() {
  curl --silent --show-error --fail --max-time 10 --cacert "$root/tls/dev.crt" \
    -H "Origin: $origin" -H 'Content-Type: application/json' "$@"
}
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
email=container@neuroday.test
challenge=$(call -d "{\"email\":\"$email\"}" "$origin/api/email/code" | field challenge)
code=$(cat "$root/mail/$email"-*.txt)
session=$(call -c "$root/cookies" -d "{\"email\":\"$email\",\"challenge\":\"$challenge\",\"code\":\"$code\"}" "$origin/api/email/verify")
[[ $(field linked <<< "$session") == True ]] || fail "sign-in"
csrf=$(field csrf <<< "$session")
call -b "$root/cookies" -H "X-CSRF-Token: $csrf" -d '{"title":"Synthetic task of the restore check"}' \
  "$origin/api/workspace/create" > /dev/null
[[ $(compose exec -T workspace id -u) == "$(id -u)" ]] || fail "unexpected user in the container"

# The restored copy has the same data, and the old session does not open it.
compose exec -T workspace python -m staging.backup backup /data/workspace.sqlite /data/copy.sqlite
compose exec -T workspace python -m staging.backup restore /data/copy.sqlite /data/restored.sqlite
[[ $(call -b "$root/cookies" "$origin/api/session" | field linked) == True ]] || fail "the session was not valid before the restore"
compose stop --timeout 5 workspace
python3 -I check_restore.py "$root/data/workspace.sqlite" "$root/data/restored.sqlite"
mkdir "$root/data/before"
mv "$root/data/workspace.sqlite"* "$root/data/before/"
mv "$root/data/restored.sqlite" "$root/data/workspace.sqlite"
compose up -d --no-build --wait --wait-timeout 60
[[ $(call -b "$root/cookies" "$origin/api/session" | field linked) == False ]] || fail "the old session opens the restored copy"
