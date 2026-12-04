// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Vm} from "forge-std/Vm.sol";
import {ResolverBase} from "./ResolverBase.sol";
import {WarrantRegistry} from "../../../src/WarrantRegistry.sol";
import {WarrantResolver} from "../../../src/WarrantResolver.sol";

/// @notice Drives the resolver and the live registry through any order of: arbitrary calls to the resolver from
///         arbitrary senders (every selector it serves, the common resolver setters and random words), registry
///         `sync` from anyone, and blocks passing. Every step the real contracts refuse is skipped.
contract ResolverLockHandler {
    Vm internal constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    WarrantResolver internal immutable res;
    WarrantRegistry internal immutable reg;
    bytes32 internal immutable nK;
    uint256 internal immutable kId;
    uint256 internal immutable mId;

    uint256 public calls;
    uint256 public syncs;

    constructor(WarrantResolver res_, WarrantRegistry reg_, bytes32 nK_, uint256 kId_, uint256 mId_) {
        res = res_;
        reg = reg_;
        nK = nK_;
        kId = kId_;
        mId = mId_;
    }

    /// @notice Any sender, any selector (served, a resolver setter, or a random word), with well-formed or raw args.
    function poke(address sender, uint8 which, bytes calldata tail) external {
        bytes4[14] memory sels = [
            bytes4(0x9061b923), // resolve(bytes,bytes)
            0x59d1d43c, // text(bytes32,string)
            0x3b3b57de, // addr(bytes32)
            0xf1cb7e06, // addr(bytes32,uint256)
            0x01ffc9a7, // supportsInterface
            WarrantResolver.entry.selector,
            0x10f13a8c, // setText(bytes32,string,string)
            0xd5fa2b00, // setAddr(bytes32,address)
            0x8b95dd71, // setAddr(bytes32,uint256,bytes)
            0x304e6ade, // setContenthash(bytes32,bytes)
            0xac9650d8, // multicall(bytes[])
            0xa22cb465, // setApprovalForAll(address,bool)
            bytes4(keccak256("upgradeToAndCall(address,bytes)")),
            bytes4(uint32(uint256(keccak256(tail))))
        ];
        bytes4 s = sels[which % sels.length];
        bytes memory cd = which % 3 == 0
            ? abi.encodeWithSelector(s, nK, "warrant", "ACTIVE/NONE;since=0")
            : abi.encodePacked(s, tail);
        vm.prank(sender);
        (bool ok,) = address(res).call(cd);
        ok;
        ++calls;
    }

    /// @notice Registry upkeep from anyone: the status of a live agent may move; the served text must follow it.
    function sync(bool which, uint8 n) external {
        try reg.sync(which ? kId : mId, uint256(n) % 8 + 1) {
            ++syncs;
        } catch {}
    }

    /// @notice Blocks pass (the reference may go stale; the served text must still equal `status()`).
    function advance(uint16 blocks) external {
        uint256 b = uint256(blocks) % 600 + 1;
        vm.roll(block.number + b);
        vm.warp(vm.getBlockTimestamp() + b * 12);
    }
}

/// @notice I-LOCK, the resolver side (spec §9.2, §9.4 "No admin can rewrite a name or status"): through any sequence
///         of calls by anyone, the resolver's node table and code never change, and each live name's
///         `text("warrant")` equals the formatted `status()` of the live registry in the same block.
contract ResolverLockInvariant is ResolverBase {
    ResolverLockHandler internal h;
    bytes32[4] internal nodes;
    bytes32[12] internal snap;
    bytes32 internal codeHash;

    function setUp() public override {
        super.setUp();
        nodes = [_node(L_KESTREL), _node(L_MAGPIE), _node(L_HEDERA), _node(L_UNBOUND)];
        for (uint256 i; i < 4; ++i) {
            for (uint256 j; j < 3; ++j) {
                snap[i * 3 + j] = vm.load(address(res), bytes32(uint256(_rowSlot(nodes[i])) + j));
            }
        }
        // the layout is the one read here: kestrel's agentId sits at its row's third slot
        require(uint256(snap[2]) == kId && uint256(snap[5]) == mId, "table layout");
        codeHash = address(res).codehash;

        h = new ResolverLockHandler(res, reg, nodes[0], kId, mId);
        targetContract(address(h));
        bytes4[] memory s = new bytes4[](3);
        s[0] = ResolverLockHandler.poke.selector;
        s[1] = ResolverLockHandler.sync.selector;
        s[2] = ResolverLockHandler.advance.selector;
        targetSelector(FuzzSelector(address(h), s));
    }

    function invariant_I_LOCK() public view {
        (bool ok, string memory why) = _lockHolds();
        assertTrue(ok, why);
    }

    /// @notice PC: a planted write into kestrel's row (the agentId slot) is caught.
    function test_PC_I_LOCK_detects_a_table_write() public {
        assertTrue(_holds(), "holds before");
        vm.store(address(res), bytes32(uint256(_rowSlot(nodes[0])) + 2), bytes32(mId));
        assertFalse(_holds(), "a table write is caught");
    }

    /// @notice PC: the text check is not vacuous: kestrel's served text does not match magpie's status (their
    ///         `since` differ), while it matches kestrel's own.
    function test_PC_I_LOCK_detects_a_text_status_mismatch() public view {
        assertTrue(_textMatches(nodes[0], kId), "kestrel matches its own status");
        assertFalse(_textMatches(nodes[0], mId), "a text that is not the agent's status is caught");
    }

    /// @notice PC: changed code at the resolver's address is caught.
    function test_PC_I_LOCK_detects_a_code_change() public {
        assertTrue(_holds(), "holds before");
        vm.etch(address(res), hex"00");
        assertFalse(_codeSame(), "a code change is caught");
    }

    function _holds() internal view returns (bool ok) {
        (ok,) = _lockHolds();
    }

    function _codeSame() internal view returns (bool) {
        return address(res).codehash == codeHash;
    }

    function _lockHolds() internal view returns (bool, string memory) {
        if (!_codeSame()) return (false, "resolver code changed");
        for (uint256 i; i < 4; ++i) {
            for (uint256 j; j < 3; ++j) {
                if (vm.load(address(res), bytes32(uint256(_rowSlot(nodes[i])) + j)) != snap[i * 3 + j]) {
                    return (false, "table changed");
                }
            }
        }
        if (!_textMatches(nodes[0], kId)) return (false, "kestrel text != status");
        if (!_textMatches(nodes[1], mId)) return (false, "magpie text != status");
        return (true, "");
    }

    function _textMatches(bytes32 node, uint256 id) internal view returns (bool) {
        return keccak256(bytes(res.text(node, "warrant"))) == keccak256(bytes(_expectWarrant(id)));
    }

    /// @dev `_table` is the resolver's only state variable (slot 0); a Row spans 3 slots.
    function _rowSlot(bytes32 node) internal pure returns (bytes32) {
        return keccak256(abi.encode(node, uint256(0)));
    }
}
