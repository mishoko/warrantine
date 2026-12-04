// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {Obs} from "touchstone/types/Obs.sol";
import {ITouchstoneHook} from "touchstone/interfaces/ITouchstoneHook.sol";
import {IIdentityRegistry} from "../../src/interfaces/IERC8004.sol";

/// @notice Spec §9.2: a fuzz of `status()` over records, bonds and ages. A bound live agent (magpie, on the real
///         vault) is put in a random state:
///         - the vault's epoch (the lag, 0 to 2K+4) and its bond-burn records over the whole window;
///         - the bond, the mode, the hook's breach count and reference freshness;
///         - the NFT owner and the agent wallet (each the same, changed, or an outage);
///         - optionally, quarantine and VOID latches taken earlier.
///
///         The test's own reference, written from the §3.1 order and not from the registry's code, gives the expected
///         (status, reason, since). The reference reads the vault's raw storage.
contract StatusFuzzTest is RegistryBase {
    Agent internal a;
    WarrantRegistry.Warrant internal w0;

    function setUp() public override {
        super.setUp();
        a = _live(false);
        _bind(a);
        w0 = reg.warrant(a.id);
    }

    struct In {
        uint8 lag;
        uint256 seed;
        uint8 burnScale; // 0 none, 1 small, 2 large: how big the records are
        uint8 breaches;
        bool refFresh;
        bool exited;
        bool lowBond;
        uint8 ownerMode; // 0 same, 1 changed, 2 outage
        uint8 walletMode;
        bool qLatch;
        bool vLatch;
        uint8 depth; // the rung the run aims at: every earlier rung is forced not to apply (g1-evidence e-m4)
    }

    function _mockObs(uint32 breaches, bool fresh) internal {
        Obs memory o = _obs(a.hook);
        (o.breachSeq, o.refFresh) = (breaches, fresh);
        vm.mockCall(a.hook, abi.encodeWithSelector(ITouchstoneHook.obs.selector), abi.encode(o));
    }

    function _mockIdentity(uint8 ownerMode, uint8 walletMode) internal {
        bytes memory oc = abi.encodeCall(IIdentityRegistry.ownerOf, (a.id));
        bytes memory wc = abi.encodeCall(IIdentityRegistry.getAgentWallet, (a.id));
        if (ownerMode == 1) vm.mockCall(address(IDENTITY), oc, abi.encode(address(0xD00D)));
        if (ownerMode == 2) vm.mockCallRevert(address(IDENTITY), oc, "");
        if (walletMode == 1) vm.mockCall(address(IDENTITY), wc, abi.encode(address(0xBEEF)));
        if (walletMode == 2) vm.mockCallRevert(address(IDENTITY), wc, "");
    }

    function _setVault(In memory x) internal {
        uint32 cur = uint32(w0.synced) + x.lag;
        uint256 s8 = uint256(vm.load(a.vault, bytes32(SLOT_EPOCH)));
        s8 = (s8 & ~(uint256(type(uint32).max) << 40)) | (uint256(cur) << 40);
        vm.store(a.vault, bytes32(SLOT_EPOCH), bytes32(s8));
        for (uint32 e = w0.synced; e <= cur; ++e) {
            uint256 r = uint256(keccak256(abi.encode(x.seed, e)));
            uint256 v;
            if (x.burnScale == 1 && r % 3 == 0) v = r % (w0.maxBondBurn / 8);
            if (x.burnScale == 2 && r % 3 == 0) v = r % (w0.maxBondBurn / 2);
            // the record's slot also holds other fields above bit 128: keep them
            bytes32 slot = bytes32(_recordSlot(e) + 4);
            uint256 old = uint256(vm.load(a.vault, slot));
            vm.store(a.vault, slot, bytes32((old >> 128 << 128) | v));
        }
        uint256 s19 = uint256(vm.load(a.vault, bytes32(SLOT_MODE)));
        uint256 mode = x.exited ? 2 : uint8(s19 >> 32) == 2 ? 0 : uint8(s19 >> 32);
        s19 = (s19 & ~(uint256(0xff) << 32)) | (mode << 32);
        vm.store(a.vault, bytes32(SLOT_MODE), bytes32(s19));
        uint256 s17 = uint256(vm.load(a.vault, bytes32(SLOT_BOND)));
        uint256 bond = x.lowBond ? w0.minBond - 1 : w0.minBond + (x.seed % 1e18);
        vm.store(a.vault, bytes32(SLOT_BOND), bytes32((s17 >> 128 << 128) | bond));
    }

    /// The §3.1 order, from the inputs (the lower bound from the vault's raw records).
    function _expected(In memory x, WarrantRegistry.Warrant memory w)
        internal
        view
        returns (WarrantCore.Status, uint8, uint64)
    {
        if (w.qBlock != 0) return (WarrantCore.Status.QUARANTINED, w.qReason, w.qBlock);
        if (x.breaches >= w.maxBreaches) {
            return (WarrantCore.Status.QUARANTINED, WarrantCore.R_UNLATCHED_BREACHES, w.bindBlock);
        }
        uint256 lb = w.acc;
        uint32 cur = uint32(w.synced) + x.lag;
        uint256 window = x.lag < 40 ? x.lag : 40; // K = 40 (spec §4.2 decision 4), a literal: not read from the registry
        for (uint32 e = w.synced; e < w.synced + window; ++e) {
            lb += _bondBurned(a.vault, e);
        }
        lb += _bondBurned(a.vault, cur);
        if (lb >= w.maxBondBurn) {
            return (WarrantCore.Status.QUARANTINED, WarrantCore.R_UNLATCHED_BOND_BURN, w.bindBlock);
        }
        if (w.voidBlock != 0) return (WarrantCore.Status.VOID, w.voidReason, w.voidBlock);
        if (x.ownerMode == 1) return (WarrantCore.Status.VOID, WarrantCore.R_VOID_OWNER, w.bindBlock);
        if (x.walletMode == 1) return (WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, w.bindBlock);
        if (!x.refFresh) return (WarrantCore.Status.STALE, WarrantCore.R_STALE_REF, w.bindBlock);
        if (x.lag > 40) return (WarrantCore.Status.STALE, WarrantCore.R_STALE_LAG, w.bindBlock);
        if (x.exited) return (WarrantCore.Status.LAPSED, WarrantCore.R_RETIRED, w.bindBlock);
        if (x.lowBond) return (WarrantCore.Status.LAPSED, WarrantCore.R_BOND, w.bindBlock);
        if (x.ownerMode == 2 || x.walletMode == 2) {
            return (WarrantCore.Status.STALE, WarrantCore.R_IDENTITY_UNKNOWN, w.bindBlock);
        }
        return (WarrantCore.Status.ACTIVE, WarrantCore.R_NONE, w.bindBlock);
    }

    function testFuzz_status_follows_the_spec_order(In memory x) public {
        x.lag = uint8(bound(x.lag, 0, 2 * 40 + 4));
        x.burnScale %= 3;
        x.breaches = uint8(bound(x.breaches, 0, 3));
        x.ownerMode %= 3;
        x.walletMode %= 3;
        // the §3.1 rungs in order; every rung before the target depth is forced off, so each depth is reached as
        // often as any other (draws were otherwise dominated by the first rungs)
        uint8 d = uint8(bound(x.depth, 0, 11));
        if (d > 0) x.qLatch = false;
        if (d > 1 && x.breaches >= w0.maxBreaches) x.breaches = uint8(w0.maxBreaches - 1);
        if (d > 2) x.burnScale = 0;
        if (d > 3) x.vLatch = false;
        if (d > 4 && x.ownerMode == 1) x.ownerMode = 0;
        if (d > 5 && x.walletMode == 1) x.walletMode = 0;
        if (d > 6) x.refFresh = true;
        if (d > 7 && x.lag > 40) x.lag = 40;
        if (d > 8) x.exited = false;
        if (d > 9) x.lowBond = false;
        if (d > 10) (x.ownerMode, x.walletMode) = (0, 0);
        vm.roll(vm.getBlockNumber() + 1);
        // latches taken earlier, each by its real entry
        if (x.vLatch) {
            _mockIdentity(1, 0);
            reg.latchVoid(a.id);
            vm.clearMockedCalls();
            assertGt(reg.warrant(a.id).voidBlock, 0);
        }
        if (x.qLatch) {
            _mockObs(w0.maxBreaches, true);
            reg.quarantine(a.id);
            vm.clearMockedCalls();
            assertGt(reg.warrant(a.id).qBlock, 0);
        }
        vm.roll(vm.getBlockNumber() + 3);
        // the state the status is asked about
        _setVault(x);
        _mockObs(x.breaches, x.refFresh);
        _mockIdentity(x.ownerMode, x.walletMode);
        WarrantRegistry.Warrant memory w = reg.warrant(a.id);
        (WarrantCore.Status es, uint8 er, uint64 eb) = _expected(x, w);
        (WarrantCore.Status s, uint8 r, uint64 b) = reg.status(a.id);
        assertEq(uint8(s), uint8(es), "status");
        assertEq(r, er, "reason");
        assertEq(b, eb, "since");
        assertLt(b, uint64(vm.getBlockNumber()), "since is a past block");
    }

    function _in() internal pure returns (In memory x) {
        x.refFresh = true; // the clean state: ACTIVE
    }

    /// Positive controls: the reference is not vacuous. Each named state, set by hand, gives its own (status, reason),
    /// asserted here as a literal, and the fuzz body agrees with the registry on it.
    function test_each_state_is_reached_and_agrees() public {
        uint256 snap = vm.snapshotState();
        In[13] memory xs;
        uint8[2][13] memory want = [
            [uint8(WarrantCore.Status.ACTIVE), WarrantCore.R_NONE],
            [uint8(WarrantCore.Status.QUARANTINED), WarrantCore.R_BREACHES],
            [uint8(WarrantCore.Status.QUARANTINED), WarrantCore.R_UNLATCHED_BREACHES],
            [uint8(WarrantCore.Status.QUARANTINED), WarrantCore.R_UNLATCHED_BOND_BURN],
            [uint8(WarrantCore.Status.VOID), WarrantCore.R_VOID_OWNER], // latched
            [uint8(WarrantCore.Status.VOID), WarrantCore.R_VOID_OWNER], // live
            [uint8(WarrantCore.Status.VOID), WarrantCore.R_VOID_WALLET],
            [uint8(WarrantCore.Status.STALE), WarrantCore.R_STALE_REF],
            [uint8(WarrantCore.Status.STALE), WarrantCore.R_STALE_LAG],
            [uint8(WarrantCore.Status.LAPSED), WarrantCore.R_RETIRED],
            [uint8(WarrantCore.Status.LAPSED), WarrantCore.R_BOND],
            [uint8(WarrantCore.Status.STALE), WarrantCore.R_IDENTITY_UNKNOWN],
            [uint8(WarrantCore.Status.VOID), WarrantCore.R_VOID_WALLET] // an owner outage does not hide a wallet change
        ];
        for (uint256 i; i < 13; ++i) {
            xs[i] = _in();
        }
        xs[1].qLatch = true;
        xs[2].breaches = 2;
        (xs[3].burnScale, xs[3].lag, xs[3].seed) = (2, 40, 7);
        xs[4].vLatch = true;
        xs[5].ownerMode = 1;
        xs[6].walletMode = 1;
        xs[7].refFresh = false;
        xs[8].lag = 41;
        xs[9].exited = true;
        xs[10].lowBond = true;
        xs[11].ownerMode = 2;
        (xs[12].ownerMode, xs[12].walletMode) = (2, 1);
        for (uint256 i; i < 13; ++i) {
            vm.revertToState(snap);
            vm.clearMockedCalls(); // a snapshot does not hold mocks: clear the last state's
            testFuzz_status_follows_the_spec_order(xs[i]);
            (WarrantCore.Status s, uint8 r,) = reg.status(a.id);
            assertEq(uint8(s), want[i][0], "the named status");
            assertEq(r, want[i][1], "the named reason");
        }
    }
}
