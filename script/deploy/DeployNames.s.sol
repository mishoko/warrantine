// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Script, console2} from "forge-std/Script.sol";
import {Vm} from "forge-std/Vm.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {WarrantResolver} from "../../src/WarrantResolver.sol";
import {ITouchstoneFactory} from "touchstone/interfaces/ITouchstoneFactory.sol";

struct Grant {
    address account;
    uint256 roleBitmap;
}

interface INamesReg {
    function register(string calldata, address, address, address, uint256, uint64) external returns (uint256);
    function setSubregistry(uint256, address) external;
    function setParent(address, string calldata) external;
    function getResolver(string calldata) external view returns (address);
    function getSubregistry(string calldata) external view returns (address);
    function getExpiry(uint256) external view returns (uint64);
    function findOwner(string calldata) external view returns (address);
}

interface INamesFactory {
    function deployProxy(address impl, uint256 salt, bytes calldata data) external returns (address);
    function verifyContract(address proxy) external view returns (address);
}

interface INamesUR {
    function resolve(bytes calldata name, bytes calldata data) external view returns (bytes memory, address);
}

/// @notice Spec §4.2 WarrantResolver, live on Sepolia: warrantine.eth -> a fresh agent UserRegistry from the ENSv2
///         VerifiableFactory -> `kestrel` and `magpie` at a new WarrantResolver whose constructor table maps each name
///         to (Sepolia, the live registry, its agentId, the seed block of its vault). The seed block is the block of
///         the tier factory's `Deployed` log for that vault (exactly one). Run with --sender <the warrantine.eth
///         owner> and WITHOUT --broadcast: the transactions in the dry-run file are what script/ops/names_live.py
///         sends, in order, at the simulated nonces. After the simulated sends it checks, in the same simulation,
///         that each name's `text("warrant")` through the Universal Resolver equals the formatted `status()`.
contract DeployNames is Script {
    INamesReg internal constant ETH_REGISTRY = INamesReg(0xD4eBcbBdF463C9c45784603Db0dDD499BC44A8B4);
    INamesFactory internal constant VFACTORY = INamesFactory(0xDa70306C98E97eCe36F997a21368e53298572991);
    address internal constant USER_REGISTRY_IMPL = 0x9BD8a88719068D09ecee662f36C0E3856708366a;
    INamesUR internal constant UR = INamesUR(0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe);
    WarrantRegistry internal constant REG = WarrantRegistry(0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1);
    address internal constant FACTORY = 0x2A8F5c8B455aacDCB4Aeddf41986f4A60B24a05d;
    uint256 internal constant REF_POOL_INIT_BLOCK = 12_265_249;
    address internal constant K_VAULT = 0x731aD0fCA264f784C812d91580bE4c747f54F1b9;
    address internal constant M_VAULT = 0x1A1a9A8eaE9f621ed373A2740220a255C3d041e1;

    string internal constant PARENT = "warrantine";
    string internal constant L_KESTREL = "kestrel";
    string internal constant L_MAGPIE = "magpie";
    // the agent UserRegistry's factory salt (fixed: a second run predicts the same proxy and refuses below)
    uint256 internal constant SALT = uint256(keccak256("warrantine.eth agent registry v1"));

    // RegistryRolesLib (as test/fork/ens/ResolverBase.sol)
    uint256 internal constant ROLE_REGISTRAR = 1 << 0;
    uint256 internal constant ROLE_SET_PARENT = 1 << 8;
    uint256 internal constant ROLE_UNREGISTER = 1 << 12;
    uint256 internal constant ROLE_RENEW = 1 << 16;
    uint256 internal constant ROLE_SET_SUBREGISTRY = 1 << 20;
    uint256 internal constant ROLE_SET_RESOLVER = 1 << 24;
    uint256 internal constant ROLE_UPGRADE = 1 << 124;

    function run() external {
        address me = msg.sender;
        require(block.chainid == 11155111, "Sepolia only");
        require(ETH_REGISTRY.findOwner(PARENT) == me, "the sender owns warrantine.eth");
        require(ETH_REGISTRY.getSubregistry(PARENT) == address(0), "warrantine.eth has no subregistry yet");
        uint256 parentId = uint256(keccak256(bytes(PARENT)));
        uint64 expiry = ETH_REGISTRY.getExpiry(parentId);
        require(expiry > block.timestamp, "warrantine.eth is live");

        uint256 kId = REG.agentOf(K_VAULT);
        uint256 mId = REG.agentOf(M_VAULT);
        require(kId != 0 && mId != 0 && kId != mId, "both live agents bound");
        uint64 kSeed = _seedBlock(K_VAULT, REG.warrant(kId).bindBlock);
        uint64 mSeed = _seedBlock(M_VAULT, REG.warrant(mId).bindBlock);

        WarrantResolver.Entry[] memory e = new WarrantResolver.Entry[](2);
        e[0] = WarrantResolver.Entry(L_KESTREL, 11155111, address(REG), kId, kSeed);
        e[1] = WarrantResolver.Entry(L_MAGPIE, 11155111, address(REG), mId, mSeed);

        Grant[] memory g = new Grant[](1);
        uint256 r = ROLE_REGISTRAR | ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_RENEW | ROLE_SET_SUBREGISTRY
            | ROLE_SET_RESOLVER | ROLE_UPGRADE;
        g[0] = Grant(me, r | (r << 128));

        vm.startBroadcast(me);
        address ureg = VFACTORY.deployProxy(
            USER_REGISTRY_IMPL, SALT, abi.encodeWithSignature("initialize((address,uint256)[])", g)
        );
        WarrantResolver res = new WarrantResolver(e);
        ETH_REGISTRY.setSubregistry(parentId, ureg);
        INamesReg(ureg).setParent(address(ETH_REGISTRY), PARENT);
        INamesReg(ureg).register(L_KESTREL, me, address(0), address(res), 0, expiry);
        INamesReg(ureg).register(L_MAGPIE, me, address(0), address(res), 0, expiry);
        vm.stopBroadcast();

        // the simulated result, checked in the same simulation
        require(VFACTORY.verifyContract(ureg) == USER_REGISTRY_IMPL, "the factory verifies the UserRegistry");
        require(ETH_REGISTRY.getSubregistry(PARENT) == ureg, "warrantine.eth -> the agent UserRegistry");
        require(INamesReg(ureg).getResolver(L_KESTREL) == address(res), "kestrel -> the resolver");
        require(INamesReg(ureg).getResolver(L_MAGPIE) == address(res), "magpie -> the resolver");
        string memory kw = _urText(L_KESTREL);
        string memory mw = _urText(L_MAGPIE);
        require(keccak256(bytes(kw)) == keccak256(bytes(_expectWarrant(kId))), "kestrel: UR text == status");
        require(keccak256(bytes(mw)) == keccak256(bytes(_expectWarrant(mId))), "magpie: UR text == status");

        console2.log("RESOLVER", address(res));
        console2.log("USER_REGISTRY", ureg);
        console2.log("RESOLVER_CODE_HASH");
        console2.logBytes32(address(res).codehash);
        console2.log("K_ID", kId);
        console2.log("M_ID", mId);
        console2.log("K_SEED", uint256(kSeed));
        console2.log("M_SEED", uint256(mSeed));
        console2.log("EXPIRY", uint256(expiry));
        console2.log("K_WARRANT_SIM", kw);
        console2.log("M_WARRANT_SIM", mw);
    }

    // ------------------------------------------------------------------ the formatted status (spec §3.4)

    function _expectWarrant(uint256 id) internal view returns (string memory) {
        (WarrantCore.Status s, uint8 rr, uint64 since) = REG.status(id);
        string[6] memory sw = ["UNBOUND", "ACTIVE", "LAPSED", "STALE", "QUARANTINED", "VOID"];
        string[12] memory rw = [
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
        return string.concat(sw[uint8(s)], "/", rw[rr], ";since=", vm.toString(since));
    }

    function _urText(string memory label) internal view returns (string memory) {
        bytes memory dns = abi.encodePacked(
            uint8(bytes(label).length), label, uint8(bytes(PARENT).length), PARENT, uint8(3), "eth", uint8(0)
        );
        bytes32 node = keccak256(
            abi.encodePacked(
                keccak256(abi.encodePacked(keccak256(abi.encodePacked(bytes32(0), keccak256("eth"))), keccak256(bytes(PARENT)))),
                keccak256(bytes(label))
            )
        );
        (bytes memory out,) = UR.resolve(dns, abi.encodeWithSignature("text(bytes32,string)", node, "warrant"));
        return abi.decode(out, (string));
    }

    // ------------------------------------------------------------------ the seed block (as test/fork/ens/ResolverBase.sol)

    function _seedBlock(address vault, uint256 hi) internal returns (uint64) {
        uint256 lo = REF_POOL_INIT_BLOCK;
        while (lo < hi) {
            uint256 mid = (lo + hi) / 2;
            if (_hasCode(vault, mid)) hi = mid;
            else lo = mid + 1;
        }
        require(_deployedLogs(vault, lo) == 1, "exactly one Deployed log for the vault");
        return uint64(lo);
    }

    function _hasCode(address a, uint256 blk) internal returns (bool) {
        bytes memory c = vm.rpc("eth_getCode", string.concat("[\"", vm.toString(a), "\",\"", _quantity(blk), "\"]"));
        return c.length != 0;
    }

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

    function _deployedLogs(address vault, uint256 blk) internal returns (uint256 n) {
        bytes32[] memory topics = new bytes32[](1);
        topics[0] = ITouchstoneFactory.Deployed.selector;
        Vm.EthGetLogs[] memory logs = vm.eth_getLogs(blk, blk, FACTORY, topics);
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].data.length >= 32 && abi.decode(logs[i].data, (address)) == vault) ++n;
        }
    }
}
