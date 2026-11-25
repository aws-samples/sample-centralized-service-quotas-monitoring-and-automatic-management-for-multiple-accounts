// setSafeHTML builds DOM from html`` templates: only the literal template
// text is parsed; every value becomes a text node or an attribute value.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
const require = createRequire(import.meta.url);
const QW = require('../../app/static/qw_components.js');
const { Document, serialize } = require('./mini_dom.js');
const html = QW.html;

function render(v) {
    const doc = new Document();
    const el = doc.createElement('div');
    doc.body.appendChild(el);
    QW.setSafeHTML(el, v);
    return el;
}
const out = (v) => serialize(render(v)).replace(/^<div>|<\/div>$/g, '');

const PAYLOADS = [
    '<img src=x onerror=alert(1)>', '"><script>alert(1)</script>', "' onmouseover='alert(1)",
    '<!--', '-->', '</div><b>x', 'qw$0$', '<!--qw$0$-->', '&lt;b&gt;', 'javascript:alert(1)',
];

test('text values become text nodes, never elements', () => {
    for (const p of PAYLOADS) {
        const el = render(html`<span>${p}</span>`);
        assert.equal(el.children.length, 1, p);
        const span = el.children[0];
        assert.equal(span.children.length, 0, p);
        assert.equal(span.childNodes.length, 1, p);
        assert.equal(span.childNodes[0].nodeType, 3, p);
        assert.equal(span.textContent, p);
    }
    assert.equal(out(html`<b>${'<i>'}</b>`), '<b>&lt;i&gt;</b>');
});

test('attribute values hold the value as text, including partial attributes', () => {
    for (const p of PAYLOADS) {
        const el = render(html`<a class="x ${p} y" title="${p}" data-n="${7}">t</a>`).children[0];
        assert.equal(el.getAttribute('class'), 'x ' + p + ' y');
        assert.equal(el.getAttribute('title'), p);
        assert.equal(el.getAttribute('data-n'), '7');
        assert.deepEqual(el.attributes.map((a) => a.name), ['class', 'title', 'data-n'], p);
        assert.equal(el.children.length, 0);
    }
    // Two values in one attribute, with single quotes, and a literal entity.
    const a = render(html`<i style='width:${50}%;color:${'red'}' title="a &amp; ${'<b>'}"></i>`).children[0];
    assert.equal(a.getAttribute('style'), 'width:50%;color:red');
    assert.equal(a.getAttribute('title'), 'a & <b>');
});

test('nested templates and arrays insert as markup; null, undefined, false as nothing', () => {
    const inner = html`<b>${'a&b'}</b>`;
    assert.equal(out(html`<p>${inner}</p>`), '<p><b>a&amp;b</b></p>');
    assert.equal(out(html`<ul>${['<x>', html`<li>1</li>`, [html`<li>${2}</li>`, 'y']]}</ul>`),
        '<ul>&lt;x&gt;<li>1</li><li>2</li>y</ul>');
    assert.equal(out(html`[${null}${undefined}${false}]`), '[]');
    assert.equal(out(html`${0} ${12.5} ${true} ${''}`), '0 12.5 true ');
    assert.equal(out(html``), '');
    // Literal entities in the template stay what they are.
    assert.equal(out(html`<i>a&nbsp;b</i>`), '<i>a&nbsp;b</i>');
});

test('a template may open a tag that a nested one closes, or add attributes to it', () => {
    const head = html`<div class="r${' on'}" data-i="${3}">`;
    assert.equal(out(html`${head}<span>${'n'}</span></div>`), '<div class="r on" data-i="3"><span>n</span></div>');
    const ro = true;
    assert.equal(out(html`<button data-x="${'1'}"${ro ? html` disabled title="Read only"` : ''}>b</button>`),
        '<button data-x="1" disabled="" title="Read only">b</button>');
    // The falsy branch of a tag-position ternary is '' and renders nothing.
    const no = false;
    assert.equal(out(html`<button data-x="${'1'}"${no ? html` disabled` : ''}>b</button>`), '<button data-x="1">b</button>');
    assert.equal(out(html`<input data-pick="${'1'}"${no ? html` checked` : ''}${html` data-admin${no ? html` title="${'t'}"` : ''}`}>`),
        '<input data-pick="1" data-admin="">');
    assert.equal(out(html`<input name="s"${no ? '' : html` checked`}${no ? html` disabled` : ''}>`), '<input name="s" checked="">');
    const rows = [1, 2].map((n) => html`<tr><td>${n}</td></tr>`);
    assert.equal(out(html`${html`<table><tbody>`}${rows}${html`</tbody></table>`}`),
        '<table><tbody><tr><td>1</td></tr><tr><td>2</td></tr></tbody></table>');
});

test('values in unsupported positions throw instead of rendering', () => {
    const bad = [
        () => html`<${'img'} src=x>`, () => html`<div ${'onclick=alert(1)'}>x</div>`,
        () => html`<div title=${'x'}>x</div>`, () => html`<div onclick="${'alert(1)'}">x</div>`,
        () => html`<style>${'a{}'}</style>`, () => html`<script>${'alert(1)'}</script>`,
        () => html`<textarea>${'x'}</textarea>`, () => html`<!-- ${'x'} -->`, () => html`</${'div'}>`,
    ];
    for (const f of bad) assert.throws(() => render(f()), Error, String(f));
});

