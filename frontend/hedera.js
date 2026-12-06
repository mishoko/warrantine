// Warrantine live page, Hedera panel (spec §6; g4 D8). Reads Hedera testnet (296) through Hashio; no keys, no writes.
// Two modes, both at ONE block:
//  live:        latest - pinLag;
//  during-run:  a block RECORDED in audits/gf/gh.json (a clock check), so the run's state stays visible after END_TIME;
//               every recorded value names its block and its gh.json / runs.json entry, and is checked against the chain.
// The read and format functions never touch the DOM, so check.mjs runs them under Node. Every address comes from
// audits/gf/deploy.json, the agent ids from audits/gf/gh.json (checked against the fund's agentIds()), the run's end from
// the fund's END_TIME() read on chain (checked against the deploy record).
import { parseAbi, encodeFunctionData, toHex, keccak256 } from './vendor/viem.js';
import { STATUS, REASON, CONFIG, clients } from './app.js';

export const HCONFIG = {
  gfDeploy: '../audits/gf/deploy.json',
  gh: '../audits/gf/gh.json',
  runs: '../audits/runs.json',
  quarantines: '../audits/quarantine/sepolia.json',
  fleet: '../agents/fleet.json',
  runsChain: 'hedera-testnet', // the chain field of a Hedera entry in runs.json
};

// HederaWarrant's reason codes from 12 (spec §4.3 GH1 item 1); 0-11 keep WarrantCore's meanings.
export const HREASON = [...REASON, 'DRAWDOWN', 'MISSED_HEARTBEAT', 'UNLATCHED_HEARTBEAT', 'ENDED', 'STALE_PRICE',
  'STALE_CHECK'];

// The custom errors quarantine() can revert with (HederaWarrant, WarrantFund, WarrantCore), matched by selector.
const ERRORS = ['NotBreached', 'NotBound', 'NotAgent', 'GasGuard', 'Locked', 'Void', 'IdentityRead', 'NotLate',
  'IsLatched', 'Ended'];
export const ERROR_BY_SELECTOR = Object.fromEntries(ERRORS.map((n) => [keccak256(toHex(`${n}()`)).slice(0, 10), n]));

const FUND_ABI = parseAbi([
  'function WARRANT() view returns (address)',
  'function END_TIME() view returns (uint256)',
  'function agentIds() view returns (uint256[3])',
  'function book(uint256 agentId) view returns ((address trader, uint64 lastHeartbeat, uint64 lastTrade, uint64 qBlock, uint8 qReason, uint64 voidAt, bool voidShares, uint8 voidReason, uint64 voidUpdatedAt, int256 voidAnswer, uint128 tusd, uint128 hbar, uint128 shares))',
  'function mark(uint256 agentId) view returns ((uint128 peak, uint128 nps, uint128 allocated, bool pending, uint128 pTusd, uint128 pHbar, uint128 pShares))',
  'event Checked(uint256 indexed agentId, bool fresh, uint256 navPerShare, uint256 peak, uint8 status)',
]);
const WARRANT_ABI = parseAbi([
  'function status(uint256 agentId) view returns (uint8, uint8, uint64)',
  'function quarantine(uint256 agentId)',
]);
const CLOCK_ABI = parseAbi([
  'function nextCheck() view returns (uint256)',
  'function currentSeq() view returns (uint256)',
  'event Scheduled(uint256 indexed seq, uint256 expiry, address schedule)',
  'event ScheduleFailed(uint256 indexed seq, uint256 rc, address schedule)',
  'event CheckpointFailed(uint256 indexed seq)',
]);
const CHECKED = FUND_ABI.find((x) => x.type === 'event' && x.name === 'Checked');
const CLOCK_EVENTS = CLOCK_ABI.filter((x) => x.type === 'event');

const word = (table, i) => table[i] ?? `UNKNOWN(${i})`;
const same = (a, b) => String(a).toLowerCase() === String(b).toLowerCase();

/** JSON.parse that keeps integers of 16+ digits exact (as strings), e.g. gh.json's navPerShare. */
export function parseJsonBig(text) {
  return JSON.parse(text.replace(/([:[,]\s*)(-?\d{16,})(?=\s*[,\]}])/g, '$1"$2"'));
}

