#!/usr/bin/env bash
# Fund the fleet keys from our own accounts (testnet). Prints addresses and tx hashes only.
set -euo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a
h(){ case "$1" in 0x*) echo "$1";; *) echo "0x$1";; esac; }
HR=https://testnet.hashio.io/api
send(){ # chain rpc pk to value purpose
  local tx; tx=$(cast send --rpc-url "$2" --private-key "$(h "$3")" "$4" --value "$5" --json | python3 -c 'import sys,json; d=json.load(sys.stdin); assert d["status"] in ("0x1",1), d["status"]; print(d["transactionHash"])')
  script/ops/record.py "$1" "$6" "$tx" to="$4" value="$5"
}
for N in RELAYER SEP_CURATOR1 SEP_CURATOR2; do
  A=$(grep "^${N}_ADDRESS=" .env | cut -d= -f2)
  [ "$(cast balance "$A" --rpc-url "$ETH_SEPOLIA_RPC_URL")" = "0" ] && send sepolia "$ETH_SEPOLIA_RPC_URL" "$DEPLOYER_PK" "$A" 0.03ether "fund $N"
done
for N in HED_CURATOR1 HED_CURATOR2 HED_CURATOR3 HED_ALLOCATOR; do
  A=$(grep "^${N}_ADDRESS=" .env | cut -d= -f2)
  [ "$(cast balance "$A" --rpc-url $HR)" = "0" ] && send hedera-testnet $HR "$HEDERA_EVM_ADDRESS_PK" "$A" 30ether "fund $N"
done
echo done
