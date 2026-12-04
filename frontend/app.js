// Warrantine live page (G2 skeleton). Reads two chains through public RPCs; no keys, no writes.
// The read and format functions below never touch the DOM, so check.mjs can run them under Node.
// viem comes from vendor/viem.js, built by `npm run vendor` from the locked node_modules; the browser (with the
// sha384 in index.html's import-map integrity) and check.mjs load these same bytes.
import { createPublicClient, http, namehash, parseAbi, encodeFunctionData, decodeFunctionResult, toHex, keccak256 }
  from './vendor/viem.js';

export const CONFIG = {
  sepoliaRpc: 'https://ethereum-sepolia-rpc.publicnode.com',
  hederaRpc: 'https://testnet.hashio.io/api',
  hederaChainId: 296,
  sepoliaChainId: 11155111,
  pinLag: 2n, // read at latest - 2, so every node behind a load-balanced public RPC already has that block
  deployJson: '../audits/g2/names.json', // relative to this file; every address below comes from it
  universalResolver: '0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe', // ENS's Universal Resolver on Sepolia
};

// The fixed status and reason words (WarrantCore enum order; the same tables as script/ops/names_live.py).
export const STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID'];
export const REASON = ['NONE', 'BREACHES', 'BOND_BURN', 'UNLATCHED_BREACHES', 'UNLATCHED_BOND_BURN', 'VOID_OWNER',
  'VOID_WALLET', 'STALE_REF', 'STALE_LAG', 'IDENTITY_UNKNOWN', 'BOND', 'RETIRED'];

const UR_ABI = parseAbi(['function resolve(bytes name, bytes data) view returns (bytes, address)']);
const TEXT_ABI = parseAbi(['function text(bytes32 node, string key) view returns (string)']);
const ENTRY_ABI = parseAbi(['function entry(bytes32 node) view returns (uint256, address, uint256, uint64)']);
const REGISTRY_ABI = parseAbi(['function status(uint256 agentId) view returns (uint8, uint8, uint64)']);
const USER_REGISTRY_ABI = parseAbi(['function isEmancipated() view returns (bool)']);

const word = (table, i) => table[i] ?? `UNKNOWN(${i})`;
const same = (a, b) => String(a).toLowerCase() === String(b).toLowerCase();

/** `<STATUS>/<REASON>;since=<block>`, the `warrant` key format (spec §3.4). */
export function formatStatus(status, reason, since) {
  return `${word(STATUS, Number(status))}/${word(REASON, Number(reason))};since=${BigInt(since)}`;
}

/** DNS wire encoding of an ENS name (length-prefixed labels, then 0), as the Universal Resolver takes it. */
export function dnsEncode(name) {
  const enc = new TextEncoder();
  const out = [];
  for (const label of name.split('.')) {
    const b = enc.encode(label);
    if (b.length < 1 || b.length > 63) throw new Error(`label length ${b.length} in ${name}`);
    out.push(b.length, ...b);
  }
  out.push(0);
  return toHex(new Uint8Array(out));
}

export function clients(config = CONFIG) {
  return {
    sepolia: createPublicClient({ transport: http(config.sepoliaRpc) }),
    hedera: createPublicClient({ transport: http(config.hederaRpc) }),
  };
}

/** Problems the deploy record reports about itself (its own verify failed); empty when it says ok. */
export function deployProblems(deploy) {
  const p = [];
  if (deploy.ok !== true) p.push('the deploy record does not say ok');
  if (!Array.isArray(deploy.errors) || deploy.errors.length) {
    p.push(`the deploy record lists errors: ${JSON.stringify(deploy.errors ?? 'missing').slice(0, 200)}`);
  }
  return p;
}

/** The deploy record's Sepolia names; rejects a record that is not for Sepolia. */
export function sepoliaNames(deploy, config = CONFIG) {
  if (deploy.chain !== config.sepoliaChainId) throw new Error(`deploy JSON is for chain ${deploy.chain}`);
  return deploy.names.filter((n) => n.chain === config.sepoliaChainId);
}

/** How many Hedera (296) entries the deploy record lists. */
export function hederaEntries(deploy, config = CONFIG) {
  return (deploy?.names ?? []).filter((n) => n.chain === config.hederaChainId).length;
}

/** The Hedera panel's line, from the deploy record (never typed into the page). */
export function hederaLine(count) {
  return count === 0
    ? 'The deploy record has no Hedera (296) entry, so this page has nothing of ours to read on this chain.'
    : `The deploy record lists ${count} Hedera (296) entr${count === 1 ? 'y' : 'ies'}; this page does not read them yet.`;
}

