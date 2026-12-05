#!/usr/bin/env bash
# D12 probe (owner-approved s8, <= 2 HBAR): does Hedera testnet (296) accept a contract creation whose initcode is
# larger than 24 KB through Hashio? Sends dummy creations (STOP + zero padding, so the runtime is empty) from the
# HED_OPS keystore with an explicit gas limit, and records each landed tx and its measured size by script.
# Prints sizes, statuses and tx hashes only.
set -euo pipefail
cd "$(dirname "$0")/../.."
HR=https://testnet.hashio.io/api
KS=(--keystore output/keys/HED_OPS --password-file output/keys/.password)
for N in "$@"; do
  CODE=0x$(python3 -c "print('00'*$N)")
  OUT=$(cast send --rpc-url $HR "${KS[@]}" --gas-limit 400000 --json --create "$CODE" 2>&1) || { echo "$N: send failed: $(echo "$OUT" | tail -1 | cut -c1-200)"; continue; }
  read -r TX ST GAS < <(echo "$OUT" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["transactionHash"], int(d["status"],16) if isinstance(d["status"],str) else d["status"], int(d["gasUsed"],16) if isinstance(d["gasUsed"],str) else d["gasUsed"])')
  echo "$N: status=$ST gasUsed=$GAS tx=$TX"
  script/ops/record.py hedera-testnet "D12 initcode probe $N B" "$TX" initcodeBytes="$N" status="$ST" gasUsed="$GAS"
done
