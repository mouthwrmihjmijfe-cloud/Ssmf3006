#!/bin/sh
set -e

APP_PORT="${PORT:-8080}"
sed "s|PORT_PLACEHOLDER|${APP_PORT}|g" config.template.json > /tmp/config.json

exec ./xray run -c /tmp/config.json