/** The lock line, from the isEmancipated() read (never typed into the page). */
export function lockLine(emancipated) {
  if (emancipated === false) return 'Not locked yet: isEmancipated() reads false, so until the lock we can still repoint these names.';
  if (emancipated === true) return 'isEmancipated() reads true. That is one part of the lock; the full check (the parent name\'s roles too) is not on this page yet, so treat the names as repointable by us.';
  return 'Unknown: the isEmancipated() read failed, so assume we can still repoint these names.';
}

/**
 * One name at one block. It matches only if ALL hold at that block (spec §4.2):
 *  resolver: the Universal Resolver resolves the name through the deploy record's resolver;
 *  codeHash: keccak256 of that resolver's code equals the deploy record's resolverCodeHash;
 *  entry:    the resolver's entry(node) equals the record's (chain, contract, agentId, seedBlock);
 *  node:     namehash(name) equals the record's node;
 *  text:     the name's text("warrant") equals the formatted status() of the registry.
 */
export async function readName(client, deploy, entry, block, config = CONFIG) {
  const node = namehash(entry.name);
  const out = { name: entry.name, agentId: entry.agentId, registry: entry.contract, node, block,
    expectedResolver: deploy.resolver, checks: {}, failures: [] };
  const check = (key, ok, why) => { out.checks[key] = ok; if (!ok) out.failures.push(why); };
  check('node', same(node, entry.node), 'the computed namehash differs from the deploy record');
  try {
    const data = encodeFunctionData({ abi: TEXT_ABI, functionName: 'text', args: [node, 'warrant'] });
    const [raw, resolver] = await client.readContract({ address: config.universalResolver, abi: UR_ABI,
      functionName: 'resolve', args: [dnsEncode(entry.name), data], blockNumber: block });
    out.urText = decodeFunctionResult({ abi: TEXT_ABI, functionName: 'text', data: raw });
    out.urResolver = resolver;
  } catch (e) {
    out.urError = shortError(e);
  }
  if (out.urResolver === undefined) check('resolver', false, `resolving the name failed: ${out.urError}`);
  else check('resolver', same(out.urResolver, deploy.resolver), 'the name resolves through a different resolver than the deploy record\'s');
  if (out.checks.resolver) {
    try {
      const code = await client.getCode({ address: out.urResolver, blockNumber: block });
      out.codeHash = code ? keccak256(code) : null;
      check('codeHash', same(out.codeHash, deploy.resolverCodeHash), 'the resolver\'s code hash differs from the deploy record');
    } catch (e) {
      check('codeHash', false, `reading the resolver's code failed: ${shortError(e)}`);
    }
    try {
      const [chain, target, agentId, seedBlock] = await client.readContract({ address: out.urResolver, abi: ENTRY_ABI,
        functionName: 'entry', args: [node], blockNumber: block });
      out.entry = { chain, target, agentId, seedBlock };
      check('entry', chain === BigInt(entry.chain) && same(target, entry.contract) && agentId === BigInt(entry.agentId)
        && seedBlock === BigInt(entry.seedBlock), 'the resolver\'s entry for this name differs from the deploy record');
    } catch (e) {
      check('entry', false, `reading the resolver's entry failed: ${shortError(e)}`);
    }
  } else {
    check('codeHash', false, 'not checked: the resolver is not the deploy record\'s');
    check('entry', false, 'not checked: the resolver is not the deploy record\'s');
  }
  try {
    const [s, r, since] = await client.readContract({ address: entry.contract, abi: REGISTRY_ABI,
      functionName: 'status', args: [BigInt(entry.agentId)], blockNumber: block });
    out.status = { status: word(STATUS, Number(s)), reason: word(REASON, Number(r)), since };
    out.statusText = formatStatus(s, r, since);
  } catch (e) {
    out.statusError = shortError(e);
  }
  check('text', out.urText !== undefined && out.statusText !== undefined && out.urText === out.statusText,
    'the name\'s warrant record and the registry\'s status() differ (or a read failed)');
  // Anything short of every check passing is shown as a mismatch with its reasons, never hidden.
  out.match = out.failures.length === 0;
  return out;
}

/** Every Sepolia read at ONE pinned block (latest - pinLag): each name, and isEmancipated() on the agent registry. */
export async function readSepolia(client, deploy, config = CONFIG) {
  const chainId = await client.getChainId();
  if (chainId !== config.sepoliaChainId) throw new Error(`Sepolia RPC answered chain ${chainId}`);
  const latest = await client.getBlockNumber();
  const block = latest - config.pinLag;
  const names = await Promise.all(sepoliaNames(deploy, config).map((e) => readName(client, deploy, e, block, config)));
  let emancipated, emancipatedError;
  try {
    emancipated = await client.readContract({ address: deploy.userRegistry, abi: USER_REGISTRY_ABI,
      functionName: 'isEmancipated', blockNumber: block });
  } catch (e) {
    emancipatedError = shortError(e);
  }
  return { chainId, latest, block, names, userRegistry: deploy.userRegistry, emancipated, emancipatedError };
}

