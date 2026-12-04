// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {WarrantCore} from "./WarrantCore.sol";
import {WarrantRegistry} from "./WarrantRegistry.sol";
import {IIdentityRegistry} from "./interfaces/IERC8004.sol";
import {Obs} from "touchstone/types/Obs.sol";

interface IRegistryView {
    function status(uint256 agentId) external view returns (WarrantCore.Status, uint8, uint64);
    function warrant(uint256 agentId) external view returns (WarrantRegistry.Warrant memory);
    function bondBurnedLowerBound(uint256 agentId) external view returns (uint256 lb, uint256 lag);
}

interface IVaultSlots {
    function extsload(bytes32 slot) external view returns (bytes32);
}

interface IHookObs {
    function obs() external view returns (Obs memory);
}

/// @title WarrantResolver
/// @notice The ENS resolver of the agent names `<label>.warrantine.eth` (spec §3.4, §4.2). Every record it serves is
///         computed in the same call from the Sepolia referee's own views and the vault's measured conduct; nobody
///         writes one. Each name's entry (chain, contract, agentId, seed block) is fixed in the constructor, keyed by
///         the name's node under the constant parent node, so a deeper name or a foreign parent is never in the table.
///         No owner, no setter, no proxy; the referee, the Identity registry and the parent node are constants.
contract WarrantResolver {
    // ------------------------------------------------------------------ constants

    /// @notice The Sepolia referee (WarrantRegistry); a Sepolia entry must name exactly this contract.
    address public constant REGISTRY = 0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1;
    /// @notice The ERC-8004 Identity registry (the same address on Sepolia and on Hedera testnet).
    address public constant IDENTITY = 0x8004A818BFB912233c491871b3d84c89A494BD9e;
    /// @notice namehash("warrantine.eth").
    bytes32 public constant PARENT_NODE =
        keccak256(abi.encodePacked(keccak256(abi.encodePacked(bytes32(0), keccak256("eth"))), keccak256("warrantine")));

    uint256 public constant SEPOLIA = 11155111;
    uint256 public constant HEDERA = 296;
    /// @notice The gas cap of each isolated Identity read (the referee's own cap, spec §2 isolation rule).
    uint256 public constant G_ID = 43_000;

    // Touchstone vault storage (the referee's reads)
    uint256 internal constant SLOT_EPOCH = 8;
    uint256 internal constant SLOT_BOND = 17;
    uint256 internal constant SLOT_MODE = 19;

    bytes4 private constant IERC165_ID = 0x01ffc9a7;
    bytes4 private constant EXTENDED_ID = 0x9061b923; // resolve(bytes,bytes)
    bytes4 private constant TEXT_ID = 0x59d1d43c; // text(bytes32,string)
    bytes4 private constant ADDR_ID = 0x3b3b57de; // addr(bytes32)
    bytes4 private constant ADDR_MULTI_ID = 0xf1cb7e06; // addr(bytes32,uint256)

    // ENSIP-25 keys (ERC-7930 encoding of the Identity registry on each chain)
    string private constant KEY_7930_SEPOLIA = "agent-registration[0x0001000003aa36a7148004a818bfb912233c491871b3d84c89a494bd9e][";
    string private constant KEY_7930_HEDERA = "agent-registration[0x00010000020128148004a818bfb912233c491871b3d84c89a494bd9e][";

    bytes32 private constant K_WARRANT = keccak256("warrant");
    bytes32 private constant K_BREACHES = keccak256("warrant.breaches");
    bytes32 private constant K_BOND = keccak256("warrant.bond");
    bytes32 private constant K_BURNED = keccak256("warrant.bondBurned");
    bytes32 private constant K_INRANGE = keccak256("warrant.inrange");
    bytes32 private constant K_MODE = keccak256("warrant.mode");
    bytes32 private constant K_REFAGE = keccak256("warrant.refAge");
    bytes32 private constant K_EPOCHS = keccak256("warrant.epochs");
    bytes32 private constant K_POLICY = keccak256("warrant.policy");
    bytes32 private constant K_VAULT = keccak256("warrant.vault");
    bytes32 private constant K_CHAIN = keccak256("warrant.chain");
    bytes32 private constant K_CONTRACT = keccak256("warrant.contract");
    bytes32 private constant K_AGENT = keccak256("warrant.agentId");
    bytes32 private constant K_DESCRIPTION = keccak256("description");

    // ------------------------------------------------------------------ the table (written in the constructor only)

    struct Entry {
        string label;
        uint256 chain;
        address target;
        uint256 agentId;
        uint64 seedBlock;
    }

    struct Row {
        uint64 chain;
        uint64 seedBlock;
        address target;
        uint256 agentId;
    }

    mapping(bytes32 node => Row) internal _table;

    error UnsupportedResolverProfile(bytes4 selector);
    error BadEntry(uint256 index);

    /// @param entries one per agent name: its label under `warrantine.eth`, the chain of its referee, the referee
    ///        contract, the agentId and the seed block of its vault (0 for a Hedera entry)
    constructor(Entry[] memory entries) {
        for (uint256 i; i < entries.length; ++i) {
            Entry memory e = entries[i];
            bytes memory l = bytes(e.label);
            // [MU-400]
            if (l.length == 0 || l.length > 255) revert BadEntry(i);
            // a Sepolia entry names exactly the constant referee [MU-401]
            if (e.chain == SEPOLIA) {
                if (e.target != REGISTRY) revert BadEntry(i);
            // [MU-402]
            } else if (e.chain != HEDERA || e.target == address(0)) {
                revert BadEntry(i);
            }
            bytes32 node = keccak256(abi.encodePacked(PARENT_NODE, keccak256(l)));
            // written once [MU-403]
            if (_table[node].chain != 0) revert BadEntry(i);
            _table[node] = Row(uint64(e.chain), e.seedBlock, e.target, e.agentId);
        }
    }

    // ------------------------------------------------------------------ ENSIP-10 and the profiles

    function supportsInterface(bytes4 id) external pure returns (bool) {
        return id == IERC165_ID || id == EXTENDED_ID || id == TEXT_ID || id == ADDR_ID || id == ADDR_MULTI_ID;
    }

    /// @notice ENSIP-10: serves `data`'s node only if it is in the table AND `name` (DNS-encoded) hashes to it, so a
    ///         deeper name, a foreign parent or a malformed name gets an empty text and the zero address.
    function resolve(bytes calldata name, bytes calldata data) external view returns (bytes memory) {
        bytes4 sel = data.length < 4 ? bytes4(0) : bytes4(data[:4]);
        if (sel == TEXT_ID) {
            (bytes32 node, string memory key) = abi.decode(data[4:], (bytes32, string));
            // [MU-404]
            if (_namehash(name) != node) return abi.encode("");
            return abi.encode(text(node, key));
        }
        if (sel == ADDR_ID) {
            bytes32 node = abi.decode(data[4:], (bytes32));
            // [MU-405]
            if (_namehash(name) != node) return abi.encode(address(0));
            return abi.encode(addr(node));
        }
        if (sel == ADDR_MULTI_ID) {
            (bytes32 node, uint256 coinType) = abi.decode(data[4:], (bytes32, uint256));
            // [MU-406]
            if (_namehash(name) != node) return abi.encode(bytes(""));
            return abi.encode(addr(node, coinType));
        }
        revert UnsupportedResolverProfile(sel);
    }

    /// @notice The name's fixed entry (zero for a node not in the table).
    function entry(bytes32 node) external view returns (uint256 chain, address target, uint256 agentId, uint64 seedBlock) {
        Row memory r = _table[node];
        return (r.chain, r.target, r.agentId, r.seedBlock);
    }

    function text(bytes32 node, string memory key) public view returns (string memory) {
        Row memory r = _table[node];
        bytes32 k = keccak256(bytes(key));
        // [MU-407]
        if (r.chain == HEDERA) return _hederaText(r, k);
        // [MU-408]
        if (r.chain != SEPOLIA) return "";
        (WarrantCore.Status s, uint8 reason, uint64 since) = IRegistryView(REGISTRY).status(r.agentId);
        if (k == K_WARRANT) return string.concat(_status(s), "/", _reason(reason), ";since=", _dec(since));
        WarrantRegistry.Warrant memory w = IRegistryView(REGISTRY).warrant(r.agentId);
        // an unbound entry serves `warrant` only, and nothing here reads a vault [MU-409]
        if (w.vault == address(0)) return "";
        if (k == K_DESCRIPTION) {
            return string.concat(
                "Warrantine licence: ", _status(s), "/", _reason(reason), " since block ", _dec(since),
                ". A licence, not a warranty."
            );
        }
        // [MU-410]
        if (k == keccak256(bytes(string.concat(KEY_7930_SEPOLIA, _dec(r.agentId), "]")))) return "1";
        if (k == K_BREACHES) return string.concat(_dec(IHookObs(w.hook).obs().breachSeq), "/", _dec(w.maxBreaches));
        if (k == K_BOND) return string.concat(_dec(uint128(_ld(w.vault, SLOT_BOND))), "/", _dec(w.minBond));
        if (k == K_BURNED) {
            (uint256 lb, uint256 lag) = IRegistryView(REGISTRY).bondBurnedLowerBound(r.agentId);
            return string.concat(_dec(lb), "/", _dec(w.maxBondBurn), ";lag=", _dec(lag));
        }
        if (k == K_INRANGE) {
            // [MU-411]
            uint256 span = block.number > r.seedBlock ? block.number - r.seedBlock : 0;
            return string.concat(_dec(IHookObs(w.hook).obs().tauV), "/", _dec(span));
        }
        if (k == K_MODE) return _modeWord(uint8(_ld(w.vault, SLOT_MODE) >> 32));
        if (k == K_REFAGE) {
            uint256 at = IHookObs(w.hook).obs().refCachedAt;
            // [MU-412]
            return _dec(block.number > at ? block.number - at : 0);
        }
        if (k == K_EPOCHS) return string.concat(_dec(w.synced), "/", _dec(uint32(_ld(w.vault, SLOT_EPOCH) >> 40)));
        if (k == K_POLICY) return _hex(abi.encodePacked(w.policyHash));
        if (k == K_VAULT) return _hex(abi.encodePacked(w.vault));
        return "";
    }

    /// @notice The agent wallet, only while the bind holds as it was made: bound, not VOID, and the Identity registry
    ///         still names the bound wallet and the bound owner (isolated reads; a failed read serves 0). Never the
    ///         vault.
    function addr(bytes32 node) public view returns (address payable) {
        Row memory r = _table[node];
        // [MU-413]
        if (r.chain != SEPOLIA) return payable(address(0));
        try IRegistryView(REGISTRY).warrant(r.agentId) returns (WarrantRegistry.Warrant memory w) {
            // [MU-414] [MU-415]
            if (w.vault == address(0) || w.voidBlock != 0) return payable(address(0));
            (bool okW, address wallet) = WarrantCore.readAddress(
                IDENTITY, abi.encodeCall(IIdentityRegistry.getAgentWallet, (r.agentId)), G_ID
            );
            (bool okO, address owner_) =
                WarrantCore.readAddress(IDENTITY, abi.encodeCall(IIdentityRegistry.ownerOf, (r.agentId)), G_ID);
            // [MU-416] [MU-417] [MU-418] [MU-419]
            if (!okW || wallet != w.wallet || !okO || owner_ != w.owner) return payable(address(0));
            return payable(w.wallet);
        } catch {
            return payable(address(0));
        }
    }

    /// @notice ENSIP-9: coinType 60 serves `addr(node)` (20 bytes); any other coinType is empty.
    function addr(bytes32 node, uint256 coinType) public view returns (bytes memory) {
        // [MU-420]
        if (coinType != 60) return "";
        return abi.encodePacked(addr(node));
    }

    // ------------------------------------------------------------------ internals

    function _hederaText(Row memory r, bytes32 k) private pure returns (string memory) {
        if (k == K_CHAIN) return _dec(r.chain);
        if (k == K_CONTRACT) return _hex(abi.encodePacked(r.target));
        if (k == K_AGENT) return _dec(r.agentId);
        if (k == K_DESCRIPTION) {
            return "Warrantine licence on Hedera testnet, linked by its owner; status is read on 296, not computed here.";
        }
        // [MU-421]
        if (k == keccak256(bytes(string.concat(KEY_7930_HEDERA, _dec(r.agentId), "]")))) return "1";
        return "";
    }

    /// @notice The node of a DNS-encoded name; 0 (never a table node) for a malformed encoding.
    function _namehash(bytes calldata name) private pure returns (bytes32 node) {
        uint256 n = name.length;
        // label offsets, read left to right, hashed right to left
        uint256[] memory at = new uint256[](n);
        uint256 count;
        uint256 i;
        while (true) {
            // [MU-422]
            if (i >= n) return bytes32(0);
            uint256 len = uint8(name[i]);
            if (len == 0) break;
            // [MU-423]
            if (i + 1 + len > n) return bytes32(0);
            at[count++] = i;
            i += 1 + len;
        }
        // [MU-424]
        if (i + 1 != n) return bytes32(0);
        while (count > 0) {
            uint256 o = at[--count];
            node = keccak256(abi.encodePacked(node, keccak256(name[o + 1:o + 1 + uint8(name[o])])));
        }
    }

    function _ld(address vault, uint256 slot) private view returns (uint256) {
        return uint256(IVaultSlots(vault).extsload(bytes32(slot)));
    }

    function _status(WarrantCore.Status s) private pure returns (string memory) {
        if (s == WarrantCore.Status.UNBOUND) return "UNBOUND";
        if (s == WarrantCore.Status.ACTIVE) return "ACTIVE";
        if (s == WarrantCore.Status.LAPSED) return "LAPSED";
        if (s == WarrantCore.Status.STALE) return "STALE";
        if (s == WarrantCore.Status.QUARANTINED) return "QUARANTINED";
        return "VOID";
    }

    function _reason(uint8 r) private pure returns (string memory) {
        if (r == WarrantCore.R_NONE) return "NONE";
        if (r == WarrantCore.R_BREACHES) return "BREACHES";
        if (r == WarrantCore.R_BOND_BURN) return "BOND_BURN";
        if (r == WarrantCore.R_UNLATCHED_BREACHES) return "UNLATCHED_BREACHES";
        if (r == WarrantCore.R_UNLATCHED_BOND_BURN) return "UNLATCHED_BOND_BURN";
        if (r == WarrantCore.R_VOID_OWNER) return "VOID_OWNER";
        if (r == WarrantCore.R_VOID_WALLET) return "VOID_WALLET";
        if (r == WarrantCore.R_STALE_REF) return "STALE_REF";
        if (r == WarrantCore.R_STALE_LAG) return "STALE_LAG";
        if (r == WarrantCore.R_IDENTITY_UNKNOWN) return "IDENTITY_UNKNOWN";
        if (r == WarrantCore.R_BOND) return "BOND";
        if (r == WarrantCore.R_RETIRED) return "RETIRED";
        return _dec(r);
    }

    /// @notice The Ladder word of the vault's mode (Touchstone: 0 NORMAL, 1 BREACHED, 2 EXITED).
    function _modeWord(uint8 m) private pure returns (string memory) {
        if (m == 0) return "NORMAL";
        if (m == 1) return "BREACHED";
        if (m == 2) return "EXITED";
        return _dec(m);
    }

    function _dec(uint256 v) private pure returns (string memory) {
        if (v == 0) return "0";
        uint256 n;
        for (uint256 t = v; t != 0; t /= 10) ++n;
        bytes memory b = new bytes(n);
        for (; v != 0; v /= 10) b[--n] = bytes1(uint8(48 + v % 10));
        return string(b);
    }

    /// @notice Lowercase 0x hex of `b`.
    function _hex(bytes memory b) private pure returns (string memory) {
        bytes memory out = new bytes(2 + 2 * b.length);
        out[0] = "0";
        out[1] = "x";
        bytes16 digits = "0123456789abcdef";
        for (uint256 i; i < b.length; ++i) {
            out[2 + 2 * i] = digits[uint8(b[i]) >> 4];
            out[3 + 2 * i] = digits[uint8(b[i]) & 0x0f];
        }
        return string(out);
    }
}
