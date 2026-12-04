// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// @notice The isolated Chainlink read (spec §2 isolation rule; §4.3 GH1 item 11): a gas-capped staticcall of
///         `latestRoundData()` whose return must be exactly 160 bytes, and the freshness rule shared by the venue and
///         the fund.
library PriceRead {
    /// @notice `ok` is false on a revert, out of gas, or any return that is not exactly five words.
    function read(address feed, uint256 cap)
        internal
        view
        returns (bool ok, uint80 roundId, int256 answer, uint256 updatedAt)
    {
        bool success;
        uint256 size;
        uint256[5] memory w;
        assembly ("memory-safe") {
            let p := mload(0x40)
            mstore(p, shl(224, 0xfeaf968c)) // latestRoundData()
            success := staticcall(cap, feed, p, 4, 0, 0)
            size := returndatasize()
            // [MU-200] [MU-301]
            if and(success, eq(size, 160)) { returndatacopy(w, 0, 160) }
        }
        // [MU-201] [MU-302]
        if (!success || size != 160) return (false, 0, 0, 0);
        return (true, uint80(w[0]), int256(w[1]), w[3]);
    }

    /// @notice Fresh: a positive answer, `updatedAt` at most 2 s ahead of `block.timestamp` (inside an HSS-scheduled
    ///         call the timestamp reads 1-2 s early), and no older than `maxAge`, written as an addition so it cannot
    ///         underflow.
    function fresh(int256 answer, uint256 updatedAt, uint256 maxAge) internal view returns (bool) {
        // [MU-202]
        if (answer <= 0) return false;
        // [MU-203]
        if (updatedAt > block.timestamp + 2) return false;
        // [MU-204]
        if (updatedAt + maxAge < block.timestamp) return false;
        return true;
    }
}
