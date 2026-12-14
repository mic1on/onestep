#!/usr/bin/env bash
set -euo pipefail

container="onestep-http-mysql-demo-$$"
mysql_root_auth="demo-$$-temporary"
database="onestep_demo"

cleanup() {
  docker rm -f "$container" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run -d --name "$container" \
  -e "MYSQL_ROOT_PASSWORD=$mysql_root_auth" \
  -e "MYSQL_DATABASE=$database" \
  -p "127.0.0.1::3306" \
  mysql:8.4 >/dev/null

port=""
for _ in $(seq 1 120); do
  port="$(docker port "$container" 3306/tcp 2>/dev/null | awk -F: 'NR==1 {print $NF}')"
  if [[ -n "$port" ]] && docker exec "$container" mysqladmin ping -h 127.0.0.1 -uroot \
    -p"$mysql_root_auth" --silent >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

if [[ -z "$port" ]] || ! docker exec "$container" mysqladmin ping -h 127.0.0.1 -uroot \
  -p"$mysql_root_auth" --silent >/dev/null 2>&1; then
  echo "temporary MySQL did not become ready" >&2
  docker logs "$container" >&2 || true
  exit 1
fi

export ONESTEP_DEMO_MYSQL_DSN="mysql+asyncmy://root:$mysql_root_auth@127.0.0.1:$port/$database"
uv run --frozen python -m example.http_api_to_mysql.demo
