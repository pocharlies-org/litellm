#!/bin/sh
set -eu

exec /app/docker-entrypoint.sh "$@"