export function utc(ts) {
  return new Date(Number(ts) * 1000).toISOString().replace('.000Z', 'Z');
}

/** `1h 02m 03s` from seconds (absolute value). */
export function fmtDuration(sec) {
  let s = Math.abs(Math.trunc(Number(sec)));
  const h = Math.floor(s / 3600); s -= h * 3600;
  const m = Math.floor(s / 60); s -= m * 60;
  return `${h}h ${String(m).padStart(2, '0')}m ${String(s).padStart(2, '0')}s`;
}

/** A fixed-point amount as a decimal string (`dp` decimals, `show` of them shown). */
export function fixed(v, dp, show = 4) {
  const b = BigInt(v), neg = b < 0n, a = neg ? -b : b, base = 10n ** BigInt(dp);
  const frac = (a % base).toString().padStart(dp, '0').slice(0, show);
  return `${neg ? '-' : ''}${a / base}${show ? '.' + frac : ''}`;
}

/** The run line: whether the fund's END_TIME has passed at the read block. No "running" wording either way. */
export function runLine(endTime, blockTs, block) {
  const end = utc(endTime);
  if (BigInt(blockTs) >= BigInt(endTime)) {
    return `The run ended at ${end}: the fund's END_TIME, read at block ${block} (block time ${utc(blockTs)}). Since then, ` +
      'an agent that is neither quarantined nor void reads LAPSED (reason ENDED), and no new breach can be latched; ' +
      'a QUARANTINED or VOID licence stays as it is.';
  }
  return `The run ends at ${end}: the fund's END_TIME, read at block ${block} (block time ${utc(blockTs)}). Until then, ` +
    'each check can change a status below.';
}

/**
 * The next-check line, from FundClock.nextCheck() and a reference time (now, or the pinned block's time). `blockTs` is
 * the read block's time: a nextCheck before it was past due at that block; one between it and now fell due after the
 * read, so the countdown stops at 0 and asks for a re-read rather than calling the check missed.
 */
export function nextCheckLine(nextCheck, refTs, block, pinned, blockTs = refTs) {
  const d = Number(nextCheck) - Number(refTs);
  const when = utc(nextCheck);
  const lead = pinned ? `At block ${block}, the next self-check was` : 'Next self-check';
  if (BigInt(nextCheck) === 0n) return `${lead}: none scheduled (FundClock.nextCheck() is 0 at block ${block}), while its HBAR lasts.`;
  if (!pinned && d <= 0 && Number(nextCheck) >= Number(blockTs)) {
    return `${lead} was due at ${when} (FundClock.nextCheck(), read at block ${block}), after this read: re-read to update.`;
  }
  return d >= 0
    ? `${lead} in ${fmtDuration(d)} (FundClock.nextCheck() ${when}, read at block ${block}), while its HBAR lasts.`
    : `${lead} due at ${when}, ${fmtDuration(d)} past due (FundClock.nextCheck(), read at block ${block}), while its HBAR lasts.`;
}

/** The deploy record's Hedera addresses, with each recorded runtime size (deploy.sizes.runtimes, keyed by NAME). */
export function hederaContracts(gf) {
  return Object.entries(gf.addresses).map(([name, address]) => ({
    name, address, recordedSize: gf.sizes?.runtimes?.[name.toUpperCase()],
  }));
}

/** The first block of the deploy record (its earliest recorded transaction): where the event scans start. */
export function firstBlock(gf) {
  return BigInt(Math.min(...Object.values(gf.txs).map((t) => Number(t.block))));
}

/** The agent names from agents/fleet.json, by id (labels only; the ids come from gh.json and the chain). */
export function namesById(fleet) {
  return Object.fromEntries((fleet?.hedera?.curators ?? []).map((c) => [String(c.agentId), c.name]));
}