/** Hedera testnet: the chain id and latest block, read live. */
export async function readHedera(client, config = CONFIG) {
  const [chainId, block] = await Promise.all([client.getChainId(), client.getBlockNumber()]);
  return { chainId, block, expected: chainId === config.hederaChainId };
}

function shortError(e) {
  return String(e?.shortMessage ?? e?.message ?? e).split('\n')[0].slice(0, 160);
}

// ---------------------------------------------------------------- page (browser only)

function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  for (const k of kids) n.append(k instanceof Node ? k : String(k));
  return n;
}

function row(dl, label, value, cls) {
  dl.append(el('dt', {}, label), el('dd', cls ? { class: cls } : {}, value));
}

function renderCard(n) {
  const card = el('article', { class: `card ${n.match ? 'ok' : 'mismatch'}`, 'aria-labelledby': `h-${n.agentId}` });
  card.append(el('h3', { id: `h-${n.agentId}` }, n.name));
  if (!n.match) {
    card.append(el('p', { class: 'alert', role: 'alert' }, 'Mismatch at this block. Failing checks:'),
      el('ul', { class: 'alert' }, ...n.failures.map((f) => el('li', {}, f))));
  }
  const dl = el('dl');
  if (n.status) {
    row(dl, 'Status', n.status.status, 'mono');
    row(dl, 'Rule (reason)', n.status.reason, 'mono');
    row(dl, 'Since block', String(n.status.since), 'mono');
  }
  row(dl, 'Name says (text "warrant")', n.urText ?? `read failed: ${n.urError}`, 'mono');
  row(dl, 'Registry says (status())', n.statusText ?? `read failed: ${n.statusError}`, 'mono');
  row(dl, 'Resolved through', n.urResolver ?? 'read failed', n.checks.resolver ? 'mono' : 'mono warn');
  row(dl, 'Read at block', String(n.block), 'mono');
  row(dl, 'Agent id', String(n.agentId), 'mono');
  row(dl, 'Test capital (ours)', 'not yet wired', 'pending');
  row(dl, 'Last decision', 'not yet wired', 'pending');
  card.append(dl);
  return card;
}

function setText(id, text, cls) {
  const n = document.getElementById(id);
  n.textContent = text;
  if (cls) n.className = cls;
}

async function main() {
  const { sepolia, hedera } = clients();
  const url = new URL(CONFIG.deployJson, import.meta.url);
  let deploy;
  try {
    deploy = await (await fetch(url)).json();
  } catch (e) {
    setText('sepolia-state', `Could not load the deploy record (${url.pathname}): ${shortError(e)}`, 'warn');
  }
  if (deploy) {
    const problems = deployProblems(deploy);
    if (problems.length) {
      const b = document.getElementById('deploy-warning');
      b.replaceChildren(el('strong', {}, 'Warning: '), problems.join('; '), '. The cards below may not describe what is deployed.');
      b.hidden = false;
    }
    setText('hedera-entries', hederaLine(hederaEntries(deploy)));
    readSepolia(sepolia, deploy).then((s) => {
      setText('sepolia-state', `Sepolia, read at block ${s.block} (latest ${s.latest} minus ${CONFIG.pinLag}, so every RPC node has it). Every value on the cards and in the lock panel comes from that one block.`);
      document.getElementById('cards').replaceChildren(...s.names.map(renderCard));
      const reg = document.getElementById('emancipated');
      reg.replaceChildren(
        el('p', {}, 'Agent name registry: ', el('code', {}, s.userRegistry)),
        el('p', {}, 'isEmancipated() at block ', String(s.block), ': ',
          el('strong', { class: 'mono' }, s.emancipatedError ? `read failed: ${s.emancipatedError}` : String(s.emancipated))),
        el('p', { class: s.emancipated === false ? 'pending' : 'warn' }, lockLine(s.emancipated)));
      setText('lock-limit', lockLine(s.emancipated));
    }).catch((e) => setText('sepolia-state', `Sepolia read failed: ${shortError(e)}`, 'warn'));
  }
  readHedera(hedera).then((h) => {
    setText('hedera-state', `Hedera testnet answered: chain ${h.chainId}${h.expected ? '' : ' (not the expected 296)'}, latest block ${h.block}.`,
      h.expected ? '' : 'warn');
  }).catch((e) => setText('hedera-state', `Hedera read failed: ${shortError(e)}`, 'warn'));
}

if (typeof document !== 'undefined') main();
