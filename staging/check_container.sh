#!/usr/bin/env bash
# Build the synthetic stand, wait until it is healthy, sign in, copy the database, clean up.
# Needs Docker with Compose on Linux. Uses its own project name and folder: other stands are not touched.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
# Exported variables win over --env-file: the caller's own stand must not get in.
unset ZINA_UID ZINA_GID ZINA_RUNTIME "${!COMPOSE_@}"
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
  [[ $status != 0 ]] || echo "PASS container: build context, health, sign-in, backup and restore, cleanup"
  exit "$status"
}
trap finish EXIT
# Inside staging on purpose: the build context check below must meet a real key.
root=$(mktemp -d "$PWD/runtime-check.XXXXXXXX")
./prepare.sh "$root"
compose config --format json | python3 -I -c '
import json, os, sys
root = sys.argv[1]
service = json.load(sys.stdin)["services"]["workspace"]
assert service["user"] == f"{os.getuid()}:{os.getgid()}", "unexpected user"
assert {item["source"] for item in service["volumes"]} == {f"{root}/{name}" for name in ("data", "tls", "mail")}, "unexpected mounts"
' "$root"

# The real build context may hold only files of the repository.
printf 'FROM scratch\nCOPY . /\n' > "$root/Dockerfile"
cp Dockerfile.dockerignore "$root/Dockerfile.dockerignore"
docker build --quiet -f "$root/Dockerfile" --output "type=local,dest=$root/context" ..
(cd "$root/context" && find . ! -type d | sed 's|^\./||' | LC_ALL=C sort) > "$root/context.txt"
git -C .. ls-files | LC_ALL=C sort > "$root/tracked.txt"
[[ -s $root/context.txt ]] || fail "empty build context"
extra=$(LC_ALL=C comm -23 "$root/context.txt" "$root/tracked.txt")
[[ -z $extra ]] || { printf 'Not from the repository, but in the build context:\n%s\n' "$extra" >&2; exit 1; }

compose build --quiet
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
linked=$(call -d "{\"email\":\"$email\",\"challenge\":\"$challenge\",\"code\":\"$code\"}" "$origin/api/email/verify" | field linked)
[[ $linked == True ]] || fail "sign-in"
compose exec -T workspace python -m staging.backup backup /data/workspace.sqlite /data/copy.sqlite
compose exec -T workspace python -m staging.backup restore /data/copy.sqlite /data/restored.sqlite
[[ $(compose exec -T workspace id -u) == "$(id -u)" ]] || fail "unexpected user in the container"
