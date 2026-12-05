// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {IFundCheckpoint} from "./IHedera.sol";

/// @notice The fund's clock (spec §4.3 FundClock): runs `WarrantFund.checkpoint()` every CHECK_INTERVAL through the
///         Hedera Schedule Service (0x16b), paying the HSS fees from its own HBAR, kept apart from the books' HBAR. Each
///         scheduled `tick(seq)` FIRST reschedules `tick(seq + 1)`, THEN runs the checkpoint under try/catch, so a
///         failing checkpoint never kills the loop. Only the scheduled call itself (`msg.sender == address(this)`)
///         reschedules, and only for `seq == currentSeq`, so a delayed old call cannot start a second chain; an outside
///         `tick(currentSeq)` may restart the loop only past `nextCheck + GRACE` (GRACE cannot observe a pending schedule: a
///         late HSS fire can leave one stale schedule, which runs one checkpoint and never reschedules). It runs
///         while its HBAR budget lasts: a balance of 0 or a failed schedule stops it silently (the watchdog alerts on a
///         missed `nextCheck`). No owner, no proxy, no setter.
contract FundClock {
    address internal constant HSS = address(0x16b);
    uint256 internal constant SUCCESS = 22; // the HSS response code for a created schedule

    IFundCheckpoint public immutable FUND;
    uint256 public immutable INTERVAL; // the fund's CHECK_INTERVAL
    uint256 public immutable GAS_LIMIT; // the scheduled gas limit, sized by the §4.3 formula (< 15M), written by script
    uint256 public immutable GRACE; // how long past nextCheck a schedule counts as dead (an outside restart)

    uint256 public currentSeq; // the only seq whose tick reschedules
    uint256 public nextCheck; // the pending schedule's expiry (0 before the first)

    event Scheduled(uint256 indexed seq, uint256 expiry, address schedule);
    event ScheduleFailed(uint256 indexed seq, uint256 rc, address schedule);
    event CheckpointFailed(uint256 indexed seq);

    error NotDue();

    constructor(address fund, uint256 gasLimit, uint256 grace) {
        FUND = IFundCheckpoint(fund);
        INTERVAL = FUND.CHECK_INTERVAL();
        (GAS_LIMIT, GRACE) = (gasLimit, grace);
    }

    /// @notice The fee HBAR.
    receive() external payable {}

    /// @notice The scheduled call (`seq == currentSeq` reschedules), or an outside restart of a dead loop. Never compares
    ///         `block.timestamp` with `nextCheck` inside the scheduled call (it reads 1-2 s early on HSS).
    function tick(uint256 seq) external {
        // an outside call: only the current seq, only past nextCheck + GRACE [MU-508] [MU-509] [MU-510]
        if (msg.sender != address(this) && (seq != currentSeq || block.timestamp <= nextCheck + GRACE)) revert NotDue();
        // FIRST the reschedule, only from the current seq [MU-511] [MU-534]
        if (seq == currentSeq) _schedule(seq);
        // THEN the checkpoint; its failure never kills the loop
        try FUND.checkpoint() {}
        catch {
            emit CheckpointFailed(seq);
        }
    }

    /// @dev Probes capacity, then `scheduleCall(self, now + INTERVAL, GAS_LIMIT, 0, tick(seq + 1))`. Never reverts: a
    ///      failed probe or schedule (rc != 22, zero address, or a malformed return) leaves currentSeq and nextCheck as
    ///      they were and emits ScheduleFailed, so an outside restart becomes possible after GRACE.
    function _schedule(uint256 seq) internal {
        uint256 expiry = block.timestamp + INTERVAL;
        (bool okP, bytes memory p) =
            HSS.staticcall(abi.encodeWithSignature("hasScheduleCapacity(uint256,uint256)", expiry, GAS_LIMIT));
        uint256 rc;
        uint256 sched;
        // [MU-512] [MU-513] [MU-514]
        if (okP && p.length == 32 && abi.decode(p, (uint256)) == 1) {
            (bool ok, bytes memory r) = HSS.call(
                abi.encodeWithSignature(
                    "scheduleCall(address,uint256,uint256,uint64,bytes)",
                    address(this),
                    expiry,
                    GAS_LIMIT,
                    uint64(0),
                    abi.encodeCall(this.tick, (seq + 1))
                )
            );
            // [MU-515] [MU-516]
            if (ok && r.length >= 64) (rc, sched) = abi.decode(r, (uint256, uint256));
        }
        // [MU-517] [MU-518] [MU-519]
        if (rc == SUCCESS && sched != 0 && sched >> 160 == 0) {
            (currentSeq, nextCheck) = (seq + 1, expiry);
            // cast bound: sched >> 160 == 0 was just checked, so the cast is exact
            emit Scheduled(seq + 1, expiry, address(uint160(sched)));
        } else {
            // cast bound: event data only (a dirty word is logged truncated); nothing is stored or called
            emit ScheduleFailed(seq, rc, address(uint160(sched)));
        }
    }
}
