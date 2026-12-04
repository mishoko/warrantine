// Headless check of the page's read logic. Run: node frontend/check.mjs   (exit 1 on any failure)
//  1. the deploy record says ok with no errors;
//  2. for every Sepolia name in audits/g2/names.json, at ONE pinned block (latest - 2): the name resolves through the
//     recorded resolver, whose code hash and entry(node) are the recorded ones, and its text("warrant") equals the
//     formatted status() of the registry;
//  3. stub cases: a foreign resolver address, a different code hash and a different entry each give match === false
//     (positive control: the real reads give true at the same block);
//  4. the vendored viem's sha384 is the integrity in index.html, and app.js imports that file;
//  5. index.html types no state (the lock and Hedera lines are rendered from reads).
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { CONFIG, clients, readSepolia, readHedera, readName, deployProblems, hederaEntries } from './app.js';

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

// 5. no typed state in the page
for (const lit of ['not locked yet', 'not deployed yet']) {
  expect(!html.toLowerCase().includes(lit), `index.html does not contain "${lit}"`);
}

const h = await readHedera(hedera);
expect(h.expected, `Hedera chain ${h.chainId}, latest block ${h.block}; deploy record Hedera entries: ${hederaEntries(deploy)}`);
console.log(fail ? `check FAILED (${fail})` : 'check OK');
process.exit(fail ? 1 : 0);
