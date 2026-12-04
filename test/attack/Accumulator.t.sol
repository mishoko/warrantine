// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {CuratorBundler} from "touchstone/periphery/CuratorBundler.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";

interface IDeposit {
    function deposit(uint256 shares, uint256 max0, uint256 max1, address to) external returns (uint256, uint256);
}

interface IMint {
    function mint(address to, uint256 amount) external;
}

/// @notice T-ACC and A3: the bond burned is summed from the vault's own epoch records, closed epochs strictly in
///         order (no skip, no repeat), the open record on top; a top-up never offsets a burn; a lag over K shows STALE
///         unless the provable lower bound already crosses the limit.
contract AccumulatorTest is RegistryBase {
    function _sumRecords(address v, uint32 from, uint32 toExcl) internal view returns (uint256 s) {
        for (uint32 e = from; e < toExcl; ++e) {
            s += _bondBurned(v, e);
        }
    }

    function _nextEpoch() internal {
        uint32 e = _epochOf(M_VAULT);
        while (_epochOf(M_VAULT) == e) {
            _keep(1);
        }
    }

    function test_TACC_burns_across_epochs_sum_exactly() public {
        Agent memory a = _live(false);
        _bind(a);
        uint32 floor_ = reg.EPOCH_FLOOR();
        uint256 b1 = _burnAction(false, false);
        _nextEpoch();
        uint256 b2 = _burnAction(false, true);
        _nextEpoch();
        _nextEpoch();
        uint256 b3 = _burnAction(false, false);
        assertGt(b1 * b2 * b3, 0, "three real burns");
        uint32 cur = _epochOf(M_VAULT);
        uint256 closed = _sumRecords(M_VAULT, floor_, cur);
        uint256 open = _bondBurned(M_VAULT, cur);
        // nothing synced yet: the lower bound already counts every closed epoch (lag <= K) and the open record
        (uint256 lb, uint256 lag) = reg.bondBurnedLowerBound(a.id);
        assertEq(lag, cur - floor_);
        assertEq(lb, closed + open, "lower bound = all closed + open when lag <= K");
        // sync in two steps (in order); a repeat adds nothing
        reg.sync(a.id, 3);
        assertEq(reg.warrant(a.id).synced, floor_ + 3);
        reg.sync(a.id, 1000);
        WarrantRegistry.Warrant memory w = reg.warrant(a.id);
        assertEq(w.synced, cur, "synced up to the open epoch, never past it");
        assertEq(w.acc, closed, "acc = the closed records' sum");
        reg.sync(a.id, 1000); // A3: a repeat
        assertEq(reg.warrant(a.id).acc, closed, "a repeat adds nothing");
        (lb,) = reg.bondBurnedLowerBound(a.id);
        assertEq(lb, closed + open);
        // every share burned since the seed is in the records (no top-up yet): the registry's sum is the vault's truth
        assertEq(lb, SEED_BOND - _bond(M_VAULT) - uint128(_ld(M_VAULT, 20)), "seed bond - bond - reserved = burned");
    }

    function test_TACC_a_top_up_never_offsets_a_burn() public {
        Agent memory a = _live(false);
        _bind(a);
        _burnAction(false, false);
        _keep(2);
        (uint256 lb0,) = reg.bondBurnedLowerBound(a.id);
        uint256 bond0 = _bond(M_VAULT);
        // the curator buys shares and tops up its bond
        uint256 shares = 1e21;
        vm.startPrank(DEPLOYER);
        IMint(MUSDC).mint(M_OWNER, 1e12);
        IMint(MWETH).mint(M_OWNER, 1e21);
        vm.stopPrank();
        vm.startPrank(M_OWNER);
        IERC20(MUSDC).approve(M_VAULT, type(uint256).max);
        IERC20(MWETH).approve(M_VAULT, type(uint256).max);
        IDeposit(M_VAULT).deposit(shares, type(uint256).max, type(uint256).max, M_OWNER);
        IERC20(M_VAULT).approve(M_BUNDLER, shares);
        CuratorBundler(M_BUNDLER).topUpBond(shares);
        vm.stopPrank();
        assertEq(_bond(M_VAULT), bond0 + shares, "the bond grew");
        (uint256 lb1,) = reg.bondBurnedLowerBound(a.id);
        assertEq(lb1, lb0, "the burned sum did not shrink");
        // PC: a later burn still adds
        _burnAction(false, true);
        (uint256 lb2,) = reg.bondBurnedLowerBound(a.id);
        assertGt(lb2, lb1);
    }

    function test_lag_over_K_is_stale_and_sync_cures_it() public {
        Agent memory a = _live(false);
        _bind(a);
        uint32 floor_ = reg.EPOCH_FLOOR();
        while (_epochOf(M_VAULT) <= floor_ + reg.K()) {
            _keep(6);
        }
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE), "lag > K: never shown as warranted");
        assertEq(r, WarrantCore.R_STALE_LAG);
        reg.sync(a.id, 1000); // anyone
        (s,) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE), "PC: synced");
    }

    function test_lag_over_K_with_a_proven_crossing_is_quarantinable() public {
        Agent memory a = _live(false);
        a.p.maxBondBurn = 20e18; // one real action crosses it
        a.salt = keccak256("small");
        a.rh = _file(a.owner, reg, a.id, a.vault, a.p, a.salt);
        _bind(a);
        uint256 b = _burnAction(false, false);
        assertGe(b, 20e18);
        uint32 floor_ = reg.EPOCH_FLOOR();
        while (_epochOf(M_VAULT) <= floor_ + reg.K() + 2) {
            _keep(6);
        }
        (, uint256 lag) = reg.bondBurnedLowerBound(a.id);
        assertGt(lag, reg.K());
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "the bound proves it even with lag > K");
        assertEq(r, WarrantCore.R_UNLATCHED_BOND_BURN);
        reg.quarantine(a.id); // no Lag revert
        (s, r) = _status(a.id);
        assertEq(r, WarrantCore.R_BOND_BURN);
    }

    function test_sync_unbound_reverts_and_zero_is_a_noop() public {
        vm.expectRevert(WarrantRegistry.NotBound.selector);
        reg.sync(31337, 1);
        Agent memory a = _live(false);
        _bind(a);
        uint32 s0 = reg.warrant(a.id).synced;
        reg.sync(a.id, 0);
        assertEq(reg.warrant(a.id).synced, s0);
    }

    function test_floor_is_at_or_below_every_live_seed_epoch() public view {
        // g-m2: EPOCH_FLOOR <= each live vault's first record (no seed burn is dropped)
        uint32 floor_ = reg.EPOCH_FLOOR();
        assertEq(floor_, uint32(REF_POOL_INIT_BLOCK / EPOCH));
        address[2] memory vs = [K_VAULT, M_VAULT];
        for (uint256 i; i < 2; ++i) {
            uint32 first;
            for (uint32 e = floor_ - 5; e <= _epochOf(vs[i]); ++e) {
                if (_recordStart(vs[i], e) != 0) {
                    first = e;
                    break;
                }
            }
            assertGe(first, floor_, "the first record is at or after the floor");
        }
    }

    /// @notice c-M3 (decision 4, 9): the bound counts the OLDEST min(lag, K) unsynced closed epochs and the open record;
    ///         a burn in a later closed epoch is not counted until someone syncs, so the status is STALE, not
    ///         QUARANTINED, and quarantine reverts. PC: after sync the same burn quarantines.
    function test_bound_counts_only_the_oldest_K_unsynced_epochs() public {
        Agent memory a = _live(false);
        a.p.maxBondBurn = 12e18; // above the window's own records (~4.4e18), below one off-reference placement
        a.salt = keccak256("window");
        a.rh = _file(a.owner, reg, a.id, a.vault, a.p, a.salt);
        _bind(a);
        uint32 floor_ = reg.EPOCH_FLOOR();
        uint32 target = floor_ + uint32(reg.K()) + 1;
        while (_epochOf(M_VAULT) < target) {
            _keep(1);
        }
        assertEq(_epochOf(M_VAULT), target);
        uint256 b = _burnAction(false, false);
        assertGe(_bondBurned(M_VAULT, target), 12e18, "the burn is in epoch floor + K + 1 alone");
        assertGe(b, 12e18);
        while (_epochOf(M_VAULT) < target + 2) {
            _keep(1);
        }
        (uint256 lb, uint256 lag) = reg.bondBurnedLowerBound(a.id);
        assertGe(lag, reg.K() + 3);
        assertLt(lb, 12e18, "outside the window: not counted");
        (WarrantCore.Status s, uint8 r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE), "never shown as warranted");
        assertEq(r, WarrantCore.R_STALE_LAG);
        vm.expectRevert(WarrantRegistry.NotBreached.selector);
        reg.quarantine(a.id);
        // PC: anyone syncs; the same burn now proves the predicate
        reg.sync(a.id, 1000);
        (s, r) = _status(a.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        assertEq(r, WarrantCore.R_UNLATCHED_BOND_BURN);
        reg.quarantine(a.id);
        (, r) = _status(a.id);
        assertEq(r, WarrantCore.R_BOND_BURN);
    }

    /// @notice c-M3: the view's cost is bounded by K whatever the lag (the resolver serves it through eth_call).
    function test_status_gas_is_bounded_at_a_large_lag() public {
        Agent memory a = _live(false);
        _bind(a);
        uint256 e = reg.EPOCH();
        vm.roll(vm.getBlockNumber() + e * 2000);
        vm.warp(vm.getBlockTimestamp() + e * 2000 * 12);
        _keep(1);
        (, uint256 lag) = reg.bondBurnedLowerBound(a.id);
        assertGe(lag, 1900, "a real lag of ~2000 epochs");
        // cold, as the resolver's eth_call sees it (r2 c-m2)
        vm.cool(M_VAULT);
        vm.cool(M_HOOK);
        vm.cool(address(IDENTITY));
        vm.cool(0x7274e874CA62410a93Bd8bf61c69d8045E399c02); // the Identity implementation
        vm.cool(POOL_MANAGER); // the hook's slot0 read
        vm.cool(address(reg));
        uint256 g = gasleft();
        (WarrantCore.Status s, uint8 r,) = reg.status(a.id);
        uint256 used = g - gasleft();
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE));
        assertEq(r, WarrantCore.R_STALE_LAG);
        emit log_named_uint("status() gas, cold, lag ~2000", used);
        assertLt(used, 300_000, "K + 1 record reads, not lag (s2: 177,040 cold)");
    }
}
