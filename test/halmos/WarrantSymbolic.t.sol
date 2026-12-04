// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Test} from "forge-std/Test.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {Obs} from "touchstone/types/Obs.sol";

/// @notice Symbolic checks for Halmos (spec §9.2, owner ruling s1). Run with
///         `forge build --ast --out out-halmos --cache-path cache-halmos test/halmos/WarrantSymbolic.t.sol` and
///         `halmos --contract WarrantSymbolicTest --loop 4 --forge-build-out out-halmos`. Forge compiles this file but runs none of it.
///         Halmos treats keccak256 as injective, so each hash check proves that the encoding keeps every field
///         (nothing dropped, nothing ambiguous). The status check proves the §3.1 order for every state that the
///         symbolic world can take, with the accumulator lag bounded at 2 (the K window over larger lags is in
///         the fuzz and the fork cells).

contract MockFactory {
    function POOL_MANAGER() external pure returns (address) {
        return address(0x4444);
    }

    function VAULT_CODE_HASH() external pure returns (bytes32) {
        return bytes32(uint256(1));
    }
}

contract MockVault {
    mapping(bytes32 => bytes32) public s;

    function set(bytes32 k, bytes32 v) external {
        s[k] = v;
    }

    function extsload(bytes32 k) external view returns (bytes32) {
        return s[k];
    }

    function extsload(bytes32[] calldata ks) external view returns (bytes32[] memory v) {
        v = new bytes32[](ks.length);
        for (uint256 i; i < ks.length; ++i) {
            v[i] = s[ks[i]];
        }
    }
}

contract MockHook {
    uint32 public breachSeq;
    bool public refFresh;

    function set(uint32 b, bool f) external {
        (breachSeq, refFresh) = (b, f);
    }

    function obs() external view returns (Obs memory o) {
        (o.breachSeq, o.refFresh) = (breachSeq, refFresh);
    }
}

contract MockIdentity {
    address public owner;
    address public wallet;
    bool public ownerDown;
    bool public walletDown;

    function set(address o, address w, bool od, bool wd) external {
        (owner, wallet, ownerDown, walletDown) = (o, w, od, wd);
    }

    function ownerOf(uint256) external view returns (address) {
        require(!ownerDown);
        return owner;
    }

    function getAgentWallet(uint256) external view returns (address) {
        require(!walletDown);
        return wallet;
    }
}

/// @notice The real registry, plus one test-only writer for a stored warrant (the symbolic state).
contract RegistryHarness is WarrantRegistry {
    constructor(address f, address id, Tier memory t)
        WarrantRegistry(f, id, address(0x8004), t, 2000, bytes32(0), 3000, 10)
    {}

    function put(uint256 agentId, Warrant memory w) external {
        _w[agentId] = w;
    }

    function rh(address validation, uint256 agentId, address subject, bytes32 ph, bytes32 salt)
        external
        view
        returns (bytes32)
    {
        return WarrantCore.requestHash(validation, agentId, subject, ph, salt);
    }

    function ph(Policy memory p) external pure returns (bytes32) {
        return keccak256(abi.encode(POLICY_TYPEHASH, p));
    }
}

