// Headless check of the page's read logic. Run: node frontend/check.mjs   (exit 1 on any failure)
//  1. the deploy record says ok with no errors;
//  2. for every Sepolia name in audits/g2/names.json, at ONE pinned block (latest - 2): the name resolves through the
//     recorded resolver, whose code hash and entry(node) are the recorded ones, and its text("warrant") equals the
//     formatted status() of the registry;
//  3. stub cases: a foreign resolver address, a different code hash and a different entry each give match === false
//     (positive control: the real reads give true at the same block);
//  4. the vendored viem's sha384 is the integrity in index.html, and app.js imports that file;
//  5. index.html types no state (the lock and Hedera lines are rendered from reads);
//  6. Hedera (hedera.js; g4 D8): at latest - 2 and at the block recorded in audits/gf/gh.json, the fund's WARRANT(),
//     END_TIME() and agentIds() equal the records, every contract's code hash equals its hash at the deploy record's
//     block and its length the recorded size, the recorded Checked values and runs.json receipts equal the chain's, and
//     "try to quarantine" on each agent is refused (NotBreached) at the recorded block; stub cases (a foreign warrant,
//     another END_TIME, other agent ids, another runtime size, other code, another recorded navPerShare, another
//     runs.json block) each give a failure (positive control: the real reads give none); a block past END_TIME gives
//     the ended line, with no "running" wording;
//     review r1: the checks are classified by sender (the schedule payer vs the ops key's start tick, which stays out
//     of the count; a stale tick still counts), an unexplained revert and a failed book()/mark() each give a failure,
//     the live render shows the recorded quarantines, the countdown stops at 0 with "re-read", and clock checks
//     between the pin and END_TIME missing from gh.json are a WARN line until END_TIME, a FAIL after it;
//  7. claims-lint over the page's strings (index.html text, and the string literals of app.js and hedera.js).
import { readFile, writeFile, mkdtemp } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { execFileSync } from 'node:child_process';
import { CONFIG, clients, readSepolia, readHedera, readName, deployProblems, hederaEntries } from './app.js';
import { HCONFIG, parseJsonBig, readFund, liveBlock, pinnedRecord, verifyPinned, tryQuarantine, runLine, nextCheckLine,
  sepoliaQuarantines, renderHedera, startTickTx, unrecordedChecks, checksLine, clockIssuesLine } from './hedera.js';

const here = (p) => new URL(p, import.meta.url);
let fail = 0;
const expect = (ok, msg) => { if (!ok) fail++; console.log(`${ok ? 'OK  ' : 'FAIL'} ${msg}`); };

const deploy = JSON.parse(await readFile(here(CONFIG.deployJson), 'utf8'));
const problems = deployProblems(deploy);
expect(problems.length === 0, `deploy record ok=${deploy.ok}, errors=${JSON.stringify(deploy.errors)}`);

const { sepolia, hedera } = clients();
const s = await readSepolia(sepolia, deploy);
console.log(`Sepolia chain ${s.chainId}, pinned block ${s.block} (latest ${s.latest} - ${CONFIG.pinLag})`);
expect(s.names.length > 0, `${s.names.length} Sepolia names in the deploy record`);
for (const n of s.names) {
  expect(n.match, `${n.name}: resolver ${n.urResolver} (recorded ${n.checks.resolver ? 'yes' : 'NO'}), code hash ` +
    `${n.checks.codeHash ? 'recorded' : 'DIFFERS'}, entry ${n.checks.entry ? 'recorded' : 'DIFFERS'}; ` +
    `UR text = ${JSON.stringify(n.urText ?? n.urError)}; status() = ${JSON.stringify(n.statusText ?? n.statusError)}` +
    (n.failures.length ? ` [${n.failures.join('; ')}]` : ''));
}
expect(typeof s.emancipated === 'boolean', `isEmancipated() on ${s.userRegistry} at ${s.block}: ${s.emancipatedError ?? s.emancipated}`);

// 3. stub cases at the same block, against the first name
const e0 = deploy.names.find((n) => n.chain === CONFIG.sepoliaChainId);
const FOREIGN = '0x000000000000000000000000000000000000dEaD';
const foreignUR = { ...sepolia, readContract: async (a) => {
  const r = await sepolia.readContract(a);
  return a.functionName === 'resolve' ? [r[0], FOREIGN] : r;
} };
const pc = await readName(sepolia, deploy, e0, s.block);
expect(pc.match === true, `stub PC: the real reads of ${e0.name} at ${s.block} give match === true`);
const f1 = await readName(foreignUR, deploy, e0, s.block);
expect(f1.match === false && f1.checks.resolver === false && f1.urText === pc.urText,
  `stub: a foreign resolver ${FOREIGN} (same text "${f1.urText}") gives match === ${f1.match}`);
