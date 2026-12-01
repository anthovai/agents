#!/bin/sh
# The AI service's test instance for an LMS team, on the droplet beside the
# production services and behind the Caddy that is already there.
#
#     scp -r deploy/digitalocean/ai-test root@<droplet>:/opt/kai-ai-test/deploy
#     ssh root@<droplet> "sh /opt/kai-ai-test/deploy/up.sh --key-stdin" < provider-key.txt
#
# What it touches, and what it does not:
#
#   * its own directory (/opt/kai-ai-test), its own container (kai-ai-test)
#     bound to loopback only, and one site block APPENDED to the proxy's
#     Caddyfile under its own host name;
#   * the face service and the agent are not restarted, rebuilt or
#     reconfigured, and no existing Caddyfile line is changed;
#   * the Caddyfile is backed up first, validated before loading, restored if
#     validation fails, and loaded with reload rather than restart.
#
# Running it again updates the code and rebuilds; the caller key is kept.
set -e

DIR="${DIR:-/opt/kai-ai-test}"
REPO="${REPO:-https://github.com/anthovai/agents.git}"
BRANCH="${BRANCH:-master}"
PROXY="${PROXY:-proxy}"
PROXY_NET="${PROXY_NET:-kai-services_default}"
DOMAIN="${DOMAIN:-ai-test.152.42.177.130.sslip.io}"
PORT="${PORT:-18083}"
MODEL="${MODEL:-gpt-4o-mini}"
# The provider key for this instance alone, read from stdin and written only
# into its own mode-600 file. Not read from production's env file: a test
# instance handed to another team should spend on a key that can be capped
# and revoked without touching the production agent. Not taken as an argument
# or variable either: those land in shell history and in `ps` on both ends.
#
#     sh up.sh --key-stdin < provider-key.txt
#
# Given on a later run, it replaces the key in the existing file; without
# --key-stdin the existing key is kept. (Opt-in, because over a plain
# `ssh host "sh up.sh"` stdin is never a terminal and a read would hang.)
TEST_LLM_API_KEY=""
if [ "${1:-}" = "--key-stdin" ]; then
    IFS= read -r TEST_LLM_API_KEY || true
    TEST_LLM_API_KEY="$(printf '%s' "$TEST_LLM_API_KEY" | tr -d '\r \t')"
    # Asked to replace the key and given none: stop, rather than carry on
    # with the old key while the caller believes it was rotated.
    [ -n "$TEST_LLM_API_KEY" ] || { echo "ERROR: --key-stdin given but no key on stdin; nothing changed" >&2; exit 1; }
fi
LLM_BASE_URL="${LLM_BASE_URL:-https://api.openai.com/v1}"
NAME=kai-ai-test
MARK="# --- kai-ai-test (added by ai-test/up.sh) ---"

say()  { printf '\n\033[1m== %s\033[0m\n' "$1"; }
die()  { printf '\n\033[31mERROR: %s\033[0m\n' "$1" >&2; exit 1; }

say "1/5  Code"
mkdir -p "$DIR"
if [ -d "$DIR/src/.git" ]; then
    git -C "$DIR/src" fetch -q origin "$BRANCH"
    git -C "$DIR/src" checkout -q --detach FETCH_HEAD
else
    git clone -q --depth 1 --branch "$BRANCH" "$REPO" "$DIR/src"
fi
echo "  $(git -C "$DIR/src" log -1 --format='%h %s')"

say "2/5  Settings"
ENVF="$DIR/.env"
if [ ! -f "$ENVF" ]; then
    [ -n "$TEST_LLM_API_KEY" ] || die "give a provider key for this instance alone on stdin: sh up.sh --key-stdin < provider-key.txt"
    umask 077
    {
        echo "# Test instance only. Keep off the repository."
        echo "AI_API_KEY=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
        echo "AI_LLM_BASE_URL=$LLM_BASE_URL"
        echo "AI_LLM_MODEL=$MODEL"
        echo "AI_LLM_API_KEY=$TEST_LLM_API_KEY"
        echo "AI_PORT=$PORT"
    } > "$ENVF"
    chmod 600 "$ENVF"
    echo "  written (mode 600): $ENVF"
elif [ -n "$TEST_LLM_API_KEY" ]; then
    umask 077
    tmp="$(mktemp "$DIR/.env.XXXXXX")"
    grep -v '^AI_LLM_API_KEY=' "$ENVF" > "$tmp"
    echo "AI_LLM_API_KEY=$TEST_LLM_API_KEY" >> "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$ENVF"
    echo "  provider key replaced: $ENVF"
else
    echo "  kept: $ENVF"
fi

cat > "$DIR/compose.override.yml" <<YML
# Joins the network the proxy already reaches, so the proxy finds this
# container by name and nothing is published beyond loopback.
services:
  ai-service:
    container_name: $NAME
    networks: [default, proxy]
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "5"}
networks:
  proxy:
    external: true
    name: $PROXY_NET
YML

unset TEST_LLM_API_KEY
say "3/5  Container"
docker compose -p kai-ai-test --env-file "$ENVF" \
    -f "$DIR/src/ai-service/docker-compose.test.yml" -f "$DIR/compose.override.yml" \
    up -d --build 2>&1 | tail -3
i=0
until curl -fsS --max-time 3 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -lt 30 ] || die "not healthy: docker logs $NAME --tail 30"
    sleep 2
done
echo "  healthy on 127.0.0.1:$PORT"

say "4/5  Proxy"
CADDYFILE="$(docker inspect "$PROXY" --format '{{range .Mounts}}{{if eq .Destination "/etc/caddy/Caddyfile"}}{{.Source}}{{end}}{{end}}')"
[ -n "$CADDYFILE" ] && [ -f "$CADDYFILE" ] || die "cannot find the proxy's Caddyfile"
if grep -qF "$MARK" "$CADDYFILE"; then
    echo "  already attached"
else
    BACKUP="${CADDYFILE}.before-ai-test-$(date +%Y%m%d-%H%M%S)"
    cp -p "$CADDYFILE" "$BACKUP"
    echo "  backup: $BACKUP"
    cat >> "$CADDYFILE" <<BLOCK

$MARK
# The AI service's test instance for the LMS team. Its own host name, so no
# other site's block is touched; remove from the marker to the closing brace.
$DOMAIN {
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		Referrer-Policy "no-referrer"
		-Server
	}
	request_body {
		max_size 3MB
	}
	reverse_proxy $NAME:9100 {
		# Above the service's own 300 s model timeout, so the caller gets the
		# service's named 504 rather than the proxy's.
		transport http {
			response_header_timeout 330s
		}
	}
}
BLOCK
    VLOG="$(mktemp)" || die "mktemp failed"
    trap 'rm -f "$VLOG"' EXIT
    if ! docker exec "$PROXY" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >"$VLOG" 2>&1; then
        cp -p "$BACKUP" "$CADDYFILE"
        tail -20 "$VLOG"
        die "validation failed; Caddyfile restored, proxy never reloaded"
    fi
    echo "  validated"
    docker exec "$PROXY" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 \
        || die "reload failed: docker logs $PROXY --tail 30"
    echo "  reloaded"
fi

say "5/5  HTTPS"
i=0
until curl -fsS --max-time 8 "https://$DOMAIN/health" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -lt 24 ] || die "https not answering yet: docker logs $PROXY --tail 40"
    sleep 5
done
echo "  https://$DOMAIN/health -> $(curl -fsS --max-time 8 "https://$DOMAIN/health")"
echo "  caller key: in $ENVF (AI_API_KEY)"
echo "  $(docker ps --format '{{.Names}}' | wc -l) containers running"
