// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Test} from "forge-std/Test.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../src/interfaces/IERC8004.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {WarrantFund} from "../../src/hedera/WarrantFund.sol";
import {HederaWarrant} from "../../src/hedera/HederaWarrant.sol";
import {OracleSwap} from "../../src/hedera/OracleSwap.sol";
import {TUSD} from "../../src/hedera/TUSD.sol";
import {Book, Terms} from "../../src/hedera/IHedera.sol";
import {WarrantFundHarness} from "./WarrantFundHarness.sol";

interface IFeed {
    function latestRoundData() external view returns (uint80, int256, uint256, uint256, uint80);
}

/// @notice The GH1 fixture on a fork of Hedera testnet (296): the REAL ERC-8004 Identity and Validation registries and
///         the REAL Chainlink HBAR/USD feed, with tUSD, the venue and the fund (through the test-only harness)
///         deployed in the GH1 item 2 order (venue first, naming the fund's CREATE address).
///         Gas caps: the read caps are 4x the cost measured on this fork in setUp (GH1 item 12's rule); the deploy's
///         caps are measured by `gas_caps.py --chain 296` at GF. G_POST and C_FRAME are test parameters whose
///         adequacy is asserted by cells (T-Q).
abstract contract HederaBase is Test {
    uint256 internal constant DEFAULT_FORK_BLOCK_296 = 43_915_000;

    IIdentityRegistry internal constant IDENTITY = IIdentityRegistry(0x8004A818BFB912233c491871b3d84c89A494BD9e);
    IValidationRegistry internal constant VALIDATION = IValidationRegistry(0x8004Cb1BF31DAf7788923b405b754f57acEB4272);
    address internal constant FEED = 0x59bC155EB6c6C415fE43255aF66EcF0523c92B4a;

    uint256 internal constant MAX_PRICE_AGE = 14_400;
    uint256 internal constant CHECK_INTERVAL = 90 minutes;
    uint256 internal constant MAX_NOTIONAL = 5e6; // $5, 6 dp
    uint256 internal constant RUN = 60 hours;
    uint256 internal constant DEFAULT_G_POST = 40_000;
    uint256 internal constant DEFAULT_C_FRAME = 20_000;
    uint256 internal constant C_STEP = 700_000; // >= 2x the measured worst step(i) (325,319 gas; test_GF_C_STEP_covers_twice_the_measured_worst_step)
    uint256 internal constant CAP = 10e6; // $10 per book (§3.6)
    uint8 internal constant BUY = 0;
    uint8 internal constant SELL = 1;

    address internal OPS = makeAddr("ops");
    address internal ALLOCATOR = makeAddr("allocator");
    address[3] internal CURATOR;

    uint256 internal G_ID;
    uint256 internal G_VAL;
    uint256 internal G_FEED;
    uint256 internal G_REC;
    uint256 internal G_POST; // DEFAULT_G_POST unless GF_G_POST is set (gfd2-4)
    uint256 internal C_FRAME; // DEFAULT_C_FRAME unless GF_C_FRAME is set (gfd2-4)
    uint256 internal END;

    TUSD internal tusd;
    OracleSwap internal venue;
    WarrantFundHarness internal fund;
    HederaWarrant internal hw;
    uint256[3] internal ids;

    function setUp() public virtual {
        vm.createSelectFork("hedera_testnet", vm.envOr("FORK_BLOCK_296", DEFAULT_FORK_BLOCK_296));
        _measureCaps();
        _applyCapOverrides();
        END = block.timestamp + RUN;
        for (uint256 i; i < 3; ++i) {
            CURATOR[i] = makeAddr(string.concat("curator", vm.toString(i)));
            vm.prank(CURATOR[i]);
            ids[i] = IDENTITY.register("warrantine:test-agent");
        }
        (tusd, venue, fund) = _deploy(END);
        hw = fund.WARRANT();
        vm.deal(OPS, 2_000e8);
        vm.startPrank(OPS);
        tusd.approve(address(venue), 30e6);
        venue.stock{value: 900e8}(30e6);
        vm.stopPrank();
    }

    // ------------------------------------------------------------------ deploy (GH1 item 2 order)

    function _config(address venue_, address tusd_, uint256 end) internal view returns (WarrantFund.Config memory c) {
        uint256[] memory a = new uint256[](3);
        (a[0], a[1], a[2]) = (ids[0], ids[1], ids[2]);
        c = WarrantFund.Config({
            identity: address(IDENTITY),
            validation: address(VALIDATION),
            feed: FEED,
            venue: venue_,
            tusd: tusd_,
            ops: OPS,
            allocator: ALLOCATOR,
            endTime: end,
            maxPriceAge: MAX_PRICE_AGE,
            checkInterval: CHECK_INTERVAL,
            maxNotional: MAX_NOTIONAL,
            gId: G_ID,
            gVal: G_VAL,
            gFeed: G_FEED,
            gRec: G_REC,
            gPost: G_POST,
            cFrame: C_FRAME,
            cStep: C_STEP,
            cap: CAP,
            agentIds: a
        });
    }

    function _deploy(uint256 end) internal returns (TUSD t, OracleSwap v, WarrantFundHarness f) {
        t = new TUSD(OPS, 1_000_000e6);
        address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        v = new OracleSwap(predicted, FEED, address(t), OPS, MAX_PRICE_AGE, end, G_FEED);
        f = new WarrantFundHarness(_config(address(v), address(t), end));
        assertEq(address(f), predicted, "fund at the predicted address");
    }

    // ------------------------------------------------------------------ the owner's side of a bind

    function _policy() internal view returns (HederaWarrant.Policy memory) {
        return HederaWarrant.Policy({
            fund: address(fund),
            venue: address(venue),
            priceFeed: FEED,
            maxPriceAge: uint32(MAX_PRICE_AGE),
            maxDrawdownBps: 800,
            heartbeat: 6 hours,
            maxNotionalUsd: uint64(MAX_NOTIONAL),
            minTradeInterval: 30 minutes,
            version: 1
        });
    }

    /// @notice The request hash computed here from spec §3.2 (not by the warrant's own code).
    function _rh(HederaWarrant w, uint256 id, HederaWarrant.Policy memory p, bytes32 salt)
        internal
        view
        returns (bytes32)
    {
        bytes32 ph = keccak256(abi.encode(keccak256("warrantine-v1/hedera-policy"), p));
        return keccak256(
            abi.encode("warrantine-v1/bind", block.chainid, address(w), address(VALIDATION), id, address(p.fund), ph, salt)
        );
    }

    function _salt(uint256 i) internal pure returns (bytes32) {
        return keccak256(abi.encode("salt", i));
    }

    function _file(uint256 i, HederaWarrant.Policy memory p) internal returns (bytes32 rh) {
        rh = _rh(hw, ids[i], p, _salt(i));
        vm.prank(CURATOR[i]);
        VALIDATION.validationRequest(address(hw), ids[i], "warrantine:bind", rh);
    }

    /// @notice File, bind (by the owner) and open the book (by the wallet): our fleet's curator key is both.
    function _bindOpen(uint256 i) internal returns (bytes32 rh) {
        HederaWarrant.Policy memory p = _policy();
        rh = _file(i, p);
        vm.prank(CURATOR[i]);
        hw.bind(ids[i], p, _salt(i));
        vm.prank(CURATOR[i]);
        fund.openBook(ids[i]);
    }

    /// @notice Funds book i with `usd` tUSD through the REAL checkpoint (GF): OPS deposits, the allocator weights
    ///         book i alone, and a checkpoint at a fresh price settles the deposit and mints (§2 steps 0 and 6).
    function _fundBook(uint256 i, uint256 usd) internal {
        _catchUp();
        _deposit(usd);
        _weigh(i);
        uint256 s0 = fund.book(ids[i]).shares;
        fund.checkpoint();
        assertGt(fund.book(ids[i]).shares, s0, "fixture: the checkpoint minted");
    }

    /// @notice What the live clock would have done before a cell funds a book after a long warp: the feed is re-served
    ///         fresh at its current answer (a cell that serves its own price keeps it if fresh), and, if no checkpoint ran
    ///         for 2 x CHECK_INTERVAL (the status would read STALE and refuse weights), one runs with all weights at 0.
    function _catchUp() internal {
        (bool ok, bytes memory r) = FEED.staticcall(abi.encodeWithSignature("latestRoundData()"));
        if (ok && r.length >= 160) {
            (uint80 id, int256 a,, uint256 u,) = abi.decode(r, (uint80, int256, uint256, uint256, uint80));
            if (a > 0 && block.timestamp > u + MAX_PRICE_AGE) {
                uint256 t = block.timestamp;
                vm.mockCall(FEED, abi.encodeWithSignature("latestRoundData()"), abi.encode(id, a, t, t, id));
            }
        }
        uint256 last = fund.lastCheck();
        if (last != 0 ? block.timestamp > last + 2 * CHECK_INTERVAL : block.timestamp > 2 * CHECK_INTERVAL + _firstBind()) {
            vm.prank(ALLOCATOR);
            fund.setWeights(new uint16[](3));
            fund.checkpoint();
        }
    }

    /// @notice The earliest bindTime among the three slots (0 if none is bound).
    function _firstBind() internal view returns (uint256 first) {
        for (uint256 k; k < 3; ++k) {
            uint256 bt = hw.terms(ids[k]).bindTime;
            if (bt != 0 && (first == 0 || bt < first)) first = bt;
        }
    }

    function _deposit(uint256 usd) internal {
        vm.startPrank(OPS);
        tusd.approve(address(fund), usd);
        fund.deposit(usd);
        vm.stopPrank();
    }

    /// @notice All weight on book i.
    function _weigh(uint256 i) internal {
        uint16[] memory w = new uint16[](3);
        w[i] = 10_000;
        vm.prank(ALLOCATOR);
        fund.setWeights(w);
    }

    function _trade(uint256 i, uint8 side, uint256 amountIn) internal returns (uint256) {
        vm.prank(CURATOR[i]);
        return fund.trade(ids[i], side, amountIn, 0);
    }

    function _heartbeat(uint256 i) internal {
        vm.prank(CURATOR[i]);
        fund.heartbeat(ids[i]);
    }

    function _book(uint256 i) internal view returns (Book memory) {
        return fund.book(ids[i]);
    }

    function _status(uint256 i) internal view returns (WarrantCore.Status s, uint8 r) {
        (s, r,) = hw.status(ids[i]);
    }

    function _price() internal view returns (uint256 answer, uint256 updatedAt) {
        (, int256 a,, uint256 u,) = IFeed(FEED).latestRoundData();
        return (uint256(a), u);
    }

    // ------------------------------------------------------------------ caps measured on this fork

    /// @dev Mirrors `script/ops/gas_caps.py` (gh1-fix r1 f6): G_ID = 4x max(ownerOf, getAgentWallet) on a registered
    ///      id and G_VAL = 4x getValidationStatus of a filed request, each read measured cold (`_coldCost`) in a
    ///      throwaway branch. The fork's first touch of each contract (every account the read reaches is cold then) is
    ///      also measured, on the fork's agent 1 and an unfiled hash, and the cap covers the larger of the two.
    function _measureCaps() internal {
        G_FEED = 4 * _cost(FEED, abi.encodeCall(IFeed.latestRoundData, ()));
        bytes32 rh = keccak256("warrantine:cap-probe");
        uint256 idFirst = _cost(address(IDENTITY), abi.encodeCall(IIdentityRegistry.getAgentWallet, (1)));
        uint256 valFirst = _cost(address(VALIDATION), abi.encodeCall(IValidationRegistry.getValidationStatus, (rh)), false);
        uint256 snap = vm.snapshotState();
        address probe = makeAddr("probe");
        vm.prank(probe);
        uint256 id = IDENTITY.register("warrantine:cap-probe");
        uint256 gO = _coldCost(address(IDENTITY), abi.encodeCall(IIdentityRegistry.ownerOf, (id)));
        uint256 gW = _coldCost(address(IDENTITY), abi.encodeCall(IIdentityRegistry.getAgentWallet, (id)));
        vm.prank(probe);
        VALIDATION.validationRequest(probe, id, "warrantine:cap-probe", rh);
        uint256 val = _coldCost(address(VALIDATION), abi.encodeCall(IValidationRegistry.getValidationStatus, (rh)));
        // the first validationResponse
        vm.prank(probe);
        uint256 g0 = gasleft();
        VALIDATION.validationResponse(rh, 0, "warrantine:quarantine:v1", keccak256("r"), "warrant:v1");
        uint256 rec = 4 * (g0 - gasleft());
        vm.revertToState(snap); // reverts this contract's storage too, so assign after
        (G_ID, G_VAL, G_REC) = (4 * _max3(idFirst, gO, gW), 4 * (val > valFirst ? val : valFirst), rec);
    }

    /// @dev gfd2-4: the 296 deploy plan re-runs the GF cells with the real caps. Each variable, when set, replaces the
    ///      measured cap (or G_POST's and C_FRAME's default); when unset, nothing changes.
    function _applyCapOverrides() internal {
        G_ID = vm.envOr("GF_G_ID", G_ID);
        G_VAL = vm.envOr("GF_G_VAL", G_VAL);
        G_FEED = vm.envOr("GF_G_FEED", G_FEED);
        G_REC = vm.envOr("GF_G_REC", G_REC);
        G_POST = vm.envOr("GF_G_POST", DEFAULT_G_POST);
        C_FRAME = vm.envOr("GF_C_FRAME", DEFAULT_C_FRAME);
    }

    /// @dev The cost of one successful read.
    function _cost(address target, bytes memory data) internal view returns (uint256) {
        return _cost(target, data, true);
    }

    /// @dev `mustSucceed = false` only for the first touch of an unfiled hash (getValidationStatus reverts there).
    function _cost(address target, bytes memory data, bool mustSucceed) internal view returns (uint256 used) {
        uint256 g0 = gasleft();
        (bool ok,) = target.staticcall(data);
        used = g0 - gasleft();
        require(ok || !mustSucceed, "cap probe: the measured read must succeed");
    }

    function _max3(uint256 a, uint256 b, uint256 c) internal pure returns (uint256 m) {
        m = a > b ? a : b;
        if (c > m) m = c;
    }

    /// @dev The cost of one successful read as in its own transaction: `vm.cool` makes the target and its storage
    ///      cold, but not the implementation an EIP-1967 proxy delegatecalls (it stays warm, checked on this fork), so
    ///      that account's cold surcharge (EIP-2929: 2600 - 100) is added when the target is such a proxy.
    function _coldCost(address target, bytes memory data) internal returns (uint256) {
        bytes32 implSlot = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
        bool proxy = vm.load(target, implSlot) != bytes32(0);
        vm.cool(target);
        return _cost(target, data) + (proxy ? 2500 : 0);
    }
}
