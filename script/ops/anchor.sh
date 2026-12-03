#!/usr/bin/env bash
# Anchors a committed record on Sepolia: exactly ONE transaction from the deployer to itself, value 0, whose calldata
# is the file's sha256 (32 bytes). Default: audits/preregistration.json; also used for deviation records
# (audits/deviations/NNN.json). Refuses if that file is already anchored or not committed. Records the transaction
# (audits/runs.json) and writes <file>.anchor.json next to it.
# Usage: anchor.sh [path]
set -euo pipefail
cd "$(dirname "$0")/../.."
P=${1:-audits/preregistration.json}; A="${P%.json}.anchor.json"
[ -f "$P" ] || { echo "no $P"; exit 1; }
[ ! -f "$A" ] || { echo "already anchored: $A"; exit 1; }
git diff --quiet HEAD -- "$P" && git ls-files --error-unmatch "$P" > /dev/null || { echo "$P must be committed first"; exit 1; }
ETH_SEPOLIA_RPC_URL=$(grep -E '^ETH_SEPOLIA_RPC_URL=' .env | cut -d= -f2- | tr -d "\"'")  # only the RPC URL: no key enters the environment
H=$(shasum -a 256 "$P" | cut -d' ' -f1)
ME=$(cast wallet address --keystore output/keys/DEPLOYER --password-file output/keys/.password)
export ETH_RPC_URL="$ETH_SEPOLIA_RPC_URL"  # cast reads it from the environment: the URL never appears in the process list
TX=$(cast send --keystore output/keys/DEPLOYER --password-file output/keys/.password \
      --json "$ME" "0x$H" | python3 -c 'import sys,json; d=json.load(sys.stdin); assert d["status"] in ("0x1",1), d["status"]; print(d["transactionHash"], int(d["blockNumber"],16))')
set -- $TX
python3 script/ops/record.py sepolia "anchor of $P (calldata = its sha256)" "$1" block="$2" sha256="$H" signer=DEPLOYER
printf '{\n "tx": "%s",\n "block": %s,\n "chain": "sepolia",\n "from": "%s",\n "sha256": "%s",\n "file": "%s",\n "commit": "%s"\n}\n' \
  "$1" "$2" "$ME" "$H" "$P" "$(git rev-parse HEAD)" > "$A"
echo "anchored $H in $1 (block $2)"
