// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../src/interfaces/IERC8004.sol";
import {CuratorBundler} from "touchstone/periphery/CuratorBundler.sol";
import {Vm} from "forge-std/Vm.sol";

/// @notice T-Q (one terminal 0, idempotent, RecordPending retry, every gas limit), A15 (false quarantine), V-S (VOID
///         and quarantine, r5-m4), A4 (operator revoke), A11 (retiring), on the live vaults through the real
///         keeper path and the real ERC-8004 Validation registry. Each cell asserts the attack fails AND has a
///         positive control.
interface IApprovals {
    function setApprovalForAll(address op, bool ok) external;
    function approve(address to, uint256 id) external;
    function isApprovedForAll(address owner, address op) external view returns (bool);
    function getApproved(uint256 id) external view returns (address);
}

contract QuarantineTest is RegistryBase {
    bytes32 internal constant T_RESPONSE =
        keccak256("ValidationResponse(address,uint256,bytes32,uint8,string,bytes32,string)");

    function _bound(bool kestrel) internal returns (Agent memory a) {
        a = _live(kestrel);
        _bind(a);
    }

    /// @notice The number of Validation-registry logs in the recorded logs (each response emits one).
    function _validationLogs(Vm.Log[] memory logs) internal pure returns (uint256 n) {
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].emitter == address(VALIDATION)) ++n;
        }
    }

    function _assertZeroRecorded(Agent memory a) internal view {
        (address validator, uint256 aid, uint8 resp, bytes32 rhash, string memory tag,) =
            VALIDATION.getValidationStatus(a.rh);
        assertEq(validator, address(reg));
        assertEq(aid, a.id);
        assertEq(resp, 0, "the response is 0");
        assertTrue(rhash != bytes32(0), "a non-zero responseHash");
        WarrantRegistry.Warrant memory w = reg.warrant(a.id);
        assertEq(rhash, keccak256(abi.encode(a.id, a.vault, w.qReason, w.qBlock)), "the decision 5 preimage (r6 c-m1)");
        assertEq(tag, "warrant:v1");
        assertTrue(reg.responded(a.rh));
    }

    // ------------------------------------------------------------------ T-Q

    function test_TQ_two_breaches_quarantine_writes_exactly_one_zero() public {
        Agent memory a = _bound(false);
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE), "PC: ACTIVE before");
        _breach(M_HOOK, 2);
        (s, r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "shown before anyone latches");
        assertEq(r, WarrantCore.R_UNLATCHED_BREACHES);
        vm.recordLogs();
        vm.prank(address(0xCAFE)); // anyone
        reg.quarantine(a.id);
        assertEq(_validationLogs(vm.getRecordedLogs()), 1, "one response");
        _assertZeroRecorded(a);
        uint64 since;
        (s, r, since) = reg.status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        assertEq(r, WarrantCore.R_BREACHES);
        assertEq(since, uint64(vm.getBlockNumber()), "since the latch block");
        assertTrue(reg.quarantinedSubject(M_VAULT));
        // idempotent: a second call writes nothing
        vm.recordLogs();
        reg.quarantine(a.id);
        assertEq(_validationLogs(vm.getRecordedLogs()), 0, "no second response");
        // the latch never returns (I-MONO), whatever happens after
        _returnRef(M_REF_TICK);
        (s,) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "latched for good");
    }

    function test_TQ_bond_burn_predicate_quarantines() public {
        // a policy whose bond-burn limit two real actions cross (the live bound is 5% of the seed bond)
        Agent memory a = _live(false);
        a.p.maxBondBurn = 50e18;
        a.salt = keccak256("small limit");
        a.rh = _file(a.owner, reg, a.id, a.vault, a.p, a.salt);
        _bind(a);
        uint256 b1 = _burnAction(false, false);
        assertGt(b1, 0);
        (WarrantCore.Status s,) = _status(a.id);
        if (b1 < 50e18) {
            vm.expectRevert(WarrantRegistry.NotBreached.selector); // PC: under the limit, no quarantine
            reg.quarantine(a.id);
            _burnAction(false, true);
        }
        uint8 r;
        (s, r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        assertEq(r, WarrantCore.R_UNLATCHED_BOND_BURN);
        reg.quarantine(a.id);
        (s, r) = _status(a.id);
        assertEq(r, WarrantCore.R_BOND_BURN);
        _assertZeroRecorded(a);
    }

    function test_TQ_record_pending_then_retry() public {
        Agent memory a = _bound(false);
        _breach(M_HOOK, 2);
        // the Validation registry fails (a callee failure, injected): the latch holds, the record is pending
        vm.mockCallRevert(address(VALIDATION), abi.encodeWithSelector(IValidationRegistry.validationResponse.selector), "down");
        vm.expectEmit(true, false, false, true, address(reg));
        emit WarrantRegistry.RecordPending(a.id, a.rh);
        reg.quarantine(a.id);
        assertFalse(reg.responded(a.rh), "not recorded");
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "the latch alone gates");
        assertEq(r, WarrantCore.R_BREACHES);
        vm.clearMockedCalls();
        // anyone retries; exactly one 0
        vm.recordLogs();
        reg.quarantine(a.id);
        assertEq(_validationLogs(vm.getRecordedLogs()), 1);
        _assertZeroRecorded(a);
        vm.recordLogs();
        reg.quarantine(a.id);
        assertEq(_validationLogs(vm.getRecordedLogs()), 0);
    }

    /// @notice T-Q2: at every gas limit from ample down to failure, a call either reverts (nothing latched) or latches
    ///         AND records; a caller-chosen gas never yields a latch with a pending record.
    function test_TQ2_every_gas_limit_reverts_or_records() public {
        Agent memory a = _bound(false);
        _breach(M_HOOK, 2);
        uint256 recorded;
        uint256 reverted;
        for (uint256 g = 2_400_000; g >= 200_000; g -= 25_000) {
            uint256 snap = vm.snapshotState();
            vm.recordLogs();
            (bool ok,) = address(reg).call{gas: g}(abi.encodeCall(WarrantRegistry.quarantine, (a.id)));
            Vm.Log[] memory logs = vm.getRecordedLogs();
            if (ok) {
                ++recorded;
                assertTrue(reg.responded(a.rh), "a successful call recorded");
                assertEq(_validationLogs(logs), 1);
                for (uint256 i; i < logs.length; ++i) {
                    assertTrue(logs[i].topics[0] != WarrantRegistry.RecordPending.selector, "no pending at any gas");
                }
            } else {
                ++reverted;
                (WarrantCore.Status s, uint8 r) = _status(a.id);
                assertEq(r, WarrantCore.R_UNLATCHED_BREACHES, "a reverted call latched nothing");
                assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
            }
            vm.revertToState(snap);
        }
        assertGt(recorded, 0, "PC: ample gas records");
        assertGt(reverted, 0, "low gas reverts");
    }

    // ------------------------------------------------------------------ A15: false quarantine

    /// @notice The quarantine latch never moves (I-MONO, as a cell): a second quarantine blocks later, with the
    ///         predicate still holding (breaches never decrease), keeps the first latch's block and reason and writes
    ///         nothing more (MU-099: re-judging a latched agent would move the latch). PC: the first call latches.
    function test_the_quarantine_latch_never_moves() public {
        Agent memory a = _bound(false);
        _breach(M_HOOK, 2);
        reg.quarantine(a.id); // PC
        WarrantRegistry.Warrant memory w1 = reg.warrant(a.id);
        assertGt(w1.qBlock, 0);
        assertTrue(reg.responded(a.rh));
        vm.roll(vm.getBlockNumber() + 25);
        _breach(M_HOOK, 1); // the predicate still holds, more strongly
        vm.recordLogs();
        reg.quarantine(a.id);
        WarrantRegistry.Warrant memory w2 = reg.warrant(a.id);
        assertEq(w2.qBlock, w1.qBlock, "the latch block never moves");
        assertEq(w2.qReason, w1.qReason, "the latch reason never changes");
        assertEq(_validationLogs(vm.getRecordedLogs()), 0, "nothing more is written");
    }

    function test_A15_no_predicate_reverts() public {
        Agent memory a = _bound(false);
        vm.expectRevert(WarrantRegistry.NotBreached.selector);
        reg.quarantine(a.id);
        _breach(M_HOOK, 1); // one breach of two
        vm.expectRevert(WarrantRegistry.NotBreached.selector);
        reg.quarantine(a.id);
        vm.expectRevert(WarrantRegistry.NotBound.selector);
        reg.quarantine(999_999);
        _breach(M_HOOK, 1); // PC: the second breach
        (, uint8 r0, uint64 since0) = reg.status(a.id);
        assertEq(r0, WarrantCore.R_UNLATCHED_BREACHES);
        assertEq(since0, reg.warrant(a.id).bindBlock, "an unlatched status's since is the bind block (r6 c-m1)");
        assertLt(since0, uint64(vm.getBlockNumber()));
        reg.quarantine(a.id);
        _assertZeroRecorded(a);
    }

    function test_A15_VS_void_without_predicate_writes_nothing() public {
        Agent memory a = _bound(false);
        vm.prank(a.owner);
        IDENTITY.unsetAgentWallet(a.id); // the owner clears the wallet: VOID
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID), "VOID shown before the latch");
        assertEq(r, WarrantCore.R_VOID_WALLET);
        vm.roll(vm.getBlockNumber() + 3);
        (,, uint64 sinceLive) = reg.status(a.id);
        assertEq(sinceLive, reg.warrant(a.id).bindBlock, "a live VOID's since is the bind block (r6 c-m1)");
        vm.expectRevert(WarrantRegistry.NotBreached.selector);
        reg.quarantine(a.id);
        vm.roll(vm.getBlockNumber() + 1);
        // G4 D3 (AV-13): the logs are counted on the VOID latch, a call that does not revert (a reverted frame keeps no
        // log, so counting the refused quarantine's could never fail); the PC that a 0 shows up as one log is test_VS_*
        vm.recordLogs();
        reg.latchVoid(a.id);
        assertEq(_validationLogs(vm.getRecordedLogs()), 0, "no 0 for a VOID alone");
        uint64 since;
        (s, r, since) = reg.status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID));
        assertEq(since, uint64(vm.getBlockNumber()), "since the VOID latch");
        assertGt(since, reg.warrant(a.id).bindBlock);
        assertFalse(reg.responded(a.rh));
    }

    // ------------------------------------------------------------------ V-S: VOID and quarantine (r5-m4)

    function test_VS_void_by_wallet_reset_then_two_breaches_writes_one_zero() public {
        Agent memory a = _bound(false);
        vm.prank(a.owner);
        IDENTITY.unsetAgentWallet(a.id);
        reg.latchVoid(a.id);
        _breach(M_HOOK, 2); // the bound key's conduct after the VOID still counts
        vm.recordLogs();
        reg.quarantine(a.id);
        assertEq(_validationLogs(vm.getRecordedLogs()), 1);
        _assertZeroRecorded(a);
        (WarrantCore.Status s,) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "QUARANTINED outranks VOID");
    }

    function test_VS_void_by_transfer_then_two_breaches_writes_one_zero() public {
        Agent memory a = _bound(false);
        vm.prank(a.owner);
        IDENTITY.transferFrom(a.owner, address(0xB17E2), a.id);
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID));
        assertEq(r, WarrantCore.R_VOID_OWNER);
        _breach(M_HOOK, 2);
        reg.quarantine(a.id); // latches VOID, then QUARANTINE on the predicate
        _assertZeroRecorded(a);
        WarrantRegistry.Warrant memory w = reg.warrant(a.id);
        assertGt(w.voidBlock, 0, "the VOID latch was taken too");
    }

    function test_VS_two_breaches_then_void_writes_one_zero() public {
        Agent memory a = _bound(false);
        _breach(M_HOOK, 2);
        vm.prank(a.owner);
        IDENTITY.unsetAgentWallet(a.id); // a VOID cannot shield a breach already latched by the hook
        vm.recordLogs();
        reg.quarantine(a.id);
        assertEq(_validationLogs(vm.getRecordedLogs()), 1);
        _assertZeroRecorded(a);
    }

    // ------------------------------------------------------------------ A4: operator revoke

    function test_A4_revoking_operators_does_not_stop_the_zero() public {
        Agent memory a = _bound(false);
        IApprovals id721 = IApprovals(address(IDENTITY));
        // grant first, so the revocations change something (c-m3)
        vm.startPrank(a.owner);
        id721.setApprovalForAll(address(reg), true);
        id721.setApprovalForAll(address(0x0BE7), true);
        id721.approve(address(reg), a.id);
        assertTrue(id721.isApprovedForAll(a.owner, address(reg)));
        assertEq(id721.getApproved(a.id), address(reg));
        id721.setApprovalForAll(address(reg), false);
        id721.setApprovalForAll(address(0x0BE7), false);
        id721.approve(address(0), a.id);
        vm.stopPrank();
        assertFalse(id721.isApprovedForAll(a.owner, address(reg)), "revoked");
        assertFalse(id721.isApprovedForAll(a.owner, address(0x0BE7)), "revoked");
        assertEq(id721.getApproved(a.id), address(0), "revoked");
        _breach(M_HOOK, 2);
        reg.quarantine(a.id); // the named validator answers; no approval is needed or consulted
        _assertZeroRecorded(a);
    }

    // ------------------------------------------------------------------ A11: retiring

    function test_A11_retire_after_the_breaches_is_quarantined() public {
        Agent memory a = _bound(false);
        _breach(M_HOOK, 2);
        vm.prank(a.owner);
        CuratorBundler(M_BUNDLER).retire();
        assertEq(_mode(M_VAULT), 2, "EXITED");
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "retiring hides nothing");
        assertEq(r, WarrantCore.R_UNLATCHED_BREACHES);
        reg.quarantine(a.id);
        _assertZeroRecorded(a);
    }

    function test_A11_retire_while_out_of_range_keeps_the_history() public {
        Agent memory a = _bound(false);
        _breach(M_HOOK, 1);
        uint32 seq = _obs(M_HOOK).breachSeq;
        vm.prank(a.owner);
        CuratorBundler(M_BUNDLER).retire();
        _keep(2);
        assertGe(_obs(M_HOOK).breachSeq, seq, "the breach count only grows");
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        if (_obs(M_HOOK).breachSeq >= 2) {
            assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        } else {
            assertEq(uint8(s), uint8(WarrantCore.Status.LAPSED), "PC: a retire with one breach is LAPSED/RETIRED");
            assertEq(r, WarrantCore.R_RETIRED);
        }
    }

    function test_retire_in_range_is_lapsed_retired() public {
        Agent memory a = _bound(false);
        vm.prank(a.owner);
        CuratorBundler(M_BUNDLER).retire();
        _keep(1);
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.LAPSED));
        assertEq(r, WarrantCore.R_RETIRED);
        vm.expectRevert(WarrantRegistry.NotBreached.selector);
        reg.quarantine(a.id);
    }

    // ------------------------------------------------------------------ the other statuses

    function test_lapsed_bond_below_min() public {
        Agent memory a = _live(false);
        a.p.minBond = uint128(SEED_BOND); // magpie's bond is already below the seed bond (its placement burned)
        a.salt = keccak256("high min");
        a.rh = _file(a.owner, reg, a.id, a.vault, a.p, a.salt);
        _bind(a);
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.LAPSED));
        assertEq(r, WarrantCore.R_BOND);
    }

    function test_stale_reference() public {
        Agent memory a = _bound(false);
        vm.roll(vm.getBlockNumber() + 2 * GRID + 1); // nobody refreshes
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE));
        assertEq(r, WarrantCore.R_STALE_REF);
        _keep(1); // PC: the keeper refreshes
        (s,) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE));
    }

    function test_identity_outage_is_stale_identity_unknown_and_latches_nothing() public {
        Agent memory a = _bound(false);
        vm.mockCallRevert(
            address(IDENTITY), abi.encodeWithSelector(IIdentityRegistry.getAgentWallet.selector), "outage"
        );
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE));
        assertEq(r, WarrantCore.R_IDENTITY_UNKNOWN);
        reg.latchVoid(a.id);
        assertEq(reg.warrant(a.id).voidBlock, 0, "an outage latches nothing");
        _breach(M_HOOK, 2);
        reg.quarantine(a.id); // a quarantine is never refused by an outage
        vm.clearMockedCalls();
        _assertZeroRecorded(a);
    }

    /// @notice r5 c-M1: the OWNER half of the Identity catch, after bind. (i) ownerOf fails alone and (ii) both reads
    ///         fail: STALE/IDENTITY_UNKNOWN, latchVoid latches nothing, and a later quarantine still writes the 0.
    ///         (iii) ownerOf fails while the wallet was cleared: VOID/VOID_WALLET (a successful differing read is VOID
    ///         even if the other read failed; decision 9). PC: mocks cleared, ACTIVE.
    function test_identity_outage_owner_half_never_latches_void() public {
        Agent memory a = _bound(false);
        bytes memory ownerSel = abi.encodeWithSelector(IIdentityRegistry.ownerOf.selector);
        bytes memory walletSel = abi.encodeWithSelector(IIdentityRegistry.getAgentWallet.selector);
        for (uint256 c; c < 2; ++c) {
            vm.mockCallRevert(address(IDENTITY), ownerSel, "outage");
            if (c == 1) vm.mockCallRevert(address(IDENTITY), walletSel, "outage");
            (WarrantCore.Status s, uint8 r) = _status(a.id);
            assertEq(uint8(s), uint8(WarrantCore.Status.STALE), "(i)/(ii) unknown, not VOID or ACTIVE");
            assertEq(r, WarrantCore.R_IDENTITY_UNKNOWN);
            reg.latchVoid(a.id);
            assertEq(reg.warrant(a.id).voidBlock, 0, "(i)/(ii) an outage latches nothing");
            vm.clearMockedCalls();
            (s,) = _status(a.id);
            assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE), "PC: the outage ends, ACTIVE");
        }
        // (iii)
        uint256 snap = vm.snapshotState();
        vm.prank(a.owner);
        IDENTITY.unsetAgentWallet(a.id);
        vm.mockCallRevert(address(IDENTITY), ownerSel, "outage");
        (WarrantCore.Status s3, uint8 r3) = _status(a.id);
        assertEq(uint8(s3), uint8(WarrantCore.Status.VOID), "(iii) the wallet read succeeds and differs");
        assertEq(r3, WarrantCore.R_VOID_WALLET);
        vm.clearMockedCalls();
        vm.revertToState(snap);
        // after (i)/(ii): the breaches still quarantine and write exactly one 0
        vm.mockCallRevert(address(IDENTITY), ownerSel, "outage");
        _breach(M_HOOK, 2);
        reg.quarantine(a.id);
        vm.clearMockedCalls();
        assertEq(reg.warrant(a.id).voidBlock, 0);
        _assertZeroRecorded(a);
    }

    /// @notice r5 c-m1: the VOID latch is permanent: a later, different change (an NFT transfer after a wallet reset)
    ///         never moves its block or its reason, so since stays the latch block (decision 7).
    function test_void_latch_never_moves() public {
        Agent memory a = _bound(false);
        vm.prank(a.owner);
        IDENTITY.unsetAgentWallet(a.id);
        reg.latchVoid(a.id);
        uint64 x = reg.warrant(a.id).voidBlock;
        assertEq(x, uint64(vm.getBlockNumber()));
        assertEq(reg.warrant(a.id).voidReason, WarrantCore.R_VOID_WALLET);
        _keep(3);
        vm.prank(a.owner);
        IDENTITY.transferFrom(a.owner, address(0xB0B0), a.id);
        reg.latchVoid(a.id);
        WarrantRegistry.Warrant memory w = reg.warrant(a.id);
        assertEq(w.voidBlock, x, "the block never moves");
        assertEq(w.voidReason, WarrantCore.R_VOID_WALLET, "the reason never changes");
        (WarrantCore.Status s, uint8 r, uint64 since) = reg.status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID));
        assertEq(r, WarrantCore.R_VOID_WALLET);
        assertEq(since, x);
    }
}
