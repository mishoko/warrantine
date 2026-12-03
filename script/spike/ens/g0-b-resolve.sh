#!/usr/bin/env bash
# G0 spike (b) read side: resolve text("warrant"), text("description"), addr() of <name> through the ENSv2 Universal
# Resolver with eth_call only. Usage: script/spike/ens/g0-b-resolve.sh <name> [rpc]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"; cd "$ROOT"
set -a; . ./.env; set +a
NAME="$1"; U="${2:-$ETH_SEPOLIA_RPC_URL}"
UR=0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe
DNS=$(python3 -I -c 'import sys;print("0x"+b"".join(bytes([len(l)])+l.encode() for l in sys.argv[1].split(".")).hex()+"00")' "$NAME")
NODE=$(cast namehash "$NAME")
echo "name $NAME node $NODE block $(cast block-number --rpc-url "$U")"
echo "findResolver: $(cast call $UR 'findResolver(bytes)(address,bytes32,uint256)' $DNS --rpc-url "$U" | tr '\n' ' ')"
for KEY in warrant description; do
  OUT=$(cast call $UR 'resolve(bytes,bytes)(bytes,address)' $DNS $(cast calldata 'text(bytes32,string)' $NODE "$KEY") --rpc-url "$U")
  RAW=$(echo "$OUT" | head -1); RESV=$(echo "$OUT" | tail -1)
  echo "UR text($KEY) = $(cast abi-decode 'f()(string)' $RAW) [resolver $RESV]"
done
OUT=$(cast call $UR 'resolve(bytes,bytes)(bytes,address)' $DNS $(cast calldata 'addr(bytes32)' $NODE) --rpc-url "$U")
echo "UR addr() = $(cast abi-decode 'f()(address)' $(echo "$OUT" | head -1))"