/** "Try to quarantine": an eth_call of HederaWarrant.quarantine(agentId) at `block`. A refusal is decoded by selector. */
export async function tryQuarantine(client, warrant, agentId, block) {
  const data = encodeFunctionData({ abi: WARRANT_ABI, functionName: 'quarantine', args: [BigInt(agentId)] });
  try {
    await client.request({ method: 'eth_call', params: [{ to: warrant, data }, toHex(block)] });
    return { agentId, block, reverted: false };
  } catch (e) {
    let x = e, rev;
    while (x && rev === undefined) { if (typeof x.data === 'string' && x.data.startsWith('0x')) rev = x.data; x = x.cause; }
    if (rev === undefined) return { agentId, block, reverted: null, error: shortError(e) };
    // a refusal only when the revert data is one of quarantine()'s known custom errors; anything else is unexplained
    const name = ERROR_BY_SELECTOR[rev.slice(0, 10)];
    if (!name) return { agentId, block, reverted: null, data: rev, error: `an unexplained revert (data ${rev.slice(0, 10) || 'empty'}): ${shortError(e)}` };
    return { agentId, block, reverted: true, data: rev, error: name };
  }
}

/** The deploy record's "GF clock first tick": the outside tick(0) our ops key sent to start the clock. */
export function startTickTx(gf) {
  return gf.txs?.['GF clock first tick']?.tx;
}

/**
 * Each transaction with the fund's Checked events, classified by its sender (getTransaction `from`):
 *  scheduled: sent by the Hedera Schedule Service's payer (the `from` of the first recorded scheduled run in
 *             audits/gf/gh.json) to the clock; among them, `scheduleFailed` logged ScheduleFailed and `stale` logged
 *             neither Scheduled nor ScheduleFailed (a tick whose seq is not currentSeq: it checks, never reschedules);
 *  startTick: the deploy record's "GF clock first tick" (our ops key's outside tick, never counted as scheduled);
 *  other:     any other sender or target (a direct checkpoint, open to anyone).
 */
export async function classifyChecks(client, gf, gh, checked, clockLogs, fail = () => {}) {
  const byHash = new Map();
  for (const l of checked) {
    if (!byHash.has(l.transactionHash)) {
      byHash.set(l.transactionHash, { hash: l.transactionHash, block: l.blockNumber,
        ts: l.blockTimestamp === undefined || l.blockTimestamp === null ? undefined : BigInt(l.blockTimestamp) });
    }
  }
  const txs = [...byHash.values()];
  const rec = (gh.scheduledRuns ?? [])[0];
  const start = startTickTx(gf);
  let hssPayer, opsKey;
  if (rec) hssPayer = (await client.getTransaction({ hash: rec.hash })).from;
  else fail('audits/gf/gh.json records no scheduled run, so the schedule payer is unknown');
  if (start) opsKey = (await client.getTransaction({ hash: start })).from;
  else fail('the deploy record has no "GF clock first tick"');
  const evIn = (name) => new Set(clockLogs.filter((l) => l.eventName === name).map((l) => l.transactionHash));
  const sch = evIn('Scheduled'), sf = evIn('ScheduleFailed');
  const out = { hssPayer, opsKey, startTick: null, scheduled: [], scheduleFailed: [], stale: [], other: [], checkpoints: txs.length };
  for (const t of txs) {
    const x = await client.getTransaction({ hash: t.hash });
    Object.assign(t, { from: x.from, to: x.to });
    if (same(t.hash, start)) {
      out.startTick = t;
      if (!same(x.from, opsKey) || same(x.from, hssPayer) || !same(x.to, gf.addresses.clock)) {
        fail(`the deploy record's first tick ${t.hash} is sent by ${x.from} to ${x.to}, not by the ops key to the clock`);
      }
    } else if (hssPayer && same(x.from, hssPayer) && same(x.to, gf.addresses.clock)) {
      out.scheduled.push(t);
      if (sf.has(t.hash)) out.scheduleFailed.push(t);
      else if (!sch.has(t.hash)) out.stale.push(t);
    } else out.other.push(t);
  }
  return out;
}

/**
 * Clock checks (sent by the schedule payer) after the pinned record and before END_TIME that audits/gf/gh.json does not
 * record: while END_TIME has not passed this is a note (the record is written after the run); after it, a failure.
 */