const f2 = await readName(sepolia, { ...deploy, resolverCodeHash: '0x' + '11'.repeat(32) }, e0, s.block);
expect(f2.match === false && f2.checks.codeHash === false, `stub: a different recorded code hash gives match === ${f2.match}`);
const f3 = await readName(sepolia, deploy, { ...e0, seedBlock: e0.seedBlock + 1 }, s.block);
expect(f3.match === false && f3.checks.entry === false, `stub: a different recorded seedBlock gives match === ${f3.match}`);
const textStub = { ...sepolia, readContract: async (a) => {
  const r = await sepolia.readContract(a);
  return a.functionName === 'status' ? [r[0], r[1], r[2] + 1n] : r;
} };
const f4 = await readName(textStub, deploy, e0, s.block);
expect(f4.match === false && f4.checks.text === false && f4.checks.resolver && f4.checks.codeHash && f4.checks.entry,
  `stub: status() since+1 ("${f4.statusText}" vs UR "${f4.urText}") gives checks.text === ${f4.checks.text}`);
for (const [field, v] of [['chain', 296], ['contract', FOREIGN], ['agentId', e0.agentId + 1]]) {
  const f = await readName(sepolia, deploy, { ...e0, [field]: v }, s.block);
  expect(f.match === false && f.checks.entry === false, `stub: a different recorded entry ${field} gives checks.entry === ${f.checks.entry}`);
}
const f5 = await readName(sepolia, deploy, { ...e0, node: '0x' + '22'.repeat(32) }, s.block);
expect(f5.match === false && f5.checks.node === false, `stub: a different recorded node gives checks.node === ${f5.checks.node}`);

// 4. the vendored viem
const vendor = await readFile(here('./vendor/viem.js'));
const sri = 'sha384-' + createHash('sha384').update(vendor).digest('base64');
const html = await readFile(here('./index.html'), 'utf8');
const app = await readFile(here('./app.js'), 'utf8');
expect(html.includes(`"./vendor/viem.js": "${sri}"`), `vendor/viem.js ${vendor.length} B, ${sri} is index.html's integrity`);
expect(/from '\.\/vendor\/viem\.js'/.test(app) && !/from 'viem'|esm\.sh/.test(app), 'app.js imports ./vendor/viem.js only');
const hjs = await readFile(here('./hedera.js'), 'utf8');
expect(/from '\.\/vendor\/viem\.js'/.test(hjs) && !/from 'viem'|esm\.sh/.test(hjs), 'hedera.js imports ./vendor/viem.js only');
expect(html.includes('<script type="module" src="hedera.js"></script>'), 'index.html loads hedera.js');

// 5. no typed state in the page
for (const lit of ['not locked yet', 'not deployed yet']) {
  expect(!html.toLowerCase().includes(lit), `index.html does not contain "${lit}"`);
}

const h = await readHedera(hedera);
expect(h.expected, `Hedera chain ${h.chainId}, latest block ${h.block}; deploy record Hedera entries: ${hederaEntries(deploy)}`);

// 6. Hedera. One memoised client, so each stub re-reads only what it changes.
const key = (m, a) => m + JSON.stringify(a, (k, v) => (typeof v === 'bigint' ? `${v}n` : v));
const memo = {};
for (const m of ['getChainId', 'getBlock', 'readContract', 'getBalance', 'getLogs', 'getCode', 'getTransactionReceipt', 'getBlockNumber', 'getTransaction']) {
  const cache = new Map();
  memo[m] = (a) => { const k = key(m, a); if (!cache.has(k)) cache.set(k, hedera[m](a)); return cache.get(k); };
}
{ const cache = new Map();
  memo.request = (a) => { const k = key('request', a); if (!cache.has(k)) cache.set(k, hedera.request(a).then((r) => ({ r }), (e) => ({ e }))); return cache.get(k).then((x) => { if ('e' in x) throw x.e; return x.r; }); }; }
const json = async (p) => parseJsonBig(await readFile(here(p), 'utf8'));
const gf = await json(HCONFIG.gfDeploy), gh = await json(HCONFIG.gh), runs = await json(HCONFIG.runs), qrec = await json(HCONFIG.quarantines);
const show = (f) => (f.failures.length ? ` [${f.failures.join('; ')}]` : '');

