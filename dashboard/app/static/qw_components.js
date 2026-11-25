/* QuotaWarden UI components: account search combobox and virtual lists.
 * UMD: module.exports in node (unit tests), window.QW in the browser.
 * No dependencies. Markup is written only through setSafeHTML(el, html`...`),
 * which parses only the templates' literal text and inserts every
 * interpolated value as a text node or attribute value through the DOM.
 */
(function (root, factory) {
    'use strict';
    if (typeof module === 'object' && module.exports) module.exports = factory();
    else root.QW = factory();
}(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    var ACCOUNT_ID_RE = /^\d{12}$/;
    var HEALTH = { access: 'Access problem', critical: 'Critical', warning: 'Warning', attention: 'Needs action', ok: 'Healthy' };

    function esc(v) {
        return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    // SafeHtml: a template built by html``. It keeps the template's literal
    // strings and its ${values} apart; values are never parsed as markup. The
    // constructor needs a token private to this module, so no other code can
    // wrap an arbitrary string as markup.
    var TOKEN = {};
    function SafeHtml(token, strings, values) {
        if (token !== TOKEN) throw new TypeError('SafeHtml values are made only by the html tag');
        this.strings = strings;
        this.values = values;
        Object.freeze(this);
    }

    function htmlPart(v) {
        if (v instanceof SafeHtml) return v.toString();
        if (Array.isArray(v)) return v.map(htmlPart).join('');
        if (v == null || v === false) return '';
        return esc(String(v));
    }
    // The escaped markup, for tests and debugging. The page is never built from it.
    SafeHtml.prototype.toString = function () {
        var s = this.strings, out = s[0];
        for (var i = 1; i < s.length; i++) out += htmlPart(this.values[i - 1]) + s[i];
        return out;
    };

    // Tagged template: the literal parts are markup, every ${value} is text
    // unless it is itself SafeHtml (or an array of values).
    function html(strings) {
        return new SafeHtml(TOKEN, strings, Array.prototype.slice.call(arguments, 1));
    }

    // Inlines nested SafeHtml and arrays, so a template may open a tag that a
    // later one closes. lits holds only literal template text; vals holds the
    // plain values, one between each pair of lits. null, undefined, false and
    // '' are dropped.
    function flatten(v, out) {
        if (v instanceof SafeHtml) {
            out.lits[out.lits.length - 1] += v.strings[0];
            for (var i = 1; i < v.strings.length; i++) {
                flatten(v.values[i - 1], out);
                out.lits[out.lits.length - 1] += v.strings[i];
            }
        } else if (Array.isArray(v)) {
            for (var j = 0; j < v.length; j++) flatten(v[j], out);
        } else if (v != null && v !== false && v !== '') {
            // '' adds nothing, so it opens no slot: `${c ? html` checked` : ''}`
            // is valid in tag position.
            out.vals.push(String(v));
            out.lits.push('');
        }
    }

    // Joins the literal text with a marker at each value: a comment where the
    // value is text content, qw$N$ where it sits inside a quoted attribute
    // value. Any other position (tag or attribute name, unquoted attribute,
    // comment, <script>/<style>/<textarea>/<title>) throws.
    var RAW = { script: 1, style: 1, textarea: 1, title: 1, template: 1, iframe: 1, noscript: 1, xmp: 1 };
    var SLOT = /qw\$(\d+)\$/g;
    function markTemplate(lits) {
        var out = '', st = 'text', quote = '', tag = '', raw = '';
        for (var i = 0; i < lits.length; i++) {
            var s = lits[i];
            if (s.indexOf('qw$') >= 0) throw new Error('html``: template text may not contain qw$');
            for (var k = 0; k < s.length; k++) {
                var c = s.charAt(k);
                if (st === 'text') {
                    if (c === '<') {
                        if (s.substr(k, 4) === '<!--') { st = 'comment'; k += 3; } else if (/[a-zA-Z\/!?]/.test(s.charAt(k + 1))) {
                            var m = /^<\/?([a-zA-Z][\w-]*)?/.exec(s.slice(k));
                            tag = m && m[1] ? m[1].toLowerCase() : '';
                            if (s.charAt(k + 1) === '/') tag = '';
                            st = 'tag';
                        } else if (k === s.length - 1 && i < lits.length - 1) {
                            throw new Error('html``: a value may not start a tag');
                        }
                    }
                } else if (st === 'comment') {
                    if (s.substr(k, 3) === '-->') { st = 'text'; k += 2; }
                } else if (st === 'raw') {
                    if (s.substr(k, raw.length + 2).toLowerCase() === '</' + raw) { st = 'tag'; tag = ''; }
                } else if (quote) {
                    if (c === quote) quote = '';
                } else if (c === '"' || c === "'") {
                    quote = c;
                } else if (c === '>') {
                    if (RAW[tag]) { st = 'raw'; raw = tag; } else st = 'text';
                }
            }
            if (i === lits.length - 1) break;
            if (st === 'text') out += s + '<!--qw$' + i + '$-->';
            else if (st === 'tag' && quote) out += s + 'qw$' + i + '$';
            else throw new Error('html``: a value must be text content or inside a quoted attribute value');
        }
        return out + lits[lits.length - 1];
    }

    // Parsed templates, by marked markup. Only literal template text is parsed.
    var cache = new Map(), CACHE_MAX = 64;
    function parsed(marked, view) {
        var frag = cache.get(marked);
        if (frag) return frag;
        var Parser = (view && view.DOMParser) || (typeof DOMParser !== 'undefined' ? DOMParser : null);
        if (!Parser) throw new Error('setSafeHTML needs DOMParser');
        var doc = new Parser().parseFromString('<template>' + marked + '</template>', 'text/html');
        frag = doc.querySelector('template').content;
        if (cache.size >= CACHE_MAX) cache.delete(cache.keys().next().value);
        cache.set(marked, frag);
        return frag;
    }

    // Puts the values into a fresh copy of the parsed template: comment
    // markers become text nodes, attribute markers become attribute text.
    function fill(node, vals, doc, seen) {
        var kids = Array.prototype.slice.call(node.childNodes);
        for (var i = 0; i < kids.length; i++) {
            var n = kids[i];
            if (n.nodeType === 8) {
                var m = /^qw\$(\d+)\$$/.exec(n.data);
                if (m) { node.replaceChild(doc.createTextNode(vals[+m[1]]), n); seen.n++; }
            } else if (n.nodeType === 1) {
                var attrs = Array.prototype.slice.call(n.attributes);
                for (var a = 0; a < attrs.length; a++) {
                    var name = attrs[a].name, val = attrs[a].value;
                    if (name.indexOf('qw$') >= 0) throw new Error('html``: a value may not be an attribute name');
                    if (val.indexOf('qw$') < 0) continue;
                    if (/^on/i.test(name)) throw new Error('html``: no values in event handler attributes');
                    n.setAttribute(name, val.replace(SLOT, function (_, idx) { seen.n++; return vals[+idx]; }));
                }
                fill(n, vals, doc, seen);
            }
        }
    }

    // The only way the dashboard writes markup. A SafeHtml value is built as
    // DOM: the literal template text is parsed, each value is inserted as a
    // text node or attribute value, never as markup. Anything else is text.
    function setSafeHTML(el, v) {
        if (!(v instanceof SafeHtml)) {
            el.textContent = String(v == null ? '' : v);
            return;
        }
        var parts = { lits: [''], vals: [] };
        flatten(v, parts);
        var doc = el.ownerDocument;
        var frag = doc.importNode(parsed(markTemplate(parts.lits), doc.defaultView), true);
        var seen = { n: 0 };
        fill(frag, parts.vals, doc, seen);
        if (seen.n !== parts.vals.length) throw new Error('html``: a value sits where the parser dropped it');
        el.textContent = '';
        el.appendChild(frag);
    }

    function words(q) {
        return String(q == null ? '' : q).toLowerCase().split(/\s+/).filter(Boolean);
    }

    // Wraps every match of any word in <mark>. Matching runs on the raw text;
    // each segment (matched or not) is escaped on its own, so markup in the
    // text never becomes markup in the page.
    function highlight(text, ws) {
        text = String(text == null ? '' : text);
        if (!ws || !ws.length || !text) return html`${text}`;
        var lower = text.toLowerCase(), hit = new Array(text.length);
        ws.forEach(function (w) {
            if (!w) return;
            var at = lower.indexOf(w);
            while (at >= 0) {
                for (var k = at; k < at + w.length; k++) hit[k] = true;
                at = lower.indexOf(w, at + w.length);
            }
        });
        var out = [], i = 0;
        while (i < text.length) {
            var on = !!hit[i], j = i;
            while (j < text.length && !!hit[j] === on) j++;
            var seg = text.slice(i, j);
            out.push(on ? html`<mark>${seg}</mark>` : seg);
            i = j;
        }
        return html`${out}`;
    }

    // The last few accounts the user picked, newest first (account IDs only).
    function RecentStore(storage, key, max) {
        this.storage = storage || null;
        this.key = key || 'qw-recent-accounts';
        this.max = max || 5;
    }
    RecentStore.prototype.list = function () {
        var raw;
        try { raw = this.storage ? JSON.parse(this.storage.getItem(this.key) || '[]') : []; } catch (e) { raw = []; }
        if (!Array.isArray(raw)) return [];
        var seen = {}, out = [];
        raw.forEach(function (id) {
            if (typeof id === 'string' && ACCOUNT_ID_RE.test(id) && !seen[id]) { seen[id] = 1; out.push(id); }
        });
        return out.slice(0, this.max);
    };
    RecentStore.prototype.add = function (id) {
        if (typeof id !== 'string' || !ACCOUNT_ID_RE.test(id)) return this.list();
        var next = [id].concat(this.list().filter(function (x) { return x !== id; })).slice(0, this.max);
        try { if (this.storage) this.storage.setItem(this.key, JSON.stringify(next)); } catch (e) { /* storage full or blocked */ }
        return next;
    };
    RecentStore.prototype.clear = function () {
        try { if (this.storage) this.storage.removeItem(this.key); } catch (e) { /* ignore */ }
    };

    // Listbox state without the DOM: results, the active option, open/closed.
    function ComboboxModel(opts) {
        opts = opts || {};
        this.cap = opts.cap || 200;
        this.items = [];
        this.total = 0;
        this.active = -1;
        this.open = false;
    }
    ComboboxModel.prototype.setResults = function (items, total) {
        items = items || [];
        this.items = items.slice(0, this.cap);
        var real = function (list) { return list.filter(function (x) { return x && x.account_id; }).length; };
        this.total = total == null ? real(items) : Math.max(Number(total) || 0, real(this.items));
        this.active = this.items.length ? 0 : -1;
        this.open = true;
    };
    ComboboxModel.prototype.activeItem = function () {
        return this.active >= 0 ? this.items[this.active] || null : null;
    };
    ComboboxModel.prototype.statusText = function () {
        var n = this.items.filter(function (x) { return x && x.account_id; }).length;
        if (!n) return 'No account matches';
        if (this.total > n) return 'Showing ' + n + ' of ' + this.total;
        return n + ' account' + (n === 1 ? '' : 's');
    };
    // Returns what the key did: move, select (with the item), close, open or none.
    ComboboxModel.prototype.keydown = function (key) {
        var n = this.items.length;
        if (key === 'ArrowDown') {
            if (!this.open) { this.open = true; if (this.active < 0 && n) this.active = 0; return { type: 'open' }; }
            if (n) this.active = Math.min(this.active + 1, n - 1);
            return { type: 'move' };
        }
        if (key === 'ArrowUp') {
            if (!this.open) { this.open = true; return { type: 'open' }; }
            if (n) this.active = Math.max(this.active - 1, 0);
            return { type: 'move' };
        }
        if (key === 'Home' && this.open && n) { this.active = 0; return { type: 'move' }; }
        if (key === 'End' && this.open && n) { this.active = n - 1; return { type: 'move' }; }
        if (key === 'Enter') {
            var item = this.open ? this.activeItem() : null;
            if (!item) return { type: 'none' };
            this.open = false;
            return { type: 'select', item: item };
        }
        if (key === 'Escape') {
            var was = this.open;
            this.open = false;
            return { type: was ? 'close' : 'none' };
        }
        return { type: 'none' };
    };

    function healthClass(h) { return HEALTH[h] ? 'h-' + h : 'h-none'; }

    // One line per account: health dot, name · id · customer. role=option.
    function renderOptions(model, ws, idPrefix) {
        idPrefix = idPrefix || 'cbo';
        return html`${model.items.map(function (a, i) {
            var on = i === model.active;
            var head = html`<div role="option" class="cbo-opt${on ? ' on' : ''}" id="${idPrefix + '-' + i}" aria-selected="${on ? 'true' : 'false'}" data-idx="${i}">`;
            if (!a.account_id) return html`${head}<span class="dot h-none"></span><span class="cbo-nm">All accounts</span></div>`;
            var name = a.name || a.account_id, cust = a.customer_name && a.customer_name !== a.account_id ? a.customer_name : '';
            var idPart = name !== a.account_id ? html`<span class="cbo-sep">·</span><span class="mono">${highlight(a.account_id, ws)}</span>` : '';
            var custPart = cust ? html`<span class="cbo-sep">·</span><span class="cbo-cu">${highlight(cust, ws)}</span>` : '';
            return html`${head}<span class="dot ${healthClass(a.health)}" title="${HEALTH[a.health] || 'No data'}"></span><span class="cbo-nm">${highlight(name, ws)}</span>${idPart}${custPart}${a.recent ? html`<span class="cbo-tag">recent</span>` : ''}</div>`;
        })}`;
    }

    function isTyping(el) {
        if (!el) return false;
        var tag = (el.tagName || '').toLowerCase();
        return tag === 'input' || tag === 'textarea' || tag === 'select' || !!el.isContentEditable;
    }

    function debounce(fn, ms) {
        var t = null;
        var d = function () {
            var args = arguments, self = this;
            clearTimeout(t);
            t = setTimeout(function () { t = null; fn.apply(self, args); }, ms);
        };
        d.cancel = function () { clearTimeout(t); t = null; };
        return d;
    }

    // DOM glue. fetchFn(query, signal) resolves to {items, total}; stale
    // requests are aborted. The hidden <select> stays the source of truth for
    // the rest of the page: choosing an account sets its value and fires change.
    function Combobox(input, list, select, fetchFn, opts) {
        opts = opts || {};
        var self = this;
        this.input = input; this.list = list; this.select = select; this.fetchFn = fetchFn;
        this.model = new ComboboxModel({ cap: opts.cap });
        this.recent = opts.recent || null;
        this.status = opts.status || null;
        this.idPrefix = opts.idPrefix || (list.id || 'cbo') + '-o';
        this.words = [];
        this.ctrl = null;
        this.seq = 0;
        this.label = '';
        input.setAttribute('role', 'combobox');
        input.setAttribute('aria-autocomplete', 'list');
        input.setAttribute('aria-expanded', 'false');
        if (list.id) input.setAttribute('aria-controls', list.id);
        list.setAttribute('role', 'listbox');
        list.hidden = true;

        var run = debounce(function () { self.search(input.value); }, opts.debounce == null ? 150 : opts.debounce);
        input.addEventListener('input', run);
        input.addEventListener('focus', function () { input.select(); self.search(input.value === self.label ? '' : input.value); });
        input.addEventListener('keydown', function (e) {
            if (['ArrowDown', 'ArrowUp', 'Enter', 'Escape', 'Home', 'End'].indexOf(e.key) < 0) return;
            if ((e.key === 'Home' || e.key === 'End') && !self.model.open) return;
            var r = self.model.keydown(e.key);
            if (r.type === 'none' && e.key !== 'Enter') return;
            e.preventDefault();
            if (e.key === 'Escape') { e.stopPropagation(); input.value = self.label; input.blur(); }
            if (r.type === 'select') self.choose(r.item);
            else self.render();
        });
        input.addEventListener('blur', function () { self.close(); if (!input.value.trim() && self.select.value) self.choose({ account_id: '' }); else input.value = self.label; });
        // mousedown (not click) so the input keeps focus until the choice is made.
        list.addEventListener('mousedown', function (e) {
            var opt = e.target.closest ? e.target.closest('[data-idx]') : null;
            if (!opt) return;
            e.preventDefault();
            self.choose(self.model.items[Number(opt.getAttribute('data-idx'))]);
        });
        var doc = input.ownerDocument;
        doc.addEventListener('keydown', function (e) {
            if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey || isTyping(e.target)) return;
            e.preventDefault();
            input.focus();
        });
    }
    Combobox.prototype.search = function (q) {
        var self = this, my = ++this.seq;
        if (this.ctrl) this.ctrl.abort();
        this.ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
        this.words = words(q);
        if (this.status) this.status.textContent = 'Searching…';
        return Promise.resolve(this.fetchFn(String(q || '').trim(), this.ctrl ? this.ctrl.signal : undefined)).then(function (res) {
            if (my !== self.seq) return;
            var items = (res && res.items) || [], total = res && res.total;
            if (!self.words.length) {
                var recent = self.recent ? self.recent.list() : [];
                var byId = {};
                items.forEach(function (a) { byId[a.account_id] = a; });
                var top = recent.map(function (id) {
                    var a = byId[id] || { account_id: id, name: id };
                    var copy = {}; Object.keys(a).forEach(function (k) { copy[k] = a[k]; }); copy.recent = true;
                    return copy;
                });
                items = [{ account_id: '' }].concat(top, items.filter(function (a) { return recent.indexOf(a.account_id) < 0; }));
            }
            self.model.setResults(items, total == null ? null : Number(total));
            if (self.input.ownerDocument.activeElement === self.input) self.render();
        }).catch(function (err) {
            if (my !== self.seq || (err && err.name === 'AbortError')) return;
            self.model.setResults([], 0);
            self.render();
            if (self.status) self.status.textContent = 'Search failed. Try again.';
        });
    };
    Combobox.prototype.render = function () {
        var m = this.model;
        setSafeHTML(this.list, html`${renderOptions(m, this.words, this.idPrefix)}${m.open ? html`<div class="cbo-foot" aria-hidden="true">${m.statusText()}</div>` : ''}`);
        this.list.hidden = !m.open;
        this.input.setAttribute('aria-expanded', m.open ? 'true' : 'false');
        if (m.open && m.active >= 0) {
            var id = this.idPrefix + '-' + m.active;
            this.input.setAttribute('aria-activedescendant', id);
            var el = this.list.ownerDocument.getElementById(id);
            if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' });
        } else this.input.removeAttribute('aria-activedescendant');
        if (this.status) this.status.textContent = m.open ? m.statusText() : '';
    };
    Combobox.prototype.close = function () {
        this.model.open = false;
        this.render();
    };
    Combobox.prototype.setValue = function (id, label, fire) {
        var sel = this.select, found = false;
        for (var i = 0; i < sel.options.length; i++) if (sel.options[i].value === id) found = true;
        if (!found) {
            var o = sel.ownerDocument.createElement('option');
            o.value = id; o.textContent = label || id;
            sel.appendChild(o);
        }
        sel.value = id;
        this.label = id ? (label || id) : '';
        this.input.value = this.label;
        if (fire) sel.dispatchEvent(new (sel.ownerDocument.defaultView || window).Event('change', { bubbles: true }));
    };
    Combobox.prototype.choose = function (item) {
        if (!item) return;
        var id = item.account_id || '';
        var label = id ? ((item.name && item.name !== id ? item.name + ' · ' : '') + id) : '';
        if (id && this.recent) this.recent.add(id);
        this.model.open = false;
        this.render();
        var changed = this.select.value !== id;
        this.setValue(id, label, changed);
        if (!changed) this.input.value = this.label;
    };

    // Which rows of a long list to render. heights maps row index -> measured
    // height for rows that differ from defaultHeight (expanded rows); every
    // other row is defaultHeight. Cost is O(rows drawn + measured rows).
    function computeWindow(o) {
        var count = Math.max(0, o.count | 0), d = o.defaultHeight || 40, view = Math.max(0, o.viewportHeight || 0);
        var top = Math.max(0, o.scrollTop || 0), over = o.overscan == null ? 6 : o.overscan, heights = o.heights || {};
        var keys = Object.keys(heights).map(Number).filter(function (k) { return k >= 0 && k < count; }).sort(function (a, b) { return a - b; });
        var h = function (i) { return heights[i] != null ? heights[i] : d; };
        var extra = 0;
        keys.forEach(function (k) { extra += heights[k] - d; });
        var total = count * d + extra;
        if (!count) return { start: 0, end: 0, top: 0, bottom: 0, total: 0 };
        // Find the first visible row and its offset.
        var pos = 0, idx = 0, start = -1, startPos = 0;
        for (var n = 0; n < keys.length && start < 0; n++) {
            var k = keys[n], block = (k - idx) * d;
            if (top < pos + block) { start = idx + Math.floor((top - pos) / d); startPos = pos + (start - idx) * d; break; }
            pos += block; idx = k;
            if (top < pos + h(k)) { start = k; startPos = pos; break; }
            pos += h(k); idx = k + 1;
        }
        if (start < 0) { start = idx + Math.floor((top - pos) / d); startPos = pos + (start - idx) * d; }
        if (start > count - 1) {
            start = count - 1;
            startPos = total - h(count - 1);
        }
        var end = start, y = startPos;
        while (end < count && y < top + view) { y += h(end); end++; }
        if (end === start) end = Math.min(count, start + 1);
        var s0 = Math.max(0, start - over), e0 = Math.min(count, end + over);
        var padTop = startPos;
        for (var i = s0; i < start; i++) padTop -= h(i);
        var drawn = 0;
        for (var j = s0; j < e0; j++) drawn += h(j);
        return { start: s0, end: e0, top: Math.max(0, padTop), bottom: Math.max(0, total - padTop - drawn), total: total };
    }

    // A scrolling container that renders only the rows in view.
    // renderRow(item, index) returns SafeHtml (built with html``); empty and
    // the footer are SafeHtml too. A plain string is shown as text.
    function VirtualList(container, opts) {
        var self = this;
        this.el = container;
        this.rowHeight = opts.rowHeight || 60;
        this.renderRow = opts.renderRow;
        this.onNearEnd = opts.onNearEnd || null;
        this.empty = opts.empty || html``;
        this.overscan = opts.overscan == null ? 6 : opts.overscan;
        this.items = [];
        this.heights = {};
        this.footer = html``;
        container.classList.add('vlist');
        setSafeHTML(container, html`<div class="vl-pad"></div><div class="vl-rows"></div><div class="vl-pad"></div><div class="vl-foot"></div>`);
        this.padTop = container.children[0]; this.rows = container.children[1]; this.padBottom = container.children[2]; this.foot = container.children[3];
        var queued = false;
        container.addEventListener('scroll', function () {
            if (queued) return;
            queued = true;
            (typeof requestAnimationFrame === 'function' ? requestAnimationFrame : setTimeout)(function () { queued = false; self.render(); });
        });
    }
    VirtualList.prototype.setItems = function (items, keepHeights) {
        this.items = items || [];
        if (!keepHeights) this.heights = {};
        this.render();
    };
    VirtualList.prototype.setFooter = function (footer) {
        this.footer = footer || html``;
        setSafeHTML(this.foot, this.footer);
    };
    VirtualList.prototype.render = function (pass) {
        var n = this.items.length;
        if (!n) {
            this.padTop.style.height = '0px'; this.padBottom.style.height = '0px';
            setSafeHTML(this.rows, this.empty);
            return;
        }
        var w = computeWindow({ scrollTop: this.el.scrollTop, viewportHeight: this.el.clientHeight || 600, count: n,
            defaultHeight: this.rowHeight, heights: this.heights, overscan: this.overscan });
        this.padTop.style.height = w.top + 'px';
        this.padBottom.style.height = w.bottom + 'px';
        var rows = [];
        for (var i = w.start; i < w.end; i++) rows.push(html`<div class="vl-row" data-vi="${i}">${this.renderRow(this.items[i], i)}</div>`);
        setSafeHTML(this.rows, html`${rows}`);
        // Measure what was drawn; expanded rows keep their real height.
        var changed = false, kids = this.rows.children;
        for (var k = 0; k < kids.length; k++) {
            var idx = w.start + k, hh = kids[k].offsetHeight;
            if (!hh) continue;
            if (Math.abs(hh - this.rowHeight) > 1) { if (this.heights[idx] !== hh) { this.heights[idx] = hh; changed = true; } }
            else if (this.heights[idx] != null) { delete this.heights[idx]; changed = true; }
        }
        if (changed && !pass) { this.render(true); return; }
        if (this.onNearEnd && w.end >= n - this.overscan) this.onNearEnd();
    };
    VirtualList.prototype.scrollToIndex = function (i) {
        var top = 0;
        for (var k = 0; k < i; k++) top += this.heights[k] != null ? this.heights[k] : this.rowHeight;
        this.el.scrollTop = top;
        this.render();
    };

    // Completeness of a streamed CSV export (docs/dashboard.md): the server
    // writes "#rows,<N>" as the last line of a complete file only after the
    // last row, and "#truncated,<N>,<reason>" when it stops early. A file
    // that ends with neither was cut in transit.
    function exportStatus(text) {
        // Only the tail is read: a full export is about 70 MB.
        var tail = String(text == null ? '' : text).slice(-256).replace(/(\r?\n)+$/, '');
        var last = tail.slice(tail.search(/[^\r\n]*$/));
        if (/^#truncated,/.test(last)) return 'truncated';
        return /^#rows,\d+$/.test(last) ? 'complete' : 'cut';
    }
    return {
        exportStatus: exportStatus,
        esc: esc, html: html, SafeHtml: SafeHtml, setSafeHTML: setSafeHTML, words: words, highlight: highlight, RecentStore: RecentStore, ComboboxModel: ComboboxModel,
        renderOptions: renderOptions, Combobox: Combobox, computeWindow: computeWindow, VirtualList: VirtualList,
        debounce: debounce, isTyping: isTyping, ACCOUNT_ID_RE: ACCOUNT_ID_RE
    };
}));
