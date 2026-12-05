// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {console2} from "forge-std/console2.sol";
import {Vm} from "forge-std/Vm.sol";
import {HederaBase} from "../../test/hedera/HederaBase.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../src/interfaces/IERC8004.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {WarrantFund} from "../../src/hedera/WarrantFund.sol";
import {HederaWarrant} from "../../src/hedera/HederaWarrant.sol";
import {OracleSwap} from "../../src/hedera/OracleSwap.sol";
import {FundClock} from "../../src/hedera/FundClock.sol";
import {TUSD} from "../../src/hedera/TUSD.sol";
import {Terms} from "../../src/hedera/IHedera.sol";
import {HssMock} from "../../test/hedera/HssMock.sol";

/// @notice PLAN ONLY (never broadcast): the 296 deploy of GF (spec §4.3 item 2, item 12, decision 26), simulated on a
///         fork (`GF_FORK_URL`, normally the anvil fork `script/ops/gf_live.py plan` runs) from the real key addresses.
///         - `GF_MODE=caps`: the fixture's `_measureCaps` on this fork (cold reads, first touch vs registered, proxy
///           surcharge); prints the fork caps (G_REC = 4 x the fork's first validationResponse, before any ratio).
///         - `GF_MODE=deploy`: the whole sequence with the caps, salts and agent ids gf_live.py passes: tUSD, the venue
///           naming the fund's CREATE address, the REAL WarrantFund (its constructor checks the pairing), each bind
///           (validationRequest with the request hash computed here from §3.2, bind, openBook), one honest checkpoint,
///           FundClock, its HBAR, the first outside tick (0x16b etched with the test HSS model), the venue's inventory. Every
///           immutable is read back and checked; the calldata of every send is printed for gf_live.py to replay on the
///           fork at its explicit limit, and later to send. Values are in tinybars (the EVM unit on 296).
contract DeployGF is HederaBase {
    string internal constant REQUEST_URI = "warrantine:bind";
    bytes32 internal constant STEP_FAILED = keccak256("StepFailed(uint256,bytes)");
    bytes32 internal constant CHECKPOINT_FAILED = keccak256("CheckpointFailed(uint256)");
    bytes32 internal constant SCHEDULED = keccak256("Scheduled(uint256,uint256,address)");
    uint256 internal constant HSS_RESCHEDULE = 1_507_879; // G0 live kick gas (audits/g0/hedera.json hss)

    address internal ops;
    uint256 internal n0; // OPS's nonce before stage 2: tUSD n0, venue n0+1, fund n0+2, checkpoint n0+3, FundClock n0+4
    address internal allocator;
    address[3] internal cur;
    uint256[3] internal aid;
    bytes32[3] internal salt;
    uint256 internal gPost;
    uint256 internal cFrame;
    uint256 internal endTime;
    uint256 internal gasLimit;
    uint256 internal grace;

    TUSD internal t;
    OracleSwap internal v;
    WarrantFund internal f;
    HederaWarrant internal w;
    FundClock internal clk;

    /// The fixture's setUp (test agents, the harness) is not run here.
    function setUp() public override {}

    function run() external {
        vm.createSelectFork(vm.envString("GF_FORK_URL"));
        console2.log("PLAN_BLOCK", block.number);
        console2.log("PLAN_TIMESTAMP", block.timestamp);
        console2.log("PLAN_CHAINID", block.chainid);
        if (keccak256(bytes(vm.envString("GF_MODE"))) == keccak256("caps")) {
            _measureCaps();
            console2.log("CAPS_G_ID", G_ID);
            console2.log("CAPS_G_VAL", G_VAL);
            console2.log("CAPS_G_FEED", G_FEED);
            console2.log("CAPS_G_REC_FORK", G_REC);
            return;
        }
        _inputs();
        _deployPair();
        _checkImmutables();
        for (uint256 i; i < 3; ++i) {
            _bind(i);
        }
        _checkpoint();
        _clock();
        _stock();
        console2.log("PLAN_OK 1");
    }

    // ------------------------------------------------------------------ inputs (never typed: gf_live.py passes them)

    function _inputs() internal {
        ops = vm.envAddress("GF_OPS");
        allocator = vm.envAddress("GF_ALLOCATOR");
        for (uint256 i; i < 3; ++i) {
            cur[i] = vm.envAddress(string.concat("GF_CURATOR", vm.toString(i)));
            aid[i] = vm.envUint(string.concat("GF_AGENT_ID", vm.toString(i)));
            salt[i] = vm.envBytes32(string.concat("GF_SALT", vm.toString(i)));
            require(IIdentityRegistry(address(IDENTITY)).ownerOf(aid[i]) == cur[i], "the curator key owns its agent");
            require(IDENTITY.getAgentWallet(aid[i]) == cur[i], "the curator key is its agent's wallet");
        }
        (G_ID, G_VAL, G_FEED, G_REC) =
            (vm.envUint("GF_G_ID"), vm.envUint("GF_G_VAL"), vm.envUint("GF_G_FEED"), vm.envUint("GF_G_REC"));
        (gPost, cFrame) = (vm.envUint("GF_G_POST"), vm.envUint("GF_C_FRAME"));
        endTime = vm.envUint("GF_END_TIME");
        (gasLimit, grace) = (vm.envUint("GF_GAS_LIMIT"), vm.envUint("GF_GRACE"));
        // the pre-registered values equal the values every GF test ran with (the fixture's constants)
        require(vm.envUint("GF_MAX_PRICE_AGE") == MAX_PRICE_AGE, "maxPriceAge");
        require(vm.envUint("GF_CHECK_INTERVAL") == CHECK_INTERVAL, "CHECK_INTERVAL");
        require(vm.envUint("GF_MAX_NOTIONAL") == MAX_NOTIONAL, "maxNotional");
        require(vm.envUint("GF_CAP") == CAP, "CAP");
        require(vm.envUint("GF_C_STEP") == C_STEP, "C_STEP");
        require(gPost == DEFAULT_G_POST && cFrame == DEFAULT_C_FRAME, "G_POST and C_FRAME are the fixture's");
        require(FEED.code.length > 0 && address(IDENTITY).code.length > 0 && address(VALIDATION).code.length > 0, "code");
        vm.deal(ops, 1e30); // fees and values on the fork only
        for (uint256 i; i < 3; ++i) {
            vm.deal(cur[i], 1e30);
        }
    }

    // ------------------------------------------------------------------ stages 2-4: tUSD, the venue, the fund

    function _deployPair() internal {
        uint256 n = vm.getNonce(ops);
        n0 = n;
        console2.log("PLAN_OPS_NONCE", n);
        address predicted = vm.computeCreateAddress(ops, n + 2);
        bytes memory iT = abi.encodePacked(type(TUSD).creationCode, abi.encode(ops, vm.envUint("GF_SUPPLY")));
        bytes memory iV = abi.encodePacked(
            type(OracleSwap).creationCode,
            abi.encode(predicted, FEED, vm.computeCreateAddress(ops, n), ops, MAX_PRICE_AGE, endTime, G_FEED)
        );
        vm.startPrank(ops);
        t = TUSD(_create(iT, "TUSD"));
        require(address(t) == vm.computeCreateAddress(ops, n), "tUSD at OPS nonce n");
        v = OracleSwap(_create(iV, "VENUE"));
        require(address(v) == vm.computeCreateAddress(ops, n + 1), "venue at OPS nonce n+1");
        bytes memory iF = abi.encodePacked(type(WarrantFund).creationCode, abi.encode(_cfg()));
        f = WarrantFund(payable(_create(iF, "FUND")));
        vm.stopPrank();
        require(address(f) == predicted, "fund at the predicted address");
        w = f.WARRANT();
        require(address(w) == vm.computeCreateAddress(address(f), 1), "the warrant is the fund's first create");
        console2.log("PLAN_FUND_CREATION_SIZE", iF.length);
        console2.log("PLAN_WARRANT", address(w));
    }

    function _cfg() internal view returns (WarrantFund.Config memory c) {
        uint256[] memory a = new uint256[](3);
        (a[0], a[1], a[2]) = (aid[0], aid[1], aid[2]);
        c = WarrantFund.Config({
            identity: address(IDENTITY),
            validation: address(VALIDATION),
            feed: FEED,
            venue: address(v),
            tusd: address(t),
            ops: ops,
            allocator: allocator,
            endTime: endTime,
            maxPriceAge: MAX_PRICE_AGE,
            checkInterval: CHECK_INTERVAL,
            maxNotional: MAX_NOTIONAL,
            gId: G_ID,
            gVal: G_VAL,
            gFeed: G_FEED,
            gRec: G_REC,
            gPost: gPost,
            cFrame: cFrame,
            cStep: C_STEP,
            cap: CAP,
            agentIds: a
        });
    }

    function _create(bytes memory initcode, string memory tag) internal returns (address a) {
        console2.log(string.concat("PLAN_INIT_", tag, " ", vm.toString(initcode)));
        assembly {
            a := create(0, add(initcode, 0x20), mload(initcode))
        }
        require(a != address(0), string.concat("create ", tag));
        console2.log(string.concat("PLAN_ADDR_", tag), a);
        console2.log(string.concat("PLAN_RUNTIME_", tag), a.code.length);
    }

    function _gMin() internal view returns (uint256) {
        return (C_STEP + 4 * (G_ID * 64 / 63 + gPost) + (G_FEED * 64 / 63 + gPost) + (G_REC * 64 / 63 + gPost)) * 64 / 63;
    }

    function _checkImmutables() internal view {
        // the pairing (the constructor checked it too)
        require(v.FUND() == address(f) && v.FEED() == FEED && v.TUSD() == address(t) && v.OPS() == ops, "venue addrs");
        require(v.MAX_PRICE_AGE() == MAX_PRICE_AGE && v.END_TIME() == endTime && v.G_FEED() == G_FEED, "venue values");
        require(v.SPREAD_BPS() == 100, "spread");
        require(f.IDENTITY() == address(IDENTITY) && f.FEED() == FEED && f.VENUE() == address(v), "fund addrs");
        require(f.TUSD() == address(t) && f.OPS() == ops && f.ALLOCATOR() == allocator, "fund roles");
        require(f.END_TIME() == endTime && f.MAX_PRICE_AGE() == MAX_PRICE_AGE, "fund times");
        require(f.CHECK_INTERVAL() == CHECK_INTERVAL && f.MAX_NOTIONAL() == MAX_NOTIONAL && f.CAP() == CAP, "fund values");
        require(f.G_ID() == G_ID && f.G_FEED() == G_FEED && f.G_MIN() == _gMin(), "fund caps");
        uint256[3] memory ids_ = f.agentIds();
        require(ids_[0] == aid[0] && ids_[1] == aid[1] && ids_[2] == aid[2], "agentIds");
        require(address(w.FUND()) == address(f) && w.IDENTITY() == address(IDENTITY), "warrant addrs");
        require(w.VALIDATION() == address(VALIDATION) && w.END_TIME() == endTime, "warrant values");
        require(w.G_ID() == G_ID && w.G_VAL() == G_VAL && w.G_REC() == G_REC, "warrant caps");
        require(w.G_POST() == gPost && w.C_FRAME() == cFrame, "warrant frame");
        require(t.balanceOf(ops) == vm.envUint("GF_SUPPLY") && t.decimals() == 6, "tUSD");
        console2.log("PLAN_G_MIN", f.G_MIN());
    }

    // ------------------------------------------------------------------ stage 5: the binds

    function _gfPolicy() internal view returns (HederaWarrant.Policy memory) {
        return HederaWarrant.Policy({
            fund: address(f),
            venue: address(v),
            priceFeed: FEED,
            maxPriceAge: uint32(MAX_PRICE_AGE),
            maxDrawdownBps: uint16(vm.envUint("GF_MAX_DRAWDOWN_BPS")),
            heartbeat: uint32(vm.envUint("GF_HEARTBEAT")),
            maxNotionalUsd: uint64(MAX_NOTIONAL),
            minTradeInterval: uint32(vm.envUint("GF_MIN_TRADE_INTERVAL")),
            version: 1
        });
    }

    function _bind(uint256 i) internal {
        HederaWarrant.Policy memory p = _gfPolicy();
        bytes32 rh = _rh(w, aid[i], p, salt[i]);
        string memory k = vm.toString(i);
        bytes memory req = abi.encodeCall(IValidationRegistry.validationRequest, (address(w), aid[i], REQUEST_URI, rh));
        bytes memory bnd = abi.encodeCall(HederaWarrant.bind, (aid[i], p, salt[i]));
        bytes memory opn = abi.encodeCall(WarrantFund.openBook, (aid[i]));
        console2.log(string.concat("PLAN_RH_", k, " ", vm.toString(rh)));
        console2.log(string.concat("PLAN_POLICY_HASH ", vm.toString(keccak256(abi.encode(w.POLICY_TYPEHASH(), p)))));
        console2.log(string.concat("PLAN_CALL_REQ_", k, " ", vm.toString(req)));
        console2.log(string.concat("PLAN_CALL_BIND_", k, " ", vm.toString(bnd)));
        console2.log(string.concat("PLAN_CALL_OPEN_", k, " ", vm.toString(opn)));
        _as(cur[i], address(VALIDATION), req, 0, "validationRequest");
        _as(cur[i], address(w), bnd, 0, "bind");
        _as(cur[i], address(f), opn, 0, "openBook");
        Terms memory tm = w.terms(aid[i]);
        require(tm.owner == cur[i] && tm.wallet == cur[i] && tm.requestHash == rh, "terms: keys and hash");
        require(tm.maxDrawdownBps == p.maxDrawdownBps && tm.heartbeat == p.heartbeat, "terms: mandate");
        require(tm.maxNotionalUsd == p.maxNotionalUsd && tm.minTradeInterval == p.minTradeInterval, "terms: trade");
        require(tm.version == 1 && f.book(aid[i]).trader == cur[i], "terms: version, trader");
        (WarrantCore.Status s,,) = w.status(aid[i]);
        console2.log(string.concat("PLAN_STATUS_", k), uint256(s));
    }

    function _as(address from, address to, bytes memory data, uint256 value, string memory what) internal {
        vm.prank(from);
        (bool ok, bytes memory ret) = to.call{value: value}(data);
        if (!ok) {
            console2.logBytes(ret);
            revert(string.concat("simulated send reverts: ", what));
        }
    }

    // ------------------------------------------------------------------ stages 6-9

    function _checkpoint() internal {
        bytes memory cp = abi.encodeCall(WarrantFund.checkpoint, ());
        console2.log(string.concat("PLAN_CALL_CHECKPOINT ", vm.toString(cp)));
        vm.recordLogs();
        vm.prank(ops);
        (bool ok,) = address(f).call{gas: gasLimit - HSS_RESCHEDULE}(cp);
        require(ok, "the honest checkpoint at GAS_LIMIT - HSS_RESCHEDULE");
        require(_count(STEP_FAILED, address(f)) == 0, "no StepFailed");
        require(f.lastCheck() == block.timestamp, "lastCheck");
    }

    function _clock() internal {
        // the fork's 0x16b is a stub whose failing probe burns the forwarded gas (TRAPS); the test model of HSS stands
        // in (its costs are not HSS's, hence the GAS_LIMIT - HSS_RESCHEDULE limit for the fork tick)
        vm.etch(address(0x16b), address(new HssMock()).code);
        // a pranked call bumps no nonce here, but the live checkpoint (stage 6) is OPS's tx at n0+3
        uint256 n = n0 + 4;
        vm.setNonce(ops, uint64(n));
        bytes memory iC = abi.encodePacked(type(FundClock).creationCode, abi.encode(address(f), gasLimit, grace));
        vm.startPrank(ops);
        clk = FundClock(payable(_create(iC, "CLOCK")));
        vm.stopPrank();
        require(address(clk) == vm.computeCreateAddress(ops, n), "clock at OPS nonce");
        require(address(clk.FUND()) == address(f) && clk.INTERVAL() == CHECK_INTERVAL, "clock pairing");
        require(clk.GAS_LIMIT() == gasLimit && clk.GRACE() == grace && clk.nextCheck() == 0, "clock values");
        _as(ops, address(clk), "", vm.envUint("GF_BUDGET"), "clock budget");
        require(address(clk).balance == vm.envUint("GF_BUDGET"), "clock balance");
        bytes memory tk = abi.encodeCall(FundClock.tick, (0));
        console2.log(string.concat("PLAN_CALL_TICK ", vm.toString(tk)));
        vm.recordLogs();
        vm.prank(ops);
        (bool ok,) = address(clk).call{gas: gasLimit - HSS_RESCHEDULE}(tk);
        require(ok, "the first tick at GAS_LIMIT - HSS_RESCHEDULE (0x16b is a stub on the fork)");
        Vm.Log[] memory logs = vm.getRecordedLogs();
        uint256 cf;
        uint256 sc;
        for (uint256 j; j < logs.length; ++j) {
            if (logs[j].emitter == address(clk) && logs[j].topics[0] == CHECKPOINT_FAILED) ++cf;
            if (logs[j].emitter == address(clk) && logs[j].topics[0] == SCHEDULED) ++sc;
        }
        require(cf == 0, "no CheckpointFailed");
        console2.log("PLAN_TICK_SCHEDULED", sc);
    }

    function _stock() internal {
        uint256 h = vm.envUint("GF_H_TINYBAR");
        uint256 tu = vm.envUint("GF_T");
        bytes memory ap = abi.encodeWithSignature("approve(address,uint256)", address(v), tu);
        bytes memory st = abi.encodeCall(OracleSwap.stock, (tu));
        console2.log(string.concat("PLAN_CALL_APPROVE ", vm.toString(ap)));
        console2.log(string.concat("PLAN_CALL_STOCK ", vm.toString(st)));
        // the pairing re-read before any inventory (h-m1)
        require(v.FUND() == address(f) && f.VENUE() == address(v) && address(w.FUND()) == address(f), "pairing");
        _as(ops, address(t), ap, 0, "approve");
        _as(ops, address(v), st, h, "stock");
        require(v.hbarInventory() == h && v.tusdInventory() == tu, "inventory counters");
    }

    function _count(bytes32 topic, address emitter) internal returns (uint256 c) {
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 j; j < logs.length; ++j) {
            if (logs[j].emitter == emitter && logs[j].topics[0] == topic) ++c;
        }
    }
}