contract WarrantSymbolicTest is Test {
    RegistryHarness internal reg;
    MockVault internal v;
    MockHook internal h;
    MockIdentity internal idr;
    uint32 internal constant SYNCED = 100;
    uint256 internal constant ID = 7;

    function setUp() public {
        Tier memory t;
        (t.EPOCH, t.GRID, t.REF_POOL) = (100, 20, address(0x5555));
        idr = new MockIdentity();
        reg = new RegistryHarness(address(new MockFactory()), address(idr), t);
        v = new MockVault();
        h = new MockHook();
    }

    // ------------------------------------------------------------------ hashes

    function check_requestHash_keeps_every_field(
        address va,
        uint256 ia,
        address sa,
        bytes32 pa,
        bytes32 xa,
        address vb,
        uint256 ib,
        address sb,
        bytes32 pb,
        bytes32 xb
    ) public view {
        if (reg.rh(va, ia, sa, pa, xa) == reg.rh(vb, ib, sb, pb, xb)) {
            assert(va == vb && ia == ib && sa == sb && pa == pb && xa == xb);
        }
    }

    function check_policyHash_keeps_every_field(WarrantRegistry.Policy memory a, WarrantRegistry.Policy memory b)
        public
        view
    {
        if (reg.ph(a) == reg.ph(b)) {
            assert(keccak256(abi.encode(a)) == keccak256(abi.encode(b)));
            assert(a.maxBreaches == b.maxBreaches && a.maxBondBurn == b.maxBondBurn && a.minBond == b.minBond);
            assert(a.version == b.version && a.tier.REF_POOL == b.tier.REF_POOL && a.tier.EPOCH == b.tier.EPOCH);
        }
    }

    // ------------------------------------------------------------------ status order

    struct S {
        uint8 lag;
        uint128 r0;
        uint128 r1;
        uint128 r2;
        uint128 bond;
        bool exited;
        uint32 breachSeq;
        bool refFresh;
        address owner;
        address wallet;
        bool ownerDown;
        bool walletDown;
    }

    function _burnSlot(uint32 e) internal pure returns (bytes32) {
        return bytes32(uint256(keccak256(abi.encode(uint256(e), uint256(29)))) + 4);
    }

    // the lag is concrete in each check (Halmos needs a concrete array length for the window read); everything else
    // is symbolic
    function check_status_order_lag0(WarrantRegistry.Warrant memory w, S memory x) public {
        x.lag = 0;
        _check(w, x);
    }

    function check_status_order_lag1(WarrantRegistry.Warrant memory w, S memory x) public {
        x.lag = 1;
        _check(w, x);
    }

    function check_status_order_lag2(WarrantRegistry.Warrant memory w, S memory x) public {
        x.lag = 2;
        _check(w, x);
    }

    function _check(WarrantRegistry.Warrant memory w, S memory x) internal {
        vm.assume(w.maxBreaches >= 1 && w.maxBreaches <= 2);
        vm.assume(w.maxBondBurn > 0 && w.minBond > 0);
        (w.vault, w.hook, w.synced) = (address(v), address(h), SYNCED);
        reg.put(ID, w);
        uint32 cur = SYNCED + x.lag;
        v.set(bytes32(uint256(8)), bytes32(uint256(cur) << 40));
        v.set(bytes32(uint256(17)), bytes32(uint256(x.bond)));
        v.set(bytes32(uint256(19)), bytes32(uint256(x.exited ? 2 : 0) << 32));
        uint128[3] memory r = [x.r0, x.r1, x.r2];
        for (uint32 i; i < 3; ++i) {
            v.set(_burnSlot(SYNCED + i), bytes32(uint256(r[i])));
        }
        h.set(x.breachSeq, x.refFresh);
        idr.set(x.owner, x.wallet, x.ownerDown, x.walletDown);

        (WarrantCore.Status s, uint8 reason, uint64 since) = reg.status(ID);

        // the reference, in the §3.1 order
        WarrantCore.Status es;
        uint8 er;
        uint64 eb = w.bindBlock;
        uint256 lb = uint256(w.acc) + r[x.lag]; // the open record
        for (uint32 i; i < x.lag; ++i) {
            lb += r[i]; // lag <= 2 < K: the whole unsynced window
        }
        if (w.qBlock != 0) (es, er, eb) = (WarrantCore.Status.QUARANTINED, w.qReason, w.qBlock);
        else if (x.breachSeq >= w.maxBreaches) (es, er) = (WarrantCore.Status.QUARANTINED, WarrantCore.R_UNLATCHED_BREACHES);
        else if (lb >= w.maxBondBurn) (es, er) = (WarrantCore.Status.QUARANTINED, WarrantCore.R_UNLATCHED_BOND_BURN);
        else if (w.voidBlock != 0) (es, er, eb) = (WarrantCore.Status.VOID, w.voidReason, w.voidBlock);
        else if (!x.ownerDown && x.owner != w.owner) (es, er) = (WarrantCore.Status.VOID, WarrantCore.R_VOID_OWNER);
        else if (!x.walletDown && x.wallet != w.wallet) (es, er) = (WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET);
        else if (!x.refFresh) (es, er) = (WarrantCore.Status.STALE, WarrantCore.R_STALE_REF);
        else if (x.exited) (es, er) = (WarrantCore.Status.LAPSED, WarrantCore.R_RETIRED);
        else if (x.bond < w.minBond) (es, er) = (WarrantCore.Status.LAPSED, WarrantCore.R_BOND);
        else if (x.ownerDown || x.walletDown) (es, er) = (WarrantCore.Status.STALE, WarrantCore.R_IDENTITY_UNKNOWN);
        else (es, er) = (WarrantCore.Status.ACTIVE, WarrantCore.R_NONE);

        assert(s == es);
        assert(reason == er);
        assert(since == eb);
    }
}
