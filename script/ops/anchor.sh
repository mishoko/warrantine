#!/usr/bin/env bash
# Anchors audits/preregistration.json on Sepolia (D4): exactly ONE transaction from the deployer to itself, value 0,
# whose calldata is the file's sha256 (32 bytes). Refuses if an anchor is already recorded or the file is not
# committed. Records the transaction (audits/runs.json) and writes audits/preregistration.anchor.json.
set -euo pipefail
cd "$(dirname "$0")/../.."
P=audits/preregistration.json; A=audits/preregistration.anchor.json
[ -f "$P" ] || { echo "no $P"; exit 1; }
[ ! -f "$A" ] || { echo "already anchored: $A"; exit 1; }
git diff --quiet HEAD -- "$P" && git ls-files --error-unmatch "$P" > /dev/null || { echo "$P must be committed first"; exit 1; }
set -a; . ./.env; set +a
H=$(shasum -a 256 "$P" | cut -d' ' -f1)
ME=$(cast wallet address --keystore output/keys/DEPLOYER --password-file output/keys/.password)
TX=$(cast send --rpc-url "$ETH_SEPOLIA_RPC_URL" --keystore output/keys/DEPLOYER --password-file output/keys/.password \
      --json "$ME" "0x$H" | python3 -c 'import sys,json; d=json.load(sys.stdin); assert d["status"] in ("0x1",1), d["status"]; print(d["transactionHash"], int(d["blockNumber"],16))')
set -- $TX
python3 script/ops/record.py sepolia "pre-registration anchor (calldata = sha256 of audits/preregistration.json)" "$1" block="$2" sha256="$H" signer=DEPLOYER
printf '{\n "tx": "%s",\n "block": %s,\n "chain": "sepolia",\n "from": "%s",\n "sha256": "%s",\n "file": "%s",\n "commit": "%s"\n}\n' \
  "$1" "$2" "$ME" "$H" "$P" "$(git rev-parse HEAD)" > "$A"
echo "anchored $H in $1 (block $2)"
