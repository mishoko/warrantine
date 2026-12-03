#!/usr/bin/env bash
# G0 (d) fork checks on an anvil fork of Sepolia: responses, overwrite, unauthorized request, squatting. No live writes.
set -uo pipefail
cd "$(dirname "$0")/../../.."
set -a; . ./.env; set +a
PORT=8547; A=http://127.0.0.1:$PORT
anvil --fork-url "$ETH_SEPOLIA_RPC_URL" --fork-block-number 12265269 --port $PORT --silent --chain-id 11155111 &
AP=$!; trap 'kill $AP' EXIT
for i in $(seq 1 60); do cast chain-id --rpc-url $A >/dev/null 2>&1 && break; sleep 1; done
echo "fork block $(cast block-number --rpc-url $A)"
I=0x8004A818BFB912233c491871b3d84c89A494BD9e; V=0x8004Cb1BF31DAf7788923b405b754f57acEB4272; ID=11552
VAL=0xFE56d7A5b0A749C4A71085AEA1faEd8038B07f7A; SALT=0x7677247afd73bf702b595d705b048bf89788d4097202364cbac89d5706f885ba; RH=0x686d5cdd3f8117fac296789a41924f119c6a015ba7169431e63891d350231234  # the G0 (d) request (audits/g0/sepolia.json)
C2=$SEP_CURATOR2_ADDRESS
ST='getValidationStatus(bytes32)(address,uint256,uint8,bytes32,string,uint256)'
st(){ cast call $V "$ST" $1 --rpc-url $A | tr '\n' ' '; echo; }
sm(){ cast call $V 'getSummary(uint256,address[],string)(uint64,uint8)' $ID "[$VAL]" "$1" --rpc-url $A | tr '\n' ' '; echo; }
imp(){ cast rpc anvil_impersonateAccount $1 --rpc-url $A >/dev/null; cast rpc anvil_setBalance $1 0x56BC75E2D63100000 --rpc-url $A >/dev/null; }
snd(){ local from=$1; shift; cast send --unlocked --from $from "$@" --rpc-url $A --json 2>&1 | python3 -c 'import sys,json
s=sys.stdin.read()
try:
  d=json.loads(s); print("status",d["status"],"gas",int(d["gasUsed"],16))
except Exception: print("REVERT:", s.strip().splitlines()[-1][:220])'; }
echo "== 0. before any response (live request, on the fork)"; st $RH; echo -n "summary(tag ''): "; sm ""
imp $VAL; imp $C2
echo "== 1. validator responds 0, tag warrant:v1, responseHash h1"
H1=$(cast keccak "g0 response 1"); snd $VAL $V 'validationResponse(bytes32,uint8,string,bytes32,string)' $RH 0 "warrantine:g0:resp1" $H1 "warrant:v1"
st $RH; echo -n "summary(tag ''): "; sm ""; echo -n "summary(tag warrant:v1): "; sm "warrant:v1"
echo "== 2. second response overwrites: 0, tag warrant:v1-overwrite, responseHash h2 (a 100 is never posted)"
cast rpc evm_increaseTime 60 --rpc-url $A >/dev/null; cast rpc evm_mine --rpc-url $A >/dev/null
H2=$(cast keccak "g0 response 2"); snd $VAL $V 'validationResponse(bytes32,uint8,string,bytes32,string)' $RH 0 "warrantine:g0:resp2" $H2 "warrant:v1-overwrite"
st $RH; echo -n "summary(tag ''): "; sm ""
echo "== 3. a bare response (0, zero hash, empty tag) reads EXACTLY like no response, except lastUpdate"
cast rpc evm_increaseTime 60 --rpc-url $A >/dev/null; cast rpc evm_mine --rpc-url $A >/dev/null
snd $VAL $V 'validationResponse(bytes32,uint8,string,bytes32,string)' $RH 0 "" 0x0000000000000000000000000000000000000000000000000000000000000000 ""
st $RH; echo -n "summary(tag ''): "; sm ""
echo "== 3b. a non-validator cannot respond"
snd $C2 $V 'validationResponse(bytes32,uint8,string,bytes32,string)' $RH 0 "" 0x0000000000000000000000000000000000000000000000000000000000000000 "warrant:v1"
echo "== 4. non-owner/non-operator cannot file a request for agent $ID"
ATT=0x000000000000000000000000000000000000dEaD; imp $ATT
S4=$(cast keccak "g0 salt 4"); RH4=$(cast keccak $(cast abi-encode 'f(string,uint256,address,address,uint256,bytes32)' "warrantine-g0/test-request" 11155111 $V $VAL $ID $S4))
snd $ATT $V 'validationRequest(address,uint256,string,bytes32)' $VAL $ID "attack" $RH4
echo "   deployer (a non-owner key of ours) too:"; DEP=0x07F30b8e65938aBC2F728878e8AFc51FfEdB8213; imp $DEP
snd $DEP $V 'validationRequest(address,uint256,string,bytes32)' $VAL $ID "attack" $RH4
echo "   positive control: the owner files the same hash"; snd $C2 $V 'validationRequest(address,uint256,string,bytes32)' $VAL $ID "owner" $RH4; st $RH4
echo "   operator path: owner setApprovalForAll(op), op files a fresh hash"
OP=0x000000000000000000000000000000000000bEEF; imp $OP; snd $C2 $I 'setApprovalForAll(address,bool)' $OP true
RH4b=$(cast keccak "g0 op request"); snd $OP $V 'validationRequest(address,uint256,string,bytes32)' $VAL $ID "operator" $RH4b; st $RH4b
echo "== 5. squatting: attacker registers its own agent and files OUR next requestHash first"
S5=$(cast keccak "g0 salt 5"); RH5=$(cast keccak $(cast abi-encode 'f(string,uint256,address,address,uint256,bytes32)' "warrantine-g0/test-request" 11155111 $V $VAL $ID $S5))
snd $ATT $I 'register(string)' "squatter"; AID=$(cast call $I 'balanceOf(address)(uint256)' $ATT --rpc-url $A); echo "   attacker owns $AID agent(s)"
AGID=$(cast logs --rpc-url $A --from-block latest --to-block latest --address $I 'Registered(uint256,string,address)' --json | python3 -c 'import sys,json; print(int(json.load(sys.stdin)[-1]["topics"][1],16))'); echo "   attacker agentId $AGID"
snd $ATT $V 'validationRequest(address,uint256,string,bytes32)' $VAL $AGID "squat" $RH5
echo "   our owner files the squatted hash:"; snd $C2 $V 'validationRequest(address,uint256,string,bytes32)' $VAL $ID "ours" $RH5
echo "   the squatted entry reads:"; st $RH5
echo "   salt + retry:"; S6=$(cast keccak "g0 salt 6"); RH6=$(cast keccak $(cast abi-encode 'f(string,uint256,address,address,uint256,bytes32)' "warrantine-g0/test-request" 11155111 $V $VAL $ID $S6))
snd $C2 $V 'validationRequest(address,uint256,string,bytes32)' $VAL $ID "ours-retry" $RH6; st $RH6
echo "== 6. getValidationStatus on an unknown hash"; cast call $V "$ST" $(cast keccak "never filed") --rpc-url $A 2>&1 | tail -1 | cut -c1-90
