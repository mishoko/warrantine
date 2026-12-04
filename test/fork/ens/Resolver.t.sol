// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Vm} from "forge-std/Vm.sol";
import {ResolverBase, IUR, IPermissionedResolver, IReg, Grant, IERC20Mint} from "./ResolverBase.sol";
import {WarrantRegistry} from "../../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {WarrantResolver} from "../../../src/WarrantResolver.sol";
import {Obs} from "touchstone/types/Obs.sol";
import {Tier} from "touchstone/types/Tier.sol";

/// @notice WarrantResolver on a Sepolia fork (spec §3.4, §4.2; cells A7 resolver side, A8): every record is formatted
///         from the LIVE registry's own views in the same block, served only for the committed names, and nothing a
///         caller or a record writer does changes it.
contract ResolverTest is ResolverBase {
    // ------------------------------------------------------------------ helpers

    function _ld(address vault, uint256 slot, bool) private view returns (uint256) {
        return uint256(vm.load(vault, bytes32(slot)));
    }

    /// @notice Every §3.4 key for a bound live agent, formatted here from the registry's views and the vault's slots
    ///         (read with vm.load, not through the resolver's own path).
    function _expected(uint256 id, uint64 seed) internal view returns (string[] memory v) {
        string[] memory k = _keys(id);
        v = new string[](k.length);
        WarrantRegistry.Warrant memory w = reg.warrant(id);
        Obs memory o = _obs(w.hook);
        (uint256 lb, uint256 lag) = reg.bondBurnedLowerBound(id);
        (WarrantCore.Status s, uint8 r, uint64 since) = reg.status(id);
        v[0] = _expectWarrant(id);
        v[1] = string.concat(vm.toString(o.breachSeq), "/", vm.toString(w.maxBreaches));
        v[2] = string.concat(vm.toString(uint128(_ld(w.vault, SLOT_BOND, true))), "/", vm.toString(w.minBond));
        v[3] = string.concat(vm.toString(lb), "/", vm.toString(w.maxBondBurn), ";lag=", vm.toString(lag));
        v[4] = string.concat(vm.toString(o.tauV), "/", vm.toString(vm.getBlockNumber() - seed));
        uint8 m = uint8(_ld(w.vault, SLOT_MODE, true) >> 32);
        v[5] = m == 0 ? "NORMAL" : m == 1 ? "BREACHED" : "EXITED";
        v[6] = vm.toString(vm.getBlockNumber() - o.refCachedAt);
        v[7] = string.concat(vm.toString(w.synced), "/", vm.toString(uint32(_ld(w.vault, SLOT_EPOCH, true) >> 40)));
        v[8] = vm.toString(w.policyHash);
        v[9] = vm.toLowercase(vm.toString(w.vault));
        (v[10], v[11], v[12]) = ("", "", "");
        v[13] = string.concat(
            "Warrantine licence: ", _statusWord(s), "/", _reasonWord(r), " since block ", vm.toString(since),
            ". A licence, not a warranty."
        );
        v[14] = "1";
        v[15] = "";
    }

    function _all(string memory label, uint256 id) internal view returns (bytes[] memory out) {
        string[] memory k = _keys(id);
        out = new bytes[](k.length + 2);
        for (uint256 i; i < k.length; ++i) {
            out[i] = bytes(_urText(label, k[i]));
        }
        out[k.length] = abi.encode(_urAddr(label));
        out[k.length + 1] = _urAddr60(label, 60);
    }

    function _accounts(Vm.AccountAccess[] memory a) internal pure returns (address[] memory acc) {
        acc = new address[](a.length);
        for (uint256 i; i < a.length; ++i) {
            acc[i] = a[i].account;
        }
    }

    function _touched(Vm.AccountAccess[] memory a, address x) internal pure returns (bool) {
        for (uint256 i; i < a.length; ++i) {
            if (a[i].account == x) return true;
        }
        return false;
    }

    // ------------------------------------------------------------------ §3.4 keys

    /// @notice Every §3.4 key of both live agents, through the Universal Resolver and directly, equals the value
    ///         formatted from the registry's own views in the same block (`warrant` from `status()` only).
    function test_KEYS_live_agents_equal_registry_views() public view {
        uint256[2] memory ids = [kId, mId];
        uint64[2] memory seeds = [kSeed, mSeed];
        string[2] memory ls = [L_KESTREL, L_MAGPIE];
        for (uint256 a; a < 2; ++a) {
            string[] memory k = _keys(ids[a]);
            string[] memory v = _expected(ids[a], seeds[a]);
            for (uint256 i; i < k.length; ++i) {
                assertEq(_urText(ls[a], k[i]), v[i], string.concat(ls[a], " UR ", k[i]));
                assertEq(res.text(_node(ls[a]), k[i]), v[i], string.concat(ls[a], " direct ", k[i]));
            }
        }
        // the live agents are ACTIVE at the fork block (the cell above is not vacuous on a fixed word)
        assertEq(_urText(L_KESTREL, "warrant"), string.concat("ACTIVE/NONE;since=", vm.toString(reg.warrant(kId).bindBlock)));
    }

    /// @notice A7 PC: text("warrant") through the Universal Resolver equals the formatted status(), and the UR names
    ///         our resolver.
    function test_PC_A7_UR_warrant_equals_status() public view {
        (bytes memory r, address via) =
            UR.resolve(_dns(L_MAGPIE), abi.encodeWithSignature("text(bytes32,string)", _node(L_MAGPIE), "warrant"));
        assertEq(abi.decode(r, (string)), _expectWarrant(mId));
        assertEq(via, address(res), "resolved by WarrantResolver");
    }

    /// @notice The unbound entry serves `warrant` = UNBOUND/... and "" for every other key, and touches only the
    ///         resolver and the registry (no vault, no hook). PC: a bound name's `warrant.bond` reads its vault.
    function test_KEYS_unbound_serves_warrant_only() public {
        string[] memory k = _keys(uId);
        bytes32 node = _node(L_UNBOUND);
        assertEq(res.text(node, "warrant"), "UNBOUND/NONE;since=0");
        assertEq(_urText(L_UNBOUND, "warrant"), "UNBOUND/NONE;since=0");
        for (uint256 i = 1; i < k.length; ++i) {
            vm.startStateDiffRecording();
            string memory got = res.text(node, k[i]);
            Vm.AccountAccess[] memory acc = vm.stopAndReturnStateDiff();
            assertEq(got, "", k[i]);
            for (uint256 j; j < acc.length; ++j) {
                assertTrue(acc[j].account == address(res) || acc[j].account == LIVE_REGISTRY, k[i]);
            }
        }
        assertEq(res.addr(node), address(0));
        assertEq(_urAddr(L_UNBOUND), address(0));
        // PC
        vm.startStateDiffRecording();
        res.text(_node(L_KESTREL), "warrant.bond");
        assertTrue(_touched(vm.stopAndReturnStateDiff(), K_VAULT), "a bound name reads its vault");
    }

    /// @notice A Hedera name serves exactly its pointers, `description` and its 296 ENSIP-25 key; `warrant`, every
    ///         other key and `addr` serve ""/0, and the registry is never called. PC: a Sepolia name calls it.
    function test_KEYS_hedera_serves_pointers_only() public {
        bytes32 node = _node(L_HEDERA);
        string[] memory k = _keys(HEDERA_AGENT);
        for (uint256 i; i < k.length; ++i) {
            vm.startStateDiffRecording();
            string memory got = _urText(L_HEDERA, k[i]);
            assertFalse(_touched(vm.stopAndReturnStateDiff(), LIVE_REGISTRY), k[i]);
            string memory want;
            if (i == 10) want = "296";
            else if (i == 11) want = vm.toLowercase(vm.toString(hederaFund));
            else if (i == 12) want = vm.toString(HEDERA_AGENT);
            else if (i == 13) {
                want =
                    "Warrantine licence on Hedera testnet, linked by its owner; status is read on 296, not computed here.";
            } else if (i == 15) want = "1";
            assertEq(got, want, k[i]);
            assertEq(res.text(node, k[i]), want, k[i]);
        }
        assertEq(_urAddr(L_HEDERA), address(0));
        assertEq(_urAddr60(L_HEDERA, 60), abi.encodePacked(address(0)));
        // PC
        vm.startStateDiffRecording();
        _urText(L_KESTREL, "warrant");
        assertTrue(_touched(vm.stopAndReturnStateDiff(), LIVE_REGISTRY));
    }

    /// @notice The Sepolia ENSIP-25 key matches only exactly (keccak of the whole key). PC: the exact key reads "1".
    function test_KEYS_ensip25_exact_only() public view {
        bytes32 node = _node(L_KESTREL);
        string memory exact = _ensip25(11155111, kId);
        assertEq(res.text(node, exact), "1", "PC: the exact key");
        string[7] memory near = [
            vm.toUppercase(exact),
            string.concat(exact, " "),
            string.concat("agent-registration[0x0001000003aa36a7148004a818bfb912233c491871b3d84c89a494bd9e][0", vm.toString(kId), "]"),
            _ensip25(11155111, mId),
            _ensip25(296, kId),
            string.concat("agent-registration[0x0001000003AA36A7148004A818BFB912233C491871B3D84C89A494BD9E][", vm.toString(kId), "]"),
            string.concat("agent-registration[0x0001000003aa36a7148004a818bfb912233c491871b3d84c89a494bd9e][", vm.toString(kId))
        ];
        for (uint256 i; i < near.length; ++i) {
            assertEq(res.text(node, near[i]), "", near[i]);
        }
    }

    // ------------------------------------------------------------------ non-default states, literal words

    function _desc(string memory sr, uint256 since) internal pure returns (string memory) {
        return string.concat("Warrantine licence: ", sr, " since block ", vm.toString(since), ". A licence, not a warranty.");
    }

    /// @notice The quarantine words, as literals: once the breach predicate holds, `warrant` reads
    ///         QUARANTINED/UNLATCHED_BREACHES since the bind block; after `quarantine`, QUARANTINED/BREACHES since the
    ///         quarantine block (A8 PC: quarantine changes `warrant` in the same block), with the matching
    ///         `description`; the ENSIP-25 key still reads "1". PC: ACTIVE/NONE before the breach.
    function test_KEYS_quarantine_words_literal() public {
        bytes32 node = _node(L_KESTREL);
        string memory bind = vm.toString(reg.warrant(kId).bindBlock);
        assertEq(_urText(L_KESTREL, "warrant"), string.concat("ACTIVE/NONE;since=", bind), "PC: ACTIVE before");
        assertEq(res.text(node, "description"), _desc("ACTIVE/NONE", reg.warrant(kId).bindBlock), "PC: description");
        _breach(K_HOOK, 2);
        assertEq(reg.warrant(kId).qBlock, 0, "not latched yet");
        assertEq(_urText(L_KESTREL, "warrant"), string.concat("QUARANTINED/UNLATCHED_BREACHES;since=", bind));
        assertEq(
            _urText(L_KESTREL, "description"),
            string.concat("Warrantine licence: QUARANTINED/UNLATCHED_BREACHES since block ", bind, ". A licence, not a warranty.")
        );
        uint256 b = vm.getBlockNumber();
        reg.quarantine(kId);
        assertEq(reg.warrant(kId).qBlock, b, "latched in this block");
        string memory q = vm.toString(b);
        assertEq(_urText(L_KESTREL, "warrant"), string.concat("QUARANTINED/BREACHES;since=", q));
        assertEq(res.text(node, "warrant"), string.concat("QUARANTINED/BREACHES;since=", q));
        assertEq(
            _urText(L_KESTREL, "description"),
            string.concat("Warrantine licence: QUARANTINED/BREACHES since block ", q, ". A licence, not a warranty.")
        );
        assertEq(res.text(node, _ensip25(11155111, kId)), "1", "ENSIP-25 while quarantined");
    }

    /// @notice A STALE word, as a literal: the reference cache 2*GRID blocks old reads STALE/STALE_REF since the bind
    ///         block. PC: one block earlier it reads ACTIVE/NONE.
    function test_KEYS_stale_ref_word_literal() public {
        string memory bind = vm.toString(reg.warrant(kId).bindBlock);
        uint256 at = _obs(K_HOOK).refCachedAt;
        vm.roll(at + 2 * GRID - 1);
        assertEq(_urText(L_KESTREL, "warrant"), string.concat("ACTIVE/NONE;since=", bind), "PC: one block before");
        vm.roll(at + 2 * GRID);
        assertEq(_urText(L_KESTREL, "warrant"), string.concat("STALE/STALE_REF;since=", bind));
        assertEq(
            _urText(L_KESTREL, "description"),
            string.concat("Warrantine licence: STALE/STALE_REF since block ", bind, ". A licence, not a warranty.")
        );
    }

    // ------------------------------------------------------------------ addr

    /// @notice PC: an ACTIVE agent serves its wallet (both profiles); never the vault; coinType != 60 is empty.
    function test_PC_ADDR_active_serves_wallet() public view {
        WarrantRegistry.Warrant memory w = reg.warrant(kId);
        assertEq(_urAddr(L_KESTREL), w.wallet);
        assertEq(_urAddr60(L_KESTREL, 60), abi.encodePacked(w.wallet));
        assertTrue(_urAddr(L_KESTREL) != w.vault && _urAddr(L_MAGPIE) != reg.warrant(mId).vault, "never the vault");
        assertEq(_urAddr(L_MAGPIE), reg.warrant(mId).wallet);
    }

    function test_ADDR_other_coin_types_empty() public view {
        uint256[4] memory cts = [uint256(0), 61, 2147483658, type(uint256).max];
        for (uint256 i; i < cts.length; ++i) {
            assertEq(_urAddr60(L_KESTREL, cts[i]).length, 0);
            assertEq(res.addr(_node(L_KESTREL), cts[i]).length, 0);
        }
        assertEq(_urAddr60(L_KESTREL, 60).length, 20, "PC: 60 serves 20 bytes");
    }

    /// @notice addr(node, 60) has ONE "not served" value, 20 zero bytes (§3.4 "serves the zero address"): on the
    ///         namehash-gate path (a foreign name asked with kestrel's node) and on the not-in-table path (the
    ///         foreign name's own node, which passes the gate), through resolve and directly. PC: the genuine name
    ///         serves the wallet's 20 bytes.
    function test_ADDR60_not_served_one_encoding() public {
        bytes32 kNode = _node(L_KESTREL);
        bytes memory zero20 = hex"0000000000000000000000000000000000000000";
        assertEq(
            abi.decode(res.resolve(_dns(L_KESTREL), abi.encodeWithSignature("addr(bytes32,uint256)", kNode, 60)), (bytes)),
            abi.encodePacked(reg.warrant(kId).wallet),
            "PC: the genuine name"
        );
        bytes memory foreign = _dns(L_KESTREL, _foreignParent(address(res)), "eth");
        bytes32 fNode = _node(foreign);
        assertTrue(fNode != kNode);
        // the gate fails
        assertEq(abi.decode(res.resolve(foreign, abi.encodeWithSignature("addr(bytes32,uint256)", kNode, 60)), (bytes)), zero20);
        // the gate passes, the node is not in the table
        assertEq(abi.decode(res.resolve(foreign, abi.encodeWithSignature("addr(bytes32,uint256)", fNode, 60)), (bytes)), zero20);
        // any other coinType is empty on both not-served paths (g2f2-1)
        assertEq(abi.decode(res.resolve(foreign, abi.encodeWithSignature("addr(bytes32,uint256)", kNode, 0)), (bytes)), bytes(""));
        assertEq(abi.decode(res.resolve(foreign, abi.encodeWithSignature("addr(bytes32,uint256)", fNode, 0)), (bytes)), bytes(""));
        assertEq(res.addr(fNode, 60), zero20);
        (bytes memory r,) = UR.resolve(foreign, abi.encodeWithSignature("addr(bytes32,uint256)", fNode, 60));
        assertEq(abi.decode(r, (bytes)), zero20, "through the Universal Resolver");
    }

    /// @notice Quarantine, then the owner unsets the wallet: status() still shows QUARANTINED first, addr serves 0.
    ///         PC: after the quarantine alone, addr still serves the wallet.
    function test_ADDR_quarantine_then_unset_wallet_serves_zero() public {
        WarrantRegistry.Warrant memory w = reg.warrant(kId);
        _breach(K_HOOK, 2);
        reg.quarantine(kId);
        (WarrantCore.Status s,,) = reg.status(kId);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        assertEq(_urAddr(L_KESTREL), w.wallet, "PC: quarantined, wallet unchanged");
        vm.prank(w.owner);
        IDENTITY.unsetAgentWallet(kId);
        (s,,) = reg.status(kId);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "status shows QUARANTINED first");
        assertEq(_urAddr(L_KESTREL), address(0));
        assertEq(_urAddr60(L_KESTREL, 60), abi.encodePacked(address(0)));
        assertEq(res.addr(_node(L_KESTREL)), address(0));
    }

    /// @notice An NFT transfer, then the wallet key re-signs for the new owner (the wallet equals the bound one again):
    ///         addr serves 0, because the owner differs. PC: bound and untouched, addr serves the wallet.
    function test_ADDR_transfer_then_wallet_reset_serves_zero() public {
        _bindUnbound();
        assertEq(_urAddr(L_UNBOUND), uW, "PC: bound agent serves its wallet");
        address o2 = makeAddr("g2-res-new-owner");
        vm.prank(uO);
        IDENTITY.transferFrom(uO, o2, uId);
        _setWallet(uId, o2, uW, uPk);
        assertEq(IDENTITY.getAgentWallet(uId), uW, "the same wallet again");
        assertEq(_urAddr(L_UNBOUND), address(0));
        assertEq(res.addr(_node(L_UNBOUND), 60), abi.encodePacked(address(0)));
    }

    /// @notice A latched VOID stays 0 even after the owner and the wallet are restored to the bound ones (the NFT
    ///         comes back and the wallet key re-signs for the original owner). PC: before the latch, the wallet.
    function test_ADDR_void_latched_serves_zero_after_restore() public {
        _bindUnbound();
        assertEq(_urAddr(L_UNBOUND), uW, "PC");
        bytes32 node = _node(L_UNBOUND);
        string memory key25 = _ensip25(11155111, uId);
        string memory bind = vm.toString(reg.warrant(uId).bindBlock);
        // PC: before the transfer the freshly bound agent reads STALE/STALE_LAG (nobody has synced; its lag is over
        // K), not VOID
        (, uint256 lag) = reg.bondBurnedLowerBound(uId);
        assertGt(lag, reg.K(), "the lag the STALE word reports");
        assertEq(_urText(L_UNBOUND, "warrant"), string.concat("STALE/STALE_LAG;since=", bind), "PC: not VOID before");
        assertEq(res.text(node, key25), "1", "PC: ENSIP-25 before VOID");
        address o2 = makeAddr("g2-res-void-owner");
        vm.prank(uO);
        IDENTITY.transferFrom(uO, o2, uId);
        assertEq(_urText(L_UNBOUND, "warrant"), string.concat("VOID/VOID_OWNER;since=", bind), "unlatched VOID");
        vm.roll(vm.getBlockNumber() + 1); // the latch block must differ from the bind block (g2f2-2)
        uint256 vb = vm.getBlockNumber();
        assertTrue(vb != reg.warrant(uId).bindBlock, "latch block differs from the bind block");
        reg.latchVoid(uId);
        assertEq(reg.warrant(uId).voidBlock, vb, "VOID latched in this block");
        string memory v = string.concat("VOID/VOID_OWNER;since=", vm.toString(vb));
        assertEq(_urText(L_UNBOUND, "warrant"), v);
        assertEq(
            res.text(node, "description"),
            string.concat("Warrantine licence: VOID/VOID_OWNER since block ", vm.toString(vb), ". A licence, not a warranty.")
        );
        assertEq(res.text(node, key25), "1", "ENSIP-25 after VOID");
        assertEq(_urText(L_UNBOUND, key25), "1", "ENSIP-25 after VOID, through the UR");
        vm.prank(o2);
        IDENTITY.transferFrom(o2, uO, uId);
        _setWallet(uId, uO, uW, uPk);
        assertEq(IDENTITY.ownerOf(uId), uO);
        assertEq(IDENTITY.getAgentWallet(uId), uW, "owner and wallet restored");
        assertEq(_urAddr(L_UNBOUND), address(0));
        assertEq(res.addr(_node(L_UNBOUND)), address(0));
        assertEq(_urText(L_UNBOUND, "warrant"), v, "the latched VOID stays after the restore");
        assertEq(res.text(node, key25), "1", "ENSIP-25 after the restore");
    }

    /// @notice Binds the table's unbound agent to a fresh vault through the LIVE registry on the fork (its owner binds).
    function _bindUnbound() internal {
        Deployed memory d = _deploy(uW, _testTier(REF_POOL));
        Agent memory a;
        (a.id, a.owner, a.vault, a.hook, a.p, a.key, a.salt) =
            (uId, uO, d.vault, d.hook, _policy(d.tier), d.key, keccak256("g2-res-unbound"));
        a.rh = _file(uO, reg, uId, d.vault, a.p, a.salt);
        _bind(a);
        assertEq(reg.agentOf(d.vault), uId);
    }

    // ------------------------------------------------------------------ A7, resolver side

    /// @notice Deeper, foreign-parent and malformed names served by our resolver return nothing. PC: the genuine name.
    function test_A7_deeper_foreign_malformed_serve_nothing() public {
        bytes32 kNode = _node(L_KESTREL);
        bytes memory genuine = _dns(L_KESTREL);
        bytes memory kText = abi.encodeWithSignature("text(bytes32,string)", kNode, "warrant");
        assertEq(abi.decode(res.resolve(genuine, kText), (string)), _expectWarrant(kId), "PC");

        // deeper: x.kestrel.warrantine.eth, with its own node and with kestrel's node
        bytes memory deeper = abi.encodePacked(uint8(1), "x", genuine);
        assertEq(abi.decode(res.resolve(deeper, kText), (string)), "");
        assertEq(
            abi.decode(res.resolve(deeper, abi.encodeWithSignature("text(bytes32,string)", _node(deeper), "warrant")), (string)),
            ""
        );
        assertEq(abi.decode(res.resolve(deeper, abi.encodeWithSignature("addr(bytes32)", kNode)), (address)), address(0));
        // through the Universal Resolver (wildcard: kestrel's resolver is asked for the deeper name)
        try UR.resolve(deeper, abi.encodeWithSignature("text(bytes32,string)", _node(deeper), "warrant")) returns (
            bytes memory r, address
        ) {
            assertEq(abi.decode(r, (string)), "");
        } catch {}

        // a foreign parent pointing `kestrel` at our resolver
        string memory fp = _foreignParent(address(res));
        bytes memory foreign = _dns(L_KESTREL, fp, "eth");
        assertEq(abi.decode(res.resolve(foreign, kText), (string)), "");
        assertEq(_urText(foreign, "warrant"), "");
        assertEq(abi.decode(res.resolve(foreign, abi.encodeWithSignature("addr(bytes32)", kNode)), (address)), address(0));
        assertEq(
            abi.decode(res.resolve(foreign, abi.encodeWithSignature("addr(bytes32,uint256)", kNode, 60)), (bytes)),
            abi.encodePacked(address(0))
        );

        // malformed encodings of the genuine name
        bytes[4] memory bad;
        bad[0] = _slice(genuine, genuine.length - 1); // no terminator
        bad[1] = abi.encodePacked(genuine, uint8(0)); // trailing byte
        bad[2] = abi.encodePacked(uint8(40), bytes(L_KESTREL)); // a length past the end
        bad[3] = "";
        for (uint256 i; i < bad.length; ++i) {
            assertEq(abi.decode(res.resolve(bad[i], kText), (string)), "");
            assertEq(abi.decode(res.resolve(bad[i], abi.encodeWithSignature("addr(bytes32)", kNode)), (address)), address(0));
        }
    }

    function _slice(bytes memory b, uint256 n) internal pure returns (bytes memory s) {
        s = new bytes(n);
        for (uint256 i; i < n; ++i) {
            s[i] = b[i];
        }
    }

    /// @notice A fresh parent through the real ETHRegistrar whose own UserRegistry points `kestrel` at `resolver`.
    function _foreignParent(address resolver) internal returns (string memory label) {
        label = "g2-test-foreign-parent";
        address o = makeAddr("g2-res-foreign-owner");
        uint64 dur = 365 days;
        vm.startPrank(o);
        USDC.mint(o, 100e6);
        USDC.approve(address(REGISTRAR), type(uint256).max);
        bytes32 secret = keccak256("g2-foreign");
        REGISTRAR.commit(REGISTRAR.makeCommitment(label, o, secret, address(0), address(0), dur, bytes32(0)));
        vm.warp(vm.getBlockTimestamp() + REGISTRAR.MIN_COMMITMENT_AGE() + 1);
        REGISTRAR.register(label, o, secret, address(0), address(0), dur, address(USDC), bytes32(0));
        IReg u = _clone(o, "g2-res-foreign-ureg");
        ETH_REGISTRY.setSubregistry(uint256(keccak256(bytes(label))), address(u));
        u.setParent(address(ETH_REGISTRY), label);
        u.register(L_KESTREL, o, address(0), resolver, 0, uint64(vm.getBlockTimestamp() + 300 days));
        vm.stopPrank();
    }

    /// @notice An unknown selector reverts UnsupportedResolverProfile (also a short data). PC: text resolves.
    function test_A7_unknown_selector_reverts() public {
        bytes memory name = _dns(L_KESTREL);
        bytes4[3] memory sels = [bytes4(0xbc1c58d1), bytes4(0x691f3431), bytes4(0x2203ab56)]; // contenthash, name, ABI
        for (uint256 i; i < 3; ++i) {
            vm.expectRevert(abi.encodeWithSelector(WarrantResolver.UnsupportedResolverProfile.selector, sels[i]));
            res.resolve(name, abi.encodeWithSelector(sels[i], _node(L_KESTREL)));
        }
        vm.expectRevert(abi.encodeWithSelector(WarrantResolver.UnsupportedResolverProfile.selector, bytes4(0)));
        res.resolve(name, hex"59d1d4");
        assertGt(bytes(abi.decode(res.resolve(name, abi.encodeWithSignature("text(bytes32,string)", _node(L_KESTREL), "warrant")), (string))).length, 0);
        assertTrue(res.supportsInterface(0x9061b923) && res.supportsInterface(0x59d1d43c));
        assertFalse(res.supportsInterface(0x8f4ee7aa) || res.supportsInterface(0xbc1c58d1), "no IERC7996, no contenthash");
    }

    /// @notice The constructor refuses a Sepolia entry whose contract is not REGISTRY, a Hedera entry with no
    ///         contract, an unknown chain, an empty label and a repeated label. PC: the same table with REGISTRY deploys.
    function test_A7_constructor_refuses_bad_entries() public {
        WarrantResolver.Entry[] memory e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        new WarrantResolver(e); // PC
        address[3] memory others = [address(reg.FACTORY()), hederaFund, address(0)];
        for (uint256 i; i < 3; ++i) {
            e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
            e[1].target = others[i];
            vm.expectRevert(abi.encodeWithSelector(WarrantResolver.BadEntry.selector, 1));
            new WarrantResolver(e);
        }
        e = _entries(kSeed, mSeed, HEDERA_AGENT, address(0));
        vm.expectRevert(abi.encodeWithSelector(WarrantResolver.BadEntry.selector, 2));
        new WarrantResolver(e);
        e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        e[2].chain = 1;
        vm.expectRevert(abi.encodeWithSelector(WarrantResolver.BadEntry.selector, 2));
        new WarrantResolver(e);
        e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        e[3].label = "";
        vm.expectRevert(abi.encodeWithSelector(WarrantResolver.BadEntry.selector, 3));
        new WarrantResolver(e);
        e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        e[3].label = string(new bytes(256));
        vm.expectRevert(abi.encodeWithSelector(WarrantResolver.BadEntry.selector, 3));
        new WarrantResolver(e);
        e[3].label = string(new bytes(255)); // PC: the longest DNS label deploys
        new WarrantResolver(e);
        e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        e[3].label = L_KESTREL;
        vm.expectRevert(abi.encodeWithSelector(WarrantResolver.BadEntry.selector, 3));
        new WarrantResolver(e);
    }

    /// @notice entry(node) returns the full committed tuple; a node outside the table (a deeper name, the parent)
    ///         returns zeros; the parent node constant is namehash("warrantine.eth").
    function test_A7_entry_full_tuple() public view {
        assertEq(res.PARENT_NODE(), _node(abi.encodePacked(uint8(10), PARENT, uint8(3), "eth", uint8(0))));
        (uint256 c, address t, uint256 id, uint64 sb) = res.entry(_node(L_KESTREL));
        assertEq(c, 11155111);
        assertEq(t, LIVE_REGISTRY);
        assertEq(id, kId);
        assertEq(sb, kSeed);
        (c, t, id, sb) = res.entry(_node(L_MAGPIE));
        assertEq(c, 11155111);
        assertEq(t, LIVE_REGISTRY);
        assertEq(id, mId);
        assertEq(sb, mSeed);
        (c, t, id, sb) = res.entry(_node(L_HEDERA));
        assertEq(c, 296);
        assertEq(t, hederaFund);
        assertEq(id, HEDERA_AGENT);
        assertEq(sb, 0);
        (c, t, id, sb) = res.entry(_node(abi.encodePacked(uint8(1), "x", _dns(L_KESTREL))));
        assertEq(c, 0);
        assertEq(t, address(0));
        assertEq(id, 0);
        assertEq(sb, 0);
        (c,,,) = res.entry(res.PARENT_NODE());
        assertEq(c, 0);
        // the seed blocks are each vault's Deployed log block, and precede the binds
        assertLt(kSeed, reg.warrant(kId).bindBlock);
        assertLt(mSeed, reg.warrant(mId).bindBlock);
        assertTrue(kSeed != mSeed);
    }

    // ------------------------------------------------------------------ A8

    /// forge-config: default.fuzz.runs = 48
    /// @notice A8: any sender, any calldata on every selector: no storage anywhere changes, and the UR output for
    ///         every key of both names is byte-identical.
    function testFuzz_A8_any_call_changes_nothing(address sender, uint8 which, bytes calldata tail) public {
        bytes4[9] memory sels = [
            bytes4(0x9061b923), // resolve
            0x59d1d43c, // text
            0x3b3b57de, // addr
            0xf1cb7e06, // addr multi
            0x01ffc9a7, // supportsInterface
            WarrantResolver.entry.selector,
            bytes4(keccak256("REGISTRY()")),
            bytes4(keccak256("PARENT_NODE()")),
            bytes4(uint32(uint256(keccak256(tail))))
        ];
        bytes[] memory kb = _all(L_KESTREL, kId);
        bytes[] memory mb = _all(L_MAGPIE, mId);
        bytes memory cd = abi.encodePacked(sels[which % sels.length], tail);
        if (which % 3 == 0) {
            // a well-formed half: a real node and a real key
            cd = abi.encodeWithSelector(sels[which % sels.length], _node(L_KESTREL), "warrant");
        }
        vm.startStateDiffRecording();
        vm.prank(sender);
        (bool ok,) = address(res).call(cd);
        ok;
        Vm.AccountAccess[] memory acc = vm.stopAndReturnStateDiff();
        for (uint256 i; i < acc.length; ++i) {
            for (uint256 j; j < acc[i].storageAccesses.length; ++j) {
                assertFalse(acc[i].storageAccesses[j].isWrite, "no storage write");
            }
        }
        _assertSame(kb, _all(L_KESTREL, kId));
        _assertSame(mb, _all(L_MAGPIE, mId));
    }

    function _assertSame(bytes[] memory a, bytes[] memory b) internal pure {
        assertEq(a.length, b.length);
        for (uint256 i; i < a.length; ++i) {
            assertEq(a[i], b[i]);
        }
    }

    /// @notice A8: we, the curator key and the agent owner each `setText` every `warrant*` key of both names on a
    ///         PermissionedResolver (the writes land there: PC), and the UR output of every key of both names stays
    ///         byte-identical.
    function test_A8_permissioned_resolver_writes_change_nothing() public {
        bytes[] memory kb = _all(L_KESTREL, kId);
        bytes[] memory mb = _all(L_MAGPIE, mId);
        address us = ETH_REGISTRY.findOwner(PARENT);
        address[3] memory writers = [us, reg.warrant(kId).wallet, reg.warrant(kId).owner];
        Grant[] memory g = new Grant[](3);
        for (uint256 i; i < 3; ++i) {
            g[i] = Grant(writers[i], PR_SET_TEXT);
        }
        vm.prank(us);
        IPermissionedResolver pr = IPermissionedResolver(
            VFACTORY.deployProxy(
                PERMISSIONED_RESOLVER_IMPL,
                uint256(keccak256("g2-res-a8-pres")),
                abi.encodeWithSignature("initialize((address,uint256)[],bytes[])", g, new bytes[](0))
            )
        );
        string[] memory k = _keys(kId);
        string[2] memory ls = [L_KESTREL, L_MAGPIE];
        for (uint256 a; a < 2; ++a) {
            for (uint256 w; w < 3; ++w) {
                for (uint256 i; i < 13; ++i) {
                    vm.prank(writers[w]);
                    pr.setText(_dns(ls[a]), k[i], "ACTIVE/NONE;since=1");
                }
            }
            bytes memory r = pr.resolve(_dns(ls[a]), abi.encodeWithSignature("text(bytes32,string)", _node(ls[a]), "warrant"));
            assertEq(abi.decode(r, (string)), "ACTIVE/NONE;since=1", "PC: the write landed on the PermissionedResolver");
        }
        _assertSame(kb, _all(L_KESTREL, kId));
        _assertSame(mb, _all(L_MAGPIE, mId));
    }

    /// @notice A8 PC: a registry `sync` on the fork changes `warrant.bondBurned` (its lag) in the same block, so the
    ///         byte-identical checks above can see a change.
    function test_PC_A8_sync_changes_bondBurned_same_block() public {
        (,uint256 lag) = reg.bondBurnedLowerBound(kId);
        if (lag == 0) {
            _keep(EPOCH / GRID + 1); // one epoch rolls (the keeper's own steps)
            (, lag) = reg.bondBurnedLowerBound(kId);
        }
        assertGt(lag, 0, "an unsynced epoch");
        string memory before = _urText(L_KESTREL, "warrant.bondBurned");
        uint256 b = vm.getBlockNumber();
        reg.sync(kId, 1);
        assertEq(vm.getBlockNumber(), b);
        string memory after_ = _urText(L_KESTREL, "warrant.bondBurned");
        assertTrue(keccak256(bytes(before)) != keccak256(bytes(after_)), "bondBurned changed");
        assertEq(after_, _expected(kId, kSeed)[3]);
    }
}
