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
    uint256 internal constant G_POST = 40_000;
    uint256 internal constant C_FRAME = 20_000;
    uint8 internal constant BUY = 0;
    uint8 internal constant SELL = 1;

    address internal OPS = makeAddr("ops");
    address internal ALLOCATOR = makeAddr("allocator");
    address[3] internal CURATOR;

    uint256 internal G_ID;
    uint256 internal G_VAL;
    uint256 internal G_FEED;
    uint256 internal G_REC;
    uint256 internal END;

    TUSD internal tusd;
    OracleSwap internal venue;
    WarrantFundHarness internal fund;
    HederaWarrant internal hw;
    uint256[3] internal ids;

    function setUp() public virtual {
        vm.createSelectFork("hedera_testnet", vm.envOr("FORK_BLOCK_296", DEFAULT_FORK_BLOCK_296));
        _measureCaps();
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

    /// @notice Funds book i with `usd` tUSD through the harness (GF's checkpoint is the real caller).
    function _fundBook(uint256 i, uint256 usd) internal {
        vm.startPrank(OPS);
        tusd.approve(address(fund), usd);
        fund.deposit(usd);
        vm.stopPrank();
        fund.h_settleDeposits();
        fund.h_mint(ids[i], usd, usd * 1e12);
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

    function _measureCaps() internal {
        G_ID = 4 * _cost(address(IDENTITY), abi.encodeCall(IIdentityRegistry.getAgentWallet, (1)));
        G_FEED = 4 * _cost(FEED, abi.encodeCall(IFeed.latestRoundData, ()));
        bytes32 rh = keccak256("warrantine:cap-probe");
        G_VAL = 4 * _cost(address(VALIDATION), abi.encodeCall(IValidationRegistry.getValidationStatus, (rh)));
        // the first validationResponse, measured in a throwaway branch
        uint256 snap = vm.snapshotState();
        address probe = makeAddr("probe");
        vm.prank(probe);
        uint256 id = IDENTITY.register("warrantine:cap-probe");
        vm.prank(probe);
        VALIDATION.validationRequest(probe, id, "warrantine:cap-probe", rh);
        vm.prank(probe);
        uint256 g0 = gasleft();
        VALIDATION.validationResponse(rh, 0, "warrantine:quarantine:v1", keccak256("r"), "warrant:v1");
        uint256 rec = 4 * (g0 - gasleft());
        vm.revertToState(snap); // reverts this contract's storage too, so assign after
        G_REC = rec;
    }

    function _cost(address target, bytes memory data) internal view returns (uint256 used) {
        uint256 g0 = gasleft();
        (bool ok,) = target.staticcall(data);
        used = g0 - gasleft();
        ok; // a revert still measures the path the cap must cover (getValidationStatus of an unfiled hash)
    }
}
