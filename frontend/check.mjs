// Headless check of the page's read logic: for every Sepolia name in audits/g2/names.json, at ONE pinned block,
// the Universal Resolver's text("warrant") equals the formatted status() of the registry. Run: node frontend/check.mjs
import { readFile } from 'node:fs/promises';
import { CONFIG, clients, readSepolia, readHedera } from './app.js';

const deploy = JSON.parse(await readFile(new URL(CONFIG.deployJson, import.meta.url), 'utf8'));
const { sepolia, hedera } = clients();
const s = await readSepolia(sepolia, deploy);
let fail = 0;
console.log(`Sepolia chain ${s.chainId}, pinned block ${s.block}`);
for (const n of s.names) {
  const ok = n.match && n.nodeMatchesDeploy;
  if (!ok) fail++;
  console.log(`${ok ? 'OK  ' : 'FAIL'} ${n.name}: UR text = ${JSON.stringify(n.urText ?? n.urError)}; ` +
    `status() = ${JSON.stringify(n.statusText ?? n.statusError)}${n.nodeMatchesDeploy ? '' : ' (node differs)'}`);
}
if (s.names.length === 0) { fail++; console.log('FAIL no Sepolia names in the deploy record'); }
console.log(`isEmancipated() on ${s.userRegistry} at ${s.block}: ${s.emancipatedError ?? s.emancipated}`);
if (s.emancipated !== false && s.emancipated !== true) fail++;
const h = await readHedera(hedera);
console.log(`Hedera chain ${h.chainId}, latest block ${h.block}`);
if (!h.expected) fail++;
console.log(fail ? `check FAILED (${fail})` : 'check OK');
process.exit(fail ? 1 : 0);
