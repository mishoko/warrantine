// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {CommonBase} from "forge-std/Base.sol";
import {StdUtils} from "forge-std/StdUtils.sol";
import {console2} from "forge-std/console2.sol";
import {HederaBase} from "../HederaBase.sol";
import {HssMock} from "../HssMock.sol";
import {FundClock} from "../../../src/hedera/FundClock.sol";

/// @notice Drives FundClock against the HSS model in any order: scheduled calls fired on time, 1-2 s early, or late
///         (a delayed old call), outsiders calling tick with any seq at any time, failed schedules of every kind.
contract ClockHandler is CommonBase, StdUtils {
    FundClock public clock;
    HssMock public hss;
    address public outsider = address(uint160(uint256(keccak256("clock inv outsider"))));

    uint256 public fires;
    uint256 public lateFires;
    uint256 public restarts;
    uint256 public failedSchedules;
    uint256 public refusedTicks;
    uint256 public tickReverts; // a scheduled call that reverted (it must never)

    // gff1-2 ghosts: HSS latency tiers, stale fires, and the states each assertion was checked on (positive controls)
    bool public firedBeyondGrace; // some schedule fired later than GRACE after its expiry
    bool public firedBeyondBound; // some schedule fired later than INTERVAL + 2·GRACE after its expiry
    uint256 public graceLateFires; // fires later than GRACE
    uint256 public staleFires; // fires of a schedule whose seq was below currentSeq
    uint256 public staleReschedules; // a stale fire that created a schedule or moved currentSeq/nextCheck (must be 0)
    uint256 public badAdvances; // currentSeq moved by a tick whose seq was not currentSeq (must be 0)
    uint256 public strongStates; // states within GRACE with exactly one pending schedule (the strong assertion bites)
    uint256 public multiPendingStates; // states with >= 2 pending schedules (the late branch was reached)
    uint256 public staleStates; // states with exactly one stale pending schedule, within the bound (the assertion is active)
    uint256 public twoStaleStates; // states with >= 2 stale pending schedules (only past INTERVAL + 2·GRACE)

    constructor(FundClock c, HssMock h) {
        (clock, hss) = (c, h);
    }

    /// The pending schedules now: in all, stale (seq < currentSeq), live (seq == currentSeq), and whether any is
    /// already later than GRACE (resp. INTERVAL + 2·GRACE) past its expiry (an HSS that has not fired by then is late).
    function scan()
        public
        view
        returns (uint256 pending, uint256 stale, uint256 live, bool overGrace, bool overBound)
    {
        uint256 cur = clock.currentSeq();
        (uint256 g, uint256 bound) = (clock.GRACE(), clock.INTERVAL() + 2 * clock.GRACE());
        for (uint256 k; k < hss.count(); ++k) {
            HssMock.Sched memory s = hss.get(k);
            if (s.done) continue;
            ++pending;
            uint256 seq = hss.seqOf(k);
            if (seq < cur) ++stale;
            else if (seq == cur) ++live;
            if (block.timestamp > s.expiry + g) overGrace = true;
            if (block.timestamp > s.expiry + bound) overBound = true;
        }
    }

    /// HSS has fired every schedule within GRACE of its expiry so far (and none pending is past it).
    function withinGrace() public view returns (bool) {
        (,,, bool overGrace,) = scan();
        return !firedBeyondGrace && !overGrace;
    }

    /// HSS has fired every schedule within INTERVAL + 2·GRACE of its expiry so far (and none pending is past it).
    function withinBound() public view returns (bool) {
        (,,,, bool overBound) = scan();
        return !firedBeyondBound && !overBound;
    }

    function _observe() internal {
        (uint256 pending, uint256 stale,,,) = scan();
        if (withinGrace() && pending == 1) ++strongStates;
        if (pending >= 2) ++multiPendingStates;
        if (stale == 1 && withinBound()) ++staleStates; // gff2-2: only states where the "at most one" assertion is active
        if (stale >= 2) ++twoStaleStates;
    }

    /// Fire one pending schedule (by index among the not-yet-run ones): early (1-2 s), on time, or late.
    function fire(uint256 pick, uint8 timing, uint16 lateMin) external {
        uint256 n = hss.count();
        uint256 pending;
        for (uint256 k; k < n; ++k) {
            if (!hss.get(k).done) ++pending;
        }
        if (pending == 0) return;
        uint256 want = pick % pending;
        uint256 k;
        for (; k < n; ++k) {
            if (hss.get(k).done) continue;
            if (want == 0) break;
            --want;
        }
        HssMock.Sched memory s = hss.get(k);
        hss.markDone(k);
        uint256 t = s.expiry - (timing % 3 == 0 ? 2 : timing % 3 == 1 ? 1 : 0);
        if (timing % 5 == 4) {
            t = s.expiry + uint256(lateMin) * 1 minutes;
            ++lateFires;
        }
        if (t > vm.getBlockTimestamp()) vm.warp(t);
        vm.roll(vm.getBlockNumber() + 1);
        uint256 now_ = vm.getBlockTimestamp();
        if (now_ > s.expiry + clock.GRACE()) {
            firedBeyondGrace = true;
            ++graceLateFires;
        }
        if (now_ > s.expiry + clock.INTERVAL() + 2 * clock.GRACE()) firedBeyondBound = true;
        uint256 seq = hss.seqOf(k);
        (uint256 cur0, uint256 next0, uint256 n0) = (clock.currentSeq(), clock.nextCheck(), hss.count());
        vm.prank(s.to, s.to);
        (bool ok,) = s.to.call{gas: s.gasLimit}(s.data);
        if (ok) ++fires;
        else ++tickReverts;
        if (seq < cur0) {
            ++staleFires;
            if (hss.count() != n0 || clock.currentSeq() != cur0 || clock.nextCheck() != next0) ++staleReschedules;
        }
        if (seq != cur0 && clock.currentSeq() != cur0) ++badAdvances;
        _observe();
    }

    /// An outsider's tick with any seq near the current one, after some time.
    function outsiderTick(uint8 seqDelta, uint32 dt) external {
        vm.warp(vm.getBlockTimestamp() + _bound(dt, 0, 4 hours));
        vm.roll(vm.getBlockNumber() + 1);
        uint256 cur = clock.currentSeq();
        uint256 seq = cur + (seqDelta % 3) - (cur > 0 ? 1 : 0);
        uint256 c0 = hss.count();
        vm.prank(outsider);
        try clock.tick(seq) {
            if (hss.count() > c0) ++restarts;
        } catch {
            ++refusedTicks;
        }
        if (seq != cur && clock.currentSeq() != cur) ++badAdvances;
        _observe();
    }

    /// The next schedules fail (mode 1-5) or succeed (0), or capacity is refused.
    function setFailure(uint8 m) external {
        uint256 mode = m % 8;
        if (mode <= 5) {
            hss.setMode(mode == 0 || mode > 5 ? 0 : mode);
            hss.setNoCapacity(false);
        } else if (mode == 6) {
            hss.setNoCapacity(true);
        } else {
            hss.setMode(0);
            hss.setNoCapacity(false);
        }
        if (mode != 0 && mode != 7) ++failedSchedules;
    }
}

