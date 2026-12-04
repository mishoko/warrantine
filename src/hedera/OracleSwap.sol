// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {PriceRead} from "./PriceRead.sol";

/// @notice The Hedera venue (spec §4.3 OracleSwap; GH1 item 11): fills the fund's trades between tUSD and native HBAR
///         at the Chainlink HBAR/USD price with a fixed spread, out of an inventory that is ours (disclosed). Only
///         `FUND` trades, so nobody else can trade our liquidity against a lagging feed. The inventory leaves only to
///         `OPS`, only at or after the pre-registered `END_TIME`, so it cannot be pulled to starve a side.
///         Units: tUSD 6 dp, HBAR in tinybars (8 dp), the answer 8 dp.
contract OracleSwap {
    uint8 public constant BUY = 0; // tUSD -> HBAR
    uint8 public constant SELL = 1; // HBAR -> tUSD
    uint256 public constant SPREAD_BPS = 100;

    address public immutable FUND;
    address public immutable FEED;
    address public immutable TUSD;
    address public immutable OPS;
    uint256 public immutable MAX_PRICE_AGE;
    uint256 public immutable END_TIME;
    uint256 public immutable G_FEED;

    uint256 public hbarInventory;
    uint256 public tusdInventory;

    event Swapped(uint8 indexed side, uint256 amountIn, uint256 amountOut, uint256 price, uint80 roundId);
    event Stocked(uint256 hbar, uint256 tusd);
    event Withdrawn(uint256 hbar, uint256 tusd);

    error BadDeploy();
    error NotFund();
    error NotOps();
    error Ended();
    error NotEnded();
    error StalePrice();
    error BadSide();
    error BadValue();
    error ZeroOut();
    error Slippage();
    error Inventory();
    error TransferFailed();

    constructor(
        address fund,
        address feed,
        address tusd,
        address ops,
        uint256 maxPriceAge,
        uint256 endTime,
        uint256 gFeed
    ) {
        if (
            fund == address(0) || feed == address(0) || tusd == address(0) || ops == address(0) || maxPriceAge == 0
                || endTime <= block.timestamp || gFeed == 0
        ) revert BadDeploy();
        (FUND, FEED, TUSD, OPS) = (fund, feed, tusd, ops);
        (MAX_PRICE_AGE, END_TIME, G_FEED) = (maxPriceAge, endTime, gFeed);
    }

    /// @notice One fill for the fund. A SELL sends `amountIn` tinybars as value and receives tUSD; a BUY pulls
    ///         `amountIn` tUSD from the fund (approved first) and sends HBAR to it. Each output is a single floor
    ///         division, so rounding is always against the trader. Returns the price and round it filled at.
    function swap(uint8 side, uint256 amountIn, uint256 minOut)
        external
        payable
        returns (uint256 out, uint256 price, uint80 roundId)
    {
        // [MU-210]
        if (msg.sender != FUND) revert NotFund();
        // [MU-211]
        if (block.timestamp >= END_TIME) revert Ended();
        (bool ok, uint80 rid, int256 answer, uint256 updatedAt) = PriceRead.read(FEED, G_FEED);
        // [MU-212]
        if (!ok || !PriceRead.fresh(answer, updatedAt, MAX_PRICE_AGE)) revert StalePrice();
        (price, roundId) = (uint256(answer), rid);
        if (side == SELL) {
            if (msg.value != amountIn) revert BadValue();
            out = amountIn * price * (1e4 - SPREAD_BPS) / (1e10 * 1e4);
            _checkOut(out, minOut, tusdInventory);
            (hbarInventory, tusdInventory) = (hbarInventory + amountIn, tusdInventory - out);
            if (!IERC20(TUSD).transfer(FUND, out)) revert TransferFailed();
        } else if (side == BUY) {
            if (msg.value != 0) revert BadValue();
            out = amountIn * 1e10 * (1e4 - SPREAD_BPS) / (price * 1e4);
            _checkOut(out, minOut, hbarInventory);
            (hbarInventory, tusdInventory) = (hbarInventory - out, tusdInventory + amountIn);
            if (!IERC20(TUSD).transferFrom(FUND, address(this), amountIn)) revert TransferFailed();
            (bool sent,) = FUND.call{value: out}("");
            if (!sent) revert TransferFailed();
        } else {
            revert BadSide();
        }
        emit Swapped(side, amountIn, out, price, rid);
    }

    /// @notice Stocks the inventory (OPS only). Sends `msg.value` tinybars and pulls `tusd` (approved first).
    function stock(uint256 tusd) external payable {
        if (msg.sender != OPS) revert NotOps();
        if (tusd != 0 && !IERC20(TUSD).transferFrom(OPS, address(this), tusd)) revert TransferFailed();
        (hbarInventory, tusdInventory) = (hbarInventory + msg.value, tusdInventory + tusd);
        emit Stocked(msg.value, tusd);
    }

    /// @notice Returns everything the venue holds to OPS, only at or after END_TIME.
    function withdraw() external {
        if (msg.sender != OPS) revert NotOps();
        // [MU-213]
        if (block.timestamp < END_TIME) revert NotEnded();
        uint256 h = address(this).balance;
        uint256 t = IERC20(TUSD).balanceOf(address(this));
        (hbarInventory, tusdInventory) = (0, 0);
        if (t != 0 && !IERC20(TUSD).transfer(OPS, t)) revert TransferFailed();
        (bool sent,) = OPS.call{value: h}("");
        if (!sent) revert TransferFailed();
        emit Withdrawn(h, t);
    }

    function _checkOut(uint256 out, uint256 minOut, uint256 inventory) private pure {
        // [MU-214]
        if (out == 0) revert ZeroOut();
        if (out < minOut) revert Slippage();
        // [MU-215]
        if (out > inventory) revert Inventory();
    }
}