export async function unrecordedChecks(client, f, gh, pin) { // check.mjs's standing check (review r1 m-3)
  const recorded = new Set((gh.scheduledRuns ?? []).map((r) => String(r.hash).toLowerCase()));
  const missing = [];
  for (const t of f.events.scheduled) {
    if (t.block <= pin.block || recorded.has(t.hash.toLowerCase())) continue;
    const ts = t.ts ?? (await client.getBlock({ blockNumber: t.block })).timestamp;
    if (ts < f.endTime) missing.push({ ...t, ts });
  }
  return { missing, ended: f.ended, severity: missing.length === 0 ? 'ok' : f.ended ? 'fail' : 'note' };
}

/** The checks line: scheduled by HSS, the start tick, ScheduleFailed and stale ticks, other checkpoints. */
export function checksLine(e, block) {
  const st = e.startTick ? `, plus 1 start tick sent by our ops key (the deploy record's "GF clock first tick", tx ${short(e.startTick.hash)})` : '';
  return `Checks scheduled by the Hedera Schedule Service: ${e.scheduled.length}${st}; transactions with the fund's Checked events, blocks ${e.from} to ${block}, classified by sender. ` +
    `Other checkpoints (anyone may call checkpoint): ${e.other.length}. Checkpoints in all: ${e.checkpoints}.`;
}

/** The line for scheduled ticks that did not reschedule, and the clock's failed checkpoints. */
export function clockIssuesLine(e) {
  return `Scheduled ticks whose reschedule failed (ScheduleFailed): ${e.scheduleFailed.length}. Stale scheduled ticks (an old seq: ` +
    `it checks once, never reschedules): ${e.stale.length}. Failed checkpoints logged by the clock: ${e.failedCheckpoints}.`;
}

/**
 * Every Hedera read at ONE block. `failures` lists each disagreement with the deploy record (never hidden):
 *  chain:    the RPC answers chain 296;
 *  warrant:  the fund's WARRANT() is the deploy record's warrant;
 *  endTime:  the fund's END_TIME() is the deploy record's inputs.END_TIME;
 *  agentIds: the fund's agentIds() are gh.json's agentIds;
 *  code:     each contract's keccak256(code) at this block equals its hash at the deploy record's block, and its length
 *            is the record's runtime size (the record keeps sizes, not hashes).
 */
