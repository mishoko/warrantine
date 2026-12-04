// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ForkBase} from "./ForkBase.sol";
import {console2} from "forge-std/console2.sol";

/// @notice Measures the ERC-8004 calls the registry makes, cold (first touch in a transaction, as in a real call),
///         through the fork's real proxies. These are the fork (cancun) costs: a floor. The isolation
///         caps are set to >= 4x the LIVE costs (script/ops/gas_caps.py), which a first state write makes ~4x higher
///         than here (spec §4.2 decision 5); both are asserted in RegistryGas.t.sol.
contract Gas8004Test is ForkBase {
    function test_measure_8004_costs() public {
        uint256 id = _registerAgent(M_OWNER);
        bytes32 rh = keccak256(abi.encode("gas-measure", id));
        vm.prank(M_OWNER);
        VALIDATION.validationRequest(address(this), id, "warrantine:test", rh);
        // cold again, as in a fresh transaction: the proxies, their implementations and every slot touched so far
        vm.roll(vm.getBlockNumber() + 1);
        _coolAll();
        uint256 g = gasleft();
        IDENTITY.ownerOf(id);
        uint256 gOwner = g - gasleft();
        _coolAll();
        g = gasleft();
        IDENTITY.getAgentWallet(id);
        uint256 gWallet = g - gasleft();
        _coolAll();
        g = gasleft();
        VALIDATION.getValidationStatus(rh);
        uint256 gStatus = g - gasleft();
        _coolAll();
        g = gasleft();
        VALIDATION.validationResponse(rh, 0, "warrantine:quarantine:v1", keccak256("r"), "warrant:v1");
        uint256 gResp = g - gasleft();
        console2.log("ownerOf", gOwner);
        console2.log("getAgentWallet", gWallet);
        console2.log("getValidationStatus", gStatus);
        console2.log("validationResponse", gResp);
    }

    function _coolAll() internal {
        vm.cool(address(IDENTITY));
        vm.cool(address(VALIDATION));
        vm.cool(0x7274e874CA62410a93Bd8bf61c69d8045E399c02); // identity implementation (G0 d)
        vm.cool(0xDB31f5d9167f8ebc8B30FbBF814c4d297c2D7F99); // validation implementation (G0 d)
    }
}
