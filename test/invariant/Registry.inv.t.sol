// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {CuratorBundler} from "touchstone/periphery/CuratorBundler.sol";
import {PreSwap} from "touchstone/types/PreSwap.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {Obs} from "touchstone/types/Obs.sol";
import {ITouchstoneHook} from "touchstone/interfaces/ITouchstoneHook.sol";
import {IVaultT, IRefDriverT, IV3PoolT} from "../fork/ForkBase.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../src/interfaces/IERC8004.sol";
import {console2} from "forge-std/console2.sol";

/// @notice Drives both live vaults through the real keeper path and the curators' real actions, and the registry
///         through every open entry, in any order. Every step that the real contracts refuse is skipped (try/catch).
contract Handler {
    // the cheatcodes (the handler is not a Test)
    VmLike internal constant vm = VmLike(address(uint160(uint256(keccak256("hevm cheat code")))));

    WarrantRegistry public reg;
    uint256[2] public ids;
    address[2] public vaults;
    address[2] public hooks;
    address[2] public bundlers;
    address[2] public owners;
    address public relayer;
    address public driver;
    address public refPool;
    uint256 public grid;
    // ghosts
    uint64[2] public firstQBlock;
    uint8[2] public firstQReason;
    uint64[2] public firstVoidBlock;
    bool[2] public walletCleared;
    uint256 public calls;
    // coverage ghost (G4 D2): either hook's breach count rose above its value at setUp, at any step of the run
    uint32[2] internal breach0;
    bool public breached;

    constructor(
        WarrantRegistry r,
        uint256[2] memory ids_,
        address[2] memory v,
        address[2] memory h,
        address[2] memory b,
        address[2] memory o,
        address relayer_,
        address driver_,
        address refPool_,
        uint256 grid_
    ) {
        (reg, ids, vaults, hooks, bundlers, owners) = (r, ids_, v, h, b, o);
        (relayer, driver, refPool, grid) = (relayer_, driver_, refPool_, grid_);
        (breach0[0], breach0[1]) = (ITouchstoneHook(h[0]).obs().breachSeq, ITouchstoneHook(h[1]).obs().breachSeq);
    }

    function _seeBreach() internal {
        if (breached) return;
        for (uint256 j; j < 2; ++j) {
            if (ITouchstoneHook(hooks[j]).obs().breachSeq > breach0[j]) breached = true;
        }
    }

    function keep(uint8 n) public {
        n = n % 4 + 1;
        for (uint256 i; i < n; ++i) {
            vm.roll(vm.getBlockNumber() + grid);
            vm.warp(vm.getBlockTimestamp() + grid * 12);
            for (uint256 j; j < 2; ++j) {
                ITouchstoneHook(hooks[j]).refreshRef();
                IVaultT(vaults[j]).poke();
            }
        }
        _seeBreach();
        ++calls;
    }

    function moveRef(int16 delta) public {
        int24 d = int24(delta) % 1800;
        (uint160 s, int24 t,,,,,) = IV3PoolT(refPool).slot0();
        uint160 target = TickMath.getSqrtPriceAtTick(t + d);
        if (target == s) return;
        bool down = target < s;
        vm.prank(relayer);
        try IRefDriverT(driver).swap(down, down ? 2_000_000e6 : 1_000e18, target) {} catch {}
        _seeBreach();
        ++calls;
    }

    function act(bool which, bool up) public {
        uint256 i = which ? 1 : 0;
        int24 ref = ITouchstoneHook(hooks[i]).obs().refTick;
        int24 cc = ref / 10 * 10;
        vm.prank(owners[i]);
        try CuratorBundler(bundlers[i]).setPositions(
            cc - 1000, cc + 1000, PreSwap(false, false, 0), TickMath.getSqrtPriceAtTick(up ? ref + 55 : ref - 55),
            type(uint256).max
        ) {} catch {}
        _seeBreach();
        ++calls;
    }

    function sync(bool which, uint16 n) public {
        reg.sync(ids[which ? 1 : 0], n % 64);
        ++calls;
    }

    function quarantine(bool which) public {
        uint256 i = which ? 1 : 0;
        try reg.quarantine(ids[i]) {} catch {}
        _ghost(i);
        ++calls;
    }

    function latchVoid(bool which) public {
        uint256 i = which ? 1 : 0;
        reg.latchVoid(ids[i]);
        _ghost(i);
        ++calls;
    }

    function clearWallet(bool which) public {
        uint256 i = which ? 1 : 0;
        if (walletCleared[i]) return;
        vm.prank(owners[i]);
        IIdentityRegistry(0x8004A818BFB912233c491871b3d84c89A494BD9e).unsetAgentWallet(ids[i]);
        walletCleared[i] = true;
        ++calls;
    }

    function _ghost(uint256 i) internal {
        WarrantRegistry.Warrant memory w = reg.warrant(ids[i]);
        if (firstQBlock[i] == 0 && w.qBlock != 0) (firstQBlock[i], firstQReason[i]) = (w.qBlock, w.qReason);
        if (firstVoidBlock[i] == 0 && w.voidBlock != 0) firstVoidBlock[i] = w.voidBlock;
        _seeBreach();
    }
}

