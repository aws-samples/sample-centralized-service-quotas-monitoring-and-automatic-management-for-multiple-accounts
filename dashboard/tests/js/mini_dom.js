/* A small DOM for the node tests: elements, text, comments, fragments,
 * <template> content and a DOMParser for the markup the dashboard templates
 * use. serialize() turns a node back into escaped markup for assertions.
 */
'use strict';

const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr']);
const ENT = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0' };

function decode(s) {
    return s.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (m, e) => {
        if (e[0] === '#') return String.fromCodePoint(e[1] === 'x' || e[1] === 'X' ? parseInt(e.slice(2), 16) : +e.slice(1));
        return ENT[e] !== undefined ? ENT[e] : m;
    });
}

class Node {
    constructor(doc, type) { this.ownerDocument = doc; this.nodeType = type; this.parentNode = null; this.childNodes = []; }
    get firstChild() { return this.childNodes[0] || null; }
    get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
    appendChild(n) {
        if (n.nodeType === 11) { for (const c of n.childNodes.slice()) this.appendChild(c); return n; }
        if (n.parentNode) n.parentNode.removeChild(n);
        n.parentNode = this; this.childNodes.push(n); adopt(n, this.ownerDocument || this);
        return n;
    }
    removeChild(n) { this.childNodes.splice(this.childNodes.indexOf(n), 1); n.parentNode = null; return n; }
    replaceChild(n, old) {
        const i = this.childNodes.indexOf(old);
        if (n.parentNode) n.parentNode.removeChild(n);
        this.childNodes[i] = n; n.parentNode = this; old.parentNode = null;
        return old;
    }
    get textContent() {
        if (this.nodeType === 3 || this.nodeType === 8) return this.data;
        return this.childNodes.filter((n) => n.nodeType !== 8).map((n) => n.textContent).join('');
    }
    set textContent(v) {
        if (this.nodeType === 3 || this.nodeType === 8) { this.data = String(v); return; }
        for (const c of this.childNodes) c.parentNode = null;
        this.childNodes = [];
        if (v !== '' && v != null) this.appendChild(this.ownerDocument.createTextNode(String(v)));
    }
    cloneNode(deep, doc) {
        doc = doc || this.ownerDocument;
        let n;
        if (this.nodeType === 1) {
            n = doc.createElement(this.tagName);
            for (const a of this.attributes) n.setAttribute(a.name, a.value);
            if (this.content) n.content = this.content.cloneNode(true, doc);
        } else if (this.nodeType === 3) n = doc.createTextNode(this.data);
        else if (this.nodeType === 8) n = doc.createComment(this.data);
        else n = doc.createDocumentFragment();
        if (deep) for (const c of this.childNodes) n.appendChild(c.cloneNode(true, doc));
        return n;
    }
}
function adopt(n, doc) { n.ownerDocument = doc; for (const c of n.childNodes) adopt(c, doc); }

class Element extends Node {
    constructor(doc, tag) {
        super(doc, 1); this.tagName = tag.toLowerCase(); this.attributes = []; this.style = {}; this.listeners = {};
        this.classList = { add: (c) => { const v = (this.getAttribute('class') || '').split(/\s+/).filter(Boolean); if (!v.includes(c)) v.push(c); this.setAttribute('class', v.join(' ')); } };
    }
    getAttribute(k) { const a = this.attributes.find((x) => x.name === k); return a ? a.value : null; }
    hasAttribute(k) { return this.getAttribute(k) !== null; }
    setAttribute(k, v) {
        k = String(k).toLowerCase();
        const a = this.attributes.find((x) => x.name === k);
        if (a) a.value = String(v); else this.attributes.push({ name: k, value: String(v) });
    }
    removeAttribute(k) { this.attributes = this.attributes.filter((x) => x.name !== k); }
    get id() { return this.getAttribute('id') || ''; }
    set id(v) { this.setAttribute('id', v); }
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
    querySelectorAll(sel) {
        const out = [], tag = sel.toLowerCase();
        (function walk(n) { for (const c of n.childNodes) { if (c.nodeType === 1 && c.tagName === tag) out.push(c); walk(c); } })(this);
        return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

class Document extends Node {
    constructor() { super(null, 9); this.ownerDocument = null; this.defaultView = { DOMParser }; this.body = this.createElement('body'); this.activeElement = null; this.listeners = {}; }
    createElement(t) { return new Element(this, t); }
    createTextNode(s) { const n = new Node(this, 3); n.data = String(s); return n; }
    createComment(s) { const n = new Node(this, 8); n.data = String(s); return n; }
    createDocumentFragment() { return new Node(this, 11); }
    importNode(n, deep) { return n.cloneNode(deep, this); }
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
    querySelector(sel) { return this.body.querySelector(sel); }
    getElementById(id) {
        let hit = null;
        (function walk(n) { for (const c of n.childNodes) { if (hit) return; if (c.nodeType === 1 && c.id === id) hit = c; else walk(c); } })(this.body);
        return hit;
    }
}

// Parses markup the way the HTML parser does for well-formed templates.
// <template> children go into its content fragment.
class DOMParser {
    parseFromString(src) {
        const doc = new Document();
        const stack = [doc.body];
        const top = () => { const t = stack[stack.length - 1]; return t.content || t; };
        const re = /<!--([\s\S]*?)-->|<\/([a-zA-Z][\w-]*)\s*>|<([a-zA-Z][\w-]*)((?:\s+[^\s"'>\/=]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*)\s*\/?>|([^<]+|<)/g;
        let m;
        while ((m = re.exec(src))) {
            if (m[1] !== undefined) top().appendChild(doc.createComment(m[1]));
            else if (m[2]) {
                const t = m[2].toLowerCase();
                const at = stack.map((e) => e.tagName).lastIndexOf(t);
                if (at > 0) stack.length = at;
            } else if (m[3]) {
                const el = doc.createElement(m[3]);
                const ar = /([^\s"'>\/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
                let a;
                while ((a = ar.exec(m[4]))) {
                    if (!el.hasAttribute(a[1].toLowerCase())) el.setAttribute(a[1], decode(a[2] ?? a[3] ?? a[4] ?? ''));
                }
                if (el.tagName === 'template') el.content = doc.createDocumentFragment();
                top().appendChild(el);
                if (!VOID.has(el.tagName)) stack.push(el);
            } else top().appendChild(doc.createTextNode(decode(m[5])));
        }
        return doc;
    }
}

function escText(s) { return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\u00a0/g, '&nbsp;'); }
function serialize(n) {
    if (n.nodeType === 3) return escText(n.data);
    if (n.nodeType === 8) return '<!--' + n.data + '-->';
    const inner = n.childNodes.map(serialize).join('');
    if (n.nodeType !== 1) return inner;
    const attrs = n.attributes.map((a) => ' ' + a.name + '="' + escText(a.value).replace(/"/g, '&quot;') + '"').join('');
    return '<' + n.tagName + attrs + '>' + (VOID.has(n.tagName) ? '' : inner + '</' + n.tagName + '>');
}

module.exports = { Document, DOMParser, serialize };
