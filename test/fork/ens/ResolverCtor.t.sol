// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Test} from "forge-std/Test.sol";
import {WarrantResolver} from "../../../src/WarrantResolver.sol";

/// @notice The constructor's chain dispatch, in a test body (no fixture constructs a resolver first, so a mutant of
///         the dispatch is killed here and not only in a suite's setUp).
contract ResolverCtorTest is Test {
    /// @notice A Sepolia entry naming the constant registry is accepted and stored as given.
    function test_A7_constructor_accepts_a_sepolia_entry() public {
        WarrantResolver r = new WarrantResolver(_one(11155111, 0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1));
        (uint256 chain, address target, uint256 agentId, uint64 seed) = r.entry(_node("kestrel"));
        assertEq(chain, 11155111);
        assertEq(target, 0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1);
        assertEq(agentId, 7);
        assertEq(seed, 123);
    }

    /// @notice PC: the same Sepolia entry naming any other contract is refused.
    function test_PC_A7_constructor_refuses_a_sepolia_entry_with_a_foreign_target() public {
        WarrantResolver.Entry[] memory e = _one(11155111, address(0xBEEF));
        vm.expectRevert(abi.encodeWithSelector(WarrantResolver.BadEntry.selector, 0));
        new WarrantResolver(e);
    }

    function _one(uint256 chain, address target) internal pure returns (WarrantResolver.Entry[] memory e) {
        e = new WarrantResolver.Entry[](1);
        e[0] = WarrantResolver.Entry("kestrel", chain, target, 7, 123);
    }

    function _node(string memory label) internal pure returns (bytes32) {
        bytes32 eth = keccak256(abi.encodePacked(bytes32(0), keccak256("eth")));
        bytes32 parent = keccak256(abi.encodePacked(eth, keccak256("warrantine")));
        return keccak256(abi.encodePacked(parent, keccak256(bytes(label))));
    }
}