/// @notice I-CLOCK (spec §9.2, gf-fix r1 gff1-2): exactly one chain: at most one pending schedule extends it (calls
///         tick(currentSeq)) and none calls a seq above currentSeq; at most one pending schedule in all while HSS fires
///         within `GRACE` of its expiry. `GRACE` cannot observe a pending schedule (§4.3): beyond `GRACE`, an outside
///         restart can leave one STALE pending schedule, which runs one checkpoint and never reschedules (the seq gate),
///         and currentSeq only advances from tick(currentSeq). Two stale schedules need an HSS latency above
///         `INTERVAL + 2·GRACE` (the second restart comes ≥ INTERVAL + GRACE after the first), so "at most one stale" is
///         asserted while every fire is within that bound. Whatever the order of scheduled calls (early, on time, late),
///         outside ticks and failed schedules. On the 296 fork with the real fund; HSS is the `HssMock` model.
contract HederaClockInvariantTest is HederaBase {
    ClockHandler internal h;
    HssMock internal hss;
    FundClock internal clock;

    function setUp() public override {
        super.setUp();
        vm.etch(address(0x16b), address(new HssMock()).code);
        hss = HssMock(address(0x16b));
        clock = new FundClock(address(fund), 6_000_000, 10 minutes);
        vm.deal(address(clock), 1_000e8);
        h = new ClockHandler(clock, hss);
        vm.prank(makeAddr("starter"));
        clock.tick(0);
        bytes4[] memory sel = new bytes4[](5);
        sel[0] = ClockHandler.fire.selector;
        sel[1] = ClockHandler.fire.selector;
        sel[2] = ClockHandler.fire.selector;
        sel[3] = ClockHandler.outsiderTick.selector;
        sel[4] = ClockHandler.setFailure.selector;
        targetSelector(FuzzSelector({addr: address(h), selectors: sel}));
        targetContract(address(h));
    }

    function invariant_I_CLOCK() public view {
        uint256 cur = clock.currentSeq();
        for (uint256 k; k < hss.count(); ++k) {
            if (hss.get(k).done) continue;
            assertLe(hss.seqOf(k), cur, "a pending schedule above currentSeq");
        }
        (uint256 pending, uint256 stale, uint256 live,,) = h.scan();
        // exactly one chain
        assertLe(live, 1, "at most one pending schedule extends the chain");
        // the strong form, while HSS fires within GRACE
        if (h.withinGrace()) assertLe(pending, 1, "at most one pending schedule in all (HSS within GRACE)");
        // beyond GRACE: at most one stale schedule (while HSS fires within INTERVAL + 2·GRACE), and it never reschedules
        if (h.withinBound()) assertLe(stale, 1, "at most one stale pending schedule");
        assertEq(h.staleReschedules(), 0, "a stale schedule rescheduled");
        assertEq(h.badAdvances(), 0, "currentSeq advanced from a seq other than currentSeq");
        assertEq(h.tickReverts(), 0, "a scheduled tick reverted");
    }

    function afterInvariant() public {
        console2.log("cov fires lateFires restarts", h.fires(), h.lateFires(), h.restarts());
        console2.log("cov failedSchedules refusedTicks seq", h.failedSchedules(), h.refusedTicks(), clock.currentSeq());
        uint256 runs = _acc("CINV_RUNS", 1);
        uint256 fires = _acc("CINV_FIRES", h.fires());
        uint256 late = _acc("CINV_LATE", h.lateFires());
        uint256 restarts = _acc("CINV_RESTARTS", h.restarts());
        uint256 refused = _acc("CINV_REFUSED", h.refusedTicks());
        console2.log("cum runs fires late", runs, fires, late);
        console2.log("cum restarts refused", restarts, refused);
        uint256 strong = _acc("CINV_STRONG", h.strongStates());
        uint256 multi = _acc("CINV_MULTI", h.multiPendingStates());
        uint256 staleS = _acc("CINV_STALE", h.staleStates());
        uint256 staleF = _acc("CINV_STALE_FIRES", h.staleFires());
        uint256 graceLate = _acc("CINV_GRACE_LATE", h.graceLateFires());
        uint256 twoStale = _acc("CINV_TWO_STALE", h.twoStaleStates());
        console2.log("cum strongStates multiPendingStates staleStates", strong, multi, staleS);
        console2.log("cum staleFires graceLateFires twoStaleStates", staleF, graceLate, twoStale);
        if (runs < 16) return;
        assertGt(fires, 0, "coverage: no scheduled call ran");
        assertGt(late, 0, "coverage: no late call");
        assertGt(restarts, 0, "coverage: no outside restart");
        assertGt(refused, 0, "coverage: no refused outside tick");
        // positive controls (gff1-2): each assertion was checked on a state where it could fail
        assertGt(strong, 0, "PC: no state within GRACE with a pending schedule (the strong assertion never bit)");
        assertGt(graceLate, 0, "PC: no fire later than GRACE");
        // The rare states (two pending schedules, a stale pending schedule and its fire) need not occur by
        // run 16 (s11: the 256x128 campaign failed here at run 16 with every I_CLOCK assertion holding), so they are
        // asserted on the campaign's last run: once the summed run count reaches the configured one. A campaign that
        // never reaches a state still fails, at its end. (forge calls afterInvariant once more, on the replay whose logs
        // it prints, so the "PC-final" line below shows in the log; a failure's shrink replays also call it.)
        if (runs < _campaignRuns()) return;
        console2.log("PC-final: rare positive controls asserted at run", runs);
        assertGt(multi, 0, "PC: the late branch (two pending schedules) was never reached");
        assertGt(staleS, 0, "PC: no stale pending schedule (the stale bound never bit)");
        assertGt(staleF, 0, "PC: no stale schedule fired (its no-reschedule never bit)");
    }

    /// The configured run count: FOUNDRY_INVARIANT_RUNS if set, else foundry.toml's (256 in the `invariant` profile,
    /// 64 by default). This suite has one invariant function, so one campaign = this many afterInvariant calls.
    function _campaignRuns() internal view returns (uint256) {
        bytes32 p = keccak256(bytes(vm.envOr("FOUNDRY_PROFILE", string("default"))));
        // the `mutation` profile runs 16 (r1-m4)
        uint256 dflt = p == keccak256("invariant") ? 256 : p == keccak256("mutation") ? 16 : 64;
        return vm.envOr("FOUNDRY_INVARIANT_RUNS", dflt);
    }

    function _acc(string memory key, uint256 add) internal returns (uint256 sum) {
        sum = vm.envOr(key, uint256(0)) + add;
        vm.setEnv(key, vm.toString(sum));
    }
}
