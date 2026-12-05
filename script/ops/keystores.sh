#!/usr/bin/env bash
# One-time: imports each key in .env into an encrypted keystore under output/keys/ (gitignored, mode 700), with one
# random password file (mode 600), so long-running agents pass `--keystore --password-file` to cast instead of a raw
# key. Prints names and addresses only. Idempotent: an existing keystore is kept.
set -euo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a
D=output/keys; mkdir -p "$D"; chmod 700 "$D"
PW="$D/.password"
[ -f "$PW" ] || { (umask 177; openssl rand -hex 32 > "$PW"); }
imp() {  # name, env var holding the key
  local n=$1 v=$2 k; k="${!v:-}"
  [ -n "$k" ] || { echo "skip $n (no $v)"; return; }
  [[ "$k" == 0x* ]] || k="0x$k"
  if [ ! -f "$D/$n" ]; then
    cast wallet import "$n" --keystore-dir "$D" --private-key "$k" --unsafe-password "$(cat "$PW")" > /dev/null
    chmod 600 "$D/$n"
  fi
  echo "$n $(cast wallet address --keystore "$D/$n" --password-file "$PW")"
}
imp DEPLOYER DEPLOYER_PK
imp RELAYER RELAYER_PK
imp SEP_CURATOR1 SEP_CURATOR1_PK
imp SEP_CURATOR2 SEP_CURATOR2_PK
imp HED_OPS HEDERA_EVM_ADDRESS_PK
imp HED_CURATOR1 HED_CURATOR1_PK
imp HED_CURATOR2 HED_CURATOR2_PK
imp HED_CURATOR3 HED_CURATOR3_PK
imp HED_ALLOCATOR HED_ALLOCATOR_PK
imp HED_FALLBACK HEDERA_EVM_ADDRESS_PK_FALLBACK
