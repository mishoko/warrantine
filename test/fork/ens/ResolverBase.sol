// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Vm} from "forge-std/Vm.sol";
import {RegistryBase} from "../RegistryBase.sol";
import {WarrantRegistry} from "../../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {WarrantResolver} from "../../../src/WarrantResolver.sol";
import {ITouchstoneFactory} from "touchstone/interfaces/ITouchstoneFactory.sol";

struct Grant {
    address account;
    uint256 roleBitmap;
}

struct RenewData {
    string label;
    uint64 duration;
    bytes32 referrer;
}

interface IERC20Mint {
    function mint(address, uint256) external;
    function approve(address, uint256) external returns (bool);
}

interface IETHRegistrar {
    function makeCommitment(string calldata, address, bytes32, address, address, uint64, bytes32)
        external
        view
        returns (bytes32);
    function commit(bytes32) external;
    function register(string calldata, address, bytes32, address, address, uint64, address, bytes32)
        external
        returns (uint256);
    function renew(RenewData calldata, address) external;
    function MIN_COMMITMENT_AGE() external view returns (uint64);
}

interface IVerifiableFactory {
    function deployProxy(address impl, uint256 salt, bytes calldata data) external returns (address);
    function verifyContract(address proxy) external view returns (address);
}

interface IEAC {
    function grantRootRoles(uint256, address) external returns (bool);
    function revokeRootRoles(uint256, address) external returns (bool);
    function grantRoles(uint256, uint256, address) external returns (bool);
    function revokeRoles(uint256, uint256, address) external returns (bool);
    function hasRootRoles(uint256, address) external view returns (bool);
    function roleCount(uint256) external view returns (uint256);
    function getAssigneeCount(uint256, uint256) external view returns (uint256 counts, uint256 mask);
    function roles(uint256, address) external view returns (uint256);
}

interface IReg is IEAC {
    function register(string calldata, address, address, address, uint256, uint64) external returns (uint256);
    function unregister(uint256) external;
    function setSubregistry(uint256, address) external;
    function setResolver(uint256, address) external;
    function setParent(address, string calldata) external;
    function getResolver(string calldata) external view returns (address);
    function getSubregistry(string calldata) external view returns (address);
    function getExpiry(uint256) external view returns (uint64);
    function findOwner(string calldata) external view returns (address);
    function isEmancipated() external view returns (bool);
    function getResource(uint256) external view returns (uint256);
    function upgradeToAndCall(address, bytes calldata) external payable;
    // ERC1155Singleton (PermissionedRegistry, contracts-v2 07e55a05)
    function getTokenId(uint256) external view returns (uint256);
    function ownerOf(uint256) external view returns (address);
    function safeTransferFrom(address, address, uint256, uint256, bytes calldata) external;
}

interface IPermissionedResolver is IEAC {
    function setText(bytes calldata name, string calldata key, string calldata value) external;
    function resolve(bytes calldata name, bytes calldata data) external view returns (bytes memory);
}

interface IUR {
    function resolve(bytes calldata name, bytes calldata data) external view returns (bytes memory, address);
    function ROOT_REGISTRY() external view returns (address);
}

interface IWalletSet {
    function setAgentWallet(uint256 agentId, address newWallet, uint256 deadline, bytes calldata signature) external;
}

