// Unit tests for app/static/qw_components.js (node:test, no browser needed).
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { performance } from 'node:perf_hooks';

const require = createRequire(import.meta.url);
const QW = require('../../app/static/qw_components.js');
const FA = require('./fake_accounts.js');

function memoryStorage() {
    const data = new Map();
    return {
        getItem: (k) => (data.has(k) ? data.get(k) : null),
        setItem: (k, v) => data.set(k, String(v)),
        removeItem: (k) => data.delete(k),
    };
}

test('esc escapes markup and quotes', () => {
    assert.equal(QW.esc('<b>&"\''), '&lt;b&gt;&amp;&quot;&#39;');
    assert.equal(QW.esc(null), '');
    assert.equal(QW.esc(0), '0');
});

test('highlight wraps matches in <mark> and escapes every segment', () => {
    const name = '<img src=x onerror=alert(1)> prod';
    const out = String(QW.highlight(name, QW.words('img prod')));
    assert.ok(!out.includes('<img'), out);
    assert.ok(out.includes('&lt;<mark>img</mark> src=x onerror=alert(1)&gt; <mark>prod</mark>'), out);
    // A word that matches inside an entity must not split the entity.
    assert.equal(String(QW.highlight('a&b', ['amp'])), 'a&amp;b');
    assert.equal(String(QW.highlight('A&B', ['&'])), 'A<mark>&amp;</mark>B');
    assert.equal(String(QW.highlight('Prod', [])), 'Prod');
    assert.equal(String(QW.highlight('ProdProd', ['prod'])), '<mark>ProdProd</mark>');
    assert.ok(QW.highlight('x', ['x']) instanceof QW.SafeHtml);
});
test('html escapes every interpolated value', () => {
    const v = '<b>&"\'';
    assert.equal(String(QW.html`<span title="${v}">${v}</span>`),
        '<span title="&lt;b&gt;&amp;&quot;&#39;">&lt;b&gt;&amp;&quot;&#39;</span>');
    // Literal parts stay markup.
    assert.equal(String(QW.html`<i>a&nbsp;b</i>`), '<i>a&nbsp;b</i>');
});
test('html inserts nested SafeHtml as is, without escaping it twice', () => {
    const inner = QW.html`<b>${'a&b'}</b>`;
    assert.equal(String(QW.html`<p>${inner}</p>`), '<p><b>a&amp;b</b></p>');
    assert.ok(QW.html`x` instanceof QW.SafeHtml);
});
test('html joins arrays and renders null, undefined and false as nothing', () => {
    assert.equal(String(QW.html`<ul>${['<x>', QW.html`<li>1</li>`, [QW.html`<li>2</li>`, 'y']]}</ul>`),
        '<ul>&lt;x&gt;<li>1</li><li>2</li>y</ul>');
    assert.equal(String(QW.html`[${null}${undefined}${false}]`), '[]');
    assert.equal(String(QW.html`${0} ${12.5} ${true} ${''}`), '0 12.5 true ');
});
test('SafeHtml cannot be made outside the module', () => {
    assert.throws(() => new QW.SafeHtml('<img src=x onerror=alert(1)>'), TypeError);
    assert.throws(() => new QW.SafeHtml({}, '<b>'), TypeError);
    // String concatenation drops the SafeHtml type, so the result is text again.
    assert.ok(!((QW.html`<b>` + '') instanceof QW.SafeHtml));
});
test('RecentStore keeps the last 5 valid account IDs, newest first', () => {
    const s = new QW.RecentStore(memoryStorage());
    for (let i = 0; i < 8; i++) s.add(String(100000000000 + i));
    assert.deepEqual(s.list(), ['100000000007', '100000000006', '100000000005', '100000000004', '100000000003']);
    s.add('100000000005');
    assert.equal(s.list()[0], '100000000005');
    assert.equal(s.list().length, 5);
    s.add('12345');
    s.add('<script>');
    s.add('1000000000001');
    assert.ok(s.list().every((id) => /^\d{12}$/.test(id)));
});

test('RecentStore ignores corrupt or hostile storage', () => {
    const st = memoryStorage();
    st.setItem('qw-recent-accounts', '{not json');
    assert.deepEqual(new QW.RecentStore(st).list(), []);
    st.setItem('qw-recent-accounts', JSON.stringify(['<img>', '111111111111', 5, '111111111111']));
    assert.deepEqual(new QW.RecentStore(st).list(), ['111111111111']);
    assert.deepEqual(new QW.RecentStore(null).list(), []);
});

test('ComboboxModel keyboard: ArrowDown, ArrowUp, Enter, Escape', () => {
    const m = new QW.ComboboxModel();
    m.setResults(FA.accounts.slice(0, 3), 3);
    assert.equal(m.open, true);
    assert.equal(m.active, 0);
    m.keydown('ArrowDown'); m.keydown('ArrowDown'); m.keydown('ArrowDown');
    assert.equal(m.active, 2, 'stops at the last option');
    m.keydown('ArrowUp');
    assert.equal(m.active, 1);
    const r = m.keydown('Enter');
    assert.equal(r.type, 'select');
    assert.equal(r.item.account_id, FA.accounts[1].account_id);
    assert.equal(m.open, false);
    assert.equal(m.keydown('Enter').type, 'none', 'Enter on a closed list does nothing');
    assert.equal(m.keydown('ArrowDown').type, 'open');
    assert.equal(m.keydown('Escape').type, 'close');
    assert.equal(m.open, false);
    assert.equal(m.keydown('Escape').type, 'none');
});