export async function readFund(client, gf, gh, block, config = CONFIG) {
  const A = gf.addresses;
  const out = { block, fund: A.fund, warrant: A.warrant, clock: A.clock, failures: [], agents: [], codes: [] };
  const fail = (why) => out.failures.push(why);
  const at = { blockNumber: block };
  out.chainId = await client.getChainId();
  if (out.chainId !== config.hederaChainId) fail(`the RPC answered chain ${out.chainId}, not ${config.hederaChainId}`);
  const blk = await client.getBlock({ blockNumber: block });
  out.blockTs = blk.timestamp;
  const read = (address, abi, functionName, args = []) => client.readContract({ address, abi, functionName, args, ...at });
  const [warrant, endTime, ids, nextCheck, seq, clockWei] = await Promise.all([
    read(A.fund, FUND_ABI, 'WARRANT'), read(A.fund, FUND_ABI, 'END_TIME'), read(A.fund, FUND_ABI, 'agentIds'),
    read(A.clock, CLOCK_ABI, 'nextCheck'), read(A.clock, CLOCK_ABI, 'currentSeq'),
    client.getBalance({ address: A.clock, ...at })]);
  Object.assign(out, { warrantRead: warrant, endTime, nextCheck, seq, clockWei });
  if (!same(warrant, A.warrant)) fail(`the fund's WARRANT() is ${warrant}, the deploy record says ${A.warrant}`);
  if (endTime !== BigInt(gf.inputs.END_TIME)) fail(`the fund's END_TIME() is ${endTime}, the deploy record says ${gf.inputs.END_TIME}`);
  const recIds = gh.agentIds.map(BigInt);
  if (ids.length !== recIds.length || ids.some((v, i) => v !== recIds[i])) {
    fail(`the fund's agentIds() are ${ids.join(', ')}, audits/gf/gh.json says ${recIds.join(', ')}`);
  }
  out.ended = out.blockTs >= endTime;

  // events, from the deploy record's first block to this block
  const from = firstBlock(gf);
  const [checked, clockLogs] = await Promise.all([
    client.getLogs({ address: A.fund, event: CHECKED, fromBlock: from, toBlock: block }),
    client.getLogs({ address: A.clock, events: CLOCK_EVENTS, fromBlock: from, toBlock: block })]);
  out.events = { from, ...await classifyChecks(client, gf, gh, checked, clockLogs, fail),
    failedCheckpoints: clockLogs.filter((l) => l.eventName === 'CheckpointFailed').length };

  for (const id of recIds) {
    const a = { agentId: id };
    try {
      const [s, r, since] = await read(A.warrant, WARRANT_ABI, 'status', [id]);
      a.status = { status: word(STATUS, Number(s)), reason: word(HREASON, Number(r)), since };
    } catch (e) { a.statusError = shortError(e); fail(`status(${id}) failed: ${a.statusError}`); }
    try { a.book = await read(A.fund, FUND_ABI, 'book', [id]); } catch (e) { a.bookError = shortError(e); fail(`book(${id}) failed: ${a.bookError}`); }
    try { a.mark = await read(A.fund, FUND_ABI, 'mark', [id]); } catch (e) { a.markError = shortError(e); fail(`mark(${id}) failed: ${a.markError}`); }
    const mine = checked.filter((l) => l.args.agentId === id);
    a.checks = mine.length;
    const last = mine.at(-1);
    if (last) a.lastCheck = { block: last.blockNumber, tx: last.transactionHash, ...last.args };
    a.quarantine = await tryQuarantine(client, A.warrant, id, block);
    if (a.quarantine.reverted === null) fail(`try to quarantine ${id} at block ${block}: ${a.quarantine.error}`);
    out.agents.push(a);
  }

  for (const c of hederaContracts(gf)) {
    const row = { ...c };
    try {
      const [now, then] = await Promise.all([client.getCode({ address: c.address, ...at }),
        client.getCode({ address: c.address, blockNumber: BigInt(gf.block) })]);
      row.size = now ? (now.length - 2) / 2 : 0;
      row.hash = now ? keccak256(now) : null;
      row.recordHash = then ? keccak256(then) : null;
      row.ok = row.hash !== null && row.hash === row.recordHash && row.size === row.recordedSize;
      if (!row.ok) {
        fail(`${c.name} ${c.address}: code at block ${block} (${row.size} B, ${row.hash}) differs from the code at the ` +
          `deploy record's block ${gf.block} (${row.recordHash}) or from the recorded size ${row.recordedSize} B`);
      }
    } catch (e) {
      row.ok = false; row.error = shortError(e); fail(`reading ${c.name}'s code failed: ${row.error}`);
    }
    out.codes.push(row);
  }
  out.match = out.failures.length === 0;
  return out;
}

/** The live block: latest - pinLag. */
export async function liveBlock(client, config = CONFIG) {
  return (await client.getBlockNumber()) - config.pinLag;
}

/**
 * The "during the run" record: gh.json scheduledRuns[idx] (default: the last one before END_TIME), its block, its
 * recorded Checked values, and per agent the last runs.json Hedera entry at or before that block (with its index).
 */
export function pinnedRecord(gh, runs, endTime, idx) {
  const list = gh.scheduledRuns ?? [];
  if (idx === undefined || idx === null) {
    idx = -1;
    list.forEach((r, i) => { if (endTime === undefined || Number(String(r.consensus_timestamp).split('.')[0]) < Number(endTime)) idx = i; });
  }
  const run = list[idx];
  if (!run) throw new Error(`audits/gf/gh.json has no scheduledRuns[${idx}]`);
  const block = BigInt(run.block);
  const lastEntry = {};
  (runs ?? []).forEach((e, i) => {
    if (e.chain !== HCONFIG.runsChain || e.agentId === undefined || e.block === undefined || !e.tx) return;
    if (BigInt(e.block) <= block) lastEntry[String(e.agentId)] = { index: i, ...e };
  });
  return { index: idx, run, block, tx: run.hash, utc: run.utc, checked: run.checked ?? [], lastEntry,
    problems: gh.problems ?? [] };
}

