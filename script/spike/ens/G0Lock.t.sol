// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Test} from "forge-std/Test.sol";
import {G0ComputedResolver} from "./G0ComputedResolver.sol";

/// G0 spike (c): the X2 lock path on an ANVIL/forge FORK of Ethereum Sepolia only (no live writes).
/// Real ENSv2 contracts (contracts-v2 07e55a05, Sepolia deployment). Throwaway parent g0-test-lock-*.eth.
/// Positive controls first (each overrule SUCCEEDS before the lock), then the lock, then each overrule REVERTS.
/// Run: FOUNDRY_SRC=script/spike/ens FOUNDRY_TEST=script/spike/ens FOUNDRY_SCRIPT=script/spike/ens \
///      FOUNDRY_OUT=output/g0-ens/out FOUNDRY_CACHE_PATH=output/g0-ens/cache forge test -vv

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
}

interface IPermissionedResolver is IEAC {
    function setText(bytes calldata name, string calldata key, string calldata value) external;
    function resolve(bytes calldata name, bytes calldata data) external view returns (bytes memory); // ENSIP-10 only
    function upgradeToAndCall(address, bytes calldata) external payable;
}

interface IUR {
    function resolve(bytes calldata name, bytes calldata data) external view returns (bytes memory, address);
}

contract G0LockTest is Test {
    // ENSv2 Sepolia (contracts-v2 deployments/sepolia, 07e55a05)
    IETHRegistrar constant REGISTRAR = IETHRegistrar(0xf633e7FC17e2bbE0D0965D18ec1821dcB754a3d3);
    IERC20Mint constant USDC = IERC20Mint(0x240b0316Df57887DBBE58b586508b19e633a14aa);
    IReg constant ETH_REGISTRY = IReg(0xD4eBcbBdF463C9c45784603Db0dDD499BC44A8B4);
    IVerifiableFactory constant FACTORY = IVerifiableFactory(0xDa70306C98E97eCe36F997a21368e53298572991);
    address constant USER_REGISTRY_IMPL = 0x9BD8a88719068D09ecee662f36C0E3856708366a;
    address constant PERMISSIONED_RESOLVER_IMPL = 0x115eb53F0c60696633855F90b138178Fb40b2b2C;
    IUR constant UR = IUR(0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe);
    address constant DEPLOYER = 0x07F30b8e65938aBC2F728878e8AFc51FfEdB8213; // owns warrantine.eth live; here only throwaways

    // RegistryRolesLib
    uint256 constant ROLE_REGISTRAR = 1 << 0;
    uint256 constant ROLE_SET_PARENT = 1 << 8;
    uint256 constant ROLE_UNREGISTER = 1 << 12;
    uint256 constant ROLE_RENEW = 1 << 16;
    uint256 constant ROLE_SET_SUBREGISTRY = 1 << 20;
    uint256 constant ROLE_SET_RESOLVER = 1 << 24;
    uint256 constant ROLE_CAN_TRANSFER_ADMIN = (1 << 28) << 128;
    uint256 constant ROLE_UPGRADE = 1 << 124;
    uint256 constant UNEMANCIPATED = ROLE_CAN_TRANSFER_ADMIN | ROLE_SET_SUBREGISTRY | (ROLE_SET_SUBREGISTRY << 128)
        | ROLE_SET_RESOLVER | (ROLE_SET_RESOLVER << 128) | ROLE_UNREGISTER | (ROLE_UNREGISTER << 128) | ROLE_UPGRADE
        | (ROLE_UPGRADE << 128);
    // PermissionedResolverLib
    uint256 constant PR_SET_TEXT = 1 << 4;
    uint256 constant PR_UPGRADE = 1 << 124;

    // errors (IEnhancedAccessControl / IStandardRegistry)
    error EACUnauthorizedAccountRoles(uint256 resource, uint256 roleBitmap, address account);
    error EACCannotGrantRoles(uint256 resource, uint256 roleBitmap, address account);
    error LabelAlreadyRegistered(string label);

    string parentLabel;
    string constant AGENT = "g0-test-agent1";
    uint256 parentId;
    uint256 agentId;
    IReg ureg; // our subname registry (UserRegistry proxy) for the parent
    IPermissionedResolver pres; // our static-key store (PermissionedResolver proxy)
    G0ComputedResolver computed;
    bytes agentDns;
    bytes32 agentNode;
    // NB: forge's makeAddr("alice") (0x3288…dac6) is an EIP-7702-delegated account on Sepolia; use a fresh label.
    address alice = makeAddr("g0-ens-c-alice");

    function _withAdmin(uint256 r) internal pure returns (uint256) {
        return r | (r << 128);
    }

    /// Root roles we hold on our UserRegistry before the lock.
    function _ourRegistryRoles() internal pure returns (uint256) {
        return _withAdmin(
            ROLE_REGISTRAR | ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_RENEW | ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER
                | ROLE_UPGRADE
        );
    }

    /// What the lock revokes on our UserRegistry: everything except REGISTRAR and RENEW (+their admins),
    /// so new agent names can still spawn and expiry can still be extended (D7).
    function _lockRevokeRegistry() internal pure returns (uint256) {
        return _withAdmin(ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER | ROLE_UPGRADE);
    }

    /// What the lock revokes on the PARENT token in the .eth registry (granted by ETHRegistrar at registration).
    function _lockRevokeParentToken() internal pure returns (uint256) {
        return _withAdmin(ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER);
    }

    function _dns(string memory a, string memory b, string memory c) internal pure returns (bytes memory) {
        return abi.encodePacked(
            uint8(bytes(a).length), a, uint8(bytes(b).length), b, uint8(bytes(c).length), c, uint8(0)
        );
    }

    function setUp() public {
        vm.createSelectFork(vm.envString("ETH_SEPOLIA_RPC_URL"));
        parentLabel = string.concat("g0-test-lock-", vm.toString(block.number));
        parentId = uint256(keccak256(bytes(parentLabel)));
        agentId = uint256(keccak256(bytes(AGENT)));
        agentDns = _dns(AGENT, parentLabel, "eth");
        agentNode = keccak256(
            abi.encodePacked(
                keccak256(
                    abi.encodePacked(
                        keccak256(abi.encodePacked(bytes32(0), keccak256("eth"))), keccak256(bytes(parentLabel))
                    )
                ),
                keccak256(bytes(AGENT))
            )
        );

        vm.startPrank(DEPLOYER);
        // 1. throwaway parent via the real ETHRegistrar (commit-reveal, MockUSDC is open-mint)
        uint64 dur = 365 days;
        USDC.mint(DEPLOYER, 100e6);
        USDC.approve(address(REGISTRAR), type(uint256).max);
        bytes32 secret = keccak256("g0-ens-c");
        REGISTRAR.commit(
            REGISTRAR.makeCommitment(parentLabel, DEPLOYER, secret, address(0), address(0), dur, bytes32(0))
        );
        vm.warp(block.timestamp + REGISTRAR.MIN_COMMITMENT_AGE() + 1);
        REGISTRAR.register(parentLabel, DEPLOYER, secret, address(0), address(0), dur, address(USDC), bytes32(0));
        assertEq(ETH_REGISTRY.findOwner(parentLabel), DEPLOYER, "parent registered");

        // 2. our subname registry, attached to the parent (designed path)
        Grant[] memory g = new Grant[](1);
        g[0] = Grant(DEPLOYER, _ourRegistryRoles());
        ureg = IReg(
            FACTORY.deployProxy(USER_REGISTRY_IMPL, uint256(keccak256("g0-ens-c-ureg")), abi.encodeWithSignature(
                "initialize((address,uint256)[])", g
            ))
        );
        ETH_REGISTRY.setSubregistry(parentId, address(ureg));
        ureg.setParent(address(ETH_REGISTRY), parentLabel);

        // 3. our PermissionedResolver (static keys; we hold SET_TEXT + UPGRADE and their admins)
        g[0] = Grant(DEPLOYER, _withAdmin(PR_SET_TEXT | PR_UPGRADE));
        pres = IPermissionedResolver(
            FACTORY.deployProxy(PERMISSIONED_RESOLVER_IMPL, uint256(keccak256("g0-ens-c-pres")), abi.encodeWithSignature(
                "initialize((address,uint256)[],bytes[])", g, new bytes[](0)
            ))
        );

        // 4. agent name: roleBitmap = 0, far expiry, computed resolver
        computed = new G0ComputedResolver();
        ureg.register(AGENT, DEPLOYER, address(0), address(computed), 0, uint64(block.timestamp + 365 days));
        vm.stopPrank();

        assertEq(ureg.roles(agentId, DEPLOYER), 0, "agent token roles are 0");
        assertFalse(ureg.isEmancipated(), "not emancipated before the lock");
        assertTrue(ETH_REGISTRY.isEmancipated(), ".eth registry is emancipated (no root overrule)");
        assertEq(alice.code.length, 0, "alice is a plain EOA on the fork");
    }

    function _lock() internal {
        vm.startPrank(DEPLOYER);
        ureg.revokeRootRoles(_lockRevokeRegistry(), DEPLOYER);
        ETH_REGISTRY.revokeRoles(parentId, _lockRevokeParentToken(), DEPLOYER);
        pres.revokeRootRoles(_withAdmin(PR_SET_TEXT | PR_UPGRADE), DEPLOYER);
        vm.stopPrank();
    }

    function _assertLocked() internal view {
        assertTrue(ureg.isEmancipated(), "UserRegistry.isEmancipated()");
        (uint256 parentCounts,) = ETH_REGISTRY.getAssigneeCount(parentId, _lockRevokeParentToken());
        assertEq(parentCounts, 0, "no holder of SET_SUBREGISTRY/SET_RESOLVER(+admin) on the parent token");
        (uint256 prCounts,) = pres.getAssigneeCount(0, _withAdmin(PR_SET_TEXT | PR_UPGRADE));
        assertEq(prCounts, 0, "no root holder of SET_TEXT/UPGRADE(+admin) on our PermissionedResolver");
        assertTrue(ureg.hasRootRoles(_withAdmin(ROLE_REGISTRAR | ROLE_RENEW), DEPLOYER), "registrar+renew kept");
    }

    function _resolveWarrant() internal view returns (string memory) {
        (bytes memory r,) = UR.resolve(agentDns, abi.encodeWithSignature("text(bytes32,string)", agentNode, "warrant"));
        return abi.decode(r, (string));
    }

    // ---------------------------------------------------------------- resolution sanity (fork)

    function test_Fork_ComputedTextResolvesThroughUR() public view {
        string memory w = _resolveWarrant();
        assertEq(w, string.concat("computed;block=", vm.toString(block.number), ";ts=", vm.toString(block.timestamp)));
    }

    // ---------------------------------------------------------------- positive controls (BEFORE the lock)

    function test_PreLock_SetText_Succeeds() public {
        vm.prank(DEPLOYER);
        pres.setText(agentDns, "warrant", "owner-written");
        bytes memory r = pres.resolve(agentDns, abi.encodeWithSignature("text(bytes32,string)", agentNode, "warrant"));
        assertEq(abi.decode(r, (string)), "owner-written");
    }

    function test_PreLock_SetResolver_Succeeds() public {
        vm.startPrank(DEPLOYER);
        ureg.setResolver(agentId, address(pres)); // agent level
        ETH_REGISTRY.setResolver(parentId, address(pres)); // parent level
        vm.stopPrank();
        assertEq(ureg.getResolver(AGENT), address(pres));
        assertEq(ETH_REGISTRY.getResolver(parentLabel), address(pres));
    }

    function test_PreLock_SetSubregistry_Succeeds() public {
        vm.startPrank(DEPLOYER);
        ureg.setSubregistry(agentId, address(0xBEEF)); // agent level
        ETH_REGISTRY.setSubregistry(parentId, address(0xBEEF)); // parent level: swaps out the whole agent registry
        vm.stopPrank();
        assertEq(ureg.getSubregistry(AGENT), address(0xBEEF));
        assertEq(ETH_REGISTRY.getSubregistry(parentLabel), address(0xBEEF));
    }

    function test_PreLock_UnregisterReregister_Succeeds() public {
        vm.startPrank(DEPLOYER);
        ureg.unregister(agentId);
        assertEq(ureg.getResolver(AGENT), address(0), "unregistered");
        ureg.register(AGENT, alice, address(0), address(pres), 0, uint64(block.timestamp + 365 days));
        vm.stopPrank();
        assertEq(ureg.getResolver(AGENT), address(pres), "re-registered to a different resolver");
        assertEq(ureg.findOwner(AGENT), alice);
    }

    function test_PreLock_RoleRegrant_Succeeds() public {
        vm.startPrank(DEPLOYER);
        ureg.grantRootRoles(ROLE_SET_RESOLVER, alice);
        ETH_REGISTRY.grantRoles(parentId, ROLE_SET_SUBREGISTRY, alice);
        pres.grantRootRoles(PR_SET_TEXT, alice);
        vm.stopPrank();
        assertTrue(ureg.hasRootRoles(ROLE_SET_RESOLVER, alice));
        assertTrue(pres.hasRootRoles(PR_SET_TEXT, alice));
    }

    function test_PreLock_Upgrade_Succeeds() public {
        vm.startPrank(DEPLOYER);
        ureg.upgradeToAndCall(USER_REGISTRY_IMPL, "");
        pres.upgradeToAndCall(PERMISSIONED_RESOLVER_IMPL, "");
        vm.stopPrank();
    }

    // ---------------------------------------------------------------- negative controls on the lock itself

    /// Revoking only the base roles is NOT a lock: admin roles can re-grant, and isEmancipated() stays false.
    function test_PartialLock_BaseRolesOnly_IsNotEmancipated_AndRegrantWorks() public {
        vm.startPrank(DEPLOYER);
        ureg.revokeRootRoles(ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER | ROLE_UPGRADE, DEPLOYER);
        assertFalse(ureg.isEmancipated(), "admin roles still count");
        ureg.grantRootRoles(ROLE_SET_RESOLVER, DEPLOYER); // the admin role re-grants
        ureg.setResolver(agentId, address(pres));
        vm.stopPrank();
        assertEq(ureg.getResolver(AGENT), address(pres));
    }

    /// A role granted to anyone else before the lock keeps the registry unemancipated (every holder must be revoked).
    function test_PartialLock_OtherHolder_IsNotEmancipated() public {
        vm.startPrank(DEPLOYER);
        ureg.grantRootRoles(ROLE_SET_RESOLVER, alice);
        ureg.revokeRootRoles(_lockRevokeRegistry(), DEPLOYER);
        vm.stopPrank();
        assertFalse(ureg.isEmancipated(), "alice still holds SET_RESOLVER");
        vm.prank(alice);
        ureg.setResolver(agentId, address(pres));
    }

    /// isEmancipated() of the subregistry says nothing about the PARENT token: without the parent-token revocation
    /// the owner swaps the whole agent registry out from above.
    function test_PartialLock_SubregistryOnly_ParentStillOverrules() public {
        vm.startPrank(DEPLOYER);
        ureg.revokeRootRoles(_lockRevokeRegistry(), DEPLOYER);
        assertTrue(ureg.isEmancipated());
        ETH_REGISTRY.setSubregistry(parentId, address(0xBEEF));
        vm.stopPrank();
        assertEq(ETH_REGISTRY.getSubregistry(parentLabel), address(0xBEEF), "overruled despite isEmancipated()");
    }

    // ---------------------------------------------------------------- the lock: every overrule REVERTS

    function test_Lock_IsEmancipated() public {
        _lock();
        _assertLocked();
        assertEq(ureg.roles(0, DEPLOYER), _withAdmin(ROLE_REGISTRAR | ROLE_RENEW));
    }

    function test_Lock_SetText_Reverts() public {
        _lock();
        vm.prank(DEPLOYER);
        vm.expectRevert(
            abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, uint256(keccak256("warrant")), PR_SET_TEXT, DEPLOYER)
        );
        pres.setText(agentDns, "warrant", "owner-written");
    }

    function test_Lock_SetResolver_Reverts() public {
        _lock();
        uint256 agentRes = ureg.getResource(agentId);
        vm.startPrank(DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, agentRes, ROLE_SET_RESOLVER, DEPLOYER));
        ureg.setResolver(agentId, address(pres));
        vm.expectRevert(abi.encodeWithSelector(
            EACUnauthorizedAccountRoles.selector, ETH_REGISTRY.getResource(parentId), ROLE_SET_RESOLVER, DEPLOYER
        ));
        ETH_REGISTRY.setResolver(parentId, address(pres));
        vm.stopPrank();
        assertEq(ureg.getResolver(AGENT), address(computed));
        assertEq(_resolveWarrant(), string.concat("computed;block=", vm.toString(block.number), ";ts=", vm.toString(block.timestamp)));
    }

    function test_Lock_SetSubregistry_Reverts() public {
        _lock();
        vm.startPrank(DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(
            EACUnauthorizedAccountRoles.selector, ureg.getResource(agentId), ROLE_SET_SUBREGISTRY, DEPLOYER
        ));
        ureg.setSubregistry(agentId, address(0xBEEF));
        vm.expectRevert(abi.encodeWithSelector(
            EACUnauthorizedAccountRoles.selector, ETH_REGISTRY.getResource(parentId), ROLE_SET_SUBREGISTRY, DEPLOYER
        ));
        ETH_REGISTRY.setSubregistry(parentId, address(0xBEEF));
        vm.stopPrank();
        assertEq(ETH_REGISTRY.getSubregistry(parentLabel), address(ureg));
    }

    function test_Lock_UnregisterReregister_Reverts() public {
        _lock();
        vm.startPrank(DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(
            EACUnauthorizedAccountRoles.selector, ureg.getResource(agentId), ROLE_UNREGISTER, DEPLOYER
        ));
        ureg.unregister(agentId);
        vm.expectRevert(abi.encodeWithSelector(LabelAlreadyRegistered.selector, AGENT));
        ureg.register(AGENT, alice, address(0), address(pres), 0, uint64(block.timestamp + 365 days));
        vm.stopPrank();
        assertEq(ureg.findOwner(AGENT), DEPLOYER);
    }

    function test_Lock_RoleRegrant_Reverts() public {
        _lock();
        vm.startPrank(DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(EACCannotGrantRoles.selector, uint256(0), ROLE_SET_RESOLVER, DEPLOYER));
        ureg.grantRootRoles(ROLE_SET_RESOLVER, DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(EACCannotGrantRoles.selector, uint256(0), ROLE_SET_RESOLVER << 128, DEPLOYER));
        ureg.grantRootRoles(ROLE_SET_RESOLVER << 128, DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(
            EACCannotGrantRoles.selector, ETH_REGISTRY.getResource(parentId), ROLE_SET_SUBREGISTRY, DEPLOYER
        ));
        ETH_REGISTRY.grantRoles(parentId, ROLE_SET_SUBREGISTRY, DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(EACCannotGrantRoles.selector, uint256(0), PR_SET_TEXT, DEPLOYER));
        pres.grantRootRoles(PR_SET_TEXT, DEPLOYER);
        // the agent token itself: roleBitmap 0, so no token-level grant path either
        vm.expectRevert(abi.encodeWithSelector(
            EACCannotGrantRoles.selector, ureg.getResource(agentId), ROLE_SET_RESOLVER, DEPLOYER
        ));
        ureg.grantRoles(agentId, ROLE_SET_RESOLVER, DEPLOYER);
        vm.stopPrank();
    }

    function test_Lock_Upgrade_Reverts() public {
        _lock();
        vm.startPrank(DEPLOYER);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, uint256(0), ROLE_UPGRADE, DEPLOYER));
        ureg.upgradeToAndCall(USER_REGISTRY_IMPL, "");
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, uint256(0), PR_UPGRADE, DEPLOYER));
        pres.upgradeToAndCall(PERMISSIONED_RESOLVER_IMPL, "");
        vm.stopPrank();
    }

    /// D7: new agent names still spawn after the lock (registrar kept); the new name is locked too.
    function test_Lock_NewAgentStillSpawns_AndIsLocked() public {
        _lock();
        vm.startPrank(DEPLOYER);
        ureg.register("g0-test-agent2", DEPLOYER, address(0), address(computed), 0, uint64(block.timestamp + 365 days));
        uint256 a2 = uint256(keccak256("g0-test-agent2"));
        vm.expectRevert(abi.encodeWithSelector(
            EACUnauthorizedAccountRoles.selector, ureg.getResource(a2), ROLE_SET_RESOLVER, DEPLOYER
        ));
        ureg.setResolver(a2, address(pres));
        vm.stopPrank();
        assertEq(ureg.getResolver("g0-test-agent2"), address(computed));
        _assertLocked();
    }

    /// The lock lasts until the parent's expiry; anyone (not only us) can extend it through the registrar.
    function test_Lock_AnyoneCanRenewParent_ButExpiryEndsIt() public {
        _lock();
        uint64 before = ETH_REGISTRY.getExpiry(parentId);
        address stranger = makeAddr("stranger");
        vm.startPrank(stranger);
        USDC.mint(stranger, 100e6);
        USDC.approve(address(REGISTRAR), type(uint256).max);
        REGISTRAR.renew(RenewData(parentLabel, 365 days, bytes32(0)), address(USDC));
        vm.stopPrank();
        uint64 after_ = ETH_REGISTRY.getExpiry(parentId);
        assertEq(after_, before + 365 days, "a stranger extended the lock");
        vm.warp(after_);
        assertEq(ETH_REGISTRY.getSubregistry(parentLabel), address(0), "expired: the subtree stops resolving");
    }
}