const lb = await liveBlock(memo);
const fl = await readFund(memo, gf, gh, lb);
expect(fl.match && fl.agents.length === gh.agentIds.length && fl.agents.every((a) => a.status && a.book && a.quarantine.reverted !== null),
  `Hedera live at ${lb}: ${fl.agents.map((a) => `${a.agentId} ${a.status?.status}/${a.status?.reason} since ${a.status?.since}, quarantine ${a.quarantine.reverted ? a.quarantine.error : a.quarantine.reverted === false ? 'would succeed' : a.quarantine.error}`).join('; ')}; ` +
  `checks ${fl.events.scheduled.length} scheduled + ${fl.events.startTick ? 1 : 0} start tick of ${fl.events.checkpoints}; END_TIME ${fl.endTime}, ended ${fl.ended}` + show(fl));
expect(fl.codes.length === Object.keys(gf.addresses).length && fl.codes.every((c) => c.ok),
  `Hedera code: ${fl.codes.map((c) => `${c.name} ${c.size} B ${c.hash?.slice(0, 10)}`).join(', ')} equal their code at block ${gf.block} and the recorded sizes`);
expect(fl.events.scheduled.length > 0 && fl.agents.every((a) => a.checks > 0), `Hedera: ${fl.events.scheduled.length} checks scheduled by HSS, ${fl.agents.map((a) => a.checks).join('/')} Checked per book`);
console.log(`     rendered: ${checksLine(fl.events, fl.block)}`);
console.log(`     rendered: ${clockIssuesLine(fl.events)}`);

// M-1: an independent classification by sender. Every Checked tx's `from` is read here; the count is the number sent
// by the schedule payer (the `from` of gh.json's first recorded scheduled run) to the clock. Control: the deploy
// record's "GF clock first tick" is sent by the ops key and lands outside the count.
{
  const all = [...fl.events.scheduled, ...fl.events.other, ...(fl.events.startTick ? [fl.events.startTick] : [])];
  const payer = (await hedera.getTransaction({ hash: gh.scheduledRuns[0].hash })).from;
  const first = startTickTx(gf);
  let hss = 0, firstFrom;
  for (const t of all) {
    const x = await hedera.getTransaction({ hash: t.hash });
    if (x.from.toLowerCase() === payer.toLowerCase() && x.to?.toLowerCase() === gf.addresses.clock.toLowerCase()) hss++;
    if (t.hash.toLowerCase() === first.toLowerCase()) firstFrom = x.from;
  }
  expect(all.length === fl.events.checkpoints && hss === fl.events.scheduled.length,
    `M-1: ${all.length} Checked txs read by sender: ${hss} sent by the schedule payer ${payer} to the clock = the page's count ${fl.events.scheduled.length}`);
  expect(firstFrom && firstFrom.toLowerCase() !== payer.toLowerCase() && fl.events.startTick?.hash === first &&
    !fl.events.scheduled.some((t) => t.hash === first),
    `M-1 control: the deploy record's first tick ${first.slice(0, 10)} (from ${firstFrom}) is the start tick, outside the count`);
  const recBefore = gh.scheduledRuns.filter((r) => BigInt(r.block) <= lb).map((r) => r.hash.toLowerCase());
  expect(recBefore.every((h) => fl.events.scheduled.some((t) => t.hash.toLowerCase() === h)),
    `M-1: all ${recBefore.length} gh.json scheduled runs are in the HSS count`);
  // stub: the first tick read as sent by the schedule payer must fail (never silently counted)
  const payerFirst = { ...memo, getTransaction: async (a) => {
    const x = await memo.getTransaction(a);
    return a.hash.toLowerCase() === first.toLowerCase() ? { ...x, from: payer } : x;
  } };
  const fs1 = await readFund(payerFirst, gf, gh, lb);
  expect(fs1.match === false && fs1.failures.some((x) => /first tick/.test(x)) && fs1.events.scheduled.length === fl.events.scheduled.length,
    `M-1 stub: the first tick sent by the schedule payer gives match === ${fs1.match}, count unchanged ${fs1.events.scheduled.length}`);
  // stub: a scheduled tick with no Scheduled event (stale seq) still counts as scheduled, on the stale line
  const dropTx = fl.events.scheduled.at(-1).hash;
  const staleLogs = { ...memo, getLogs: async (a) => {
    const r = await memo.getLogs(a);
    return a.address === gf.addresses.clock ? r.filter((l) => !(l.eventName === 'Scheduled' && l.transactionHash === dropTx)) : r;
  } };
  const fs2 = await readFund(staleLogs, gf, gh, lb);
  expect(fs2.events.scheduled.length === fl.events.scheduled.length && fs2.events.stale.length === fl.events.stale.length + 1,
    `M-1 stub: a scheduled tick without Scheduled stays counted (${fs2.events.scheduled.length}) and reads stale (${fs2.events.stale.length}); control ${fl.events.stale.length}`);
}

