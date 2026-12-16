#!/usr/bin/env bash
# Disposable Nginx DNS-change smoke using the same installed image. No production binds.
set -Eeuo pipefail

IMAGE=$(docker inspect --format '{{.Image}}' "${1:-nginx}")
TMP=$(mktemp -d)
PREFIX="nginx-dns-smoke-$(basename "$TMP" | tr '[:upper:]' '[:lower:]' | tr -cd '[:alnum:]')"
LABEL="rar-stream-reuse.dns-smoke=$PREFIX"
NET="$PREFIX"
PROXY="$PREFIX-proxy"
A="$PREFIX-a"
B="$PREFIX-b"

cleanup() {
    local rc=$?
    trap - EXIT
    if (( rc != 0 )); then
        docker logs --tail 20 "$PROXY" 2>/dev/null || true
    fi
    for container in "$A" "$B" "$PROXY"; do
        if [[ $(docker inspect -f '{{index .Config.Labels "rar-stream-reuse.dns-smoke"}}' "$container" 2>/dev/null || true) == "$PREFIX" ]]; then
            docker rm -f "$container" >/dev/null || rc=1
        fi
    done
    if [[ $(docker network inspect -f '{{index .Labels "rar-stream-reuse.dns-smoke"}}' "$NET" 2>/dev/null || true) == "$PREFIX" ]]; then
        docker network rm "$NET" >/dev/null || rc=1
    fi
    rm -rf -- "$TMP"
    exit "$rc"
}
trap cleanup EXIT

cat > "$TMP/proxy.conf" <<'EOF'
upstream smoke_dynamic {
    zone smoke_dynamic 64k;
    resolver 127.0.0.11 valid=5s ipv6=off;
    resolver_timeout 2s;
    server fixture-backend:8080 resolve;
}
server {
    listen 8080;
    location / {
        proxy_pass http://smoke_dynamic;
    }
}
EOF
printf 'server { listen 8080; location / { return 200 "one"; } }\n' > "$TMP/a.conf"
printf 'server { listen 8080; location / { return 200 "two"; } }\n' > "$TMP/b.conf"
chmod 644 "$TMP/"*.conf

docker network create --label "$LABEL" "$NET" >/dev/null

run_nginx() {
    local name=$1 cfg=$2
    shift 2
    docker run -d --pull never --name "$name" --label "$LABEL" --network "$NET" \
        --cpus .5 --memory 96m --pids-limit 32 \
        --mount "type=bind,source=$cfg,target=/etc/nginx/conf.d/default.conf,readonly" \
        "$@" --entrypoint nginx "$IMAGE" -g 'daemon off;' >/dev/null
}

run_nginx "$PROXY" "$TMP/proxy.conf" -p 127.0.0.1::8080
docker exec "$PROXY" nginx -t
URL="http://$(docker port "$PROXY" 8080/tcp)/"
STARTED=$(docker inspect -f '{{.State.StartedAt}}' "$PROXY")

wait_body() {
    local expected=$1 body
    for _ in {1..30}; do
        body=$(curl --noproxy '*' -fsS --max-time 2 "$URL" 2>/dev/null || true)
        if [[ "$body" == "$expected" ]]; then
            return
        fi
        sleep 1
    done
    echo "Expected fixture response '$expected' was not received." >&2
    return 1
}

run_nginx "$A" "$TMP/a.conf" --network-alias fixture-backend
wait_body one
old_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$A")
echo "PASS: proxy started before backend; first backend $old_ip"

# Allocate distinct address before removing A to prevent Docker reusing it.
# Both temporarily share the alias; after A removal, only B remains.
run_nginx "$B" "$TMP/b.conf" --network-alias fixture-backend
new_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$B")
[[ -n "$old_ip" && -n "$new_ip" && "$old_ip" != "$new_ip" ]]
docker rm -f "$A" >/dev/null
wait_body two
test "$(docker inspect -f '{{.State.StartedAt}}' "$PROXY")" = "$STARTED"
echo "DNS SMOKE PASS: $old_ip -> $new_ip; no proxy reload or recreation"
