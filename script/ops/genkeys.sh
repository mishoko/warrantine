#!/usr/bin/env bash
# Generate the fleet keys into .env (appends only missing names). Prints ADDRESSES only, never keys.
set -euo pipefail
cd "$(dirname "$0")/../.."
touch .env; chmod 600 .env
[ -z "$(tail -c1 .env)" ] || echo >> .env  # a missing final newline once glued RELAYER_PK onto the line before (s1)
for NAME in RELAYER SEP_CURATOR1 SEP_CURATOR2 HED_CURATOR1 HED_CURATOR2 HED_CURATOR3 HED_ALLOCATOR; do
  if ! grep -q "^${NAME}_PK=" .env; then
    J=$(cast wallet new --json)
    PK=$(printf '%s' "$J" | python3 -c 'import sys,json; print(json.load(sys.stdin)[0]["private_key"])')
    AD=$(printf '%s' "$J" | python3 -c 'import sys,json; print(json.load(sys.stdin)[0]["address"])')
    printf '%s_PK=%s\n%s_ADDRESS=%s\n' "$NAME" "$PK" "$NAME" "$AD" >> .env
  fi
  echo "$NAME $(grep "^${NAME}_ADDRESS=" .env | cut -d= -f2)"
done