/**
 * The recorded values checked against the chain at their block: the fund's Checked logs in the recorded tx equal
 * gh.json's (agentId, fresh, navPerShare, peak, status); each runs.json entry's receipt has its recorded block and status.
 */
export async function verifyPinned(client, gf, pin) {
  const failures = [];
  const logs = await client.getLogs({ address: gf.addresses.fund, event: CHECKED, fromBlock: pin.block, toBlock: pin.block });
  const inTx = logs.filter((l) => same(l.transactionHash, pin.tx));
  if (inTx.length !== pin.checked.length) {
    failures.push(`gh.json scheduledRuns[${pin.index}] records ${pin.checked.length} Checked events in ${pin.tx}; the chain has ${inTx.length} at block ${pin.block}`);
  }
  for (const r of pin.checked) {
    const l = inTx.find((x) => x.args.agentId === BigInt(r.agentId));
    const ok = l && l.args.fresh === r.fresh && l.args.navPerShare === BigInt(r.navPerShare)
      && l.args.peak === BigInt(r.peak) && Number(l.args.status) === Number(r.status);
    if (!ok) failures.push(`gh.json scheduledRuns[${pin.index}] Checked for agent ${r.agentId} differs from the chain's log at block ${pin.block}`);
  }
  const entries = {};
  for (const [id, e] of Object.entries(pin.lastEntry)) {
    try {
      const rc = await client.getTransactionReceipt({ hash: e.tx });
      const ok = rc.blockNumber === BigInt(e.block) && (rc.status === 'success') === (e.status === 'ok');
      entries[id] = { ok, receiptBlock: rc.blockNumber, receiptStatus: rc.status };
      if (!ok) failures.push(`runs.json #${e.index} (${e.purpose}): the receipt says block ${rc.blockNumber}, ${rc.status}; the record says block ${e.block}, ${e.status}`);
    } catch (err) {
      entries[id] = { ok: false, error: shortError(err) };
      failures.push(`runs.json #${e.index}: reading its receipt failed: ${shortError(err)}`);
    }
  }
  for (const p of pin.problems) failures.push(`audits/gf/gh.json lists a problem: ${JSON.stringify(p).slice(0, 160)}`);
  return { failures, entries, match: failures.length === 0 };
}