interface VmLike {
    function roll(uint256) external;
    function warp(uint256) external;
    function prank(address) external;
    function getBlockNumber() external view returns (uint256);
    function getBlockTimestamp() external view returns (uint256);
}

/// @notice I-MONO, I-WRITE, I-ACC, I-BIND and the predicate rule ("once a predicate holds, never ACTIVE or LAPSED"),
///         over random sequences on the live vaults (64 runs x 64 calls; 256 x 128 once at the code gate).
contract RegistryInvariantTest is RegistryBase {
    Handler internal h;
    Agent internal ka;
    Agent internal ma;

    function setUp() public override {
        super.setUp();
        ka = _live(true);
        ma = _live(false);
        // small limits, so random sequences reach both predicates
        ka.p.maxBondBurn = 60e18;
        ka.salt = keccak256("inv k");
        ka.rh = _file(ka.owner, reg, ka.id, ka.vault, ka.p, ka.salt);
        _bind(ka);
        _bind(ma);
        h = new Handler(
            reg, [ka.id, ma.id], [K_VAULT, M_VAULT], [K_HOOK, M_HOOK], [K_BUNDLER, M_BUNDLER], [K_OWNER, M_OWNER],
            RELAYER, MIRROR_DRIVER, REF_POOL, GRID
        );
        targetContract(address(h));
    }

    function _agent(uint256 i) internal view returns (Agent memory) {
        return i == 0 ? ka : ma;
    }

    /// I-MONO: a quarantine latch never clears and never changes; QUARANTINED is served from then on.
    function invariant_I_MONO() public view {
        for (uint256 i; i < 2; ++i) {
            WarrantRegistry.Warrant memory w = reg.warrant(_agent(i).id);
            // the VOID latch never clears or moves, whatever the quarantine latch (r5 c-m1)
            if (h.firstVoidBlock(i) != 0) assertEq(w.voidBlock, h.firstVoidBlock(i), "the VOID latch never changes");
            if (h.firstQBlock(i) == 0) continue;
            assertEq(w.qBlock, h.firstQBlock(i), "the latch block never changes");
            assertEq(w.qReason, h.firstQReason(i));
            (WarrantCore.Status s,,) = reg.status(_agent(i).id);
            assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        }
    }

    /// I-WRITE: the only response ever written is one terminal 0 with our tag, and only after the quarantine latch.
    function invariant_I_WRITE() public view {
        for (uint256 i; i < 2; ++i) {
            Agent memory a = _agent(i);
            (,, uint8 resp, bytes32 rhash, string memory tag,) = VALIDATION.getValidationStatus(a.rh);
            if (reg.responded(a.rh)) {
                assertEq(resp, 0);
                assertEq(tag, "warrant:v1");
                assertTrue(rhash != bytes32(0));
                assertGt(reg.warrant(a.id).qBlock, 0, "a record only after the latch");
            } else {
                assertEq(bytes(tag).length, 0, "no response before the record");
                assertEq(rhash, bytes32(0));
            }
        }
    }

    /// I-ACC: the accumulator equals the vault's own records over [EPOCH_FLOOR, synced), and never passes the open epoch.
    function invariant_I_ACC() public view {
        for (uint256 i; i < 2; ++i) {
            Agent memory a = _agent(i);
            WarrantRegistry.Warrant memory w = reg.warrant(a.id);
            uint32 cur = _epochOf(a.vault);
            assertLe(w.synced, cur, "never past the open epoch");
            uint256 sum;
            for (uint32 e = reg.EPOCH_FLOOR(); e < w.synced; ++e) {
                sum += _bondBurned(a.vault, e);
            }
            assertEq(w.acc, sum, "acc = the records");
            (uint256 lb,) = reg.bondBurnedLowerBound(a.id);
            assertGe(lb, w.acc, "the bound includes acc");
        }
    }

    /// The predicate rule, from the vault's own records (not the registry's bound; c-m2): once a predicate holds, the
    /// status is never ACTIVE or LAPSED; and it is QUARANTINED whenever the breaches hold, or the true burned sum
    /// crosses the limit with lag <= K (then the bound's window covers every unsynced record).
    function invariant_predicate_never_warranted() public view {
        for (uint256 i; i < 2; ++i) {
            Agent memory a = _agent(i);
            WarrantRegistry.Warrant memory w = reg.warrant(a.id);
            uint32 cur = _epochOf(a.vault);
            uint256 truth;
            for (uint32 e = reg.EPOCH_FLOOR(); e <= cur; ++e) {
                truth += _bondBurned(a.vault, e);
            }
            bool breaches = _obs(a.hook).breachSeq >= w.maxBreaches;
            bool burned = truth >= w.maxBondBurn;
            uint256 lag = cur > w.synced ? cur - w.synced : 0;
            (WarrantCore.Status s,,) = reg.status(a.id);
            if (breaches || burned) {
                assertTrue(s != WarrantCore.Status.ACTIVE && s != WarrantCore.Status.LAPSED, "never warranted");
            }
            if (breaches || (burned && lag <= reg.K())) {
                assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "a provable predicate is shown");
            }
        }
    }

    /// Coverage (G4 D2): what each run reached, logged; and a campaign-wide check that the handler latched a quarantine
    /// (with its record, I-WRITE's `responded` branch), latched a VOID and drove a breach, so a vacuous campaign cannot
    /// pass. A single run need not reach all three, so as in Hedera.inv.t.sol the runs of >= 48 calls are counted in the
    /// process environment (summed across this suite's invariant functions), and the check fires from the 16th such run.
    function afterInvariant() public {
        console2.log("coverage q0 q1 v0", h.firstQBlock(0), h.firstQBlock(1), h.firstVoidBlock(0));
        console2.log("coverage v1 breached calls", h.firstVoidBlock(1), h.breached() ? 1 : 0, h.calls());
        if (h.calls() < 48) return;
        bool q = h.firstQBlock(0) != 0 || h.firstQBlock(1) != 0;
        bool rec = reg.responded(ka.rh) || reg.responded(ma.rh);
        bool v = h.firstVoidBlock(0) != 0 || h.firstVoidBlock(1) != 0;
        uint256 runs = _acc("RINV_RUNS", 1);
        uint256 qs = _acc("RINV_QUARANTINES", q ? 1 : 0);
        uint256 recs = _acc("RINV_RECORDS", rec ? 1 : 0);
        uint256 voids = _acc("RINV_VOIDS", v ? 1 : 0);
        uint256 breaches = _acc("RINV_BREACHES", h.breached() ? 1 : 0);
        console2.log("cum runs quarantines records", runs, qs, recs);
        console2.log("cum voids breaches", voids, breaches);
        if (runs < 16) return;
        assertGt(qs, 0, "coverage: no quarantine latch");
        assertGt(recs, 0, "coverage: no quarantine record (I-WRITE's responded branch never bit)");
        assertGt(voids, 0, "coverage: no VOID latch");
        // a breach is reached in about 28% of runs (64x64): asserted from 64 counted runs, so a vacuous campaign still
        // fails while an honest one cannot fail by early sampling (r1-m1)
        if (runs >= 64) assertGt(breaches, 0, "coverage: no breach");
    }

    function _acc(string memory key, uint256 add) internal returns (uint256 sum) {
        sum = vm.envOr(key, uint256(0)) + add;
        vm.setEnv(key, vm.toString(sum));
    }

    /// I-BIND: the bound subject's fields never change after bind.
    function invariant_I_BIND() public view {
        for (uint256 i; i < 2; ++i) {
            Agent memory a = _agent(i);
            WarrantRegistry.Warrant memory w = reg.warrant(a.id);
            assertEq(w.vault, a.vault);
            assertEq(w.hook, a.hook);
            assertEq(w.wallet, a.owner);
            assertEq(w.requestHash, a.rh);
            assertEq(reg.agentOf(a.vault), a.id);
        }
    }
}
