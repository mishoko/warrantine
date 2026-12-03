// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Test} from "forge-std/Test.sol";

/// Toolchain smoke test: solc 0.8.26, cancun, via_ir, remappings into the pinned Touchstone submodule.
contract ScaffoldTest is Test {
    function test_toolchain() public pure {
        assertEq(uint256(1), 1);
    }
}
