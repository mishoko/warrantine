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

    constructor(FundClock c, HssMock h) {
        (clock, hss) = (c, h);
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
        vm.prank(s.to, s.to);
        (bool ok,) = s.to.call{gas: s.gasLimit}(s.data);
        if (ok) ++fires;
        else ++tickReverts;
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

/// @notice I-CLOCK (spec §9.2): at most one pending schedule can extend the chain (the one calling tick(currentSeq)),
///         and no pending schedule calls a seq above currentSeq, whatever the order of scheduled calls (early, on time,
///         late), outside ticks and failed schedules. On the 296 fork with the real fund; HSS is the `HssMock` model.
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
        uint256 live;
        for (uint256 k; k < hss.count(); ++k) {
            if (hss.get(k).done) continue;
            uint256 seq = hss.seqOf(k);
            assertLe(seq, cur, "a pending schedule above currentSeq");
            if (seq == cur) ++live;
        }
        assertLe(live, 1, "at most one pending schedule extends the chain");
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
        if (runs < 16) return;
        assertGt(fires, 0, "coverage: no scheduled call ran");
        assertGt(late, 0, "coverage: no late call");
        assertGt(restarts, 0, "coverage: no outside restart");
        assertGt(refused, 0, "coverage: no refused outside tick");
    }

    function _acc(string memory key, uint256 add) internal returns (uint256 sum) {
        sum = vm.envOr(key, uint256(0)) + add;
        vm.setEnv(key, vm.toString(sum));
    }
}