test('plain strings and concatenated SafeHtml are set as text', () => {
    const el = render('<img src=x onerror=alert(1)>');
    assert.equal(el.children.length, 0);
    assert.equal(el.textContent, '<img src=x onerror=alert(1)>');
    const el2 = render(html`<b>` + 'x');
    assert.equal(el2.children.length, 0, 'a concatenated string is shown as text');
    assert.equal(el2.textContent, '<b>x');
    assert.equal(render(null).textContent, '');
});

test('setSafeHTML replaces the previous content and reuses parsed templates', () => {
    const doc = new Document();
    const el = doc.createElement('div');
    const t = (v) => html`<i>${v}</i>`;
    QW.setSafeHTML(el, t('a'));
    QW.setSafeHTML(el, t('<b>'));
    assert.equal(serialize(el), '<div><i>&lt;b&gt;</i></div>');
    QW.setSafeHTML(el, 'plain');
    assert.equal(serialize(el), '<div>plain</div>');
});

test('the combobox list renders as DOM with escaped names', () => {
    const m = new QW.ComboboxModel();
    m.setResults([{ account_id: '' }, { account_id: '111111111111', name: '<img src=x onerror=alert(1)> pay', customer_name: 'C"o', health: 'critical', recent: true }], 1);
    const el = render(QW.renderOptions(m, QW.words('pay'), 'x'));
    const opts = el.children;
    assert.equal(opts.length, 2);
    assert.equal(opts[0].getAttribute('id'), 'x-0');
    assert.equal(opts[0].getAttribute('aria-selected'), 'true');
    assert.equal(opts[1].getAttribute('class'), 'cbo-opt');
    assert.ok(opts[1].textContent.includes('<img src=x onerror=alert(1)> pay'));
    assert.ok(!el.querySelector('img'));
    assert.equal(el.querySelectorAll('mark').map((n) => n.textContent).join(), 'pay');
});

// Every html`` template in the dashboard script puts its values only where
// setSafeHTML supports them (text content or a quoted attribute value).
function templates(src) {
    const found = [];
    let i = 0;
    function readTemplate(at) {
        // at is just past the opening backtick; returns [strings, end].
        // strings.exprs holds the source of each ${expression}.
        const strings = [];
        strings.exprs = [];
        let cur = '';
        for (let k = at; k < src.length; k++) {
            const c = src[k];
            if (c === '\\') { cur += c + src[k + 1]; k++; continue; }
            if (c === '`') { strings.push(cur); return [strings, k + 1]; }
            if (c === '$' && src[k + 1] === '{') { strings.push(cur); cur = ''; const e = skipExpr(k + 2); strings.exprs.push(src.slice(k + 2, e - 1)); k = e - 1; continue; }
            cur += c;
        }
        throw new Error('unterminated template');
    }
    function skipExpr(k) {
        let depth = 1;
        for (; k < src.length; k++) {
            const c = src[k];
            if (c === '`') { const isHtml = src.slice(k - 4, k) === 'html'; const [s, end] = readTemplate(k + 1); if (isHtml) found.push(s); k = end - 1; } else if (c === '"' || c === "'") {
                for (k++; src[k] !== c; k++) if (src[k] === '\\') k++;
            } else if (c === '{') depth++;
            else if (c === '}' && --depth === 0) return k + 1;
        }
        throw new Error('unterminated expression');
    }
    while ((i = src.indexOf('html`', i)) >= 0) {
        const [s, end] = readTemplate(i + 5);
        found.push(s);
        i = end;
    }
    return found;
}

test('every dashboard template uses supported value positions', () => {
    const src = readFileSync(new URL('../../app/static/quotawarden.js', import.meta.url), 'utf8');
    const all = templates(src);
    assert.ok(all.length > 200, `found ${all.length} templates`);
    const failed = [];
    for (const t of all) {
        let strings = t.slice();
        // A fragment that adds attributes to a tag opened elsewhere
        // (` disabled title="${x}"`) is checked inside a tag.
        if (!/[<>]/.test(strings.join('')) && (/^\s[a-z-]+$/.test(strings[0]) || strings.some((x) => x.includes('="')))) {
            strings = strings.map((s, k) => (k === 0 ? '<i' : '') + s + (k === strings.length - 1 ? '>' : ''));
        }
        // Values that are templates themselves (html`` or a helper that
        // returns one, such as adm()) are inlined; any other value is text.
        // Each such value is checked as an empty template, as '' (the falsy
        // branch of `c ? html`...` : ''`) and, for adm(), in its admin form.
        const variants = [
            (e) => (/^\s*adm\(/.test(e) ? html` data-admin${''}` : html``),
            (e) => (/^\s*adm\(/.test(e) ? html` data-admin disabled title="${'Admins only'}"` : ''),
        ];
        for (const pick of variants) {
            const values = t.exprs.map((e) => (/html`|^\s*adm\(/.test(e) ? pick(e) : 'v'));
            try { render(html(strings, ...values)); } catch (e) { failed.push(strings.join('${}') + ' :: ' + e.message); }
        }
    }
    assert.deepEqual(failed, []);
});
