#!/usr/bin/env bash
# G0 spike (b): computed text through the ENSv2 Universal Resolver on a THROWAWAY name (never warrantine.eth).
# Registers g0-test-<rand>.eth (ETHRegistrar, MockUSDC, as internal/tools/ens-register.sh), deploys a UserRegistry
# proxy via VerifiableFactory, attaches it, creates a roleBitmap=0 subname, sets G0ComputedResolver on it.
# Every signed tx: deployer lock + record.py. Prints only public data. State: output/g0-ens/b-state.env
# Usage: script/spike/ens/g0-b-live.sh [label]   (rehearsal: G0_DRY=1 G0_RPC=http://127.0.0.1:8546; nothing recorded)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"; cd "$ROOT"
set -a; . ./.env; set +a
U="${G0_RPC:-$ETH_SEPOLIA_RPC_URL}"; PK="0x${DEPLOYER_PK#0x}"
LOCK="$ROOT/output/deployer.lock"; FL="$ROOT/script/spike/ens/flock.py"; REC="$ROOT/script/ops/record.py"
STATE="$ROOT/output/g0-ens/b-state${G0_DRY:+-dry}.env"; mkdir -p "$(dirname "$STATE")"
REGISTRAR=0xf633e7fc17e2bbe0d0965d18ec1821dcb754a3d3; USDC=0x240b0316df57887dbbe58b586508b19e633a14aa
ETHREG=0xd4ebcbbdf463c9c45784603db0ddd499bc44a8b4; FACTORY=0xda70306c98e97ece36f997a21368e53298572991
USERREG_IMPL=0x9bd8a88719068d09ecee662f36c0e3856708366a; UR=0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe
ADDR=$(cast wallet address --private-key "$PK")
ZERO=0x0000000000000000000000000000000000000000; Z32=0x$(printf '0%.0s' {1..64})
LABEL="${1:-g0-test-$(openssl rand -hex 4)}"; SUB="g0-test-agent1"; DUR=31536000
case "$LABEL" in g0-test-*) ;; *) echo "refusing non g0-test label"; exit 1;; esac
echo "LABEL=$LABEL" > "$STATE"; echo "SUB=$SUB" >> "$STATE"
# tx <purpose> <cast send args...>: lock, send, record, assert success; sets TXH
tx() {
  local purpose="$1"; shift; local out
  out=$(python3 "$FL" "$LOCK" cast send --private-key "$PK" --rpc-url "$U" --json "$@")
  TXH=$(printf '%s' "$out" | python3 -I -c 'import json,sys;print(json.load(sys.stdin)["transactionHash"])')
  local st gas; st=$(printf '%s' "$out" | python3 -I -c 'import json,sys;print(json.load(sys.stdin)["status"])')
  gas=$(printf '%s' "$out" | python3 -I -c 'import json,sys;print(int(json.load(sys.stdin)["gasUsed"],16))')
  if [ -z "${G0_DRY:-}" ]; then python3 "$REC" sepolia "$purpose" "$TXH" spike=g0-ens-b status="$st" gasUsed="$gas"; fi
  echo "  $purpose: $TXH status=$st gas=$gas"
  [ "$st" = "0x1" ] || { echo "FAILED: $purpose"; exit 1; }
}

[ "$(cast call $REGISTRAR 'isAvailable(string)(bool)' "$LABEL" --rpc-url "$U")" = "true" ] || { echo "$LABEL.eth not available"; exit 1; }
PRICE=$(cast call $REGISTRAR 'getRegisterPrice(string,uint64,address)(uint256,uint256)' "$LABEL" $DUR $USDC --rpc-url "$U" | head -1 | awk '{print $1}')
ALLOW=$(cast call $USDC 'allowance(address,address)(uint256)' $ADDR $REGISTRAR --rpc-url "$U" | awk '{print $1}')
echo "label $LABEL.eth price $PRICE (6dp, 1y) allowance $ALLOW"
if [ "$ALLOW" -lt "$PRICE" ]; then tx "g0-ens-b approve MockUSDC to ETHRegistrar" $USDC 'approve(address,uint256)' $REGISTRAR $PRICE; fi
SECRET=0x$(openssl rand -hex 32)
C=$(cast call $REGISTRAR 'makeCommitment(string,address,bytes32,address,address,uint64,bytes32)(bytes32)' "$LABEL" $ADDR $SECRET $ZERO $ZERO $DUR $Z32 --rpc-url "$U")
tx "g0-ens-b commit $LABEL.eth" $REGISTRAR 'commit(bytes32)' $C
sleep 75
tx "g0-ens-b register $LABEL.eth" $REGISTRAR 'register(string,address,bytes32,address,address,uint64,address,bytes32)' "$LABEL" $ADDR $SECRET $ZERO $ZERO $DUR $USDC $Z32
echo "owner: $(cast call $ETHREG 'findOwner(string)(address)' "$LABEL" --rpc-url "$U")"

# UserRegistry proxy: root roles for us = REGISTRAR, SET_PARENT, UNREGISTER, RENEW, SET_SUBREGISTRY, SET_RESOLVER, UPGRADE (+ admins)
ROLES=$(python3 -I -c 'b=[0,8,12,16,20,24,124];r=0
for s in b: r|=(1<<s)|(1<<(s+128))
print(r)')
INIT=$(cast calldata 'initialize((address,uint256)[])' "[($ADDR,$ROLES)]")
SALT=$(python3 -I -c 'import secrets;print(int(secrets.token_hex(32),16))')
UREG=$(cast call $FACTORY 'predictProxyAddress(address,uint256)(address)' $ADDR $SALT --rpc-url "$U")
echo "UREG=$UREG" >> "$STATE"; echo "predicted UserRegistry $UREG"
tx "g0-ens-b deploy UserRegistry proxy for $LABEL.eth" $FACTORY 'deployProxy(address,uint256,bytes)' $USERREG_IMPL $SALT $INIT
LH=$(cast keccak "$LABEL")
tx "g0-ens-b setSubregistry $LABEL.eth" $ETHREG 'setSubregistry(uint256,address)' $LH $UREG
tx "g0-ens-b setParent (canonical) on $LABEL.eth UserRegistry" $UREG 'setParent(address,string)' $ETHREG "$LABEL"

# computed resolver (bytecode from the spike build; no setter, no owner)
BYTECODE=$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["bytecode"]["object"])' output/g0-ens/out/G0ComputedResolver.sol/G0ComputedResolver.json)
tx "g0-ens-b deploy G0ComputedResolver" --create "$BYTECODE"
RES=$(cast receipt "$TXH" contractAddress --rpc-url "$U"); echo "RES=$RES" >> "$STATE"; echo "resolver $RES"

EXP=$(( $(date +%s) + DUR ))
tx "g0-ens-b register subname $SUB.$LABEL.eth roleBitmap=0" $UREG 'register(string,address,address,address,uint256,uint64)' "$SUB" $ADDR $ZERO $ZERO 0 $EXP
tx "g0-ens-b setResolver $SUB.$LABEL.eth -> G0ComputedResolver" $UREG 'setResolver(uint256,address)' $(cast keccak "$SUB") $RES
echo "done; state in $STATE"
