// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// @title G0ComputedResolver (early spike; throwaway, not WarrantResolver)
/// @notice Proves that a custom ENSv2 resolver can serve a text record that nobody writes:
///         `text(node, "warrant")` is computed at call time from block state. No owner, no setter, no storage.
contract G0ComputedResolver {
    bytes4 private constant IERC165_ID = 0x01ffc9a7;
    bytes4 private constant IEXTENDED_RESOLVER_ID = 0x9061b923; // resolve(bytes,bytes)
    bytes4 private constant TEXT_ID = 0x59d1d43c; // text(bytes32,string)
    bytes4 private constant ADDR_ID = 0x3b3b57de; // addr(bytes32)
    bytes4 private constant ADDR_MULTI_ID = 0xf1cb7e06; // addr(bytes32,uint256)

    error UnsupportedResolverProfile(bytes4 selector);

    function supportsInterface(bytes4 id) external pure returns (bool) {
        return id == IERC165_ID || id == IEXTENDED_RESOLVER_ID || id == TEXT_ID || id == ADDR_ID
            || id == ADDR_MULTI_ID;
    }

    /// @notice ENSIP-10 entry point used by the Universal Resolver.
    function resolve(bytes calldata, bytes calldata data) external view returns (bytes memory) {
        bytes4 sel = bytes4(data[:4]);
        if (sel == TEXT_ID) {
            (bytes32 node, string memory key) = abi.decode(data[4:], (bytes32, string));
            return abi.encode(text(node, key));
        }
        if (sel == ADDR_ID) {
            return abi.encode(addr(bytes32(data[4:36])));
        }
        if (sel == ADDR_MULTI_ID) {
            (bytes32 node, uint256 coinType) = abi.decode(data[4:], (bytes32, uint256));
            return abi.encode(addr(node, coinType));
        }
        revert UnsupportedResolverProfile(sel);
    }

    function text(bytes32, string memory key) public view returns (string memory) {
        bytes32 k = keccak256(bytes(key));
        if (k == keccak256("warrant")) {
            return string.concat("computed;block=", _u(block.number), ";ts=", _u(block.timestamp));
        }
        if (k == keccak256("description")) {
            return string.concat("Warrantine G0 spike: computed at block ", _u(block.number), ", nobody writes it");
        }
        return "";
    }

    function addr(bytes32) public view returns (address payable) {
        return payable(address(this));
    }

    function addr(bytes32, uint256 coinType) public view returns (bytes memory) {
        return coinType == 60 ? abi.encodePacked(address(this)) : bytes("");
    }

    function _u(uint256 v) private pure returns (string memory) {
        if (v == 0) return "0";
        uint256 n;
        for (uint256 t = v; t != 0; t /= 10) ++n;
        bytes memory b = new bytes(n);
        for (; v != 0; v /= 10) b[--n] = bytes1(uint8(48 + v % 10));
        return string(b);
    }
}