/// @notice The ENS side of the Sepolia fixture: the LIVE WarrantRegistry with its two bound agents (kestrel, magpie),
///         a `WarrantResolver` whose table holds them, one Hedera entry and one unbound Sepolia agent, and the names
///         under `warrantine.eth` reached through the real ENSv2 path (Universal Resolver -> root -> .eth registry ->
///         a VerifiableFactory UserRegistry clone -> the resolver). Fork only: `warrantine.eth`'s owner is pranked on
///         the fork to attach the UserRegistry, because the resolver's parent node is the constant
///         namehash("warrantine.eth"). Nothing is written to a live chain.
abstract contract ResolverBase is RegistryBase {
    // a block after both live binds (kestrel 12,268,134; magpie 12,268,137)
    uint256 internal constant RESOLVER_FORK_BLOCK = 12_270_400;
    address internal constant LIVE_REGISTRY = 0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1;

    // ENSv2 Sepolia (contracts-v2 deployments/sepolia, 07e55a05)
    IETHRegistrar internal constant REGISTRAR = IETHRegistrar(0xf633e7FC17e2bbE0D0965D18ec1821dcB754a3d3);
    IERC20Mint internal constant USDC = IERC20Mint(0x240b0316Df57887DBBE58b586508b19e633a14aa);
    IReg internal constant ETH_REGISTRY = IReg(0xD4eBcbBdF463C9c45784603Db0dDD499BC44A8B4);
    IVerifiableFactory internal constant VFACTORY = IVerifiableFactory(0xDa70306C98E97eCe36F997a21368e53298572991);
    address internal constant USER_REGISTRY_IMPL = 0x9BD8a88719068D09ecee662f36C0E3856708366a;
    address internal constant PERMISSIONED_RESOLVER_IMPL = 0x115eb53F0c60696633855F90b138178Fb40b2b2C;
    IUR internal constant UR = IUR(0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe);

    // RegistryRolesLib
    uint256 internal constant ROLE_REGISTRAR = 1 << 0;
    uint256 internal constant ROLE_SET_PARENT = 1 << 8;
    uint256 internal constant ROLE_UNREGISTER = 1 << 12;
    uint256 internal constant ROLE_RENEW = 1 << 16;
    uint256 internal constant ROLE_SET_SUBREGISTRY = 1 << 20;
    uint256 internal constant ROLE_SET_RESOLVER = 1 << 24;
    uint256 internal constant ROLE_CAN_TRANSFER_ADMIN = (1 << 28) << 128;
    uint256 internal constant ROLE_UPGRADE = 1 << 124;
    uint256 internal constant UNEMANCIPATED = ROLE_CAN_TRANSFER_ADMIN | ROLE_SET_SUBREGISTRY
        | (ROLE_SET_SUBREGISTRY << 128) | ROLE_SET_RESOLVER | (ROLE_SET_RESOLVER << 128) | ROLE_UNREGISTER
        | (ROLE_UNREGISTER << 128) | ROLE_UPGRADE | (ROLE_UPGRADE << 128);
    uint256 internal constant PR_SET_TEXT = 1 << 4;

    error EACUnauthorizedAccountRoles(uint256 resource, uint256 roleBitmap, address account);
    error EACCannotGrantRoles(uint256 resource, uint256 roleBitmap, address account);
    error LabelAlreadyRegistered(string label);

    // the ERC-8004 Identity registry's EIP-712 domain and wallet-set typehash (as test/attack/Bind.t.sol)
    bytes32 internal constant ID_DOMAIN = 0x4df9eabda5b6ac3ea8e1409dbeedcd742a92769edeb22bb6f8d66475d06f3a07;
    bytes32 internal constant ID_WALLET_TYPEHASH = 0x678b53cd718d595370ab070ebf48edfdcd834beac116bf23e625fc7f4d5b7d32;

    string internal constant PARENT = "warrantine";
    string internal constant L_KESTREL = "kestrel";
    string internal constant L_MAGPIE = "magpie";
    string internal constant L_HEDERA = "g2-test-hedera";
    string internal constant L_UNBOUND = "g2-test-unbound";

    WarrantResolver internal res;
    IReg internal ureg;
    uint256 internal parentId;
    uint64 internal parentExpiry;

    uint256 internal kId;
    uint256 internal mId;
    uint64 internal kSeed;
    uint64 internal mSeed;
    address internal hederaFund = makeAddr("g2-res-hedera-fund");
    // a Hedera agentId equal to kestrel's Sepolia id (ids are per chain): a Hedera name must never serve kestrel's
    // Sepolia records
    uint256 internal HEDERA_AGENT;
    // the unbound agent: owner uO, wallet uW (a key the test can sign with)
    uint256 internal uId;
    address internal uO = makeAddr("g2-res-unbound-owner");
    uint256 internal uPk = uint256(keccak256("warrantine/test/g2-unbound-wallet"));
    address internal uW;

    function setUp() public virtual override {
        vm.createSelectFork("sepolia", RESOLVER_FORK_BLOCK);
        reg = WarrantRegistry(LIVE_REGISTRY);
        kId = reg.agentOf(K_VAULT);
        mId = reg.agentOf(M_VAULT);
        require(kId != 0 && mId != 0, "live agents bound");
        HEDERA_AGENT = kId;
        kSeed = _seedBlock(K_VAULT, reg.warrant(kId).bindBlock);
        mSeed = _seedBlock(M_VAULT, reg.warrant(mId).bindBlock);

        uW = vm.addr(uPk);
        uId = _registerAgent(uO);
        _setWallet(uId, uO, uW, uPk);

        res = new WarrantResolver(_entries(kSeed, mSeed, HEDERA_AGENT, hederaFund));
        _attachPath(address(res));
    }

    // ------------------------------------------------------------------ the table and the path

    function _entries(uint64 ks, uint64 ms, uint256 hAgent, address hContract)
        internal
        view
        returns (WarrantResolver.Entry[] memory e)
    {
        e = new WarrantResolver.Entry[](4);
        e[0] = WarrantResolver.Entry(L_KESTREL, 11155111, LIVE_REGISTRY, kId, ks);
        e[1] = WarrantResolver.Entry(L_MAGPIE, 11155111, LIVE_REGISTRY, mId, ms);
        e[2] = WarrantResolver.Entry(L_HEDERA, 296, hContract, hAgent, 0);
        e[3] = WarrantResolver.Entry(L_UNBOUND, 11155111, LIVE_REGISTRY, uId, 0);
    }

    function _withAdmin(uint256 r) internal pure returns (uint256) {
        return r | (r << 128);
    }

    function _ourRegistryRoles() internal pure returns (uint256) {
        return _withAdmin(
            ROLE_REGISTRAR | ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_RENEW | ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER
                | ROLE_UPGRADE
        );
    }

    /// @notice warrantine.eth -> a fresh factory UserRegistry clone -> the four labels at `resolver` (roleBitmap 0,
    ///         expiry = the parent's), done by the parent's owner on the fork.
    function _attachPath(address resolver) internal {
        parentId = uint256(keccak256(bytes(PARENT)));
        address owner_ = ETH_REGISTRY.findOwner(PARENT);
        parentExpiry = ETH_REGISTRY.getExpiry(parentId);
        vm.startPrank(owner_);
        ureg = _clone(owner_, "g2-res-ureg");
        ETH_REGISTRY.setSubregistry(parentId, address(ureg));
        ureg.setParent(address(ETH_REGISTRY), PARENT);
        string[4] memory ls = [L_KESTREL, L_MAGPIE, L_HEDERA, L_UNBOUND];
        for (uint256 i; i < 4; ++i) {
            ureg.register(ls[i], owner_, address(0), resolver, 0, parentExpiry);
        }
        vm.stopPrank();
    }

    /// @notice A UserRegistry clone from the VerifiableFactory, all our roles granted to `to` (called while pranked).
    function _clone(address to, string memory salt) internal returns (IReg) {
        Grant[] memory g = new Grant[](1);
        g[0] = Grant(to, _ourRegistryRoles());
        return IReg(
            VFACTORY.deployProxy(
                USER_REGISTRY_IMPL, uint256(keccak256(bytes(salt))), abi.encodeWithSignature("initialize((address,uint256)[])", g)
            )
        );
    }

    // ------------------------------------------------------------------ names

    function _dns(string memory a, string memory b, string memory c) internal pure returns (bytes memory) {
        return abi.encodePacked(
            uint8(bytes(a).length), a, uint8(bytes(b).length), b, uint8(bytes(c).length), c, uint8(0)
        );
    }

    function _dns(string memory label) internal pure returns (bytes memory) {
        return _dns(label, PARENT, "eth");
    }

    function _node(bytes memory dns) internal pure returns (bytes32 node) {
        return _nodeAt(dns, 0);
    }

    function _nodeAt(bytes memory dns, uint256 i) private pure returns (bytes32) {
        uint256 len = uint8(dns[i]);
        if (len == 0) return bytes32(0);
        bytes memory l = new bytes(len);
        for (uint256 j; j < len; ++j) {
            l[j] = dns[i + 1 + j];
        }
        return keccak256(abi.encodePacked(_nodeAt(dns, i + 1 + len), keccak256(l)));
    }

    function _node(string memory label) internal pure returns (bytes32) {
        return _node(_dns(label));
    }

    // ------------------------------------------------------------------ reads through the Universal Resolver

    function _urText(bytes memory dns, string memory key) internal view returns (string memory) {
        (bytes memory r,) = UR.resolve(dns, abi.encodeWithSignature("text(bytes32,string)", _node(dns), key));
        return abi.decode(r, (string));
    }

    function _urText(string memory label, string memory key) internal view returns (string memory) {
        return _urText(_dns(label), key);
    }

    function _urAddr(string memory label) internal view returns (address) {
        (bytes memory r,) = UR.resolve(_dns(label), abi.encodeWithSignature("addr(bytes32)", _node(label)));
        return abi.decode(r, (address));
    }

    function _urAddr60(string memory label, uint256 coinType) internal view returns (bytes memory) {
        (bytes memory r,) =
            UR.resolve(_dns(label), abi.encodeWithSignature("addr(bytes32,uint256)", _node(label), coinType));
        return abi.decode(r, (bytes));
    }

    /// @notice Every key a name can serve, in a fixed order (the computed keys, the pointers, description, both
    ///         ENSIP-25 keys for `id`).
    function _keys(uint256 id) internal pure returns (string[] memory k) {
        k = new string[](16);
        (k[0], k[1], k[2], k[3], k[4]) =
            ("warrant", "warrant.breaches", "warrant.bond", "warrant.bondBurned", "warrant.inrange");
        (k[5], k[6], k[7], k[8], k[9]) =
            ("warrant.mode", "warrant.refAge", "warrant.epochs", "warrant.policy", "warrant.vault");
        (k[10], k[11], k[12], k[13]) = ("warrant.chain", "warrant.contract", "warrant.agentId", "description");
        k[14] = _ensip25(11155111, id);
        k[15] = _ensip25(296, id);
    }

    /// @notice The ENSIP-25 key, built here from its ERC-7930 parts (not copied from the resolver).
    function _ensip25(uint256 chain, uint256 id) internal pure returns (string memory) {
        bytes memory ref = chain == 296 ? bytes(hex"0128") : bytes(hex"aa36a7");
        bytes memory b = abi.encodePacked(hex"00010000", uint8(ref.length), ref, uint8(20), address(IDENTITY));
        return string.concat("agent-registration[", _lowerHex(b), "][", vm.toString(id), "]");
    }

    function _lowerHex(bytes memory b) internal pure returns (string memory) {
        return vm.toLowercase(vm.toString(b));
    }

    // ------------------------------------------------------------------ formatting from the registry's own views

    function _statusWord(WarrantCore.Status s) internal pure returns (string memory) {
        string[6] memory w = ["UNBOUND", "ACTIVE", "LAPSED", "STALE", "QUARANTINED", "VOID"];
        return w[uint8(s)];
    }

    function _reasonWord(uint8 r) internal pure returns (string memory) {
        string[12] memory w = [
            "NONE",
            "BREACHES",
            "BOND_BURN",
            "UNLATCHED_BREACHES",
            "UNLATCHED_BOND_BURN",
            "VOID_OWNER",
            "VOID_WALLET",
            "STALE_REF",
            "STALE_LAG",
            "IDENTITY_UNKNOWN",
            "BOND",
            "RETIRED"
        ];
        return w[r];
    }

    function _expectWarrant(uint256 id) internal view returns (string memory) {
        (WarrantCore.Status s, uint8 r, uint64 since) = reg.status(id);
        return string.concat(_statusWord(s), "/", _reasonWord(r), ";since=", vm.toString(since));
    }

    // ------------------------------------------------------------------ identity

    function _setWallet(uint256 id, address owner_, address wallet, uint256 pk) internal {
        uint256 dl = vm.getBlockTimestamp() + 60;
        bytes32 digest = keccak256(
            abi.encodePacked("\x19\x01", ID_DOMAIN, keccak256(abi.encode(ID_WALLET_TYPEHASH, id, wallet, owner_, dl)))
        );
        (uint8 v, bytes32 r, bytes32 sg) = vm.sign(pk, digest);
        vm.prank(owner_);
        IWalletSet(address(IDENTITY)).setAgentWallet(id, wallet, dl, abi.encodePacked(r, sg, v));
        require(IDENTITY.getAgentWallet(id) == wallet, "wallet set");
    }

    // ------------------------------------------------------------------ the seed block, from the factory's log



    /// @notice The block of the tier factory's `Deployed` log whose `vault` (not indexed: the first data word) is
    ///         `vault`; exactly one such log. The block is found as the first block where the vault has code
    ///         (`armAtSeed` runs inside the same deploy), then the log is read from that block.
    function _seedBlock(address vault, uint256 hi) internal returns (uint64) {
        uint256 lo = REF_POOL_INIT_BLOCK; // no vault of this tier predates its reference pool
        while (lo < hi) {
            uint256 mid = (lo + hi) / 2;
            if (_hasCode(vault, mid)) hi = mid;
            else lo = mid + 1;
        }
        require(_deployedLogs(vault, lo) == 1, "exactly one Deployed log for the vault");
        return uint64(lo);
    }

    function _hasCode(address a, uint256 blk) internal returns (bool) {
        bytes memory c = vm.rpc(
            "eth_getCode", string.concat("[\"", vm.toString(a), "\",\"", _quantity(blk), "\"]")
        );
        return c.length != 0;
    }

    /// @notice A JSON-RPC quantity: 0x-hex without leading zeros.
    function _quantity(uint256 v) internal pure returns (string memory) {
        bytes memory d = "0123456789abcdef";
        bytes memory out = new bytes(64);
        uint256 n;
        do {
            out[63 - n++] = d[v & 15];
            v >>= 4;
        } while (v != 0);
        bytes memory q = new bytes(n);
        for (uint256 i; i < n; ++i) {
            q[i] = out[64 - n + i];
        }
        return string.concat("0x", string(q));
    }

    /// @notice The number of the pinned factory's `Deployed` logs in block `blk` whose vault is `vault`.
    function _deployedLogs(address vault, uint256 blk) internal returns (uint256 n) {
        bytes32[] memory topics = new bytes32[](1);
        topics[0] = ITouchstoneFactory.Deployed.selector;
        Vm.EthGetLogs[] memory logs = vm.eth_getLogs(blk, blk, FACTORY, topics);
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].data.length >= 32 && abi.decode(logs[i].data, (address)) == vault) ++n;
        }
    }
}