const pin = pinnedRecord(gh, runs, gf.inputs.END_TIME);
const vp = await verifyPinned(memo, gf, pin);
expect(vp.match && Object.keys(pin.lastEntry).length === gh.agentIds.length,
  `during-the-run pin: gh.json scheduledRuns[${pin.index}] block ${pin.block} tx ${pin.tx.slice(0, 10)}: recorded Checked = chain; ` +
  `runs.json ${Object.values(pin.lastEntry).map((e) => `#${e.index}`).join(', ')} receipts agree` + (vp.failures.length ? ` [${vp.failures.join('; ')}]` : ''));
const fp = await readFund(memo, gf, gh, pin.block);
expect(fp.match && !fp.ended && fp.agents.every((a) => a.quarantine.reverted === true && a.quarantine.error === 'NotBreached'),
  `try to quarantine at the pinned block ${pin.block}: ${fp.agents.map((a) => `${a.agentId} ${a.quarantine.error}`).join(', ')}` + show(fp));
const ctl = await tryQuarantine(memo, gf.addresses.warrant, Math.max(...gh.agentIds) + 1, pin.block);
expect(ctl.reverted === true && ctl.error === 'NotBound', `control: quarantine of an unbound id ${ctl.agentId} at ${pin.block} decodes as ${ctl.error}`);
const qs = sepoliaQuarantines(qrec);
expect(qs.length > 0 && qs.every((q) => q.tx && q.block && q.reason !== 'not in the record'),
  `recorded Sepolia quarantines: ${qs.map((q) => `${q.agent} ${q.reason} at ${q.block}`).join(', ')}`);

// m-3: clock checks after the pin and before END_TIME that gh.json does not record. A WARN line (not a FAIL) until
// END_TIME has passed and gh_evidence.py has re-written gh.json; after END_TIME, a FAIL.
{
  const g = await unrecordedChecks(memo, fl, gh, pin);
  const gapMsg = `m-3: ${g.missing.length} clock-sent Checked tx(s) after the pin (block ${pin.block}) and before END_TIME missing from audits/gf/gh.json` +
    (g.missing.length ? ` (blocks ${g.missing.map((t) => t.block).join(', ')})` : '') + `; ended ${g.ended}`;
  if (g.severity === 'note') console.log(`WARN ${gapMsg}: re-run script/ops/gh_evidence.py write after END_TIME`);
  else expect(g.severity === 'ok', gapMsg);
  const ghAll = { ...gh, scheduledRuns: [...gh.scheduledRuns, ...g.missing.map((t) => ({ hash: t.hash, block: Number(t.block) }))] };
  const gOk = await unrecordedChecks(memo, fl, ghAll, pin);
  expect(gOk.severity === 'ok', `m-3 control: with every missing tx recorded, ${gOk.missing.length} missing`);
  const gEnd = await unrecordedChecks(memo, { ...fl, ended: true, endTime: fl.blockTs + 1n }, gh, pin);
  expect(g.missing.length === 0 || gEnd.severity === 'fail', `m-3 stub: past END_TIME, ${gEnd.missing.length} missing give severity ${gEnd.severity}`);
}

// m-1: an empty revert ("RPC Request failed.", data 0x) is not a refusal
{
  const emptyRevert = { ...memo, request: async (a) => {
    if (a.method === 'eth_call') { const e = new Error('RPC Request failed.'); e.data = '0x'; throw e; }
    return memo.request(a);
  } };
  const fr = await readFund(emptyRevert, gf, gh, pin.block);
  expect(fr.match === false && fr.agents.every((a) => a.quarantine.reverted === null) && fr.failures.some((x) => /unexplained revert/.test(x)),
    `m-1 stub: an eth_call reverting with data 0x gives match === ${fr.match} (${fr.failures.find((x) => /unexplained/.test(x))?.slice(0, 90)})`);
}
// m-2: a failed book() or mark() is a failure
for (const fn of ['book', 'mark']) {
  const bad = { ...memo, readContract: async (a) => { if (a.functionName === fn) throw new Error(`${fn} stub`); return memo.readContract(a); } };
  const fb = await readFund(bad, gf, gh, pin.block);
  expect(fb.match === false && fb.failures.some((x) => x.startsWith(`${fn}(`)), `m-2 stub: ${fn}() throwing gives match === ${fb.match}`);
}

// M-2: the live render (a minimal DOM shim) shows the recorded quarantines next to the refusals; m-1/m-2 cards go red
{
  class N {
    constructor(tag) { this.tag = tag; this.attrs = {}; this.kids = []; }
    setAttribute(k, v) { this.attrs[k] = v; }
    append(...k) { this.kids.push(...k); }
    replaceChildren(...k) { this.kids = k; }
    set textContent(v) { this.kids = [String(v)]; }
    get textContent() { return this.kids.map((k) => (typeof k === 'string' ? k : k.textContent)).join(''); }
    all(pred) { return [...(pred(this) ? [this] : []), ...this.kids.flatMap((k) => (k instanceof N ? k.all(pred) : []))]; }
  }
  globalThis.Node = N; globalThis.document = { createElement: (t) => new N(t) };
  const names = {};
  const live = new N('div');
  renderHedera(live, fl, { gf, names, quarantines: qrec });
  const txt = live.textContent;
  expect(/Recorded quarantines on Ethereum Sepolia/.test(txt) && qs.every((q) => txt.includes(q.tx)) && /refused at block/.test(txt),
    `M-2: the live render shows ${qs.length} recorded quarantines next to the refusals`);
  const none = new N('div');
  renderHedera(none, fl, { gf, names, quarantines: null });
  expect(!qs.some((q) => none.textContent.includes(q.tx)) && /Could not load audits\/quarantine/.test(none.textContent),
    'M-2 control: without the record the live render says it could not load it');
  const fr = await readFund({ ...memo, request: async (a) => { if (a.method === 'eth_call') { const e = new Error('x'); e.data = '0x'; throw e; } return memo.request(a); } }, gf, gh, pin.block);
  const red = new N('div'); renderHedera(red, fr, { gf, names, quarantines: qrec });
  const cards = red.all((n) => n.tag === 'article');
  expect(cards.length === 3 && cards.every((c) => /mismatch/.test(c.attrs.class)) && red.all((n) => n.attrs.role === 'alert').length > 0,
    'm-1 render: an unexplained revert gives mismatch cards and an alert');
  const okc = live.all((n) => n.tag === 'article');
  expect(okc.length === 3 && okc.every((c) => /card ok/.test(c.attrs.class)) && live.all((n) => n.attrs.role === 'alert').length === 0,
    'm-1 render control: the real reads give ok cards and no alert');
  renderHedera(new N('div'), fl, { gf, names, quarantines: qrec, pin: pinnedRecord(gh, runs, gf.inputs.END_TIME), verified: vp }); // clears the live timer
}

// m-4: the live countdown stops at 0 ("re-read") when the check fell due after the read; past due only if due before it
{
  const nc = 1_000_000n;
  const after = nextCheckLine(nc, Number(nc) + 5, 7n, false, Number(nc) - 10);
  const before = nextCheckLine(nc, Number(nc) + 5, 7n, false, Number(nc) + 1);
  expect(/re-read/.test(after) && !/past due/.test(after), `m-4: due after the read: "${after.slice(0, 80)}…"`);
  expect(/past due/.test(before) && !/re-read/.test(before), `m-4 control: due before the read block: "${before.slice(0, 80)}…"`);
}

// stub cases: each must fail (the real reads above are the positive control)
const FOREIGN2 = '0x000000000000000000000000000000000000dEaD';
const cases = [
  ['a foreign warrant in the deploy record', { ...gf, addresses: { ...gf.addresses, warrant: FOREIGN2 } }, gh, memo, /WARRANT\(\)/],
  ['another recorded END_TIME', { ...gf, inputs: { ...gf.inputs, END_TIME: Number(gf.inputs.END_TIME) + 1 } }, gh, memo, /END_TIME/],
  ['other recorded agent ids', gf, { ...gh, agentIds: [...gh.agentIds].reverse() }, memo, /agentIds/],
  ['another recorded runtime size', { ...gf, sizes: { ...gf.sizes, runtimes: { ...gf.sizes.runtimes, FUND: gf.sizes.runtimes.FUND + 1 } } }, gh, memo, /^fund /],
  ['other code at the read block', gf, gh, { ...memo, getCode: async (a) => (a.blockNumber === pin.block && a.address === gf.addresses.clock ? '0x00' : memo.getCode(a)) }, /^clock /],
];
for (const [what, g, r, c, re] of cases) {
  const f = await readFund(c, g, r, pin.block);
  expect(f.match === false && f.failures.some((x) => re.test(x)), `stub: ${what} gives match === ${f.match} (${f.failures[0]?.slice(0, 90)})`);
}
const ghBad = { ...gh, scheduledRuns: gh.scheduledRuns.map((x, i) => (i === pin.index ? { ...x, checked: x.checked.map((c, j) => (j === 0 ? { ...c, navPerShare: String(BigInt(c.navPerShare) + 1n) } : c)) } : x)) };
const vb = await verifyPinned(memo, gf, pinnedRecord(ghBad, runs, gf.inputs.END_TIME));
expect(vb.match === false && vb.failures.some((x) => /Checked for agent/.test(x)), `stub: another recorded navPerShare gives match === ${vb.match}`);
const e0h = Object.values(pin.lastEntry)[0];
const runsBad = runs.map((e, i) => (i === e0h.index ? { ...e, block: Number(e.block) + 1 } : e));
const pb = pinnedRecord(gh, runsBad, gf.inputs.END_TIME);
const vr = pb.lastEntry[String(e0h.agentId)]?.index === e0h.index ? await verifyPinned(memo, gf, pb) : { match: false, failures: ['moved past the pin'] };
expect(vr.match === false && vr.failures.some((x) => /runs\.json/.test(x) || /moved/.test(x)), `stub: another runs.json block for #${e0h.index} gives match === ${vr.match}`);

// the ended state: a block whose time is END_TIME reads "ended", with no "running" wording; before it, "ends"
const ended = { ...memo, getBlock: async (a) => ({ ...(await memo.getBlock(a)), timestamp: fp.endTime }) };
const fe = await readFund(ended, gf, gh, pin.block);
const le = runLine(fe.endTime, fe.endTime, pin.block), lr = runLine(fp.endTime, fp.blockTs, pin.block);
expect(fe.ended === true && /ended/.test(le) && !/running/i.test(le), `stub: a block at END_TIME gives ended === ${fe.ended}: "${le.slice(0, 70)}…"`);
expect(fp.ended === false && /ends at/.test(lr) && !/running/i.test(lr + nextCheckLine(fp.nextCheck, fp.blockTs, pin.block, true)),
  `control: the pinned block reads "${lr.slice(0, 60)}…"; ${nextCheckLine(fp.nextCheck, fp.blockTs, pin.block, true)}`);

// 7. claims-lint over the page's strings
const lits = (src) => [...src.matchAll(/'((?:[^'\\\n]|\\.)*)'|`((?:[^`\\]|\\.)*)`/g)].map((m) => (m[1] ?? m[2]).replace(/\$\{[^}]*\}/g, '1'))
  .filter((t) => /[a-z] [a-z]/i.test(t));
