// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {HederaBase, IFeed} from "../HederaBase.sol";
import {IIdentityRegistry} from "../../../src/interfaces/IERC8004.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {WarrantFund} from "../../../src/hedera/WarrantFund.sol";
import {HederaWarrant} from "../../../src/hedera/HederaWarrant.sol";
import {OracleSwap} from "../../../src/hedera/OracleSwap.sol";
import {TUSD} from "../../../src/hedera/TUSD.sol";
import {Book, Terms} from "../../../src/hedera/IHedera.sol";
import {WarrantFundHarness} from "../WarrantFundHarness.sol";

interface IWalletSet296 {
    function setAgentWallet(uint256 agentId, address newWallet, uint256 deadline, bytes calldata signature) external;
}

interface I5267 {
    function eip712Domain()
        external
        view
        returns (bytes1, string memory, string memory, uint256, address, bytes32, uint256[] memory);
}

/// @notice GH1 attack cells on the 296 fork, derived from spec §4.3 (GH1 items 2-7, 11, 13, 14) and §9.1:
///         B1 (Hedera), the bind check order, openBook, A4/A9, A5, H4, H8, H9, H10 (receive half), H5 and H6 (trade
///         halves), the venue guards, the deploy pairing and H16 (trade, heartbeat, deposit, status). Every expected
///         value below is computed from the spec's formulas, never read back from the code under test.
///         Mocks only where the fork cannot produce the input (a zero/negative/future/short answer, a hostile callee).
contract HederaBindVenueTest is HederaBase {
    // spec §4.3 GH1 item 11: SPREAD_BPS 100; the formulas' constants
    uint256 internal constant SPREAD = 100;
    bytes32 internal constant WALLET_SET_TYPEHASH = 0x678b53cd718d595370ab070ebf48edfdcd834beac116bf23e625fc7f4d5b7d32;

    // hostile callee runtimes (raw EVM, so no optimizer can change them)
    bytes internal constant CODE_REVERT = hex"60006000fd"; // revert(0, 0)
    bytes internal constant CODE_BURN = hex"5b600056"; // JUMPDEST PUSH1 0 JUMP: an endless loop
    bytes internal constant CODE_RET64 = hex"60406000f3"; // return(0, 64)
    bytes internal constant CODE_BOMB = hex"6180006000f3"; // return(0, 0x8000): a 32 KB return
    bytes internal constant CODE_DIRTY = hex"60ff60005360206000f3"; // one word with its top byte set

    event IdentityUnknown(uint256 indexed agentId);

    // ================================================================== helpers

    /// @dev spec §3.2 request hash with every field explicit (subject and chain included).
    function _rhX(address w, uint256 chainid, uint256 id, address subject, HederaWarrant.Policy memory p, bytes32 salt)
        internal
        view
        returns (bytes32)
    {
        bytes32 ph = keccak256(abi.encode(keccak256("warrantine-v1/hedera-policy"), p));
        return keccak256(abi.encode("warrantine-v1/bind", chainid, w, address(VALIDATION), id, subject, ph, salt));
    }

    /// @dev The hash a correct bind on `hw` computes: subject = the fund (GH1 item 3), whatever `p.fund` says.
    function _rhS(uint256 i, HederaWarrant.Policy memory p, bytes32 salt) internal view returns (bytes32) {
        return _rhX(address(hw), block.chainid, ids[i], address(fund), p, salt);
    }

    function _fileRaw(address filer, address validator, uint256 agentField, bytes32 rh) internal {
        vm.prank(filer);
        VALIDATION.validationRequest(validator, agentField, "warrantine:bind", rh);
    }

    function _fileS(uint256 i, HederaWarrant.Policy memory p, bytes32 salt) internal returns (bytes32 rh) {
        rh = _rhS(i, p, salt);
        _fileRaw(CURATOR[i], address(hw), ids[i], rh);
    }

    function _bindExpect(uint256 i, HederaWarrant.Policy memory p, bytes32 salt, address sender, bytes4 err) internal {
        uint256 id = ids[i];
        vm.prank(sender);
        vm.expectRevert(err);
        hw.bind(id, p, salt);
    }

    /// @dev Files `p` exactly as a correct bind would hash it, then expects the owner's bind to revert `err`.
    function _policyRefused(HederaWarrant.Policy memory p, bytes4 err) internal {
        uint256 snap = vm.snapshotState();
        _fileS(0, p, _salt(0));
        _bindExpect(0, p, _salt(0), CURATOR[0], err);
        vm.revertToState(snap);
    }

    function _policyBinds(HederaWarrant.Policy memory p) internal {
        uint256 snap = vm.snapshotState();
        _fileS(0, p, _salt(0));
        vm.prank(CURATOR[0]);
        hw.bind(ids[0], p, _salt(0));
        assertGt(hw.terms(ids[0]).bindTime, 0, "the edge binds");
        vm.revertToState(snap);
    }

    function _bindOpenP(uint256 i, HederaWarrant.Policy memory p) internal {
        _fileS(i, p, _salt(i));
        vm.prank(CURATOR[i]);
        hw.bind(ids[i], p, _salt(i));
        vm.prank(CURATOR[i]);
        fund.openBook(ids[i]);
    }

    function _mockFeed(int256 answer, uint256 updatedAt) internal {
        vm.mockCall(
            FEED,
            abi.encodeWithSelector(IFeed.latestRoundData.selector),
            abi.encode(uint80(7), answer, updatedAt, updatedAt, uint80(7))
        );
    }

    function _sellOut(uint256 hbarIn, uint256 p) internal pure returns (uint256) {
        return hbarIn * p * (1e4 - SPREAD) / (1e10 * 1e4);
    }

    function _buyOut(uint256 usdIn, uint256 p) internal pure returns (uint256) {
        return usdIn * 1e10 * (1e4 - SPREAD) / (p * 1e4);
    }

    function _expectTrade(uint256 i, uint8 side, uint256 amountIn, uint256 minOut, bytes4 err) internal {
        uint256 id = ids[i];
        vm.prank(CURATOR[i]);
        vm.expectRevert(err);
        fund.trade(id, side, amountIn, minOut);
    }

    /// @dev Bound, open and funded book 0 with $10 (harness mint; GF's checkpoint is the real caller).
    function _ready() internal {
        _bindOpen(0);
        _fundBook(0, 10e6);
    }

    /// @dev Makes book i's agent wallet `w` (≠ the owner) through the Identity registry's own setAgentWallet.
    function _setWallet(uint256 i, uint256 pk) internal returns (address w) {
        w = vm.addr(pk);
        (, string memory name, string memory version, uint256 cid, address vc,,) =
            I5267(address(IDENTITY)).eip712Domain();
        bytes32 dom = keccak256(
            abi.encode(
                keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                keccak256(bytes(name)),
                keccak256(bytes(version)),
                cid,
                vc
            )
        );
        uint256 dl = vm.getBlockTimestamp() + 60;
        bytes32 digest = keccak256(
            abi.encodePacked("\x19\x01", dom, keccak256(abi.encode(WALLET_SET_TYPEHASH, ids[i], w, CURATOR[i], dl)))
        );
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, digest);
        vm.prank(CURATOR[i]);
        IWalletSet296(address(IDENTITY)).setAgentWallet(ids[i], w, dl, abi.encodePacked(r, s, v));
        assertEq(IDENTITY.getAgentWallet(ids[i]), w, "wallet set");
        assertEq(IDENTITY.ownerOf(ids[i]), CURATOR[i], "owner unchanged");
    }

    // ================================================================== B1 (Hedera)

    function test_PC_B1_committed_policy_binds() public {
        HederaWarrant.Policy memory p = _policy();
        bytes32 rh = _rhX(address(hw), 296, ids[0], address(fund), p, _salt(0));
        _fileRaw(CURATOR[0], address(hw), ids[0], rh);
        vm.prank(CURATOR[0]);
        hw.bind(ids[0], p, _salt(0));
        Terms memory t = hw.terms(ids[0]);
        assertEq(t.requestHash, rh, "the filed hash");
        assertEq(t.policyHash, keccak256(abi.encode(keccak256("warrantine-v1/hedera-policy"), p)));
        assertEq(t.owner, CURATOR[0]);
        assertEq(t.wallet, CURATOR[0]);
        assertEq(t.bindTime, vm.getBlockTimestamp());
        assertEq(t.heartbeat, p.heartbeat);
        assertEq(t.maxDrawdownBps, p.maxDrawdownBps);
        assertEq(t.maxNotionalUsd, p.maxNotionalUsd);
        assertEq(t.minTradeInterval, p.minTradeInterval);
        (WarrantCore.Status s,) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE));
    }

    function test_B1_another_subject_reverts() public {
        HederaWarrant.Policy memory p = _policy();
        address other = makeAddr("otherFund");
        _fileRaw(CURATOR[0], address(hw), ids[0], _rhX(address(hw), block.chainid, ids[0], other, p, _salt(0)));
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_B1_another_policy_reverts() public {
        HederaWarrant.Policy memory filed = _policy();
        HederaWarrant.Policy memory sent = _policy();
        sent.maxDrawdownBps = 2000;
        _fileS(0, filed, _salt(0));
        _bindExpect(0, sent, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
        // another salt is another commitment too
        _bindExpect(0, filed, _salt(9), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_B1_another_chain_reverts() public {
        HederaWarrant.Policy memory p = _policy();
        // a hash committed on another chain does not bind here
        _fileRaw(CURATOR[0], address(hw), ids[0], _rhX(address(hw), 1, ids[0], address(fund), p, _salt(0)));
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
        // and the 296 commitment does not bind on another chain
        _fileS(0, p, _salt(1));
        vm.chainId(1);
        _bindExpect(0, p, _salt(1), CURATOR[0], HederaWarrant.BadRequest.selector);
        vm.chainId(296);
        vm.prank(CURATOR[0]);
        hw.bind(ids[0], p, _salt(1)); // PC: back on 296 the same filing binds
    }

    function test_B1_another_warrant_reverts() public {
        (, OracleSwap v2, WarrantFundHarness f2) = _deploy(END);
        HederaWarrant hw2 = f2.WARRANT();
        HederaWarrant.Policy memory p = _policy();
        // a hash committing to hw2, filed naming hw: hw does not bind it
        _fileRaw(CURATOR[0], address(hw), ids[0], _rhX(address(hw2), block.chainid, ids[0], address(fund), p, _salt(0)));
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
        // the owner's full commitment to fund 2 does not bind on fund 1 ...
        HederaWarrant.Policy memory p2 = _policy();
        (p2.fund, p2.venue) = (address(f2), address(v2));
        bytes32 rh2 = _rhX(address(hw2), block.chainid, ids[0], address(f2), p2, _salt(1));
        _fileRaw(CURATOR[0], address(hw2), ids[0], rh2);
        _bindExpect(0, p, _salt(1), CURATOR[0], HederaWarrant.BadRequest.selector);
        // ... and binds where it was committed (PC)
        vm.prank(CURATOR[0]);
        hw2.bind(ids[0], p2, _salt(1));
        assertEq(hw2.terms(ids[0]).requestHash, rh2);
        assertEq(hw.terms(ids[0]).bindTime, 0, "fund 1 untouched");
    }

    // ================================================================== bind check order (GH1 item 4)

    function test_PC_bind_edges_bind() public {
        HederaWarrant.Policy memory p = _policy();
        p.maxDrawdownBps = 100;
        _policyBinds(p);
        p = _policy();
        p.maxDrawdownBps = 2000;
        _policyBinds(p);
        p = _policy();
        p.heartbeat = 1;
        _policyBinds(p);
        p = _policy();
        p.heartbeat = 12 hours;
        _policyBinds(p);
        p = _policy();
        p.maxNotionalUsd = 1;
        _policyBinds(p);
        p = _policy();
        p.maxNotionalUsd = uint64(MAX_NOTIONAL);
        _policyBinds(p);
        p = _policy();
        p.minTradeInterval = 1800;
        _policyBinds(p);
    }

    function test_bind_not_an_agent_of_the_fund() public {
        vm.prank(CURATOR[0]);
        uint256 stranger = IDENTITY.register("warrantine:stranger");
        HederaWarrant.Policy memory p = _policy();
        _fileRaw(CURATOR[0], address(hw), stranger, _rhX(address(hw), block.chainid, stranger, address(fund), p, _salt(0)));
        vm.prank(CURATOR[0]);
        vm.expectRevert(HederaWarrant.NotAgent.selector);
        hw.bind(stranger, p, _salt(0));
    }

    function test_bind_already_bound() public {
        _bindOpen(0);
        HederaWarrant.Policy memory p = _policy();
        _fileS(0, p, _salt(5));
        _bindExpect(0, p, _salt(5), CURATOR[0], HederaWarrant.AgentBound.selector);
    }

    function test_bind_referee_fields_refused() public {
        HederaWarrant.Policy memory p = _policy();
        p.fund = makeAddr("x");
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.venue = makeAddr("x");
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.priceFeed = makeAddr("x");
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.maxPriceAge = uint32(MAX_PRICE_AGE + 1);
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.maxPriceAge = uint32(MAX_PRICE_AGE - 1);
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
    }

    function test_bind_bounds_refused() public {
        HederaWarrant.Policy memory p = _policy();
        p.maxDrawdownBps = 99;
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.maxDrawdownBps = 2001;
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.heartbeat = 0;
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.heartbeat = 12 hours + 1;
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.maxNotionalUsd = 0;
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.maxNotionalUsd = uint64(MAX_NOTIONAL + 1);
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
        p = _policy();
        p.minTradeInterval = 1799;
        _policyRefused(p, HederaWarrant.BadPolicy.selector);
    }

    function test_bind_identity_read_failure() public {
        HederaWarrant.Policy memory p = _policy();
        _fileS(0, p, _salt(0));
        uint256 snap = vm.snapshotState();
        vm.mockCallRevert(address(IDENTITY), abi.encodeCall(IIdentityRegistry.ownerOf, (ids[0])), "");
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.IdentityRead.selector);
        vm.revertToState(snap);
        vm.clearMockedCalls();
        vm.mockCallRevert(address(IDENTITY), abi.encodeCall(IIdentityRegistry.getAgentWallet, (ids[0])), "");
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.IdentityRead.selector);
        vm.revertToState(snap);
        vm.clearMockedCalls();
        vm.etch(address(IDENTITY), CODE_BURN);
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.IdentityRead.selector);
    }

    function test_bind_zero_wallet() public {
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        assertEq(IDENTITY.getAgentWallet(ids[0]), address(0));
        HederaWarrant.Policy memory p = _policy();
        _fileS(0, p, _salt(0));
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadWallet.selector);
    }

    function test_bind_unfiled_request() public {
        _bindExpect(0, _policy(), _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_bind_request_names_another_validator() public {
        HederaWarrant.Policy memory p = _policy();
        _fileRaw(CURATOR[0], makeAddr("otherValidator"), ids[0], _rhS(0, p, _salt(0)));
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_bind_request_names_another_agent() public {
        HederaWarrant.Policy memory p = _policy();
        // the owner of ids[1] files ids[0]'s hash, naming its own agent
        _fileRaw(CURATOR[1], address(hw), ids[1], _rhS(0, p, _salt(0)));
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_bind_request_already_answered() public {
        HederaWarrant.Policy memory p = _policy();
        bytes32 rh = _fileS(0, p, _salt(0));
        vm.prank(address(hw)); // the named validator answers before the bind
        VALIDATION.validationResponse(rh, 100, "x", keccak256("x"), "warrant:v1");
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_bind_sender_not_owner_outsider() public {
        HederaWarrant.Policy memory p = _policy();
        _fileS(0, p, _salt(0));
        _bindExpect(0, p, _salt(0), makeAddr("outsider"), HederaWarrant.NotOwner.selector);
        _bindExpect(0, p, _salt(0), CURATOR[1], HederaWarrant.NotOwner.selector);
    }

    function test_bind_sender_is_wallet_not_owner() public {
        address w = _setWallet(0, uint256(keccak256("warrantine/test/hedera-wallet")));
        HederaWarrant.Policy memory p = _policy();
        _fileS(0, p, _salt(0));
        _bindExpect(0, p, _salt(0), w, HederaWarrant.NotOwner.selector);
        // PC: the owner binds; the bound wallet (not the owner) opens the book
        vm.prank(CURATOR[0]);
        hw.bind(ids[0], p, _salt(0));
        assertEq(hw.terms(ids[0]).wallet, w);
        uint256 id = ids[0];
        vm.prank(CURATOR[0]);
        vm.expectRevert(WarrantFund.NotWallet.selector);
        fund.openBook(id);
        vm.prank(w);
        fund.openBook(id);
        assertEq(_book(0).trader, w);
    }

    function test_bind_once_per_agent_ever_after_quarantine() public {
        _ready();
        vm.warp(vm.getBlockTimestamp() + 6 hours + 1);
        hw.quarantine(ids[0]);
        (WarrantCore.Status s,) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        HederaWarrant.Policy memory p = _policy();
        _fileS(0, p, _salt(7));
        _bindExpect(0, p, _salt(7), CURATOR[0], HederaWarrant.AgentBound.selector);
    }

    function test_bind_once_per_agent_ever_after_transfer() public {
        _bindOpen(0);
        address next = makeAddr("nextOwner");
        vm.prank(CURATOR[0]);
        IDENTITY.transferFrom(CURATOR[0], next, ids[0]);
        HederaWarrant.Policy memory p = _policy();
        bytes32 rh = _rhS(0, p, _salt(8));
        _fileRaw(next, address(hw), ids[0], rh);
        _bindExpect(0, p, _salt(8), next, HederaWarrant.AgentBound.selector);
    }

    // ================================================================== openBook (GH1 item 5)

    function test_openBook_before_bind() public {
        uint256 id = ids[0];
        vm.prank(CURATOR[0]);
        vm.expectRevert(WarrantFund.NotBound.selector);
        fund.openBook(id);
    }

    function test_openBook_not_the_wallet() public {
        HederaWarrant.Policy memory p = _policy();
        _fileS(0, p, _salt(0));
        vm.prank(CURATOR[0]);
        hw.bind(ids[0], p, _salt(0));
        uint256 id = ids[0];
        vm.prank(makeAddr("outsider"));
        vm.expectRevert(WarrantFund.NotWallet.selector);
        fund.openBook(id);
        vm.prank(CURATOR[1]);
        vm.expectRevert(WarrantFund.NotWallet.selector);
        fund.openBook(id);
    }

    function test_openBook_only_once() public {
        _bindOpen(0);
        uint256 id = ids[0];
        vm.prank(CURATOR[0]);
        vm.expectRevert(WarrantFund.BookOpen.selector);
        fund.openBook(id);
    }

    function test_PC_openBook_wallet_opens() public {
        _bindOpen(0);
        assertEq(_book(0).trader, CURATOR[0]);
    }

    // ================================================================== A4/A9 (VOID on a wallet reset or an NFT transfer)

    function _assertVoid(uint8 reason) internal {
        uint256 id = ids[0];
        _expectTrade(0, BUY, 1e6, 0, WarrantFund.Void.selector);
        vm.prank(CURATOR[0]);
        vm.expectRevert(WarrantFund.Void.selector);
        fund.heartbeat(id);
        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID), "live VOID");
        assertEq(r, reason);
        (uint256 answer, uint256 updatedAt) = _price();
        vm.warp(vm.getBlockTimestamp() + 1);
        fund.latchVoid(id); // anyone
        Book memory b = _book(0);
        assertEq(b.voidAt, vm.getBlockTimestamp(), "voidAt");
        assertEq(b.voidReason, reason, "voidReason");
        assertTrue(b.voidShares, "voidShares (funded)");
        assertEq(uint256(b.voidAnswer), answer, "the answer at voidAt");
        assertEq(b.voidUpdatedAt, updatedAt);
        (s, r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID), "latched VOID");
        assertEq(r, reason);
        // a second latch is a no-op
        vm.warp(vm.getBlockTimestamp() + 10);
        fund.latchVoid(id);
        assertEq(_book(0).voidAt, b.voidAt);
    }

    function test_A4_wallet_reset_voids() public {
        _ready();
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        _assertVoid(WarrantCore.R_VOID_WALLET);
    }

    function test_A9_nft_transfer_voids() public {
        _ready();
        address next = makeAddr("nextOwner");
        vm.prank(CURATOR[0]);
        IDENTITY.transferFrom(CURATOR[0], next, ids[0]);
        _assertVoid(WarrantCore.R_VOID_OWNER);
    }

    function test_PC_A4_no_change_active_and_fills() public {
        _ready();
        (WarrantCore.Status s,) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE));
        assertGt(_trade(0, BUY, 1e6), 0);
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAt, 0, "nothing to latch");
    }

    // ================================================================== A5 (a squatted or pre-answered request)

    function test_A5_squatted_by_another_owner_naming_hw() public {
        HederaWarrant.Policy memory p = _policy();
        bytes32 rh = _rhS(0, p, _salt(0));
        _fileRaw(CURATOR[1], address(hw), ids[1], rh); // squatted first, naming the squatter's agent
        vm.prank(CURATOR[0]);
        try VALIDATION.validationRequest(address(hw), ids[0], "warrantine:bind", rh) {} catch {}
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_A5_squatted_naming_another_validator_and_answered() public {
        HederaWarrant.Policy memory p = _policy();
        bytes32 rh = _rhS(0, p, _salt(0));
        address squatter = makeAddr("squatter");
        vm.prank(squatter);
        uint256 sid = IDENTITY.register("warrantine:squatter");
        _fileRaw(squatter, squatter, sid, rh);
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
        vm.prank(squatter);
        VALIDATION.validationResponse(rh, 0, "", bytes32(0), "");
        vm.prank(CURATOR[0]);
        try VALIDATION.validationRequest(address(hw), ids[0], "warrantine:bind", rh) {} catch {}
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_A5_pre_answered() public {
        HederaWarrant.Policy memory p = _policy();
        bytes32 rh = _fileS(0, p, _salt(0));
        vm.prank(address(hw));
        VALIDATION.validationResponse(rh, 0, "warrantine:quarantine:v1", keccak256("pre"), "warrant:v1");
        _bindExpect(0, p, _salt(0), CURATOR[0], HederaWarrant.BadRequest.selector);
    }

    function test_PC_A5_clean_request_binds() public {
        HederaWarrant.Policy memory p = _policy();
        _fileRaw(CURATOR[1], address(hw), ids[1], _rhS(0, p, _salt(0))); // squatted
        bytes32 rh = _fileS(0, p, _salt(1)); // the owner salts afresh
        vm.prank(CURATOR[0]);
        hw.bind(ids[0], p, _salt(1));
        assertEq(hw.terms(ids[0]).requestHash, rh);
    }

    // ================================================================== H4 (curator withdraws or trades another book)

    function test_H4_curator_trades_or_heartbeats_another_book() public {
        _ready();
        _bindOpen(1);
        uint256 id0 = ids[0];
        vm.prank(CURATOR[1]);
        vm.expectRevert(WarrantFund.NotTrader.selector);
        fund.trade(id0, BUY, 1e6, 0);
        vm.prank(CURATOR[1]);
        vm.expectRevert(WarrantFund.NotTrader.selector);
        fund.heartbeat(id0);
    }

    function test_H4_outsider_trades() public {
        _ready();
        uint256 id0 = ids[0];
        address o = makeAddr("outsider");
        vm.prank(o);
        vm.expectRevert(WarrantFund.NotTrader.selector);
        fund.trade(id0, BUY, 1e6, 0);
        vm.prank(o);
        vm.expectRevert(WarrantFund.NotTrader.selector);
        fund.heartbeat(id0);
        // an unopened book has no trader
        uint256 id2 = ids[2];
        vm.prank(CURATOR[2]);
        vm.expectRevert(WarrantFund.NotTrader.selector);
        fund.trade(id2, BUY, 1e6, 0);
    }

    /// @dev Every state-changing entry of WarrantFund (src/hedera/WarrantFund.sol: openBook, trade, heartbeat,
    ///      latchVoid, latchMissedHeartbeat, deposit, requestExit, receive) and of the venue (swap, stock, withdraw),
    ///      called by the curator, moves nothing to the curator. The harness's h_* are test-only and excluded.
    function test_H4_curator_has_no_withdrawal_path() public {
        _ready();
        address c = CURATOR[0];
        uint256 id = ids[0];
        uint256 hbarOut = _trade(0, BUY, 4e6);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        vm.deal(c, 1e8);
        uint256 cH = c.balance;
        uint256 cT = tusd.balanceOf(c);
        uint256 fT = tusd.balanceOf(address(fund));
        uint256 fH = address(fund).balance;

        vm.startPrank(c);
        uint256 usdOut = fund.trade(id, SELL, hbarOut / 2, 0);
        assertEq(c.balance, cH, "a sell pays the book, not the curator");
        assertEq(tusd.balanceOf(c), cT);
        assertEq(tusd.balanceOf(address(fund)), fT + usdOut);
        assertEq(address(fund).balance, fH - hbarOut / 2);
        fund.heartbeat(id);
        fund.latchVoid(id);
        (bool ok,) = address(fund).call(abi.encodeCall(WarrantFund.latchMissedHeartbeat, (id)));
        assertFalse(ok);
        (ok,) = address(fund).call(abi.encodeCall(WarrantFund.openBook, (id)));
        assertFalse(ok);
        (ok,) = address(fund).call(abi.encodeCall(WarrantFund.deposit, (1)));
        assertFalse(ok);
        (ok,) = address(fund).call(abi.encodeCall(WarrantFund.requestExit, (1e18)));
        assertFalse(ok);
        (ok,) = address(fund).call{value: 1}("");
        assertFalse(ok);
        (ok,) = address(venue).call(abi.encodeCall(OracleSwap.withdraw, ()));
        assertFalse(ok);
        (ok,) = address(venue).call(abi.encodeCall(OracleSwap.swap, (BUY, 1e6, 0)));
        assertFalse(ok);
        vm.stopPrank();
        vm.warp(END);
        vm.prank(c);
        (ok,) = address(venue).call(abi.encodeCall(OracleSwap.withdraw, ()));
        assertFalse(ok, "withdraw is OPS only even after END");
        assertEq(c.balance, cH, "no HBAR reached the curator");
        assertEq(tusd.balanceOf(c), cT, "no tUSD reached the curator");
    }

    function test_PC_H4_own_trade_fills() public {
        _ready();
        uint256 out = _trade(0, BUY, 1e6);
        assertGt(out, 0);
        assertEq(_book(0).hbar, out);
    }

    // ================================================================== H8 (outsider uses OracleSwap)

    function test_H8_outsider_swap_reverts() public {
        address o = makeAddr("outsider");
        vm.deal(o, 10e8);
        vm.prank(o);
        vm.expectRevert(OracleSwap.NotFund.selector);
        venue.swap{value: 10e8}(SELL, 10e8, 0);
        vm.prank(o);
        vm.expectRevert(OracleSwap.NotFund.selector);
        venue.swap(BUY, 1e6, 0);
        vm.prank(OPS); // even the inventory's owner
        vm.expectRevert(OracleSwap.NotFund.selector);
        venue.swap(BUY, 1e6, 0);
        vm.prank(CURATOR[0]);
        vm.expectRevert(OracleSwap.NotFund.selector);
        venue.swap(BUY, 1e6, 0);
    }

    function test_PC_H8_fund_fills() public {
        _ready();
        uint256 hInv = venue.hbarInventory();
        uint256 out = _trade(0, BUY, 1e6);
        assertEq(venue.hbarInventory(), hInv - out);
    }

    // ================================================================== H9 (tinybar/decimal mix-ups)

    function test_PC_H9_exact_values_at_fixed_prices() public {
        _ready();
        // $0.05/HBAR (8 dp answer 5_000_000). Buy $1: 1e6*1e10*9900/(5e6*1e4) = 1_980_000_000 tinybars (19.8 HBAR)
        _mockFeed(5_000_000, vm.getBlockTimestamp());
        assertEq(_trade(0, BUY, 1e6), 1_980_000_000, "buy $1 at $0.05");
        // sell 10 HBAR at $0.05: 10e8*5e6*9900/1e14 = 495_000 ($0.495)
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _mockFeed(5_000_000, vm.getBlockTimestamp());
        assertEq(_trade(0, SELL, 10e8), 495_000, "sell 10 HBAR at $0.05");
        // a real round's answer (4_951_175), where both divisions have a remainder:
        // buy $1: 9.9e19 / 4.951175e10 = 1_999_525_365.19... -> 1_999_525_365
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _mockFeed(4_951_175, vm.getBlockTimestamp());
        assertEq(_trade(0, BUY, 1e6), 1_999_525_365, "buy floors");
        // sell 1 HBAR: 1e8*4951175*9900/1e14 = 49_016.6325 -> 49_016
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _mockFeed(4_951_175, vm.getBlockTimestamp());
        assertEq(_trade(0, SELL, 1e8), 49_016, "sell floors");
        Book memory b = _book(0);
        assertEq(b.tusd, 10e6 - 2e6 + 495_000 + 49_016, "book tUSD");
        assertEq(b.hbar, 1_980_000_000 - 10e8 + 1_999_525_365 - 1e8, "book HBAR");
    }

    function _stockBig() internal {
        vm.deal(OPS, 3e14);
        vm.startPrank(OPS);
        tusd.approve(address(venue), 5e11);
        venue.stock{value: 2e14}(5e11);
        vm.stopPrank();
    }

    function testFuzz_H9_sell_never_rounds_for_trader(uint256 hbarIn, uint256 price) public {
        price = bound(price, 1e5, 1e10); // $0.001 .. $100
        hbarIn = bound(hbarIn, 1, 1e11); // up to 1000 HBAR
        uint256 num = hbarIn * price * (1e4 - SPREAD);
        uint256 den = 1e10 * 1e4;
        vm.assume(num / den > 0);
        _stockBig();
        _mockFeed(int256(price), vm.getBlockTimestamp());
        vm.deal(address(fund), hbarIn);
        vm.prank(address(fund));
        (uint256 out,,) = venue.swap{value: hbarIn}(SELL, hbarIn, 0);
        assertLe(out * den, num, "never above the exact value");
        assertGt((out + 1) * den, num, "a single floor");
    }

    function testFuzz_H9_buy_never_rounds_for_trader(uint256 usdIn, uint256 price) public {
        price = bound(price, 1e5, 1e10);
        usdIn = bound(usdIn, 1, 1e9); // up to $1000
        uint256 num = usdIn * 1e10 * (1e4 - SPREAD);
        uint256 den = price * 1e4;
        vm.assume(num / den > 0);
        _stockBig();
        vm.prank(OPS);
        tusd.transfer(address(fund), usdIn);
        vm.prank(address(fund));
        tusd.approve(address(venue), usdIn);
        _mockFeed(int256(price), vm.getBlockTimestamp());
        vm.prank(address(fund));
        (uint256 out,,) = venue.swap(BUY, usdIn, 0);
        assertLe(out * den, num, "never above the exact value");
        assertGt((out + 1) * den, num, "a single floor");
    }

    /// @dev h-m3: a SELL's notional is rounded UP. At $0.05, 5e9 tinybars are exactly $2.5; one tinybar more is
    ///      $2.5000005, which a floor would admit under a $2.5 cap.
    function test_H9_sell_notional_rounds_up() public {
        HederaWarrant.Policy memory p = _policy();
        p.maxNotionalUsd = 2_500_000;
        _bindOpenP(0, p);
        _fundBook(0, 10e6);
        _mockFeed(2_000_000, vm.getBlockTimestamp()); // buy cheap: $2.5 at $0.02 = 12_375_000_000 tinybars
        assertEq(_trade(0, BUY, 2_500_000), 12_375_000_000);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _mockFeed(5_000_000, vm.getBlockTimestamp());
        _expectTrade(0, SELL, 5e9 + 1, 0, WarrantFund.Notional.selector);
        // PC: exactly at the cap fills (5e9*5e6*9900/1e14 = 2_475_000)
        assertEq(_trade(0, SELL, 5e9), 2_475_000);
    }

    // ================================================================== H10 (receive half)

    function test_H10_eoa_and_contracts_cannot_send_hbar() public {
        _ready();
        address eoa = makeAddr("eoa");
        vm.deal(eoa, 1e8);
        vm.prank(eoa);
        (bool ok, bytes memory ret) = address(fund).call{value: 1e8}("");
        assertFalse(ok);
        assertEq(ret, abi.encodeWithSelector(WarrantFund.NotVenue.selector));
        // this test contract is "another contract"
        vm.deal(address(this), 1e8);
        (ok, ret) = address(fund).call{value: 1e8}("");
        assertFalse(ok);
        assertEq(ret, abi.encodeWithSelector(WarrantFund.NotVenue.selector));
        // nor the warrant, OPS or a curator
        address[3] memory who = [address(hw), OPS, CURATOR[0]];
        for (uint256 i; i < 3; ++i) {
            vm.deal(who[i], 1e8);
            vm.prank(who[i]);
            (ok, ret) = address(fund).call{value: 1}("");
            assertFalse(ok);
            assertEq(ret, abi.encodeWithSelector(WarrantFund.NotVenue.selector));
        }
        // with calldata, too (no fallback)
        vm.prank(eoa);
        (ok,) = address(fund).call{value: 1}(hex"12345678");
        assertFalse(ok);
    }

    function test_H10_codeless_credit_leaves_counters() public {
        _ready();
        uint256 out = _trade(0, BUY, 2e6);
        Book memory b0 = _book(0);
        (uint256 bh, uint256 bt, uint256 ih) = (fund.bookHbar(), fund.bookTusd(), fund.idleHbar());
        vm.deal(address(fund), address(fund).balance + 7e8); // a HAPI transfer: no code runs
        Book memory b1 = _book(0);
        assertEq(b1.hbar, b0.hbar);
        assertEq(b1.tusd, b0.tusd);
        assertEq(fund.bookHbar(), bh);
        assertEq(fund.bookTusd(), bt);
        assertEq(fund.idleHbar(), ih);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _expectTrade(0, SELL, out + 1, 0, WarrantFund.Holding.selector);
    }

    function test_PC_H10_venue_buy_credits_book() public {
        _ready();
        uint256 bal = address(fund).balance;
        uint256 out = _trade(0, BUY, 2e6);
        assertEq(address(fund).balance, bal + out);
        assertEq(_book(0).hbar, out);
        assertEq(fund.bookHbar(), out);
    }

    // ================================================================== H5 (trade half)

    function test_PC_H5_fresh_answer_fills() public {
        _ready();
        (uint256 p, uint256 u) = _price();
        emit log_named_uint("feed answer", p);
        emit log_named_uint("feed age at fork (s)", vm.getBlockTimestamp() - u);
        assertEq(_trade(0, BUY, 1e6), _buyOut(1e6, p));
    }

    function test_H5_older_than_max_price_age_reverts() public {
        _ready();
        (, uint256 u) = _price();
        vm.warp(u + MAX_PRICE_AGE + 1);
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
    }

    function test_PC_H5_exactly_max_price_age_fills() public {
        _ready();
        (uint256 p, uint256 u) = _price();
        vm.warp(u + MAX_PRICE_AGE);
        assertEq(_trade(0, BUY, 1e6), _buyOut(1e6, p));
    }

    function test_H5_zero_and_negative_answer_revert() public {
        _ready();
        _mockFeed(0, vm.getBlockTimestamp());
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
        _mockFeed(-1, vm.getBlockTimestamp());
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
        _mockFeed(type(int256).min, vm.getBlockTimestamp());
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
    }

    function test_H5_future_updatedAt_edges() public {
        _ready();
        (uint256 p,) = _price();
        _mockFeed(int256(p), vm.getBlockTimestamp() + 3);
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
        _mockFeed(int256(p), type(uint256).max); // no overflow path either
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
        _mockFeed(int256(p), vm.getBlockTimestamp() + 2); // PC: the HSS 2 s allowance
        assertEq(_trade(0, BUY, 1e6), _buyOut(1e6, p));
    }

    function test_H5_short_and_long_returns_revert() public {
        _ready();
        (uint256 p,) = _price();
        bytes memory sel = abi.encodeWithSelector(IFeed.latestRoundData.selector);
        vm.mockCall(FEED, sel, abi.encode(uint80(7), int256(p), vm.getBlockTimestamp(), vm.getBlockTimestamp())); // 128 bytes
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
        vm.mockCall(
            FEED, sel, abi.encode(uint80(7), int256(p), vm.getBlockTimestamp(), vm.getBlockTimestamp(), uint80(7), uint256(0))
        ); // 192 bytes
        _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
    }

    function test_H5_hostile_feed_reverts_stale() public {
        _ready();
        uint256 snap = vm.snapshotState();
        bytes[4] memory codes = [CODE_BURN, CODE_BOMB, CODE_REVERT, CODE_RET64];
        for (uint256 i; i < 4; ++i) {
            vm.etch(FEED, codes[i]);
            _expectTrade(0, BUY, 1e6, 0, OracleSwap.StalePrice.selector);
            vm.revertToState(snap);
        }
    }

    // ================================================================== H6 (trade half)

    /// @dev The feed's deviation threshold measured from 600 recorded rounds (audits/g0/chainlink-hbar-usd-rounds.json,
    ///      spec §4.3 / parameter table): the smallest move between consecutive answers.
    function test_H6_spread_covers_measured_deviation() public view {
        string memory json = vm.readFile("audits/g0/chainlink-hbar-usd-rounds.json");
        assertEq(vm.parseJsonAddress(json, ".feed"), FEED, "the same feed");
        uint256 minDev = type(uint256).max; // in 1e-6 (1 bps = 100)
        uint256 prev;
        uint256 n;
        for (uint256 i; i < 1000; ++i) {
            string memory k = string.concat(".rows[", vm.toString(i), "][1]");
            if (!vm.keyExistsJson(json, k)) break;
            uint256 a = vm.parseJsonUint(json, k);
            if (i > 0) {
                uint256 d = a > prev ? a - prev : prev - a;
                uint256 dev = d * 1e6 / prev;
                if (dev < minDev) minDev = dev;
            }
            (prev, n) = (a, i + 1);
        }
        assertGe(n, 500, "rounds parsed");
        assertGe(minDev, 4900, "the threshold is ~0.5%");
        assertGe(venue.SPREAD_BPS() * 100, minDev, "spread >= the measured deviation threshold");
        assertEq(venue.SPREAD_BPS(), 100);
    }

    function test_H6_round_trip_at_unchanged_price_loses() public {
        _ready();
        (uint256 p,) = _price();
        uint256 h = _trade(0, BUY, 1e6);
        assertEq(h, _buyOut(1e6, p));
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        (uint256 p2,) = _price();
        assertEq(p2, p, "unchanged price");
        uint256 back = _trade(0, SELL, h);
        assertEq(back, _sellOut(h, p));
        assertLt(back, 1e6, "the round trip loses");
        // at a fixed $0.05: $1 -> 19.8 HBAR -> $0.9801
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _mockFeed(5_000_000, vm.getBlockTimestamp());
        h = _trade(0, BUY, 1e6);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _mockFeed(5_000_000, vm.getBlockTimestamp());
        assertEq(_trade(0, SELL, h), 980_100);
    }

    function testFuzz_H6_round_trip_never_profits(uint256 usdIn, uint256 price) public {
        price = bound(price, 1e5, 1e10);
        usdIn = bound(usdIn, 1, 1e9);
        vm.assume(_buyOut(usdIn, price) > 0 && _sellOut(_buyOut(usdIn, price), price) > 0);
        _stockBig();
        vm.prank(OPS);
        tusd.transfer(address(fund), usdIn);
        vm.prank(address(fund));
        tusd.approve(address(venue), usdIn);
        _mockFeed(int256(price), vm.getBlockTimestamp());
        vm.prank(address(fund));
        (uint256 h,,) = venue.swap(BUY, usdIn, 0);
        vm.prank(address(fund));
        (uint256 back,,) = venue.swap{value: h}(SELL, h, 0);
        assertLt(back, usdIn, "a round trip at one price always loses");
    }

    function test_H6_min_trade_interval() public {
        _ready();
        _trade(0, BUY, 1e6);
        vm.warp(vm.getBlockTimestamp() + 1799);
        _expectTrade(0, BUY, 1e6, 0, WarrantFund.TooSoon.selector);
        vm.warp(vm.getBlockTimestamp() + 1); // PC: exactly minTradeInterval later fills
        assertGt(_trade(0, BUY, 1e6), 0);
    }

    function test_H6_max_notional() public {
        _ready();
        _expectTrade(0, BUY, MAX_NOTIONAL + 1, 0, WarrantFund.Notional.selector);
        assertGt(_trade(0, BUY, MAX_NOTIONAL), 0, "PC: exactly the cap fills");
    }

    function test_PC_H6_trade_after_interval_fills() public {
        _ready();
        _trade(0, BUY, 1e6);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        assertGt(_trade(0, BUY, 1e6), 0);
    }

    // ================================================================== venue guards (GH1 item 11)

    function test_venue_zero_out() public {
        _ready();
        _trade(0, BUY, 1e6);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        _expectTrade(0, SELL, 1, 0, OracleSwap.ZeroOut.selector); // 1 tinybar is worth < 1e-6 USD
    }

    function test_venue_inventory() public {
        // at $0.099: a BUY of $90 = 90e6*1e10*9900/(9.9e6*1e4) = 9e10 = the whole 900 HBAR inventory
        assertEq(venue.hbarInventory(), 900e8);
        vm.prank(OPS);
        tusd.transfer(address(fund), 200e6);
        vm.prank(address(fund));
        tusd.approve(address(venue), 200e6);
        _mockFeed(9_900_000, vm.getBlockTimestamp());
        uint256 snap = vm.snapshotState();
        vm.prank(address(fund));
        vm.expectRevert(OracleSwap.Inventory.selector);
        venue.swap(BUY, 90e6 + 1, 0); // 90_000_001_000 > 9e10
        vm.prank(address(fund));
        (uint256 out,,) = venue.swap(BUY, 90e6, 0); // PC: exactly the inventory fills
        assertEq(out, 900e8);
        vm.revertToState(snap);
        // SELL: 30e6 tUSD inventory; 1000 HBAR at $0.099 = $98.01 > $30
        vm.deal(address(fund), 1000e8);
        vm.prank(address(fund));
        vm.expectRevert(OracleSwap.Inventory.selector);
        venue.swap{value: 1000e8}(SELL, 1000e8, 0);
    }

    function test_venue_slippage() public {
        _ready();
        (uint256 p,) = _price();
        uint256 expected = _buyOut(1e6, p);
        _expectTrade(0, BUY, 1e6, expected + 1, OracleSwap.Slippage.selector);
        vm.prank(CURATOR[0]);
        assertEq(fund.trade(ids[0], BUY, 1e6, expected), expected, "PC: minOut == out fills");
    }

    function test_venue_ended() public {
        vm.deal(address(fund), 2e8);
        vm.warp(END - 1);
        _mockFeed(5_000_000, vm.getBlockTimestamp());
        vm.prank(address(fund));
        (uint256 out,,) = venue.swap{value: 1e8}(SELL, 1e8, 0); // PC: one second before END
        assertEq(out, _sellOut(1e8, 5_000_000));
        vm.warp(END);
        _mockFeed(5_000_000, vm.getBlockTimestamp());
        vm.prank(address(fund));
        vm.expectRevert(OracleSwap.Ended.selector);
        venue.swap{value: 1e8}(SELL, 1e8, 0);
        vm.warp(END + 1 days);
        vm.prank(address(fund));
        vm.expectRevert(OracleSwap.Ended.selector);
        venue.swap{value: 1e8}(SELL, 1e8, 0);
    }

    function test_venue_withdraw_only_ops_only_after_end() public {
        vm.prank(OPS);
        vm.expectRevert(OracleSwap.NotEnded.selector);
        venue.withdraw();
        vm.warp(END - 1);
        vm.prank(OPS);
        vm.expectRevert(OracleSwap.NotEnded.selector);
        venue.withdraw();
        vm.warp(END);
        address[3] memory who = [makeAddr("outsider"), address(fund), CURATOR[0]];
        for (uint256 i; i < 3; ++i) {
            vm.prank(who[i]);
            vm.expectRevert(OracleSwap.NotOps.selector);
            venue.withdraw();
        }
        // PC: OPS at END gets everything
        uint256 h = OPS.balance;
        uint256 t = tusd.balanceOf(OPS);
        vm.prank(OPS);
        venue.withdraw();
        assertEq(OPS.balance, h + 900e8);
        assertEq(tusd.balanceOf(OPS), t + 30e6);
        assertEq(address(venue).balance, 0);
        assertEq(venue.hbarInventory(), 0);
        assertEq(venue.tusdInventory(), 0);
    }

    function test_venue_stock_only_ops() public {
        address[3] memory who = [makeAddr("outsider"), address(fund), CURATOR[0]];
        for (uint256 i; i < 3; ++i) {
            vm.deal(who[i], 1e8);
            vm.prank(who[i]);
            vm.expectRevert(OracleSwap.NotOps.selector);
            venue.stock{value: 1e8}(0);
        }
        vm.prank(OPS); // PC
        venue.stock{value: 1e8}(0);
        assertEq(venue.hbarInventory(), 901e8);
    }

    // ================================================================== deploy pairing (GH1 item 2)

    struct V {
        address fund;
        address feed;
        address tusd;
        address ops;
        uint256 age;
        uint256 end;
        uint256 gFeed;
    }

    function _goodV() internal view returns (V memory) {
        return V(address(0), FEED, address(tusd), OPS, MAX_PRICE_AGE, END, G_FEED);
    }

    /// @dev Deploys a venue (fund = the predicted fund address unless set), then the fund with the standard config.
    function _pair(V memory v, uint256[] memory agents, bytes4 err) internal returns (address f) {
        address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        if (v.fund == address(0)) v.fund = predicted;
        OracleSwap ven = new OracleSwap(v.fund, v.feed, v.tusd, v.ops, v.age, v.end, v.gFeed);
        WarrantFund.Config memory c = _config(address(ven), address(tusd), END);
        if (agents.length != 99) c.agentIds = agents;
        if (err != bytes4(0)) {
            vm.expectRevert(err);
            new WarrantFundHarness(c);
        } else {
            WarrantFundHarness wf = new WarrantFundHarness(c);
            f = address(wf);
            assertEq(f, predicted);
        }
    }

    function _std() internal pure returns (uint256[] memory a) {
        a = new uint256[](99); // sentinel: keep the standard 3 ids
    }

    function test_deploy_bad_venue_each_field() public {
        bytes4 bad = WarrantFund.BadVenue.selector;
        V memory v = _goodV();
        v.fund = makeAddr("notTheFund");
        _pair(v, _std(), bad);
        v = _goodV();
        v.feed = makeAddr("otherFeed");
        _pair(v, _std(), bad);
        v = _goodV();
        v.age = MAX_PRICE_AGE + 1;
        _pair(v, _std(), bad);
        v = _goodV();
        v.end = END + 1;
        _pair(v, _std(), bad);
        v = _goodV();
        v.tusd = makeAddr("otherTusd");
        _pair(v, _std(), bad);
        v = _goodV();
        v.ops = makeAddr("otherOps");
        _pair(v, _std(), bad);
        v = _goodV();
        v.gFeed = G_FEED + 1;
        _pair(v, _std(), bad);
    }

    function test_deploy_bad_agent_lists() public {
        bytes4 bad = WarrantFund.BadDeploy.selector;
        _pair(_goodV(), new uint256[](0), bad);
        uint256[] memory a = new uint256[](4);
        (a[0], a[1], a[2], a[3]) = (ids[0], ids[1], ids[2], 999_999);
        _pair(_goodV(), a, bad);
        a = new uint256[](3);
        (a[0], a[1], a[2]) = (ids[0], ids[1], ids[0]);
        _pair(_goodV(), a, bad);
        a = new uint256[](2);
        (a[0], a[1]) = (ids[1], ids[1]);
        _pair(_goodV(), a, bad);
        a = new uint256[](3);
        (a[0], a[1], a[2]) = (ids[0], 0, ids[2]);
        _pair(_goodV(), a, bad);
        a = new uint256[](1);
        _pair(_goodV(), a, bad); // [0]
    }

    function test_PC_deploy_correct_pairing() public {
        address f = _pair(_goodV(), _std(), bytes4(0));
        WarrantFund wf = WarrantFund(payable(f));
        assertEq(address(wf.WARRANT().FUND()), f, "the warrant's FUND is its creator");
        assertEq(OracleSwap(wf.VENUE()).FUND(), f);
        uint256[] memory a = new uint256[](1);
        a[0] = ids[0];
        _pair(_goodV(), a, bytes4(0));
        a = new uint256[](2);
        (a[0], a[1]) = (ids[0], ids[2]);
        _pair(_goodV(), a, bytes4(0));
    }

    // ================================================================== H16 (trade, heartbeat, deposit, status)

    function _outage(bytes memory code) internal {
        _ready();
        uint256 h = _trade(0, BUY, 2e6);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        vm.etch(address(IDENTITY), code);
        uint256 id = ids[0];

        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE), "not ACTIVE during an outage");
        assertEq(r, WarrantCore.R_IDENTITY_UNKNOWN);

        _expectTrade(0, BUY, 1e6, 0, WarrantFund.IdentityRead.selector);

        vm.expectEmit(true, false, false, false, address(fund));
        emit IdentityUnknown(id);
        uint256 out = _trade(0, SELL, h / 2);
        assertEq(out, _sellOut(h / 2, _priceNow()), "the sell fills at the feed");

        vm.warp(vm.getBlockTimestamp() + 10 minutes);
        vm.expectEmit(true, false, false, false, address(fund));
        emit IdentityUnknown(id);
        _heartbeat(0);
        assertEq(_book(0).lastHeartbeat, vm.getBlockTimestamp(), "a heartbeat still raises");

        vm.startPrank(OPS);
        tusd.approve(address(fund), 1e6);
        vm.expectRevert(WarrantFund.IdentityRead.selector);
        fund.deposit(1e6);
        vm.stopPrank();

        fund.latchVoid(id);
        assertEq(_book(0).voidAt, 0, "a failed read latches nothing");
        (s, r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE));
        assertEq(r, WarrantCore.R_IDENTITY_UNKNOWN);
    }

    function _priceNow() internal view returns (uint256 p) {
        (p,) = _price();
    }

    function test_H16_identity_reverts() public {
        _outage(CODE_REVERT);
    }

    function test_H16_identity_burns_gas() public {
        _outage(CODE_BURN);
    }

    function test_H16_identity_returns_64_bytes() public {
        _outage(CODE_RET64);
    }

    function test_H16_identity_return_bomb() public {
        _outage(CODE_BOMB);
    }

    function test_H16_identity_dirty_word() public {
        _outage(CODE_DIRTY);
    }

    function test_PC_H16_honest_callees() public {
        _ready();
        uint256 h = _trade(0, BUY, 2e6);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE));
        assertEq(r, WarrantCore.R_NONE);
        assertGt(_trade(0, SELL, h / 2), 0);
        vm.warp(vm.getBlockTimestamp() + 30 minutes);
        assertGt(_trade(0, BUY, 1e6), 0, "a BUY fills");
        _heartbeat(0);
        assertEq(_book(0).lastHeartbeat, vm.getBlockTimestamp());
        uint256 pend = fund.pendingDeposit();
        vm.startPrank(OPS);
        tusd.approve(address(fund), 1e6);
        fund.deposit(1e6);
        vm.stopPrank();
        assertEq(fund.pendingDeposit(), pend + 1e6, "deposit queued");
    }
}
