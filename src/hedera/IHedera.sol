// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

// The reason code the fund writes on a missed heartbeat; `HederaWarrant.R_MISSED_HEARTBEAT` is this value.
uint8 constant REASON_MISSED_HEARTBEAT = 13;
// The reason code the fund's checkpoint writes on a crossed floor; `HederaWarrant.R_DRAWDOWN` is this value.
uint8 constant REASON_DRAWDOWN = 12;

/// @notice What `HederaWarrant` stores at bind (spec §4.3 GH1 item 4), read by the fund through a view.
struct Terms {
    address owner; // ownerOf at bind
    uint64 bindTime; // 0 = unbound
    uint32 heartbeat;
    address wallet; // getAgentWallet at bind
    uint64 bindBlock;
    uint16 maxDrawdownBps;
    uint32 minTradeInterval;
    uint64 maxNotionalUsd; // 6-dp USD
    uint32 version;
    bytes32 requestHash;
    bytes32 policyHash;
}

/// @notice A book of the fund: one per agentId fixed at construction (spec §4.3 GH1 items 3, 5, 8).
struct Book {
    address trader; // fixed once by openBook
    uint64 lastHeartbeat;
    uint64 lastTrade;
    uint64 qBlock; // the quarantine latch (0 = not latched)
    uint8 qReason;
    uint64 voidAt; // the VOID latch (0 = not latched)
    bool voidShares; // shares > 0 at voidAt
    uint8 voidReason;
    uint64 voidUpdatedAt; // the feed's updatedAt at voidAt, 0 = stale at voidAt
    int256 voidAnswer;
    uint128 tusd;
    uint128 hbar;
    uint128 shares;
}

interface IHederaWarrant {
    function terms(uint256 agentId) external view returns (Terms memory);
}

interface IWarrantFund {
    function END_TIME() external view returns (uint256);
    function VENUE() external view returns (address);
    function FEED() external view returns (address);
    function MAX_PRICE_AGE() external view returns (uint256);
    function MAX_NOTIONAL() external view returns (uint256);
    function CHECK_INTERVAL() external view returns (uint256);
    function isAgent(uint256 agentId) external view returns (bool);
    function book(uint256 agentId) external view returns (Book memory);
    function isLate(uint256 agentId) external view returns (bool);
    function lastCheck() external view returns (uint64);
    function staleRun() external view returns (uint8);
    function latchVoid(uint256 agentId) external;
    function latchMissedHeartbeat(uint256 agentId) external;
}

/// @notice What `FundClock` calls (spec §4.3 FundClock).
interface IFundCheckpoint {
    function CHECK_INTERVAL() external view returns (uint256);
    function checkpoint() external;
}

interface IOracleSwap {
    function FUND() external view returns (address);
    function FEED() external view returns (address);
    function TUSD() external view returns (address);
    function OPS() external view returns (address);
    function MAX_PRICE_AGE() external view returns (uint256);
    function END_TIME() external view returns (uint256);
    function G_FEED() external view returns (uint256);
    function SPREAD_BPS() external view returns (uint256);
    function swap(uint8 side, uint256 amountIn, uint256 minOut)
        external
        payable
        returns (uint256 out, uint256 price, uint80 roundId);
}
