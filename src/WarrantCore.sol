// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {IValidationRegistry} from "./interfaces/IERC8004.sol";

/// @notice The licence rule shared by both referees (spec §3, §4.1): the status words, the bind request's hash, and the
///         isolated calls to the ERC-8004 registries (spec §2 isolation rule: every call to a contract we do not
///         deploy is gas-capped with bounded returndata, and a `gasleft` guard makes a soft failure come only from the
///         callee, never from a caller choosing the gas).
library WarrantCore {
    enum Status {
        UNBOUND,
        ACTIVE,
        LAPSED,
        STALE,
        QUARANTINED,
        VOID
    }

    // reason codes (the rule that decided the status)
    uint8 internal constant R_NONE = 0;
    uint8 internal constant R_BREACHES = 1; // QUARANTINED: latched breaches >= maxBreaches
    uint8 internal constant R_BOND_BURN = 2; // QUARANTINED: accumulated bond burned >= maxBondBurn
    uint8 internal constant R_UNLATCHED_BREACHES = 3; // QUARANTINED, predicate holds, anyone may latch it
    uint8 internal constant R_UNLATCHED_BOND_BURN = 4; // same, by the bond burned
    uint8 internal constant R_VOID_OWNER = 5; // the agent NFT's owner changed since bind
    uint8 internal constant R_VOID_WALLET = 6; // the agent wallet changed since bind
    uint8 internal constant R_STALE_REF = 7; // the referee's reference is not fresh
    uint8 internal constant R_STALE_LAG = 8; // the accumulator lags by more than K epochs
    uint8 internal constant R_IDENTITY_UNKNOWN = 9; // the Identity read failed (replaces ACTIVE only)
    uint8 internal constant R_BOND = 10; // LAPSED: bond below minBond
    uint8 internal constant R_RETIRED = 11; // LAPSED: the vault exited with fewer breaches than maxBreaches

    string internal constant DOMAIN_TAG = "warrantine-v1/bind";
    string internal constant TAG = "warrant:v1";
    string internal constant RESPONSE_URI = "warrantine:quarantine:v1";

    error GasGuard();

    /// @notice The bind request's hash (spec §3.2): the owner files it with the Validation registry, naming this
    ///         contract as validator, so a bind can only bind the policy and subject the owner committed to.
    function requestHash(address validation, uint256 agentId, address subject, bytes32 policyHash, bytes32 salt)
        internal
        view
        returns (bytes32)
    {
        return keccak256(
            // [MU-041] [MU-052] [MU-053] [MU-054] [MU-055] [MU-056] [MU-057] [MU-058]
            abi.encode(DOMAIN_TAG, block.chainid, address(this), validation, agentId, subject, policyHash, salt)
        );
    }

    /// @notice Reads a filed request with no response yet. `ok` is false on a revert (an unfiled hash), out of gas, or
    ///         any return other than the exact 224-byte encoding of an EMPTY tag: a response always carries our tag,
    ///         so a longer return means a response exists.
    function readUnanswered(address validation, bytes32 rh, uint256 cap)
        internal
        view
        returns (bool ok, address validator, uint256 agentId)
    {
        bytes memory data = abi.encodeCall(IValidationRegistry.getValidationStatus, (rh));
        bool success;
        uint256 size;
        uint256[7] memory w;
        assembly ("memory-safe") {
            success := staticcall(cap, validation, add(data, 0x20), mload(data), 0, 0)
            size := returndatasize()
            // [MU-102]
            if and(success, eq(size, 224)) { returndatacopy(w, 0, 224) }
        }
        if (!success || size != 224) return (false, address(0), 0);
        // words: validator, agentId, response, responseHash, tag offset (0xc0), lastUpdate, tag length [MU-042]
        // [MU-080] [MU-081] [MU-082] [MU-083] [MU-084]
        if (w[0] >> 160 != 0 || w[2] != 0 || w[3] != 0 || w[4] != 0xc0 || w[6] != 0) return (false, address(0), 0);
        return (true, address(uint160(w[0])), w[1]);
    }

    /// @notice A gas-capped view returning one address (`ownerOf`, `getAgentWallet`); `ok` false on any failure or a
    ///         return that is not exactly one clean address word.
    function readAddress(address target, bytes memory data, uint256 cap) internal view returns (bool ok, address a) {
        bool success;
        uint256 size;
        uint256 word;
        assembly ("memory-safe") {
            success := staticcall(cap, target, add(data, 0x20), mload(data), 0, 0)
            size := returndatasize()
            // [MU-103]
            if and(success, eq(size, 32)) {
                returndatacopy(0, 0, 32)
                word := mload(0)
            }
        }
        // [MU-044] [MU-045]
        // [MU-085]
        if (!success || size != 32 || word >> 160 != 0) return (false, address(0));
        return (true, address(uint160(word)));
    }

    /// @notice The single terminal response: 0, tag `warrant:v1`, a non-zero responseHash. Reverts `GasGuard` unless
    ///         the caller left enough gas for the capped call and the work after it, so a failure can only come from
    ///         the callee. Copies no returndata. Returns whether the registry accepted it.
    function writeZero(address validation, bytes32 rh, bytes32 responseHash, uint256 cap, uint256 post)
        internal
        returns (bool success)
    {
        bytes memory data = abi.encodeCall(IValidationRegistry.validationResponse, (rh, uint8(0), RESPONSE_URI, responseHash, TAG));
        // the guard: the caller cannot starve the record into a soft failure [MU-029]
        if (gasleft() < cap * 64 / 63 + post) revert GasGuard();
        assembly ("memory-safe") {
            success := call(cap, validation, 0, add(data, 0x20), mload(data), 0, 0)
        }
    }
}