const pageText = html.replace(/<(script|style)\b[\s\S]*?<\/\1>|<!--[\s\S]*?-->/gi, ' ').replace(/<[^>]+>/g, ' ');
const dir = await mkdtemp(join(tmpdir(), 'wpage-'));
const strings = join(dir, 'page-strings.md');
await writeFile(strings, [pageText, ...lits(app), ...lits(hjs)].join('\n\n'));
let lint;
try { lint = { code: 0, out: execFileSync('python3', [new URL('../internal/tools/claims-lint.py', import.meta.url).pathname, strings], { encoding: 'utf8' }) }; }
catch (e) { lint = { code: e.status ?? 1, out: String(e.stdout ?? '') + String(e.stderr ?? '') }; }
if (lint.code === null || lint.code === undefined) lint.code = 1;
await writeFile(join(dir, 'planted.md'), 'The fund is guaranteed. The clock is running.');
let planted = 0;
try { execFileSync('python3', [new URL('../internal/tools/claims-lint.py', import.meta.url).pathname, join(dir, 'planted.md')], { stdio: 'pipe' }); }
catch (e) { planted = e.status ?? 1; }
expect(planted !== 0, `claims-lint control: a planted "guaranteed" and an unscoped "running" exit ${planted}`);
expect(lint.code === 0, `claims-lint over ${lits(app).length + lits(hjs).length} page strings and index.html text: exit ${lint.code}${lint.code ? ' ' + lint.out.slice(0, 400) : ''}`);
console.log(fail ? `check FAILED (${fail})` : 'check OK');
process.exit(fail ? 1 : 0);
