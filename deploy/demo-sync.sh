#!/usr/bin/env bash
# Demo / local CD (ADR 0037) — fast-forward this checkout to origin/main and
# rebuild the production on-prem compose stack from that commit.
#
# Same shape as a customer install (SPA + API + migrate, DEPLOYMENT_MODE=onprem)
# but images are built here. This does not pull GitHub Release assets or the
# floating GHCR `onprem` tag. Do not use it to upgrade a versioned install.
#
#   ./deploy/demo-sync.sh
#   ./deploy/demo-sync.sh -f docker-compose.external-db.yml
#
# Run it from a dedicated clone. A dirty tracked tree aborts; deploy/.env is
# ignored by git and is kept. WEB_BASE_URL / CORS_ORIGINS live in that .env.
# A tunnel is only needed when Meta must reach this host.
#
# The sha that last built successfully is recorded in deploy/.demo-deployed.
# A run that fast-forwards but fails the build leaves the marker stale, so the
# next run retries the build instead of reporting "nothing to do".
set -euo pipefail

# docker is not on PATH under non-interactive SSH on the Synology.
command -v docker >/dev/null 2>&1 || export PATH="/usr/local/bin:$PATH"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DEPLOYED_FILE="$ROOT/deploy/.demo-deployed"

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "demo-sync: $ROOT is not a git checkout." >&2
  exit 1
fi

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "demo-sync: tracked files are dirty; commit, stash, or reset before updating." >&2
  exit 1
fi

git fetch origin main

if git show-ref --verify --quiet refs/heads/main; then
  git checkout main
  if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
    git merge --ff-only origin/main
  fi
else
  git checkout -b main --track origin/main
fi

head_sha="$(git rev-parse HEAD)"
sha="$(git rev-parse --short "$head_sha")"
if [ -f "$DEPLOYED_FILE" ] && [ "$(cat "$DEPLOYED_FILE")" = "$head_sha" ]; then
  echo "demo-sync: main @ ${sha} already deployed — nothing to do"
  exit 0
fi

echo "demo-sync: building on-prem stack from main @ ${sha}"

cd "$ROOT/deploy"
# "$@" are Compose global options (-f, --env-file) and must precede `up`.
# Gate the rebuild: a broken compose on main must fail here, not mid-deploy.
if ! docker compose "$@" config -q; then
  echo "demo-sync: compose failed validation — aborting, stack left untouched" >&2
  exit 1
fi
docker compose "$@" up -d --build
echo "$head_sha" > "$DEPLOYED_FILE"
