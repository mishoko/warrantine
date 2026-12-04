// Warrantine live page (G2 skeleton). Reads two chains through public RPCs; no keys, no writes.
// The read and format functions below never touch the DOM, so check.mjs can run them under Node.
// `viem` resolves through the import map in index.html (browser) or frontend/node_modules (Node), same pinned version.
import { createPublicClient, http, namehash, parseAbi, encodeFunctionData, decodeFunctionResult, toHex } from 'viem';

export const CONFIG = {
  sepoliaRpc: 'https://ethereum-sepolia-rpc.publicnode.com',
  hederaRpc: 'https://testnet.hashio.io/api',
  hederaChainId: 296,
  sepoliaChainId: 11155111,
  deployJson: '../audits/g2/names.json', // relative to this page; every address below comes from it
  universalResolver: '0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe', // ENS's Universal Resolver on Sepolia
};

// The fixed status and reason words (WarrantCore enum order; the same tables as script/ops/names_live.py).
export const STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID'];
export const REASON = ['NONE', 'BREACHES', 'BOND_BURN', 'UNLATCHED_BREACHES', 'UNLATCHED_BOND_BURN', 'VOID_OWNER',
  'VOID_WALLET', 'STALE_REF', 'STALE_LAG', 'IDENTITY_UNKNOWN', 'BOND', 'RETIRED'];

const UR_ABI = parseAbi(['function resolve(bytes name, bytes data) view returns (bytes, address)']);
const TEXT_ABI = parseAbi(['function text(bytes32 node, string key) view returns (string)']);
const REGISTRY_ABI = parseAbi(['function status(uint256 agentId) view returns (uint8, uint8, uint64)']);
const USER_REGISTRY_ABI = parseAbi(['function isEmancipated() view returns (bool)']);

const word = (table, i) => table[i] ?? `UNKNOWN(${i})`;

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

/** The deploy record's Sepolia names; rejects a record that is not for Sepolia. */
export function sepoliaNames(deploy, config = CONFIG) {
  if (deploy.chain !== config.sepoliaChainId) throw new Error(`deploy JSON is for chain ${deploy.chain}`);
  return deploy.names.filter((n) => n.chain === config.sepoliaChainId);
}

/** One name at one block: text("warrant") through the Universal Resolver, and status() from the registry. */
export async function readName(client, entry, block, config = CONFIG) {
  const node = namehash(entry.name);
  const out = { name: entry.name, agentId: entry.agentId, registry: entry.contract, node, block,
    nodeMatchesDeploy: node.toLowerCase() === String(entry.node).toLowerCase() };
  try {
    const data = encodeFunctionData({ abi: TEXT_ABI, functionName: 'text', args: [node, 'warrant'] });
    const [raw, resolver] = await client.readContract({ address: config.universalResolver, abi: UR_ABI,
      functionName: 'resolve', args: [dnsEncode(entry.name), data], blockNumber: block });
    out.urText = decodeFunctionResult({ abi: TEXT_ABI, functionName: 'text', data: raw });
    out.urResolver = resolver;
  } catch (e) {
    out.urError = shortError(e);
  }
  try {
    const [s, r, since] = await client.readContract({ address: entry.contract, abi: REGISTRY_ABI,
      functionName: 'status', args: [BigInt(entry.agentId)], blockNumber: block });
    out.status = { status: word(STATUS, Number(s)), reason: word(REASON, Number(r)), since };
    out.statusText = formatStatus(s, r, since);
  } catch (e) {
    out.statusError = shortError(e);
  }
  // A match needs both reads to succeed and agree; anything else is shown as a mismatch or an error, never hidden.
  out.match = out.urText !== undefined && out.statusText !== undefined && out.urText === out.statusText;
  return out;
}

/** Every Sepolia read at ONE pinned block: each name, and isEmancipated() on the agent registry. */
export async function readSepolia(client, deploy, config = CONFIG) {
  const chainId = await client.getChainId();
  if (chainId !== config.sepoliaChainId) throw new Error(`Sepolia RPC answered chain ${chainId}`);
  const block = await client.getBlockNumber();
  const names = await Promise.all(sepoliaNames(deploy, config).map((e) => readName(client, e, block, config)));
  let emancipated, emancipatedError;
  try {
    emancipated = await client.readContract({ address: deploy.userRegistry, abi: USER_REGISTRY_ABI,
      functionName: 'isEmancipated', blockNumber: block });
  } catch (e) {
    emancipatedError = shortError(e);
  }
  return { chainId, block, names, userRegistry: deploy.userRegistry, emancipated, emancipatedError };
}

/** Hedera testnet: the chain id and latest block, read live. Nothing else exists there yet to read. */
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
  const state = n.match ? 'ok' : 'mismatch';
  const card = el('article', { class: `card ${state}`, 'aria-labelledby': `h-${n.agentId}` });
  card.append(el('h3', { id: `h-${n.agentId}` }, n.name));
  if (!n.match) {
    card.append(el('p', { class: 'alert', role: 'alert' },
      'Mismatch: the name and the registry do not agree at this block (or a read failed). Both values are shown below.'));
  }
  const dl = el('dl');
  if (n.status) {
    row(dl, 'Status', n.status.status, 'mono');
    row(dl, 'Rule (reason)', n.status.reason, 'mono');
    row(dl, 'Since block', String(n.status.since), 'mono');
  }
  row(dl, 'Name says (text "warrant")', n.urText ?? `read failed: ${n.urError}`, 'mono');
  row(dl, 'Registry says (status())', n.statusText ?? `read failed: ${n.statusError}`, 'mono');
  row(dl, 'Read at block', String(n.block), 'mono');
  row(dl, 'Agent id', String(n.agentId), 'mono');
  if (!n.nodeMatchesDeploy) row(dl, 'Node', 'the computed namehash differs from the deploy record', 'warn');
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
    readSepolia(sepolia, deploy).then((s) => {
      setText('sepolia-state', `Sepolia, read at block ${s.block}. Each card's two values come from that one block.`);
      const box = document.getElementById('cards');
      box.replaceChildren(...s.names.map(renderCard));
      const reg = document.getElementById('emancipated');
      reg.replaceChildren(
        el('p', {}, 'Agent name registry: ', el('code', {}, s.userRegistry)),
        el('p', {}, 'isEmancipated() at block ', String(s.block), ': ',
          el('strong', { class: 'mono' }, s.emancipatedError ? `read failed: ${s.emancipatedError}` : String(s.emancipated))));
      const verdict = s.emancipated === false
        ? 'Not locked yet: until the lock, we can still repoint these names.'
        : s.emancipated === true
          ? 'The registry reports true. This is one part of the lock; the full check (the parent name\'s roles too) is not on this page yet.'
          : 'Unknown: the read failed, so assume we can still repoint these names.';
      reg.append(el('p', { class: s.emancipated === false ? 'pending' : 'warn' }, verdict));
    }).catch((e) => setText('sepolia-state', `Sepolia read failed: ${shortError(e)}`, 'warn'));
  }
  readHedera(hedera).then((h) => {
    setText('hedera-state', `Hedera testnet answered: chain ${h.chainId}${h.expected ? '' : ' (not the expected 296)'}, latest block ${h.block}.`,
      h.expected ? '' : 'warn');
  }).catch((e) => setText('hedera-state', `Hedera read failed: ${shortError(e)}`, 'warn'));
}

if (typeof document !== 'undefined') main();
