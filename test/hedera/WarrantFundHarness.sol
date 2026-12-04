// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {WarrantFund} from "../../src/hedera/WarrantFund.sol";

/// @notice TEST ONLY (spec §4.3 GH1 item 14): exposes the fund's internal `_mint`/`_burn`, whose only external caller
///         is GF's checkpoint, and settles queued deposits into idle the way that checkpoint will. Every claim-map row
///         relying on this harness is labelled "harness; re-run on the real checkpoint at GF".
contract WarrantFundHarness is WarrantFund {
    constructor(Config memory c) WarrantFund(c) {}

    function h_settleDeposits() external {
        (idleTusd, pendingDeposit) = (idleTusd + pendingDeposit, 0);
    }

    function h_mint(uint256 agentId, uint256 usd, uint256 shares) external {
        _mint(agentId, usd, shares);
    }

    function h_burn(uint256 agentId, uint256 shares) external {
        _burn(agentId, shares);
    }
}
