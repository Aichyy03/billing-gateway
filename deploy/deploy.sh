#!/bin/bash
# Deploy one commit on the server. If it does not become healthy, go back to
# the commit that was running before.
# Usage: deploy.sh <commit>
set -uo pipefail

commit=$1
cd "$(dirname "$0")/.." || exit 1
previous=$(git rev-parse HEAD)

compose() {
  docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml "$@"
}

healthy() {
  for _ in $(seq 30); do
    if compose exec -T api_gateway python -c \
      "import urllib.request as u; u.urlopen('http://localhost:8000/healthz', timeout=3)" \
      2>/dev/null; then
      return 0
    fi
    sleep "${WAIT:-2}"
  done
  return 1
}

# Every step must succeed. Otherwise a failed build would leave the old
# containers running and look like a successful deployment.
start() {
  git checkout --quiet --detach "$1" &&
    compose up --detach --build --remove-orphans &&
    compose restart caddy &&
    healthy
}

# The body is a function, so bash has read all of it before git replaces
# this file during a checkout.
main() {
  if git fetch --quiet origin && start "$commit"; then
    docker image prune --force >/dev/null
    echo "Deployed $commit"
    exit 0
  fi

  echo "Commit $commit could not be deployed. Going back to $previous." >&2
  compose logs --tail 50 api_gateway >&2
  start "$previous" || echo "The previous commit is not healthy either." >&2
  exit 1
}

main