/** The recorded Sepolia quarantines (audits/quarantine/sepolia.json), each with its block, tx and reason. */
export function sepoliaQuarantines(q) {
  return (q?.agents ?? []).map((a, i) => {
    const ev = (a.events ?? []).find((e) => e.event === 'Quarantined');
    return { index: i, agent: a.agent, agentId: a.agentId, tx: a.tx, block: a.block, utc: a.recordedUtc,
      reason: ev ? word(REASON, Number(ev.reason)) : 'not in the record' };
  });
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
const short = (h) => `${String(h).slice(0, 10)}…`;

function quarantineText(q) {
  if (q.reverted === true) return `refused at block ${q.block}: ${q.error}()`;
  if (q.reverted === false) return `would succeed at block ${q.block}: this agent can be quarantined`;
  return `call failed at block ${q.block}: ${q.error}`;
}

function renderAgent(a, f, names, pin, verified) {
  const label = names[String(a.agentId)];
  const ok = !a.statusError && !a.bookError && !a.markError && a.quarantine.reverted !== null;
  const card = el('article', { class: `card ${ok ? 'ok' : 'mismatch'}`, 'aria-labelledby': `hh-${a.agentId}` });
  card.append(el('h3', { id: `hh-${a.agentId}` }, label ? `${label} (agent ${a.agentId})` : `agent ${a.agentId}`));
  const dl = el('dl');
  if (a.status) {
    row(dl, 'Status', a.status.status, 'mono');
    row(dl, 'Rule (reason)', a.status.reason, 'mono');
    row(dl, 'Since block', String(a.status.since), 'mono');
  } else row(dl, 'Status', `read failed: ${a.statusError}`, 'mono warn');
  if (a.book) {
    row(dl, 'Test capital (ours)', `${fixed(a.book.tusd, 6, 2)} tUSD + ${fixed(a.book.hbar, 8, 4)} HBAR in the book`, 'mono');
    if (a.mark && a.mark.nps > 0n) {
      row(dl, 'Valued at its last check', `${fixed(a.book.shares * a.mark.nps / 10n ** 30n, 6, 2)} USD (shares × navPerShare ${fixed(a.mark.nps, 18, 4)}; peak ${fixed(a.mark.peak, 18, 4)})`, 'mono');
    }
  } else row(dl, 'Test capital (ours)', `read failed: ${a.bookError}`, 'mono warn');
  if (a.markError) row(dl, 'Valued at its last check', `read failed: ${a.markError}`, 'mono warn');
  row(dl, 'Checks of this book', String(a.checks), 'mono');
  if (a.lastCheck) {
    row(dl, 'Last check', `block ${a.lastCheck.block}, navPerShare ${fixed(a.lastCheck.navPerShare, 18, 4)}, ${a.lastCheck.fresh ? 'fresh price' : 'stale price'}, ${word(STATUS, Number(a.lastCheck.status))}`, 'mono');
  }
  row(dl, 'Try to quarantine', quarantineText(a.quarantine), a.quarantine.reverted === true ? 'mono' : 'mono warn');
  if (pin) {
    const r = pin.checked.find((c) => BigInt(c.agentId) === a.agentId);
    if (r) {
      row(dl, `Recorded (gh.json scheduledRuns[${pin.index}], block ${pin.block})`,
        `Checked: ${word(STATUS, Number(r.status))}, navPerShare ${fixed(r.navPerShare, 18, 4)}, peak ${fixed(r.peak, 18, 4)}`, 'mono');
    }
    const e = pin.lastEntry[String(a.agentId)];
    if (e) {
      const v = verified?.entries?.[String(a.agentId)];
      row(dl, `Last action (runs.json #${e.index}, block ${e.block})`,
        `${e.purpose}, ${e.status}, tx ${short(e.tx)}${v ? (v.ok ? '; the receipt agrees' : '; the receipt DIFFERS') : ''}`,
        v && !v.ok ? 'mono warn' : 'mono');
    }
  }
  row(dl, 'Read at block', String(f.block), 'mono');
  card.append(dl);
  return card;
}

let timer;

/** Renders the panel into #hedera-panel. */
export function renderHedera(root, f, ctx) {
  const { gf, names, pin, verified, quarantines, reread } = ctx;
  clearInterval(timer); clearTimeout(timer);
  const kids = [];
  const failures = [...f.failures, ...(verified?.failures ?? [])];
  if (failures.length) {
    kids.push(el('p', { class: 'alert', role: 'alert' }, 'Mismatch with the deploy record. Failing checks:'),
      el('ul', { class: 'alert' }, ...failures.map((x) => el('li', {}, x))));
  }
  if (pin) {
    kids.push(el('p', {}, `During the run: every value below is read at block ${pin.block} (${pin.utc}), the clock's check recorded in `,
      el('code', {}, `audits/gf/gh.json scheduledRuns[${pin.index}]`), ` (tx ${short(pin.tx)}). The recorded values are checked against the chain at their block.`));
  } else {
    kids.push(el('p', {}, `Live: every value below is read at block ${f.block} (latest minus ${CONFIG.pinLag}).`));
  }
  kids.push(el('p', {}, runLine(f.endTime, f.blockTs, f.block)));
  const nc = el('p', { 'aria-live': 'off' });
  // live: the countdown stops at 0 (the read predates the check), then re-reads the chain once
  const tick = () => {
    const now = pin ? f.blockTs : Math.floor(Date.now() / 1000);
    nc.textContent = nextCheckLine(f.nextCheck, now, f.block, !!pin, f.blockTs);
    if (!pin && f.nextCheck > 0n && Number(f.nextCheck) <= now) {
      clearInterval(timer);
      if (reread && Number(f.nextCheck) >= Number(f.blockTs)) timer = setTimeout(reread, 30000);
    }
  };
  if (!pin) timer = setInterval(tick, 1000);
  tick();
  kids.push(nc);
  kids.push(el('p', {}, checksLine(f.events, f.block)));
  kids.push(el('p', {}, `${clockIssuesLine(f.events)} Clock balance at block ${f.block}: ${fixed(f.clockWei, 18, 2)} HBAR, spent while its HBAR lasts.`));
  kids.push(el('div', { class: 'cards' }, ...f.agents.map((a) => renderAgent(a, f, names, pin, verified))));
  // the positive control for "try to quarantine", in both modes (spec §6)
  const qs = sepoliaQuarantines(quarantines);
  kids.push(el('h3', {}, 'Recorded quarantines on Ethereum Sepolia'));
  if (qs.length) {
    kids.push(el('p', {}, 'Next to the refusals above: quarantines that went through, from ', el('code', {}, 'audits/quarantine/sepolia.json'), '.'),
      el('ul', {}, ...qs.map((q) => el('li', {}, `agents[${q.index}] ${q.agent} (agent ${q.agentId}): quarantined at Sepolia block ${q.block} (${q.utc}), reason ${q.reason}, tx `, el('code', {}, q.tx)))));
  } else kids.push(el('p', { class: 'warn' }, 'Could not load audits/quarantine/sepolia.json, so the quarantines that went through are not shown.'));
  const tbl = el('ul', {}, ...f.codes.map((c) => el('li', { class: c.ok ? '' : 'alert' },
    `${c.name} `, el('code', {}, c.address), `: keccak256(code) `, el('code', {}, String(c.hash)),
    `, ${c.size} B at block ${f.block}; ${c.ok ? 'the same code as at the deploy record\'s block ' + gf.block + ', and the recorded size' : 'DIFFERS from the deploy record'}`)));
  kids.push(el('h3', {}, 'Contract code'), el('p', {}, `Read with getCode at block ${f.block} and at the deploy record's block ${gf.block} (commit `,
    el('code', {}, String(gf.commit).slice(0, 7)), '); the record keeps each runtime size, compared too.'), tbl);
  root.replaceChildren(...kids);
}

async function getJson(path) {
  const url = new URL(path, import.meta.url);
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url.pathname}: HTTP ${r.status}`);
  return parseJsonBig(await r.text());
}

/** Loads the records, reads the chain in the chosen mode, renders; the mode buttons re-run it. */
export async function startHedera(client) {
  const root = document.getElementById('hedera-panel');
  const state = document.getElementById('hedera-mode-state');
  const params = new URLSearchParams(location.search);
  let gf, gh, fleet;
  try {
    [gf, gh] = await Promise.all([getJson(HCONFIG.gfDeploy), getJson(HCONFIG.gh)]);
  } catch (e) {
    root.replaceChildren(el('p', { class: 'warn' }, `Could not load the Hedera deploy record: ${shortError(e)}`));
    return;
  }
  fleet = await getJson(HCONFIG.fleet).catch(() => null);
  const quarantines = await getJson(HCONFIG.quarantines).catch(() => null);
  const names = namesById(fleet);
  const run = async (mode) => {
    for (const b of document.querySelectorAll('[data-hmode]')) b.setAttribute('aria-pressed', String(b.dataset.hmode === mode));
    state.textContent = mode === 'run' ? 'Reading the recorded block…' : 'Reading the latest block…';
    state.className = '';
    try {
      let pin, verified, block;
      if (mode === 'run') {
        const runs = await getJson(HCONFIG.runs);
        const i = params.has('pin') ? Number(params.get('pin')) : undefined;
        pin = pinnedRecord(gh, runs, gf.inputs.END_TIME, i);
        block = pin.block;
        verified = await verifyPinned(client, gf, pin);
      } else block = await liveBlock(client);
      const f = await readFund(client, gf, gh, block);
      renderHedera(root, f, { gf, names, pin, verified, quarantines, reread: () => run('live') });
      state.textContent = '';
    } catch (e) {
      state.textContent = `Hedera read failed: ${shortError(e)}`;
      state.className = 'warn';
    }
  };
  for (const b of document.querySelectorAll('[data-hmode]')) b.addEventListener('click', () => run(b.dataset.hmode));
  run(params.get('mode') === 'run' ? 'run' : 'live');
}

if (typeof document !== 'undefined') startHedera(clients().hedera);
