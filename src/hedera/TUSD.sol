// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";

/// @notice The test dollar the Hedera fund keeps its books in (spec §4.3 GH1 item 2): a plain ERC-20 with 6 decimals,
///         its whole fixed supply minted once to `ops` in the constructor. No minter, no owner, not an HTS token.
contract TUSD is ERC20 {
    constructor(address ops, uint256 supply) ERC20("Warrantine test USD", "tUSD") {
        _mint(ops, supply);
    }

    function decimals() public pure override returns (uint8) {
        return 6;
    }
}