test('1,000 results render at most 200 options with "Showing N of M"', () => {
    const res = FA.search('', 1000);
    assert.equal(res.items.length, 1000);
    const m = new QW.ComboboxModel();
    m.setResults(res.items, res.total);
    assert.equal(m.items.length, 200);
    assert.equal(m.statusText(), 'Showing 200 of 1000');
    const html = String(QW.renderOptions(m, [], 'opt'));
    assert.equal((html.match(/role="option"/g) || []).length, 200);
    assert.ok(html.includes('id="opt-0"') && html.includes('aria-selected="true"'));
    assert.ok(!html.includes('<img'), 'hostile names are escaped');
});

test('renderOptions shows name, id and customer on one line with highlights', () => {
    const m = new QW.ComboboxModel();
    m.setResults([{ account_id: '111111111111', name: 'Payments prod', customer_name: 'Contoso', health: 'critical' }], 1);
    const html = String(QW.renderOptions(m, QW.words('pay 1111'), 'x'));
    assert.ok(html.includes('<mark>Pay</mark>ments prod'));
    assert.ok(html.includes('<mark>11111111</mark><mark>1111</mark>') || html.includes('<mark>111111111111</mark>'));
    assert.ok(html.includes('Contoso') && html.includes('h-critical'));
    const bad = new QW.ComboboxModel();
    bad.setResults([{ account_id: '111111111111', name: 'x', health: '" onclick="x' }], 1);
    assert.ok(String(QW.renderOptions(bad, [], 'x')).includes('h-none'));
});

test('fake account search: multi-word AND, needs attention first, total', () => {
    const r = FA.search('northwind prod');
    assert.ok(r.total > 0 && r.items.every((a) => /northwind/i.test(a.name + a.customer_name) && /prod/i.test(a.name)));
    const ranks = r.items.map((a) => FA.HEALTH.indexOf(a.health));
    assert.deepEqual(ranks, [...ranks].sort((a, b) => a - b));
    assert.equal(FA.search('no-such-account-anywhere').total, 0);
});

test('computeWindow on 1,000 and 100,000 rows renders <= 60 rows quickly', () => {
    for (const count of [1000, 100000]) {
        for (const scrollTop of [0, 12345, count * 40 - 600, count * 40 * 2]) {
            const t0 = performance.now();
            const w = QW.computeWindow({ scrollTop, viewportHeight: 800, count, defaultHeight: 40, heights: {}, overscan: 6 });
            const ms = performance.now() - t0;
            assert.ok(w.end - w.start <= 60, `${count} rows at ${scrollTop}: ${w.end - w.start} drawn`);
            assert.ok(w.end - w.start > 0);
            assert.ok(ms < 5, `${ms} ms`);
            assert.equal(w.total, count * 40);
            assert.ok(w.end <= count && w.start >= 0);
        }
    }
});

test('computeWindow accounts for measured (expanded) rows', () => {
    const heights = { 2: 400, 50: 300 };
    const base = { viewportHeight: 200, count: 100000, defaultHeight: 40, heights, overscan: 0 };
    const w0 = QW.computeWindow({ ...base, scrollTop: 0 });
    assert.equal(w0.start, 0);
    assert.equal(w0.total, 100000 * 40 + 360 + 260);
    // Row 2 spans 80..480, so scrolling to 300 starts inside it.
    const w1 = QW.computeWindow({ ...base, scrollTop: 300 });
    assert.equal(w1.start, 2);
    assert.equal(w1.top, 80);
    // Past row 2: row 3 starts at 480.
    const w2 = QW.computeWindow({ ...base, scrollTop: 480 });
    assert.equal(w2.start, 3);
    assert.equal(w2.top, 480);
    // top + drawn + bottom always equals the total height.
    for (const st of [0, 300, 480, 2500, 999999]) {
        const w = QW.computeWindow({ ...base, scrollTop: st, overscan: 3 });
        let drawn = 0;
        for (let i = w.start; i < w.end; i++) drawn += heights[i] ?? 40;
        assert.equal(w.top + drawn + w.bottom, w.total, `scrollTop ${st}`);
    }
});

test('computeWindow handles empty lists', () => {
    assert.deepEqual(QW.computeWindow({ scrollTop: 0, viewportHeight: 500, count: 0, defaultHeight: 40 }),
        { start: 0, end: 0, top: 0, bottom: 0, total: 0 });
});

test('exportStatus tells a complete export from a cut one', () => {
    const head = 'account_id,region\n111111111111,us-east-1\n';
    assert.equal(QW.exportStatus(head + '#rows,1\n'), 'complete');
    assert.equal(QW.exportStatus(head + '#rows,1\r\n'), 'complete');
    assert.equal(QW.exportStatus(head + '#truncated,1,time_limit\n'), 'truncated');
    assert.equal(QW.exportStatus(head + '#truncated,1,error\r\n'), 'truncated');
    // Cut in transit: no trailer, or the stream stopped inside a row.
    assert.equal(QW.exportStatus(head), 'cut');
    assert.equal(QW.exportStatus(head + '#rows,'), 'cut');
    assert.equal(QW.exportStatus(''), 'cut');
    assert.equal(QW.exportStatus(null), 'cut');
    // Only the tail is read, so a large file is cheap to check.
    const big = head + '222222222222,eu-west-1\n'.repeat(200000) + '#rows,200001\n';
    assert.equal(QW.exportStatus(big), 'complete');
});
