// renderCoverage() from app/static/quotawarden.js on the mini DOM. The
// dashboard script is one closure that needs a browser to start, so the test
// runs only its "coverage" section in a VM context with the helpers it uses.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
const require = createRequire(import.meta.url);
const QW = require('../../app/static/qw_components.js');
const FA = require('./fake_accounts.js');
const { Document } = require('./mini_dom.js');
const SRC = readFileSync(new URL('../../app/static/quotawarden.js', import.meta.url), 'utf8');
const START = SRC.indexOf('// ---------------------------------------------------------------- coverage');
const END = SRC.indexOf('// ---------------------------------------------------------- events / records');
function coverageSection() {
    assert.ok(START > 0 && END > START, 'coverage section markers not found in quotawarden.js');
    return SRC.slice(START, END);
}
function setup(items) {
    const doc = new Document();
    for (const id of ['covHead', 'cSeg', 'covNotices', 'cRows', 'cMore']) {
        const el = doc.createElement('div');
        el.id = id;
        doc.body.appendChild(el);
    }
    const html = QW.html;
    const ctx = vm.createContext({
        html, setSafeHTML: QW.setSafeHTML, current: 'coverage',
        $: (s) => doc.getElementById(s.replace(/^#/, '')),
        fmt: (n) => (n == null || n === '' || isNaN(Number(n)) ? '–' : Number(n).toLocaleString('en-US')),
        dot: () => html`<span class="dot"></span>`,
        covRegionTable: () => '',
        S: { covF: '', covOpen: {}, F: { account: '', region: '', search: '' } },
        P: { coverage: {
            loaded: true, error: '', items,
            raw: { summary: { accounts: items.length, accounts_with_problems: 1, regions_complete: 1, regions_incomplete: 0,
                regions_failed: 0, never_scanned: 0, accounts_with_region_gap: 1, accounts_need_role_update: 1 } },
            footer: (noun) => items.length + ' ' + noun,
        } },
    });
    vm.runInContext(coverageSection() + '\nthis.renderCoverage = renderCoverage;', ctx);
    return { doc, renderCoverage: ctx.renderCoverage };
}
test('Scan coverage renders accounts with a region gap, a Bedrock note and role updates', () => {
    const a = FA.accounts;
    const items = [
        { account_id: a[0].account_id, name: a[0].name, problems: 1, regions_total: 1, regions_complete: 1,
            region_gap: { status: 'gap', regions: [{ region: 'eu-west-1', cost_usd: '12.50' }] },
            regions: [{ region: 'us-west-2', status: 'complete', errors: 0, bedrock_unmatched_models: ['model-a'] }],
            role_updates: ['ce:GetCostAndUsage'] },
        { account_id: a[1].account_id, name: a[1].name, problems: 0, regions_total: 1, regions_complete: 1,
            regions: [{ region: 'us-west-2', status: 'complete', errors: 0 }] },
    ];
    const { doc, renderCoverage } = setup(items);
    assert.doesNotThrow(() => renderCoverage());
    const rows = doc.getElementById('cRows');
    assert.equal(rows.children.length, items.length, 'one row per account');
    assert.ok(!rows.textContent.includes('Loading'), rows.textContent);
    assert.ok(rows.textContent.includes(a[0].name) && rows.textContent.includes(a[1].name));
    assert.ok(rows.textContent.includes('region gap'));
    const notes = doc.getElementById('covNotices');
    assert.equal(notes.children.length, 3, 'region gap, Bedrock and permission notices');
    assert.ok(notes.textContent.includes('eu-west-1 ($12.50)'), notes.textContent);
    assert.ok(notes.textContent.includes('model-a'));
    assert.ok(notes.textContent.includes('ce:GetCostAndUsage'));
});
