// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {WarrantCore} from "../WarrantCore.sol";

/// @notice The referee interface both chains serve (spec §4.1).
interface IWarrant {
    /// @return s the status word; reason the rule that decided it (WarrantCore.R_*); sinceBlock the latch block for a
    ///         latched state, else the bind block (0 when unbound)
    function status(uint256 agentId) external view returns (WarrantCore.Status s, uint8 reason, uint64 sinceBlock);

    /// @notice Open to anyone: latches QUARANTINED on proof of a breach and writes the single terminal 0.
    function quarantine(uint256 agentId) external;

    /// @notice The bound policy's hash (recomputed from the policy struct at bind).
    function policy(uint256 agentId) external view returns (bytes32);
}
