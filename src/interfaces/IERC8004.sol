// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// @notice The ERC-8004 v2.0.0 (Draft) functions Warrantine calls (Identity and Validation registries; the same
///         addresses on Ethereum Sepolia and Hedera testnet).
interface IIdentityRegistry {
    function ownerOf(uint256 agentId) external view returns (address);
    function getAgentWallet(uint256 agentId) external view returns (address);
    function register(string calldata agentURI) external returns (uint256 agentId);
    function transferFrom(address from, address to, uint256 agentId) external;
    function setApprovalForAll(address operator, bool approved) external;
    function unsetAgentWallet(uint256 agentId) external;
}

interface IValidationRegistry {
    function validationRequest(address validatorAddress, uint256 agentId, string calldata requestURI, bytes32 requestHash)
        external;
    function validationResponse(
        bytes32 requestHash,
        uint8 response,
        string calldata responseURI,
        bytes32 responseHash,
        string calldata tag
    ) external;
    function getValidationStatus(bytes32 requestHash)
        external
        view
        returns (
            address validatorAddress,
            uint256 agentId,
            uint8 response,
            bytes32 responseHash,
            string memory tag,
            uint256 lastUpdate
        );
}
