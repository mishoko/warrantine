// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// Early spike (Hedera 296), not production code.
/// Proves: cancun/via_ir deploy; HSS 0x16b self-rescheduling (HIP-1215 scheduleCall);
/// native HBAR units (tinybars in the EVM) and receive() semantics.
/// Bounded: stops scheduling after MAX_TICKS; leftover HBAR can only go back to HOME after that.
contract G0Clock {
    address internal constant HSS = address(0x16b);
    int64 internal constant SUCCESS = 22;

    uint256 public immutable INTERVAL;
    uint256 public immutable GAS_LIMIT;
    uint256 public immutable MAX_TICKS;
    address public immutable HOME;

    uint256 public ticks;
    bool public kicked;
    uint256 public lastExpiry;
    address public lastSchedule;

    event Tick(uint256 indexed n, uint256 ts, uint256 expectedTs, address sender, address origin, uint256 balanceStart, uint256 gasLeft);
    event Scheduled(uint256 indexed n, uint256 expiry, bool capacity, int64 rc, address schedule, uint256 balBefore, uint256 balAfter);
    event Stopped(uint256 ticks, uint256 balance);
    event Received(address from, uint256 value, uint256 balance, bool viaReceive);
    event Probe(uint256 msgValue, uint256 balance, uint256 oneEtherLiteral);
    event Forwarded(address to, uint256 amount, bool ok, uint256 balanceAfter);

    constructor(uint256 interval, uint256 gasLimit, uint256 maxTicks) payable {
        INTERVAL = interval;
        GAS_LIMIT = gasLimit;
        MAX_TICKS = maxTicks;
        HOME = msg.sender;
    }

    receive() external payable {
        emit Received(msg.sender, msg.value, address(this).balance, true);
    }

    // ---------- HSS loop ----------
    function kick() external {
        require(!kicked, "kicked");
        kicked = true;
        _schedule();
    }

    function tick() external {
        uint256 b = address(this).balance;
        require(kicked && ticks < MAX_TICKS, "stopped");
        ticks += 1;
        emit Tick(ticks, block.timestamp, lastExpiry, msg.sender, tx.origin, b, gasleft());
        if (ticks < MAX_TICKS) _schedule();
        else emit Stopped(ticks, address(this).balance);
    }

    function _schedule() internal {
        uint256 expiry = block.timestamp + INTERVAL;
        bool cap = _hasCapacity(expiry);
        uint256 b0 = address(this).balance;
        (bool ok, bytes memory ret) = HSS.call(
            abi.encodeWithSignature(
                "scheduleCall(address,uint256,uint256,uint64,bytes)",
                address(this), expiry, GAS_LIMIT, uint64(0), abi.encodeWithSelector(this.tick.selector)
            )
        );
        int64 rc = -1;
        address sched;
        if (ok && ret.length >= 64) (rc, sched) = abi.decode(ret, (int64, address));
        lastExpiry = expiry;
        lastSchedule = sched;
        emit Scheduled(ticks, expiry, cap, rc, sched, b0, address(this).balance);
    }

    function _hasCapacity(uint256 expiry) internal view returns (bool) {
        (bool ok, bytes memory ret) =
            HSS.staticcall(abi.encodeWithSignature("hasScheduleCapacity(uint256,uint256)", expiry, GAS_LIMIT));
        return ok && ret.length >= 32 && abi.decode(ret, (bool));
    }

    // ---------- native HBAR probes ----------
    function probe() external payable {
        emit Probe(msg.value, address(this).balance, 1 ether);
    }

    /// contract -> contract value transfer (or back HOME once stopped).
    function forward(address payable to, uint256 amount) external {
        require(msg.sender == HOME, "home");
        (bool ok,) = to.call{value: amount}("");
        emit Forwarded(to, amount, ok, address(this).balance);
    }

    function payIn() external payable {
        emit Received(msg.sender, msg.value, address(this).balance, false);
    }
}
