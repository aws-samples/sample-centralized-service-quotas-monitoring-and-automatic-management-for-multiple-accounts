/* QuotaWarden dashboard.
 * Uses the internal APIs (/api/v1/quotawarden-internal) with the Cognito session cookie.
 * Every page loads its own data, one paged request at a time (no per-account
 * requests from the browser); long lists render only the rows in view
 * (QW.VirtualList from qw_components.js).
 * CSP: script-src 'self', so no inline handlers; every click goes through the
 * delegated handler at the bottom (data-go, data-action, data-menu).
 */
(function () {
    'use strict';
    // URL prefix (the API Gateway stage, /prod) from <html data-root>.
    var ROOT = document.documentElement.getAttribute('data-root') || '';
    var BASE = ROOT + '/api/v1/quotawarden-internal';
    var QW = window.QW;
    var html = QW.html, setSafeHTML = QW.setSafeHTML;
    var $ = function (s) { return document.querySelector(s); };
    var $$ = function (s) { return Array.prototype.slice.call(document.querySelectorAll(s)); };

    // ------------------------------------------------------------------ state
    var S = {
        me: { user: '', groups: [], is_admin: false, loaded: false },
        summary: null, thresholds: { watch: 70, warning: 80, critical: 95 }, regionsList: [],
        acc: {}, regions: {}, pending: {}, scan: {}, assess: {}, assessPage: {}, knownServices: {},
        ovEvents: null, ovTop: null, subs: null, rel: {},
        F: { account: '', region: '', search: '' },
        openAcc: {}, accTab: {}, amSel: {}, regOpen: {}, covOpen: {}, sel: {},
        aStatus: '', covF: '', recF: '', drawer: '', collectPoll: null
    };

    // ---------------------------------------------------------------- helpers
    function fmt(n) { return n == null || n === '' || isNaN(Number(n)) ? '–' : Number(n).toLocaleString('en-US'); }
    function hasPct(v) { return v !== null && v !== undefined && v !== '' && !isNaN(parseFloat(v)); }
    function pct(q) { return hasPct(q.utilization_pct) ? Math.round(parseFloat(q.utilization_pct)) : null; }
    function when(iso) {
        if (!iso) return '–';
        var d = new Date(iso); if (isNaN(d)) return iso;
        return d.toLocaleString([], { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    }
    function ago(iso) {
        if (!iso) return '–';
        var s = (Date.now() - new Date(iso).getTime()) / 1000; if (isNaN(s)) return '–';
        if (s < 90) return 'just now'; if (s < 3600) return Math.round(s / 60) + ' min ago';
        if (s < 86400) return Math.round(s / 3600) + ' h ago'; return Math.round(s / 86400) + ' days ago';
    }
    var LV = { critical: ['Critical', 'var(--crit)'], warning: ['Warning', 'var(--warn)'], watch: ['Watch', 'var(--watch)'], ok: ['OK', 'var(--ok)'], unknown: ['No data', 'var(--grey)'] };
    function lvl(q) {
        if (LV[q.level]) return q.level;
        var p = pct(q), t = S.thresholds;
        if (p == null) return 'unknown';
        return p >= t.critical ? 'critical' : p >= t.warning ? 'warning' : p >= t.watch ? 'watch' : 'ok';
    }
    function hot(l) { return l === 'critical' || l === 'warning'; }
    // Markup helpers return SafeHtml (QW.html); text helpers (fmt, when, ago,
    // pct) return plain strings that html escapes where they are used.
    function dot(color, filled) {
        return html`<span class="dot" style="background:${filled ? color : 'transparent'};${filled ? '' : 'box-shadow:inset 0 0 0 1.5px var(--grey)'}"></span>`;
    }
    function bar(w, c) { return html`<div class="track"><i style="width:${Math.max(0, Math.min(w, 100))}%;background:${c}"></i></div>`; }
    function toast(msg, kind) {
        var t = document.createElement('div'); t.className = 'toast ' + (kind || ''); t.textContent = msg;
        $('#toasts').appendChild(t); setTimeout(function () { t.remove(); }, 5200);
    }
    function csrfToken() {
        var m = document.cookie.match(/(?:^|;\s*)qw_csrf=([^;]*)/);
        return m ? decodeURIComponent(m[1]) : '';
    }
    function api(path, opts) {
        opts = opts || {};
        var method = opts.method || 'GET', headers = { 'Content-Type': 'application/json' };
        // Session-bound CSRF token: the server compares the header with the session.
        if (method !== 'GET' && method !== 'HEAD') headers['X-QW-CSRF'] = csrfToken();
        var init = { method: method, headers: headers, credentials: 'same-origin' };
        if (opts.signal) init.signal = opts.signal;
        if (opts.body !== undefined) init.body = JSON.stringify(opts.body);
        return fetch(BASE + path, init).then(function (r) {
            if (r.status === 401) { window.location.href = ROOT + '/'; throw new Error('Signed out'); }
            return r.json().catch(function () { return {}; }).then(function (d) { d.__status = r.status; d.__ok = r.ok; return d; });
        });
    }
    function errMsg(d, fallback) { return (d && d.error && d.error.message) || (d && typeof d.message === 'string' && d.message) || fallback; }
    function enc(v) { return encodeURIComponent(v); }
    function qs(o) {
        var p = new URLSearchParams();
        Object.keys(o).forEach(function (k) { if (o[k] !== '' && o[k] != null) p.set(k, o[k]); });
        var s = p.toString(); return s ? '?' + s : '';
    }
    // Rows are referenced from the DOM by a small id (data-quota, data-event,
    // data-record), never by their position in some global array.
    var REFS = {}, refSeq = 0;
    function ref(o) { if (!o.__r) { o.__r = ++refSeq; REFS[o.__r] = o; } return o.__r; }
    function deref(id) { return REFS[id] || null; }

    function remember(a) { if (a && a.account_id) S.acc[a.account_id] = a; return a; }
    function accName(id, fallback) { var a = S.acc[id]; return a ? (a.name || id) : (fallback || id); }
    function custName(a) { return a.tenant_name || (a.customer_name && a.customer_name !== a.account_id ? a.customer_name : '') || ''; }
    function accessProblem(a) {
        if (a.access_status && a.access_status !== 'ok') return a.access_error || 'Access revoked or expired';
        return '';
    }
    // Admin-only controls: viewers get them disabled with a tooltip.
    function adm(title) {
        if (S.me.is_admin) return html` data-admin${title ? html` title="${title}"` : ''}`;
        return html` data-admin disabled title="Admins only"`;
    }
    function applyRole() {
        var admin = S.me.is_admin;
        $$('[data-admin]').forEach(function (el) {
            if (el.dataset.title === undefined) el.dataset.title = el.title || '';
            el.disabled = !admin;
            el.title = admin ? el.dataset.title : 'Admins only';
        });
        $('#viewerNote').hidden = !S.me.loaded || admin;
    }

    // ------------------------------------------------------------------ pager
    // One paged list per page: {items, next, total, loading}. ensure() loads
    // the first page when the filters changed; more() loads the next page.
    function Pager(path, paramsFn, opts) {
        this.path = path; this.paramsFn = paramsFn; this.key = opts.key || 'items'; this.limit = opts.limit;
        this.onUpdate = opts.onUpdate;
        this.items = []; this.next = null; this.total = null; this.loading = false; this.loaded = false;
        this.error = ''; this.raw = null; this.sig = null; this.gen = 0;
    }
    Pager.prototype.params = function () { var o = this.paramsFn(); o.limit = this.limit; return o; };
    Pager.prototype.reset = function () {
        this.gen++;
        this.items.forEach(function (o) { if (o.__r) delete REFS[o.__r]; });
        this.items = []; this.next = null; this.total = null; this.loading = false; this.loaded = false; this.error = ''; this.raw = null; this.sig = null;
    };
    Pager.prototype.ensure = function () {
        var o = this.params(), sig = qs(o);
        if (sig === this.sig && (this.loaded || this.loading)) return;
        this.reset(); this.sig = sig; this.fetch(o, 0);
    };
    Pager.prototype.reload = function () { this.sig = null; this.ensure(); };
    Pager.prototype.more = function () {
        if (this.loading || !this.next) return;
        var o = this.params(); o.next = this.next; this.fetch(o, 0);
    };
    Pager.prototype.fetch = function (o, tries) {
        var self = this, gen = this.gen;
        this.loading = true; this.onUpdate();
        api(this.path + qs(o)).then(function (d) {
            if (gen !== self.gen) return;
            self.loading = false; self.loaded = true;
            if (!d.__ok) { self.error = errMsg(d, 'Could not load this list'); self.onUpdate(); return; }
            var rows = d[self.key] || [];
            self.items = self.items.concat(rows); self.next = d.next || null; self.raw = d; self.error = '';
            if (d.total != null) self.total = d.total;
            // A page that hit the server's read budget can come back short.
            if (d.partial && self.next && rows.length < 10 && tries < 4) { var n = self.params(); n.next = self.next; self.fetch(n, tries + 1); return; }
            self.onUpdate();
        }).catch(function (err) {
            if (gen !== self.gen) return;
            self.loading = false; self.loaded = true; self.error = err.message || 'Network error'; self.onUpdate();
        });
    };
    Pager.prototype.footer = function (noun) {
        if (this.error) return html`<span class="err">${this.error}</span> <button class="link" data-action="retry" data-v="${this.name}">Try again</button>`;
        var n = this.items.length;
        var txt = 'Showing ' + fmt(n) + (this.total != null ? ' of ' + fmt(this.total) : '') + ' ' + noun;
        if (this.loading) return html`${txt} · loading…`;
        return html`${txt}${this.next ? html` · <button class="link" data-action="more" data-v="${this.name}">Load more</button>` : ''}`;
    };

    var UTIL_LEVELS = { '': '', critical: 'critical', warning: 'critical,warning', warning_only: 'warning', watch: 'watch', ok: 'ok', '0': '' };
    var P = {
        accounts: new Pager('/accounts', function () {
            return { q: S.F.account || S.F.search, level: S.aStatus, sort: 'attention' };
        }, { limit: 50, onUpdate: function () { renderAccounts(); } }),
        quotas: new Pager('/quotas', function () {
            return { level: UTIL_LEVELS[$('#qUtil').value] || '', region: S.F.region, service: $('#qService').value,
                q: ($('#qSearch').value || S.F.search).trim(), account_id: S.F.account };
        }, { limit: 100, onUpdate: function () { renderQuotas(); } }),
        records: new Pager('/records', function () {
            return { path_status: S.recF, account_id: S.F.account };
        }, { limit: 100, onUpdate: function () { renderRecords(); } }),
        events: new Pager('/events', function () {
            return { account_id: S.F.account, region: S.F.region };
        }, { limit: 100, onUpdate: function () { renderEvents(); } }),
        coverage: new Pager('/coverage', function () {
            return { status: S.covF || 'all', account_id: S.F.account };
        }, { limit: 50, key: 'accounts', onUpdate: function () { renderCoverage(); } })
    };
    Object.keys(P).forEach(function (k) { P[k].name = k; });

    var VL = {};
    function vlist(id, rowHeight, renderRow, pager, empty) {
        if (!VL[id]) VL[id] = new QW.VirtualList($('#' + id), { rowHeight: rowHeight, renderRow: renderRow, empty: empty,
            onNearEnd: function () { if (pager.loaded && !pager.error) pager.more(); } });
        return VL[id];
    }

    // --------------------------------------------------------- confirm / rename
    function confirmBox(title, text, yes, danger) {
        $('#dTitle').textContent = title; $('#dText').textContent = text; $('#dYes').textContent = yes || 'Confirm';
        $('#dYes').className = 'btn ' + (danger ? 'danger' : 'pri');
        $('#dialog').classList.add('on'); $('#scrim').classList.add('on');
        return new Promise(function (res) {
            $('#dYes').onclick = function () { closeAll(); res(true); };
            $('#dNo').onclick = function () { closeAll(); res(false); };
        });
    }
    function renameBox(title, current, o) {
        o = o || {};
        $('#rnTitle').textContent = title; $('#rnInput').value = current || '';
        $('#rnHint').textContent = o.hint || 'Leave empty to use the default name.';
        $('#rnInput').maxLength = o.max || 100; $('#rnInput').placeholder = o.placeholder || '';
        $('#rnYes').textContent = o.yes || 'Save';
        $('#renameDlg').classList.add('on'); $('#scrim').classList.add('on'); setTimeout(function () { $('#rnInput').focus(); }, 50);
        return new Promise(function (res) {
            $('#rnYes').onclick = function () { var v = $('#rnInput').value.trim(); closeAll(); res(v); };
            $('#rnNo').onclick = function () { closeAll(); res(null); };
        });
    }
    function closeAll() { ['#dialog', '#renameDlg', '#drawer', '#bulkDlg', '#scrim'].forEach(function (s) { $(s).classList.remove('on'); }); S.drawer = ''; }
    function openDrawer(key, markup) {
        S.drawer = key; setSafeHTML($('#drawer'), markup);
        $('#drawer').classList.add('on'); $('#scrim').classList.add('on');
    }

    // -------------------------------------------------------------- navigation
    var TITLES = { overview: 'Overview', accounts: 'Accounts', quotas: 'Quota utilization', coverage: 'Scan coverage', events: 'Health events', records: 'Quota records', notifications: 'Notifications' };
    var UTIL_LBL = { critical: 'Critical', warning: 'Warning or Critical', warning_only: 'Warning only', watch: 'Watch', ok: 'OK', '0': 'Any usage' };
    var current = 'overview', trail = [];
    function show(page, util) {
        current = page;
        $$('.nav[data-page]').forEach(function (n) { n.classList.toggle('on', n.dataset.page === page); });
        $$('.page').forEach(function (p) { p.classList.toggle('on', p.id === 'p-' + page); });
        var home = page === 'overview';
        $('#crumbHome').style.display = home ? 'none' : ''; $('#crumbSep').style.display = home ? 'none' : '';
        $('#crumb').textContent = TITLES[page]; $('#backBtn').classList.toggle('on', !home);
        if (util !== undefined) $('#qUtil').value = UTIL_LEVELS[util] !== undefined ? (util === '0' ? '' : util) : '';
        var u = $('#qUtil').value, showCtx = page === 'quotas' && u;
        $('#ctx').classList.toggle('on', !!showCtx); if (showCtx) $('#ctxTxt').textContent = 'Showing: ' + UTIL_LBL[u];
        window.scrollTo(0, 0);
        loadView(page);
    }
    function go(page, util) {
        if (page === current && util === undefined) return;
        trail.push(current); history.pushState({ page: page, util: util }, '', '#' + page); show(page, util);
    }
    function goBack() { if (trail.length) history.back(); else { show('overview'); history.replaceState({ page: 'overview' }, '', '#overview'); } }
    window.addEventListener('popstate', function (e) { trail.pop(); var st = e.state || { page: 'overview' }; show(st.page, st.util); });

    // ------------------------------------------------------------------ loading
    // Overview: summary + the latest events (+ the account's top quotas when one
    // account is selected). Every other page: one paged request.
    function loadView(page) {
        if (page === 'overview') { loadOverview(); return; }
        if (page === 'notifications') { if (!S.subs) loadSubs(); return; }
        if (P[page]) { P[page].ensure(); renderPage(page); }
    }
    function loadMe() {
        return api('/me').then(function (d) {
            if (d.__ok) S.me = { user: d.user || '', groups: d.groups || [], is_admin: d.is_admin === true, loaded: true };
            else S.me.loaded = true;
            if (S.me.user) { $('#userName').textContent = S.me.user; $('#avatar').textContent = String(S.me.user).slice(0, 2).toUpperCase(); }
            applyRole(); renderPage(current);
        }).catch(function () { S.me.loaded = true; applyRole(); });
    }
    function loadSummary() {
        return api('/summary').then(function (d) {
            if (!d.__ok) throw new Error(errMsg(d, 'summary ' + d.__status));
            S.summary = d;
            if (d.thresholds) S.thresholds = d.thresholds;
            (d.needs_attention || []).forEach(remember);
            S.regionsList = d.regions || [];
            renderFresh(d.freshness, d.last_collection); fillRegions(); renderNav();
            if (current === 'overview') renderOverview(); else renderPage(current);
            return d;
        }).catch(function (err) { toast('Could not load the summary: ' + err.message, 'err'); renderOverview(); });
    }
    function loadOverview() {
        var f = { limit: 4, account_id: S.F.account, region: S.F.region };
        api('/events' + qs(f)).then(function (d) { S.ovEvents = d.__ok ? d.items || [] : []; renderOverview(); });
        if (S.F.account) {
            api('/quotas' + qs({ account_id: S.F.account, level: 'critical,warning', region: S.F.region, limit: 10 }))
                .then(function (d) { S.ovTop = d.__ok ? d.items || [] : []; renderOverview(); });
        } else S.ovTop = null;
        renderOverview();
    }
    function refreshAll() {
        Object.keys(P).forEach(function (k) { P[k].reset(); });
        S.regions = {}; S.scan = {}; S.assess = {}; S.subs = null;
        loadSummary(); loadView(current);
    }
    function renderFresh(f, last) {
        var st = (f && f.status) || (last ? 'fresh' : 'never'), txt;
        if (st === 'never') txt = 'No collection yet';
        else txt = 'Collected ' + ago(last) + (f && f.cycle_status === 'partial' ? ' · partial' : '');
        $('#fresh').textContent = txt;
        $('#freshDot').style.background = f && f.stale ? 'var(--crit)' : (f && f.cycle_status === 'partial') ? 'var(--warn)' : 'var(--ok)';
        $('#freshWrap').title = (last ? 'Last successful collection: ' + when(last) : '') + (f && f.stale ? ' — data is stale' : '') +
            (f && (f.cycle_issues || []).length ? '. Last cycle issues: ' + f.cycle_issues.join('; ') : '');
    }
    function fillRegions() {
        var rsel = $('#fRegion'), rcur = S.F.region;
        setSafeHTML(rsel, html`<option value="">All regions</option>${S.regionsList.slice().sort().map(function (r) { return html`<option>${r}</option>`; })}`);
        rsel.value = rcur;
    }
    function fillServices() {
        var ssel = $('#qService'), scur = ssel.value;
        setSafeHTML(ssel, html`<option value="">Service: all</option>${Object.keys(S.knownServices).sort().map(function (x) {
            return html`<option value="${x}">${S.knownServices[x]}</option>`;
        })}`);
        ssel.value = scur;
    }
    function loadSubs() {
        return api('/notifications/subscriptions').then(function (d) { S.subs = d; renderSubs(); });
    }

    // ----------------------------------------------------------------- overview
    function portfolio() { return (S.summary && S.summary.portfolio) || {}; }
    function renderOverview() {
        var sm = S.summary, pf = portfolio(), acct = S.F.account ? S.acc[S.F.account] : null;
        var nAcc = Number(pf.accounts || 0), attn = Number(sm && sm.needs_attention_total || 0);
        var mode = sm ? sm.mode : '';
        setSafeHTML($('#ovSub'), !sm ? html`Loading…` : S.F.account
            ? html`Account <b>${accName(S.F.account)}</b> (${S.F.account}). Totals below are for this account where shown.`
            : html`What needs your attention across <b>${fmt(nAcc)}</b> account${nAcc === 1 ? '' : 's'}.`);
        var MODE = { observe: html`<b>Observe mode.</b> QuotaWarden watches and reports, but changes nothing in customer accounts. Automatic Management changes run only when you click them on an account.`,
            notify_only: html`<b>Notify only mode.</b> QuotaWarden turns on Automatic Management in notification mode where it is not configured.`,
            notify_and_adjust: html`<b>Notify and adjust mode.</b> QuotaWarden turns on Automatic Management in Notify and adjust mode where it is not configured.` };
        if (MODE[mode]) { $('#modeBanner').style.display = ''; setSafeHTML($('#modeText'), MODE[mode]); } else $('#modeBanner').style.display = 'none';

        var n = acct ? acct.counts || {} : pf.quotas_by_level || {};
        var access = (sm && sm.needs_attention || []).filter(function (a) { return a.health === 'access'; });
        setSafeHTML($('#kAcc'), html`${fmt(nAcc)}<small>${attn ? fmt(attn) + ' need attention' : 'all healthy'}</small>`);
        $('#kAccF').textContent = access.length ? access.length + (access.length >= 20 ? '+' : '') + ' with an access problem' : '';
        setSafeHTML($('#kAtt'), html`${fmt(n.critical || 0)}<small>critical</small>`);
        $('#kAttF').textContent = fmt(n.warning || 0) + ' warning · ' + fmt(n.watch || 0) + ' watch' + (acct ? ' · this account' : '');
        var nc = Number(n.critical || 0), nw = Number(n.warning || 0), nh = Number(n.watch || 0), t = nc + nw + nh || 1;
        setSafeHTML($('#kAttB'), html`<i style="width:${nc / t * 100}%;background:var(--crit)"></i><i style="width:${nw / t * 100}%;background:var(--warn)"></i><i style="width:${nh / t * 100}%;background:var(--watch)"></i>`);
        var healthy = Math.max(nAcc - attn, 0);
        setSafeHTML($('#kHealthy'), html`${fmt(healthy)}<small>of ${fmt(nAcc)}</small>`);
        $('#kHealthyF').textContent = 'Click to see the accounts';
        setSafeHTML($('#kHealthyB'), nAcc ? html`<i style="width:${healthy / nAcc * 100}%;background:var(--ok)"></i>` : '');
        var rb = pf.records_by_path_status || {};
        var happy = Number(rb.happy_path_in_progress || 0) + Number(rb.happy_path_resolved || 0);
        var waitN = Number(rb.unhappy_path_alert || 0), resN = Number(rb.unhappy_path_resolved || 0), unhappy = waitN + resN, te = happy + unhappy;
        $('#kHappy').textContent = fmt(happy);
        $('#kHappyF').textContent = te ? 'AWS raised the limit · ' + Math.round(happy / te * 100) + '% of quota events' : 'No quota events yet';
        setSafeHTML($('#kHappyB'), te ? html`<i style="width:${happy / te * 100}%;background:var(--ok)"></i>` : '');
        $('#kUnhappy').textContent = fmt(unhappy);
        $('#kUnhappyF').textContent = (waitN ? fmt(waitN) + ' waiting for a manual increase' : 'Nothing waiting for action') + (resN ? ' · ' + fmt(resN) + ' resolved' : '');
        $('#kUnhappy').style.color = waitN ? 'var(--warn)' : '';
        setSafeHTML($('#kUnhappyB'), te ? html`<i style="width:${unhappy / te * 100}%;background:var(--warn)"></i>` : '');

        var att = (S.F.account ? S.ovTop : sm && sm.top_quotas) || [];
        att = att.filter(function (q) { return hot(lvl(q)) && (!S.F.region || q.region === S.F.region); }).slice();
        att.sort($('#attSort').value === 'breach'
            ? function (a, b) { return (a.days_to_breach == null ? 1e9 : a.days_to_breach) - (b.days_to_breach == null ? 1e9 : b.days_to_breach); }
            : function (a, b) { return (pct(b) || 0) - (pct(a) || 0); });
        var loadingTop = !sm || (S.F.account && S.ovTop === null);
        setSafeHTML($('#attList'), loadingTop ? html`<div class="loading">Loading…</div>` : att.length ? html`${att.slice(0, 6).map(function (q) {
            var l = lvl(q), p = pct(q);
            var breach = q.days_to_breach === 0 ? ' · at the limit' : q.days_to_breach != null ? ' · limit in ~' + q.days_to_breach + ' days' : '';
            return html`<div class="att" data-quota="${ref(q)}">${dot(LV[l][1], true)}<div class="n"><b>${shortSvc(q)} · ${q.quota_name}</b><div>${accName(q.account_id, q.account_name)} · ${q.region} · ${fmt(q.value)} of ${fmt(q.limit)}${breach}</div></div>${bar(p, LV[l][1])}<div class="pct">${String(p)}%</div></div>`;
        })}` : html`<div class="empty">No quota is at Warning or Critical.</div>`);

        var counts = { critical: n.critical, warning: n.warning, watch: n.watch, ok: n.ok, unknown: n.no_data };
        var tot = Object.keys(counts).reduce(function (s, k) { return s + Number(counts[k] || 0); }, 0);
        $('#lvlTotal').textContent = fmt(tot) + ' quotas' + (acct ? ' in this account' : '');
        var th = S.thresholds;
        setSafeHTML($('#lvlList'), !sm ? html`<div class="loading">Loading…</div>` : html`${[['critical', 'Critical · ≥' + th.critical + '%', 'critical'], ['warning', 'Warning · ≥' + th.warning + '%', 'warning_only'], ['watch', 'Watch · ≥' + th.watch + '%', 'watch'], ['ok', 'OK', 'ok'], ['unknown', 'No data', '']].map(function (r) {
            var k = r[0], v = Number(counts[k] || 0);
            return html`<div style="margin-bottom:11px;cursor:pointer" data-go="quotas" data-util="${r[2]}"><div style="display:flex;justify-content:space-between;margin-bottom:5px"><span style="display:flex;gap:7px;align-items:center">${dot(LV[k][1], true)}${r[1]}</span><b>${fmt(v)}</b></div>${bar(Math.max(v / (tot || 1) * 100, v ? 2 : 0), LV[k][1])}</div>`;
        })}`);
        var cov = pf.coverage || {}, bad = Number(cov.incomplete || 0);
        setSafeHTML($('#covFoot'), !sm ? '' : bad ? html`<span style="color:var(--warn)">${fmt(bad)} region scan(s) need a look</span> · <button class="link" data-go="coverage">Scan coverage ›</button>` : html`Every region scanned completely.`);

        var checks = [];
        access.slice(0, 5).forEach(function (a) { checks.push(['critical', html`${a.name} (${a.account_id}): ${accessProblem(a)}.`, 'accounts']); });
        if (access.length > 5) checks.push(['critical', (access.length - 5) + ' more account(s) with an access problem.', 'accounts']);
        if (bad) checks.push(['warning', fmt(bad) + ' region scan(s) incomplete or with errors, so some quotas may be missing.', 'coverage']);
        if (waitN) checks.push(['warning', fmt(waitN) + ' quota event(s) need a manual increase request.', 'records']);
        var cs = sm && sm.collect_status || {};
        if (sm && sm.freshness && sm.freshness.cycle_status === 'failed') checks.push(['warning', 'The last collection cycle failed. Check the scheduler logs.', 'overview']);
        if (cs.status === 'pending' || cs.status === 'running') checks.push(['watch', html`A collection is ${cs.status === 'pending' ? 'queued' : 'running'} (requested ${ago(cs.requested_at)}).`, 'overview']);
        setSafeHTML($('#checks'), !sm ? html`<div class="loading">Loading…</div>` : checks.length ? html`${checks.map(function (c) {
            return html`<div class="att" style="grid-template-columns:8px 1fr 60px" data-go="${c[2]}">${dot(LV[c[0]][1], true)}<div>${c[1]}</div><span class="link" style="text-align:right">Open ›</span></div>`;
        })}` : html`<div class="empty">Nothing to check.</div>`);
        var evs = S.ovEvents || [];
        setSafeHTML($('#ovEvents'), S.ovEvents === null ? html`<div class="loading">Loading…</div>` : evs.length ? html`${evs.map(function (e) {
            return html`<div class="att" style="grid-template-columns:1fr" data-event="${ref(e)}"><div class="n"><b>${e.event_type}</b><div>${accName(e.account_id, e.customer_name)} · ${e.region} · ${when(e.timestamp)}</div></div></div>`;
        })}` : html`<div class="empty">No events.</div>`);
    }
    function shortSvc(q) { return (q.service_code || q.service_name || '').toUpperCase().replace(/^AMAZON |^AWS /, ''); }

    // ----------------------------------------------------------------- accounts
    var HEALTH_TXT = { access: ['Access problem', 'var(--crit)'], critical: ['Critical', 'var(--crit)'], warning: ['Warning', 'var(--warn)'], attention: ['Needs action', 'var(--warn)'], ok: ['Healthy', 'var(--ok)'] };
    function utilCell(q, withSub) {
        if (!q || !hasPct(q.utilization_pct)) return html`<span class="hint">No usage data</span>`;
        var p = pct(q), l = lvl(q), c = hot(l) || l === 'watch' ? LV[l][1] : 'var(--grey)';
        var qn = String(q.quota_name || ''), name = qn.length > 34 ? qn.slice(0, 34) + '…' : qn;
        return html`<div class="u2">${bar(p, c)}<b style="color:${hot(l) ? c : 'var(--text)'}">${p}%</b></div>${withSub ? html`<div class="sub">${shortSvc(q)} · ${name}</div>` : ''}`;
    }
    function riskCell(a) {
        var c = a.counts || {};
        if (a.worst_level === 'no_data' && !Number(c.ok || 0)) return html`<span class="hint">No usage data yet</span>`;
        var parts = [];
        if (Number(c.critical)) parts.push(html`<b style="color:var(--crit)">${fmt(c.critical)} critical</b>`);
        if (Number(c.warning)) parts.push(html`<b style="color:var(--warn)">${fmt(c.warning)} warning</b>`);
        if (Number(c.watch)) parts.push(html`<span style="color:var(--watch)">${fmt(c.watch)} watch</span>`);
        return html`${parts.length ? parts.map(function (x, i) { return i ? html` · ${x}` : x; }) : html`<span class="hint">None at risk</span>`}<div class="sub">${a.regions_total ? fmt(a.regions_complete) + ' of ' + fmt(a.regions_total) + ' regions scanned' : 'Not scanned yet'}</div>`;
    }
    var ASEG = [['', 'All', null], ['critical', 'Critical', 'critical'], ['warning', 'Warning', 'warning'], ['watch', 'Watch', 'watch'], ['ok', 'OK', 'ok'], ['no_data', 'No data', 'no_data']];
    function renderAccounts() {
        if (current !== 'accounts') return;
        var pg = P.accounts, by = portfolio().accounts_by_level || {}, filtered = !!(S.F.account || S.F.search);
        setSafeHTML($('#aSeg'), html`${ASEG.map(function (s) {
            var n = filtered ? (S.aStatus === s[0] && pg.total != null ? pg.total : '') : s[2] ? by[s[2]] : portfolio().accounts;
            return html`<button class="${S.aStatus === s[0] ? 'on' : ''}" data-action="aStatus" data-v="${s[0]}">${s[1]}<span>${n === '' || n == null ? '' : fmt(n)}</span></button>`;
        })}`);
        pg.items.forEach(remember);
        var list = vlist('custList', 64, accountRow, pg, '');
        list.empty = html`<div class="empty">${pg.loading || !pg.loaded ? 'Loading…' : pg.error ? pg.error : 'No account matches these filters.'}</div>`;
        fill(list, pg);
        setSafeHTML($('#aCount'), pg.footer('accounts'));
        renderSelInfo();
    }
    function renderSelInfo() {
        var n = Object.keys(S.sel).length;
        $('#aSelInfo').textContent = n ? n + ' selected' : '';
        $('#selAll').checked = n > 0 && P.accounts.items.length > 0 && P.accounts.items.every(function (a) { return S.sel[a.account_id]; });
    }
    function rerenderAccounts() { if (VL.custList) VL.custList.render(); }
    function accountRow(a) {
        var id = a.account_id, h = HEALTH_TXT[a.health] ? a.health : 'ok', st = HEALTH_TXT[h], prob = accessProblem(a);
        var regs = regionsOf(id), amLine = amTxt({ am_status: a.am_status, am_mode: a.am_mode_effective })[0], amSub = '';
        if (regs) {
            var col = regs.filter(function (r) { return r.am_status !== 'not_opted_in'; });
            var on = col.filter(function (r) { return r.am_status === 'enabled' || r.am_status === 'already_enabled'; }).length;
            var enf = col.filter(function (r) { return r.enforce === true; }).length, off = col.filter(function (r) { return /disabled/.test(r.am_status || ''); }).length;
            amLine = on + ' of ' + col.length + ' regions on';
            amSub = [enf ? enf + ' enforced' : '', off ? off + ' turned off' : ''].filter(Boolean).join(' · ');
        }
        var open = !!S.openAcc[id], name = a.name || id, cust = custName(a);
        return html`${[
            html`<div class="acc ${open ? 'open' : ''}" id="acc-${id}"><div class="ar2 acc-g" data-action="toggleAcc" data-id="${id}">`,
            html`<span><input type="checkbox" class="pick" data-pick="${id}"${S.sel[id] ? html` checked` : ''}${adm()} aria-label="Select account"></span><span class="tw">›</span>`,
            html`<div><div class="nm">${name}<button class="edit" data-action="renameAcc" data-id="${id}"${adm('Rename account')}>✎</button></div>`,
            html`<div class="sub tags">${name !== id ? html`<span class="mono">${id}</span>` : ''}${cust ? html`<span>${cust}</span>` : ''}${accTags(a)}</div></div>`,
            html`<div><div>${amLine}</div><div class="sub">${amSub || html`&nbsp;`}</div></div>`,
            html`<div>${prob ? html`<span class="hint">–</span>` : riskCell(a)}</div>`,
            html`<div class="st">${dot(st[1], true)}<span style="color:${h === 'ok' ? 'var(--text)' : st[1]}">${st[0]}</span></div>`,
            html`<span class="ddw"><button class="icon" data-menu="m-${id}" title="Account actions">⋯</button><div class="menu" id="m-${id}">`,
            html`<a href="${BASE}/accounts/${encodeURIComponent(id)}/report" download>⤓ Customer report (HTML)</a>`,
            html`<button data-action="showQuotas" data-id="${id}">▤ Show this account's quotas</button>`,
            html`<button data-action="collectAcc" data-id="${id}"${adm()}>↻ Collect now for this account</button><div class="hr"></div>`,
            html`<button data-action="renameAcc" data-id="${id}"${adm()}>✎ Rename</button>`,
            a.tenant_id ? html`<button data-action="renameTenant" data-id="${a.tenant_id}"${adm()}>✎ Rename customer</button>` : '',
            html`</div></span></div>`,
            html`<div class="acc-b">${prob ? html`<div class="note2"><b>${prob}.</b> QuotaWarden can't reach this account. Check the customer's QuotaWarden-Direct- role, its trust policy and ExternalId; collection resumes on its own. Earlier data is kept.</div>` : open ? accBody(a) : ''}</div></div>`
        ]}`;
    }
    var SUPPORT = { enterprise: ['Enterprise', 'b-ok', 'Receives AWS Health events about Service Quotas'], business: ['Business', 'b-ok', 'Receives AWS Health events about Service Quotas'],
        developer: ['Developer', 'b-dim', 'No AWS Health events about Service Quotas (needs Business or Enterprise)'], basic: ['Basic', 'b-dim', 'No AWS Health events about Service Quotas (needs Business or Enterprise)'] };
    function accTags(a) {
        var lv = String(a.support_level || '').toLowerCase().replace(/ support$/, ''), sp = SUPPORT[lv];
        return html`${sp ? html`<span class="badge ${sp[1]}" title="${sp[2]}">${sp[0]} support</span>` : html`<span class="badge b-dim" title="Support plan not detected yet">Support unknown</span>`}${a.status === 'paused' ? html`<span class="badge b-warn" title="Collection is paused for this account">Paused</span>` : ''}`;
    }
    function accBody(a) {
        var id = a.account_id, tab = S.accTab[id] || 'regions', as = a.assessment || {}, regs = regionsOf(id);
        var col = regs ? regs.filter(function (r) { return r.am_status !== 'not_opted_in'; }).length : null;
        return html`${[
            html`<div class="tabs2"><div class="seg sm">`,
            html`<button class="${tab === 'regions' ? 'on' : ''}" data-action="tab" data-id="${id}" data-v="regions">Regions<span>${regs ? col + ' of ' + regs.length : '…'}</span></button>`,
            html`<button class="${tab === 'am' ? 'on' : ''}" data-action="tab" data-id="${id}" data-v="am">AM coverage<span>${fmt(as.total)}</span></button>`,
            html`<button class="${tab === 'scan' ? 'on' : ''}" data-action="tab" data-id="${id}" data-v="scan">Scan coverage</button></div>`,
            html`<span class="hint ml">Last checked ${when(a.last_checked)}</span></div>`,
            tab === 'regions' ? regionsTab(a) : tab === 'am' ? amTab(a) : scanTab(a)
        ]}`;
    }
    function loadRegions(id) {
        if (S.regions[id] === 'loading') return Promise.resolve();
        S.regions[id] = S.regions[id] || 'loading';
        return api('/accounts/' + encodeURIComponent(id) + '/regions').then(function (d) {
            S.regions[id] = d.__ok ? d.regions || [] : [];
            if (!d.__ok) toast(errMsg(d, 'Could not load the regions'), 'err');
            rerenderAccounts();
        });
    }
    function regionsOf(id) { var r = S.regions[id]; return Array.isArray(r) ? r : null; }
    function amTxt(r) {
        var s = r.am_status || 'unknown', m = (r.am_mode || '').toLowerCase();
        if (s === 'enabled' || s === 'already_enabled') return [m.indexOf('adjust') >= 0 ? 'Notify and adjust' : 'Notify only', 'var(--ok)'];
        if (s === 'disabled_outside_quotawarden') return ['Turned off outside QuotaWarden', 'var(--warn)'];
        if (s === 'disabled') return ['Off', 'var(--grey)'];
        if (s === 'read_only') return ['Read only (role can\'t change AM)', 'var(--warn)'];
        if (s === 'error') return ['Error', 'var(--crit)'];
        if (s === 'not_enabled' || s === 'not_configured') return ['Not configured', 'var(--grey)'];
        if (s === 'unknown') return ['–', 'var(--grey)'];
        return [s.replace(/_/g, ' '), 'var(--grey)'];
    }
    function regionsTab(a) {
        var id = a.account_id, regs = regionsOf(id);
        if (!regs) { loadRegions(id); return html`<div class="loading">Loading regions…</div>`; }
        var readOnly = a.am_mode === 'requires_power_user' || a.am_status === 'read_only';
        var col = regs.filter(function (r) { return r.am_status !== 'not_opted_in' && (!S.F.region || r.region === S.F.region); });
        var opt = regs.filter(function (r) { return r.am_status === 'not_opted_in'; });
        var names = regs.map(function (r) { return r.region; });
        var notCol = (a.enabled_regions || []).filter(function (r) { return names.indexOf(r) < 0; });
        var k1 = id + ':nc', k2 = id + ':oi';
        var out = [
            html`<div class="rsec">Collected regions <span class="cnt">${col.length}</span> <span class="hint">· the regions in RegionAllowlist</span></div>`,
            html`<table class="t2"><thead><tr><th>Region</th><th>Automatic Management</th><th>Enforce <span class="tip" title="If AM is turned off outside QuotaWarden, QuotaWarden turns it back on.">i</span></th><th>Highest utilization</th><th>Scan</th><th></th></tr></thead><tbody>`,
            col.map(function (r) {
                var t = amTxt(r), sm = r.summary || {}, top = sm.top_quota, pend = S.pending[id + '#' + r.region];
                var busy = pend && (pend.status === 'pending' || pend.status === 'running');
                var sub = busy ? html`<span style="color:var(--accent-text)">${pend.action} ${pend.status === 'running' ? 'running' : 'queued'}, waiting for the scheduler…</span>`
                    : r.compliance_status === 'non_compliant' ? html`<span style="color:var(--warn)">Non-compliant</span> · ${r.compliance_annotation || ''}`
                    : '';
                var hotc = t[1] === 'var(--warn)' || t[1] === 'var(--crit)';
                var on = r.am_status === 'enabled' || r.am_status === 'already_enabled', adj = (r.am_mode || '').toLowerCase().indexOf('adjust') >= 0;
                var menu = readOnly ? html`<span class="hint">read only</span>` : busy ? html`<span class="hint">…</span>` : !S.me.is_admin ? html`<span class="hint" title="Admins only">–</span>` : html`${[
                    html`<span class="ddw"><button class="icon" data-menu="r-${id + r.region}" title="Automatic Management actions">⋯</button><div class="menu" id="r-${id + r.region}">`,
                    !on || adj ? html`<button data-action="am" data-id="${id}" data-r="${r.region}" data-v="notify_only"${adm()}>${on ? 'Switch to Notify only' : 'Enable AM: Notify only'}<small>alerts only</small></button>` : '',
                    !on || !adj ? html`<button data-action="am" data-id="${id}" data-r="${r.region}" data-v="notify_and_adjust"${adm()}>${on ? 'Switch to Notify and adjust' : 'Enable AM: Notify and adjust'}<small>AWS can raise limits</small></button>` : '',
                    on ? html`<div class="hr"></div><button class="bad" data-action="am" data-id="${id}" data-r="${r.region}" data-v="disable"${adm()}>Disable AM</button>` : '',
                    html`</div></span>`
                ]}`;
                return html`${[
                    html`<tr><td><div class="rg">${r.region}</div><div class="sub" title="${when(r.last_checked)}">checked ${ago(r.last_checked)}</div></td>`,
                    html`<td><span class="st" title="${r.compliance_annotation || ''}">${dot(t[1], true)}<span style="color:${hotc ? t[1] : 'var(--text)'}">${t[0]}</span></span>${sub ? html`<div class="sub">${sub}</div>` : ''}</td>`,
                    html`<td><button class="toggle ${r.enforce === true ? 'on' : ''}" data-action="enforce" data-id="${id}" data-r="${r.region}"${readOnly ? html` disabled title="Read only"` : adm('Enforce AM in this region')}></button></td>`,
                    html`<td>${top ? utilCell(top, true) : html`<span class="hint">–</span>`}</td>`,
                    html`<td>${scanTxt(r.coverage_status || sm.coverage_status)}</td><td style="text-align:right">${menu}</td></tr>`
                ]}`;
            }),
            html`</tbody></table>`];
        if (notCol.length) out.push(html`<div class="fold ${S.regOpen[k1] ? 'open' : ''}"><button class="fold-h" data-action="fold" data-k="${k1}"><span class="tw">›</span>Enabled on the account, not collected<span class="cnt">${notCol.length}</span><span class="hint ml">QuotaWarden doesn't scan or change these</span></button>`,
            html`<div class="fold-b"><p class="hint" style="margin:2px 0 10px">To collect a region, add it to <b>RegionAllowlist</b> in the parameters file and run deploy.sh. It applies to every account.</p><div class="chips2">${notCol.map(function (r) { return html`<span>${r}</span>`; })}</div></div></div>`);
        if (opt.length) out.push(html`<div class="fold ${S.regOpen[k2] ? 'open' : ''}"><button class="fold-h" data-action="fold" data-k="${k2}"><span class="tw">›</span>Opt-in regions not enabled on the account<span class="cnt">${opt.length}</span><span class="hint ml">the customer must enable them in AWS first</span></button>`,
            html`<div class="fold-b"><div class="chips2 dim">${opt.map(function (r) { return html`<span>${r.region}</span>`; })}</div></div></div>`);
        return html`${out}`;
    }
    function scanTxt(s) {
        if (s === 'complete') return html`<span class="scan-ok" title="Every service in this region was scanned">✓ Complete</span>`;
        if (s === 'incomplete') return html`<span class="badge b-warn" title="Some services could not be scanned; see the Scan coverage tab">Incomplete</span>`;
        if (s === 'failed') return html`<span class="badge b-warn" title="The scan failed; see the Scan coverage tab">Failed</span>`;
        return html`<span class="badge b-dim">Not scanned yet</span>`;
    }
    var GROUPS = [
        ['unmanaged_in_use', 'Unmanaged, in use', 'var(--warn)', html`No usage metric, so AM can't watch it, and the service is used here. Watch these another way.`],
        ['managed_auto_adjust', 'Auto-adjust', 'var(--ok)', html`AM watches usage and AWS can raise the limit.`],
        ['managed_notify_only', 'Notify only', 'var(--watch)', html`AM watches usage; this quota can't be adjusted.`],
        ['unmanaged_unused', 'Unmanaged, not in use', 'var(--grey)', html`No usage metric; the service isn't used in this account.`],
        ['unmanaged_usage_unknown', 'Unmanaged, usage unknown', 'var(--grey)', html`CloudWatch usage could not be read, so in-use is unknown.`]];
    function amTab(a) {
        var id = a.account_id, as = a.assessment || {}, sel = S.amSel[id] || 'unmanaged_in_use', tot = Number(as.total || 0) || 1;
        var g = GROUPS.filter(function (x) { return x[0] === sel; })[0];
        var out = [
            html`<p class="hint" style="margin-bottom:8px">Which quotas Automatic Management can watch in this account. Click a group to see its quotas.</p>`,
            html`<div class="bar" style="height:8px;margin:0 0 12px">${GROUPS.map(function (x) { return html`<i style="width:${Number(as[x[0]] || 0) / tot * 100}%;background:${x[2]}"></i>`; })}</div>`,
            html`<div class="cov">${GROUPS.slice(0, 4).map(function (x) {
                return html`<button class="cv ${sel === x[0] ? 'sel' : ''}" data-action="amSel" data-id="${id}" data-v="${x[0]}"><span class="st">${dot(x[2], true)}${x[1]}</span><div class="n" style="margin-top:6px">${fmt(as[x[0]] || 0)}</div><div class="d">${x[3]}</div></button>`;
            })}</div>`,
            html`<div class="row"><input class="search" data-amsearch="${id}" placeholder="Search quotas or services in this group…" value="${(S.assessPage[id] || {}).q || ''}">`,
            html`<a class="btn ml" href="${BASE}/assessment/${encodeURIComponent(id)}/export?scenario=${encodeURIComponent(sel)}" download>⤓ Export CSV</a></div>`];
        var data = S.assess[id + ':' + sel];
        if (!data || (data.loading && !data.items.length)) { loadAssess(id, sel, 1); out.push(html`<div class="loading">Loading quotas…</div>`); return html`${out}`; }
        var q = ((S.assessPage[id] || {}).q || '').toLowerCase();
        var rows = data.items.filter(function (r) { return !q || ((r.service_name || '') + ' ' + (r.quota_name || '')).toLowerCase().indexOf(q) >= 0; });
        out.push(html`<div class="grp open"><div class="grp-h"><b>${g[1]}</b><span class="why">${g[3]}</span><span class="c">${fmt(data.total)} quotas</span></div><div class="grp-b">`,
            html`<table class="t2"><thead><tr><th>Service</th><th>Quota</th><th>Adjustable</th><th>Usage metric</th></tr></thead><tbody>`,
            rows.length ? rows.map(function (r) {
                return html`<tr><td>${r.service_name || r.service_code}</td><td>${r.quota_name}</td><td style="color:${r.is_adjustable ? 'var(--ok)' : 'var(--dim)'}">${r.is_adjustable ? 'Yes' : 'No'}</td><td style="color:${r.has_usage_metric ? 'var(--ok)' : 'var(--dim)'}">${r.has_usage_metric ? 'Yes' : 'No'}</td></tr>`;
            }) : html`<tr><td colspan="4" class="empty">No quota matches.</td></tr>`,
            html`</tbody></table>`,
            data.items.length < data.total ? html`<div class="pager"><button class="link" data-action="amMore" data-id="${id}">Show 100 more</button><span>${fmt(data.items.length)} of ${fmt(data.total)} loaded · search covers loaded rows; Export CSV has all</span></div>` : '',
            html`</div></div>`);
        return html`${out}`;
    }
    function loadAssess(id, scenario, page) {
        var key = id + ':' + scenario;
        if (S.assess[key] && S.assess[key].loading) return;
        var prev = S.assess[key]; if (prev) prev.loading = true; else S.assess[key] = { items: [], total: 0, page: 0, loading: true };
        api('/assessment/' + encodeURIComponent(id) + '?limit=100&page=' + page + '&scenario=' + encodeURIComponent(scenario)).then(function (d) {
            var cur = S.assess[key];
            cur.items = cur.items.concat(d.assessments || []); cur.total = (d.pagination || {}).total || cur.items.length; cur.page = page; cur.loading = false;
            rerenderAccounts();
        }).catch(function () { S.assess[key].loading = false; toast('Could not load the AM coverage list', 'err'); });
    }
    function scanTab(a) {
        var id = a.account_id, sc = S.scan[id];
        if (!sc) {
            S.scan[id] = 'loading';
            api('/coverage' + qs({ account_id: id, limit: 1 })).then(function (d) {
                S.scan[id] = d.__ok ? ((d.accounts || [])[0] || { regions: [], not_scanned: [] }) : { error: errMsg(d, 'Could not load scan results'), regions: [] };
                rerenderAccounts();
            });
            return html`<div class="loading">Loading scan results…</div>`;
        }
        if (sc === 'loading') return html`<div class="loading">Loading scan results…</div>`;
        if (sc.error) return html`<div class="empty">${sc.error}</div>`;
        return covRegionTable(sc.regions || [], sc.not_scanned || []) || html`<div class="empty">No scan results yet for this account.</div>`;
    }
    function covProblems(r) {
        var probs = [];
        if (r.status === 'incomplete') probs.push('Scan incomplete');
        if (r.status === 'failed') probs.push('Scan failed');
        if ((r.missing_key_quotas || []).length) probs.push('Missing: ' + r.missing_key_quotas.join(', '));
        if (Number(r.errors || 0)) probs.push(fmt(r.errors) + ' errors' + (r.first_error ? ': ' + r.first_error : ''));
        if (Number(r.services_throttled || 0)) probs.push(fmt(r.services_throttled) + ' services throttled (retried next cycle)');
        if (Number(r.services_access_denied || 0)) probs.push(fmt(r.services_access_denied) + ' services access denied');
        if ((r.failed_services || []).length) probs.push('Failed: ' + r.failed_services.slice(0, 5).join(', '));
        return probs;
    }
    function covRegionTable(rows, notScanned) {
        if (!rows.length && !notScanned.length) return '';
        return html`${[
            html`<table class="t2"><thead><tr><th>Region</th><th>Status</th><th>Services</th><th>Usage metrics with data</th><th>Problems</th><th>Scanned</th></tr></thead><tbody>`,
            rows.filter(function (r) { return !S.F.region || r.region === S.F.region; }).map(function (r) {
                var probs = covProblems(r);
                return html`${[
                    html`<tr><td>${r.region}</td><td>${scanTxt(r.status)}</td><td>${r.services_discovered != null ? fmt(r.services_succeeded) + ' of ' + fmt(r.services_discovered) : '–'}</td>`,
                    html`<td>${r.quotas_with_usage_metric != null ? fmt(r.quotas_with_data) + ' of ' + fmt(r.quotas_with_usage_metric) : '–'}</td>`,
                    html`<td>${probs.length ? probs.map(function (x) { return html`<div style="color:var(--warn)">${x}</div>`; }) : html`<span class="hint">None</span>`}</td>`,
                    html`<td class="hint">${ago(r.updated_at)}</td></tr>`
                ]}`;
            }),
            notScanned.map(function (reg) { return html`<tr><td>${reg}</td><td>${scanTxt('')}</td><td>–</td><td>–</td><td><span class="hint">Not scanned yet</span></td><td class="hint">–</td></tr>`; }),
            html`</tbody></table>`
        ]}`;
    }

    // ------------------------------------------------------------------ quotas
    function trendTxt(q) {
        if (q.usage_note === 'rate_quota') return html`<span class="hint">Rate quota, not compared</span>`;
        if (q.trend === 'at_limit') return html`<span style="color:var(--crit)">At the limit</span>`;
        if (q.trend === 'rising') return html`↗ Rising${q.days_to_breach != null ? ' · limit in ~' + q.days_to_breach + ' d' : ''}`;
        if (q.trend === 'falling') return html`↘ Falling`;
        if (q.trend === 'flat') return html`→ Flat`;
        return html`<span class="hint">Not enough data yet</span>`;
    }
    function recTxt(q) {
        var r = q.recommendation;
        if (!r) return 'No change needed';
        return r.action === 'request_increase' ? 'Suggested limit ' + fmt(r.suggested_limit) : 'Not adjustable';
    }
    var QSEG = [['', 'All'], ['critical', 'Critical'], ['warning_only', 'Warning'], ['watch', 'Watch'], ['ok', 'OK']];
    function quotaCounts() {
        var acct = S.F.account ? S.acc[S.F.account] : null;
        if (S.F.region || $('#qService').value || ($('#qSearch').value || S.F.search).trim()) return null;
        return acct ? acct.counts || null : portfolio().quotas_by_level || null;
    }
    function renderQuotas() {
        if (current !== 'quotas') return;
        var pg = P.quotas, u = $('#qUtil').value, c = quotaCounts();
        pg.items.forEach(function (q) { var k = q.service_code || ''; if (k && !S.knownServices[k]) S.knownServices[k] = q.service_name || k; });
        fillServices();
        setSafeHTML($('#qSeg'), html`${QSEG.map(function (x) {
            var n = '';
            if (c) n = x[0] === '' ? ['critical', 'warning', 'watch', 'ok'].reduce(function (s, k) { return s + Number(c[k] || 0); }, 0) : c[x[0] === 'warning_only' ? 'warning' : x[0]];
            else if (u === x[0] && pg.total != null) n = pg.total;
            return html`<button class="${u === x[0] ? 'on' : ''}" data-action="qSeg" data-v="${x[0]}">${x[1]}<span>${n === '' || n == null ? '' : fmt(n)}</span></button>`;
        })}`);
        var list = vlist('qRows', 62, quotaRow, pg, '');
        list.empty = html`<div class="empty">${pg.loading || !pg.loaded ? 'Loading…' : pg.error ? pg.error : 'No quota matches these filters.'}</div>`;
        fill(list, pg);
        setSafeHTML($('#qCount'), html`${pg.footer('quotas')} · highest utilization first`);
    }
    function quotaRow(q) {
        var l = lvl(q), p = pct(q), c = hot(l) ? LV[l][1] : 'var(--grey)';
        return html`${[
            html`<div class="li q-g" data-quota="${ref(q)}">${dot(LV[l][1], hot(l))}`,
            html`<div><div class="nm">${q.quota_name}</div><div class="sub">${q.service_name || q.service_code} · ${accName(q.account_id, q.account_name)} · ${q.region}</div></div>`,
            html`<div>${p == null ? html`<span class="hint">${q.usage_note === 'rate_quota' ? 'Rate quota, not compared' : 'No usage data'}</span>` :
                html`<div class="u2">${bar(p, c)}<b style="color:${hot(l) ? c : 'var(--text)'}">${p}%</b></div><div class="sub">${fmt(q.value)} of ${fmt(q.limit)}</div>`}</div>`,
            html`<div><div>${trendTxt(q)}</div><div class="sub">${recTxt(q)}</div></div><span class="tw">›</span></div>`
        ]}`;
    }
    function openQuota(id) {
        var q = deref(id); if (!q) return;
        var l = lvl(q), p = pct(q), r = q.recommendation;
        openDrawer('quota:' + id, html`${[
            html`<div class="row" style="margin:0"><div><h2>${q.quota_name}</h2><div class="hint">${q.service_name} · ${accName(q.account_id, q.account_name)} (${q.account_id}) · ${q.region}</div></div><button class="btn sm ml" data-action="close">✕</button></div>`,
            html`<div class="kv"><span>Level</span><span>${dot(LV[l][1], true)} ${LV[l][0]}</span>`,
            html`<span>7-day peak usage</span><span>${q.usage_note === 'rate_quota' ? 'not comparable (rate quota)' : fmt(q.value)}</span>`,
            html`<span>Limit</span><span>${fmt(q.limit)}</span><span>Utilization</span><span>${p == null ? '–' : (parseFloat(q.utilization_pct)).toFixed(1) + '%'}</span>`,
            html`<span>Trend</span><span>${trendTxt(q)}</span>`,
            q.daily_growth != null ? html`<span>Daily growth</span><span>${fmt(q.daily_growth)}</span>` : '',
            Number(q.minutes_at_limit) ? html`<span>Minutes at the limit</span><span>${fmt(q.minutes_at_limit)}</span>` : '',
            Number(q.throttles) ? html`<span>Throttles</span><span>${fmt(q.throttles)}</span>` : '',
            html`<span>Adjustable</span><span>${q.is_adjustable ? 'Yes' : 'No'}</span><span>Quota code</span><span class="mono">${q.quota_code}</span>`,
            html`<span>Updated</span><span>${when(q.last_updated)}</span></div>`,
            q.usage_note === 'rate_quota' ? html`<p class="hint">This limit is per second or per minute. CloudWatch reports hourly totals, so QuotaWarden doesn't compare them.</p>` : '',
            html`<div class="rec"><b>Recommendation</b><p style="margin-top:4px;color:var(--muted)">${r ? r.text || recTxt(q) : 'No change needed now.'}</p>`,
            html`<div class="row" style="margin:10px 0 0">${r && r.console_url ? html`<a class="btn pri" href="${r.console_url}" target="_blank" rel="noopener noreferrer">Open in Service Quotas ↗</a>` : ''}`,
            html`<a class="btn" href="${BASE}/accounts/${encodeURIComponent(q.account_id)}/report" download>⤓ Customer report</a></div></div>`
        ]}`);
    }

    // ---------------------------------------------------------------- coverage
    var PERM = {
        'cloudwatch:GetMetricData': 'usage is still collected (with GetMetricStatistics); only the Bedrock per-model check is skipped',
        'cloudwatch:ListMetrics': 'usage is still collected, but every usage metric is queried (more CloudWatch requests)',
        'ec2:DescribeVpcs': '"VPCs per Region" uses the CloudWatch value instead of an exact count',
        'iam:GetAccountSummary': 'IAM roles and policies use the CloudWatch value instead of an exact count',
        'ce:GetCostAndUsage': 'the region gap check (spend in regions not scanned) is skipped' };
    var CSEG = [['', 'All', 'accounts'], ['incomplete', 'Needs a look', 'accounts_with_problems'], ['failed', 'Failed regions', 'regions_failed']];
    function renderCoverage() {
        if (current !== 'coverage') return;
        var pg = P.coverage, hd = (pg.raw && pg.raw.summary) || null;
        setSafeHTML($('#covHead'), !hd ? '' : html`${[
            ['Accounts with problems', fmt(hd.accounts_with_problems), 'of ' + fmt(hd.accounts) + ' accounts'],
            ['Regions complete', fmt(hd.regions_complete), fmt(hd.regions_incomplete) + ' incomplete' + (hd.regions_failed != null ? ' · ' + fmt(hd.regions_failed) + ' failed' : '')],
            ['Never scanned', fmt(hd.never_scanned), 'accounts with no scan yet'],
            ['Region gaps and role updates', fmt(hd.accounts_with_region_gap) + ' · ' + fmt(hd.accounts_need_role_update), 'accounts with spend outside the scan · roles missing permissions']
        ].map(function (k) { return html`<div class="kpi" style="cursor:default"><div class="t">${k[0]}</div><div class="v">${k[1]}</div><div class="f">${k[2]}</div></div>`; })}`);
        setSafeHTML($('#cSeg'), html`${CSEG.map(function (x) {
            var n = hd && hd[x[2]] != null ? fmt(hd[x[2]]) : '';
            return html`<button class="${S.covF === x[0] ? 'on' : ''}" data-action="covF" data-v="${x[0]}">${x[1]}<span>${n}</span></button>`;
        })}`);
        var notes = [];
        var notes = '';
        pg.items.forEach(function (acc) {
            var nm = acc.name || acc.account_id, g = acc.region_gap;
            if (g && g.status === 'gap') notes.push(html`<div class="notice"><b>Region gap:</b> ${nm} had spend in the last 30 days in regions QuotaWarden doesn't scan: ${(g.regions || []).map(function (r, i) { return html`${i ? ', ' : ''}${r.region} ($${r.cost_usd})`; })}.</div>`);
            (acc.regions || []).forEach(function (r) {
                if ((!(r.bedrock_unmatched_models || []).length && !r.bedrock_error) || (S.F.region && r.region !== S.F.region)) return;
                notes.push(html`<div class="notice info"><b>Bedrock</b> ${nm} ${r.region}: ${(r.bedrock_unmatched_models || []).length ? html`models with traffic but no matching per-minute quota (limit unknown): ${r.bedrock_unmatched_models.join(', ')}` : html`check failed: ${r.bedrock_error}`}</div>`);
            });
            if ((acc.role_updates || []).length) notes.push(html`<div class="notice info"><b>Optional permission missing</b> for ${nm}:<ul>${acc.role_updates.map(function (p) { return html`<li><code>${p}</code>: ${PERM[p] || 'this check is skipped'}</li>`; })}</ul></div>`);
        });
        setSafeHTML($('#covNotices'), html`${notes}`);
        setSafeHTML($('#cRows'), !pg.loaded && !pg.items.length ? html`<div class="loading">Loading…</div>` : pg.error && !pg.items.length ? html`<div class="empty">${pg.error}</div>` :
            pg.items.length ? html`${pg.items.map(covAccountRow)}` : html`<div class="empty">Nothing here.</div>`);
        setSafeHTML($('#cMore'), html`${pg.footer('accounts')} · problems first`);
    }
    function covAccountRow(acc) {
        var id = acc.account_id, open = !!S.covOpen[id], bad = Number(acc.problems || 0) > 0;
        var regs = acc.regions || [], failed = regs.filter(function (r) { return r.status === 'failed'; }).length;
        var errs = regs.reduce(function (s, r) { return s + Number(r.errors || 0); }, 0);
        var missing = regs.filter(function (r) { return (r.missing_key_quotas || []).length; }).length;
        var probs = [];
        if (bad) probs.push(fmt(acc.problems) + ' region(s) not complete');
        if (failed) probs.push(failed + ' failed');
        if (missing) probs.push(missing + ' missing key quotas');
        if (errs) probs.push(fmt(errs) + ' errors');
        if ((acc.not_scanned || []).length) probs.push(acc.not_scanned.length + ' not scanned yet');
        if (acc.region_gap && acc.region_gap.status === 'gap') probs.push('region gap');
        if ((acc.role_updates || []).length) probs.push('role misses ' + acc.role_updates.length + ' permission(s)');
        return html`${[
            html`<div class="acc ${open ? 'open' : ''}"><div class="li cg-g" data-action="covOpen" data-id="${id}">${dot('var(--warn)', bad || failed > 0)}`,
            html`<div><div class="nm">${acc.name || id}</div><div class="sub"><span class="mono">${id}</span></div></div>`,
            html`<div>${acc.regions_total ? fmt(acc.regions_complete) + ' of ' + fmt(acc.regions_total) + ' complete' : html`<span class="hint">Not scanned yet</span>`}</div>`,
            html`<div>${probs.length ? html`<span style="color:var(--warn)">${probs.join(' · ')}</span>` : html`<span class="hint">None</span>`}</div><span class="tw">›</span></div>`,
            html`<div class="acc-b">${open ? (covRegionTable(regs, acc.not_scanned || []) || html`<div class="empty">No region rows match this filter.</div>`) : ''}</div></div>`
        ]}`;
    }

    // ---------------------------------------------------------- events / records
    function fill(list, pg) {
        if (list.sig !== pg.sig) { list.sig = pg.sig; list.el.scrollTop = 0; list.setItems(pg.items, false); }
        else list.setItems(pg.items, true);
    }
    function evColor(e) { var t = (e.event_type || '') + ' ' + (e.status || ''); return /fail|unhappy|action/i.test(t) ? 'var(--warn)' : 'var(--grey)'; }
    function renderEvents() {
        if (current !== 'events') return;
        var pg = P.events;
        setSafeHTML($('#eSeg'), html`<button class="on" data-action="evAll">All<span>${pg.total != null ? fmt(pg.total) : ''}</span></button>`);
        var list = vlist('eRows', 60, eventRow, pg, '');
        list.empty = html`<div class="empty">${pg.loading || !pg.loaded ? 'Loading…' : pg.error ? pg.error : html`No events. Accounts on Basic support don't receive AWS Health events.`}</div>`;
        fill(list, pg);
        setSafeHTML($('#eCount'), html`${pg.footer('events')} · newest first`);
    }
    function eventRow(e) {
        var c = evColor(e), h = c !== 'var(--grey)';
        return html`${[
            html`<div class="li e-g" data-event="${ref(e)}" title="Show event details">${dot(c, h)}<div><div class="nm" style="color:${h ? c : 'var(--text)'}">${e.event_type}</div><div class="sub" style="color:var(--muted)">${evLine(e)}</div></div>`,
            html`<div><div>${accName(e.account_id, e.customer_name)}</div><div class="sub"><span class="mono">${e.account_id}</span> · ${e.region}</div></div><div class="hint">${when(e.timestamp)} ›</div></div>`
        ]}`;
    }
    var HSTATUS = { open: 'Open', closed: 'Closed', upcoming: 'Upcoming' };
    var HTYPE = { AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD: 'A quota passed the utilization threshold you set in Service Quotas.',
        AWS_SERVICEQUOTAS_THRESHOLD_BREACH: 'A quota reached its limit.',
        AWS_SERVICEQUOTAS_INCREASE_REQUESTED: 'Automatic Management asked AWS to raise a quota.',
        AWS_SERVICEQUOTAS_INCREASE_APPROVED: 'AWS raised a quota.', AWS_SERVICEQUOTAS_INCREASE_DENIED: 'AWS did not raise a quota. A manual request is needed.' };
    var NOTE = { suppressed: 'Not sent (suppressed: event already closed or already notified)', sent: 'Sent', failed: 'Failed' };
    // v is SafeHtml or text; an empty value leaves the row out.
    function kvRow(k, v) { return v == null || v === '' ? '' : html`<span>${k}</span><span>${v}</span>`; }
    function knownEvents() { return P.events.items.concat(S.ovEvents || [], S.relEvents || []); }
    function evByArn(arn, kind) { return arn ? knownEvents().filter(function (x) { return x.details && x.details.kind === kind && x.details.event_arn === arn; })[0] : null; }
    function evLine(e) {
        var d = e.details || {}, a = (d.affected || [])[0];
        if (d.kind === 'health' && a && a.quota_name) return a.quota_name + ' (' + a.service_code + ')' + (a.utilization_pct ? ' at ' + a.utilization_pct + '%' : '') + (d.affected.length > 1 ? ' and ' + (d.affected.length - 1) + ' more' : '') + ' · AWS Health';
        if (d.kind === 'record' && d.quota_name) return d.quota_name + ' (' + d.service_code + ')' + (d.utilization_pct ? ' at ' + d.utilization_pct + '%' : '') + ' · QuotaWarden record';
        return e.description;
    }
    // Related events for one account: fetched once, when a drawer needs them.
    function loadRelEvents(accountId, region) {
        var key = accountId + '#' + (region || '');
        S.relFetched = S.relFetched || {};
        if (S.relFetched[key]) return S.relFetched[key];
        S.relFetched[key] = api('/events' + qs({ account_id: accountId, region: region, limit: 100 })).then(function (d) {
            S.relEvents = (S.relEvents || []).concat(d.__ok ? d.items || [] : []);
        });
        return S.relFetched[key];
    }
    function openEvent(id, noFetch) {
        var e = deref(id); if (!e) return;
        var d = e.details || {}, out = [], rel;
        var nm = accName(e.account_id, e.customer_name);
        var head = html`<div class="row" style="margin:0"><div><h2>${e.event_type}</h2><div class="hint">${nm}${nm !== e.account_id ? html` (${e.account_id})` : ''} · ${e.region}</div></div><button class="btn sm ml" data-action="close">✕</button></div>`;
        if (d.kind === 'health') {
            out.push(html`<p style="color:var(--muted)">${HTYPE[d.type_code] || 'AWS Health event about Service Quotas.'}</p>`);
            out.push(html`<div class="kv">${[kvRow('Status', HSTATUS[d.status] || d.status), kvRow('Started', when(d.start_time)), kvRow('Ends', d.end_time ? when(d.end_time) : ''),
                kvRow('Last updated by AWS', d.last_updated_time ? when(d.last_updated_time) : ''), kvRow('Event type', html`<span class="mono">${d.type_code}</span>`)]}</div>`);
            if ((d.affected || []).length) out.push(html`<h3 style="margin:16px 0 6px">Affected quotas</h3>${d.affected.map(function (a) {
                return html`${[
                    html`<div class="li" style="cursor:default;grid-template-columns:1fr auto auto"><div><div class="nm">${a.quota_name || '–'}</div><div class="sub">${a.service_code}</div></div>`,
                    html`<div>${a.utilization_pct ? html`${a.utilization_pct}%` : ''}</div>`,
                    html`${a.console_url ? html`<a class="btn sm" href="${a.console_url}" target="_blank" rel="noopener noreferrer">Service Quotas ↗</a>` : html`<span></span>`}</div>`
                ]}`;
            })}`);
            if (d.description) out.push(html`<h3 style="margin:16px 0 6px">Message from AWS</h3><div class="msgbox">${d.description}</div>`);
            rel = evByArn(d.event_arn, 'record');
            if (rel) out.push(html`<div class="rec"><b>What QuotaWarden did</b><p style="margin-top:4px;color:var(--muted)">${rel.event_type} · ${(PATH[rel.status] || [])[1] || ''}</p><button class="btn sm" data-event="${ref(rel)}">Show QuotaWarden record ›</button></div>`);
        } else if (d.kind === 'record') {
            var pth = PATH[d.path_status] || [e.event_type, ''];
            out.push(html`<p style="color:var(--muted)">QuotaWarden's record of this quota event${pth[1] ? ': ' + pth[1].toLowerCase() : ''}.</p>`);
            out.push(html`<div class="kv">${[kvRow('Quota', d.quota_name), kvRow('Service', d.service_code), kvRow('Utilization', d.utilization_pct ? html`${d.utilization_pct}%` : ''),
                kvRow('Path', pth[0]), kvRow('Event time', when(d.last_event_time)), kvRow('Notification', NOTE[d.notification_status] || d.notification_status),
                kvRow('SNS', d.sns_delivery_status ? snsTag(d.sns_delivery_status) : ''), kvRow('Checked', d.notified_at ? when(d.notified_at) : '')]}</div>`);
            if (pth[2]) out.push(html`<div class="rec"><b>Next step</b><p style="margin-top:4px;color:var(--muted)">Automatic Management can't raise this quota on its own. Request an increase in Service Quotas for this account and region.</p></div>`);
            rel = evByArn(d.event_arn, 'health');
            if (rel) out.push(html`<div class="row" style="margin:12px 0 0"><button class="btn sm" data-event="${ref(rel)}">Show the AWS Health event ›</button></div>`);
        } else {
            out.push(html`<p style="color:var(--muted)">${e.description}</p>`);
        }
        out.push(html`<div class="row" style="margin:14px 0 0"><button class="btn sm" data-action="evAcc" data-id="${e.account_id}">Open account</button>${d.event_arn ? html`<span class="hint mono" style="font-size:11px;word-break:break-all">${d.event_arn}</span>` : ''}</div>`);
        openDrawer('event:' + id, html`${head}${out}`);
        if (!rel && d.event_arn && !noFetch) loadRelEvents(e.account_id, e.region).then(function () { if (S.drawer === 'event:' + id) openEvent(id, true); });
    }
    var PATH = { happy_path_in_progress: ['Auto-adjusting', 'Raised by AWS', false], happy_path_resolved: ['Auto-adjusted', 'Raised by AWS', false],
        unhappy_path_alert: ['Action required', 'Needs a manual increase request', true], unhappy_path_resolved: ['Resolved', 'Was handled manually', false], healthy: ['Healthy', '', false] };
    function snsTag(s) {
        if (s === 'published') return html`<span class="nt">SNS ✓</span>`;
        if (s === 'failed') return html`<span class="nt bad">SNS failed</span>`;
        if (s === 'skipped_too_old') return html`<span class="nt" title="Older than the maximum event age: recorded, not notified">SNS skipped (too old)</span>`;
        return html`<span class="nt" title="SNS not configured">SNS skipped</span>`;
    }
    function sqUrl(region, svc, code) {
        if (!region || !svc) return '';
        return 'https://' + encodeURIComponent(region) + '.console.aws.amazon.com/servicequotas/home/services/' + encodeURIComponent(svc) + '/quotas' + (code ? '/' + encodeURIComponent(code) : '');
    }
    var SNS_WHY = { published: 'Sent to the SNS alerts topic.', failed: 'Sending to SNS failed. Check the alerts topic and the scheduler logs.',
        skipped_too_old: 'Not sent: the AWS event was older than the maximum event age when QuotaWarden first saw it, so it was recorded without alerting.',
        skipped: 'Not sent: no SNS alerts topic is configured.' };
    function recAction(id, kind) {
        var r = deref(id); if (!r) return;
        var go2 = function (note) {
            if (note === null) return;
            api('/accounts/' + encodeURIComponent(r.account_id) + '/records/' + kind, { method: 'POST', body: { quota_key: r.quota_key, note: note || '' } }).then(function (d) {
                if (!d.__ok) { toast(errMsg(d, 'Could not update the record'), 'err'); return; }
                var now = new Date().toISOString();
                if (kind === 'resolve') { r.path_status = 'unhappy_path_resolved'; r.resolved_at = now; r.resolved_by = S.me.user || 'you'; r.resolved_note = note || ''; }
                else { r.path_status = 'unhappy_path_alert'; r.reopened_at = now; r.reopened_by = S.me.user || 'you'; }
                toast(kind === 'resolve' ? 'Marked resolved' : 'Reopened');
                loadSummary(); renderRecords(); openRecord(id, true);
            });
        };
        if (kind === 'resolve') renameBox('Mark resolved: ' + r.quota_name, '', { hint: 'Optional note, for example the new limit or the Service Quotas request ID. The record stays resolved until AWS sends a new update for this event.', max: 500, yes: 'Mark resolved', placeholder: 'Raised to 20, request ID …' }).then(go2);
        else confirmBox('Reopen this record?', r.quota_name + ' will show as Action required again.', 'Reopen').then(function (ok) { if (ok) go2(''); });
    }
    // The record drawer fetches what it relates to when it opens: the quota's
    // current usage, the AWS Health event and the account's regions.
    function loadRecordRel(id, r) {
        var rel = S.rel[id] = { loading: true, quota: null };
        var svc = r.service_code || r.service_name || '';
        var jobs = [api('/quotas' + qs({ account_id: r.account_id, region: r.region, q: String(r.quota_name || '').slice(0, 200), limit: 20 })).then(function (d) {
            rel.quota = (d.__ok ? d.items || [] : []).filter(function (x) { return x.quota_name === r.quota_name && (!svc || x.service_code === svc || x.service_name === svc); })[0] || null;
        })];
        if (r.event_arn) jobs.push(loadRelEvents(r.account_id, r.region));
        if (!regionsOf(r.account_id)) jobs.push(loadRegions(r.account_id));
        Promise.all(jobs).catch(function () { /* the drawer shows what it has */ }).then(function () {
            rel.loading = false; if (S.drawer === 'record:' + id) openRecord(id, true);
        });
    }
    function openRecord(id, noFetch) {
        var r = deref(id); if (!r) return;
        if (!S.rel[id] && !noFetch) loadRecordRel(id, r);
        var rel = S.rel[id] || {}, acc = S.acc[r.account_id] || {};
        var p = PATH[r.path_status] || [r.path_status || 'Unknown', '', false];
        var svc = r.service_code || r.service_name || '';
        var q = rel.quota;
        var he = r.event_arn ? evByArn(r.event_arn, 'health') : null;
        var aff = he ? (he.details.affected || []).filter(function (a) { return a.quota_name === r.quota_name; })[0] : null;
        var url = (aff && aff.console_url) || sqUrl(r.region, svc, q && q.quota_code);
        var reg = (regionsOf(r.account_id) || []).filter(function (x) { return x.region === r.region; })[0];
        var am = reg ? amTxt(reg)[0] : '', adj = reg && /adjust/i.test(reg.am_mode || '');
        var thr = S.thresholds || {}, nowPct = q && hasPct(q.utilization_pct) ? parseFloat(q.utilization_pct) : null;
        var nm = accName(r.account_id, r.customer_name);
        var out = [html`<div class="row" style="margin:0"><div><h2>${r.quota_name}</h2><div class="hint">${svc} · ${nm}${nm !== r.account_id ? html` (${r.account_id})` : ''} · ${r.region}</div></div><button class="btn sm ml" data-action="close">✕</button></div>`];
        out.push(html`<div class="kv">${[
            kvRow('Outcome', html`${dot('var(--warn)', p[2])} ${p[0]}${p[1] ? html` · ${p[1]}` : ''}`),
            kvRow('At the event', hasPct(r.utilization_pct) ? Math.round(r.utilization_pct) + '% used' : ''),
            kvRow('Now', q ? html`${q.usage_note === 'rate_quota' ? 'rate quota, not compared' : fmt(q.value) + ' of ' + fmt(q.limit) + (nowPct != null ? ' (' + nowPct.toFixed(1) + '%)' : '')} · ${when(q.last_updated)}` : rel.loading ? 'loading…' : ''),
            kvRow('Event time', when(r.last_event_time || r.last_updated)),
            kvRow('Automatic Management', am),
            kvRow('Support plan', acc.support_level || ''),
            kvRow('Quota code', q && q.quota_code ? html`<span class="mono">${q.quota_code}</span>` : '')
        ]}</div>`);
        // What to do
        var steps = [];
        if (r.path_status === 'unhappy_path_alert') {
            if (nowPct != null && nowPct < (thr.warning || 80)) steps.push('Usage is now ' + nowPct.toFixed(1) + '%, below the warning level (' + (thr.warning || 80) + '%). Check whether the limit was already raised or resources were removed. If so, no request is needed.');
            steps.push('Open the quota in Service Quotas for account ' + r.account_id + ' in ' + r.region + ' and request an increase. Size it for expected growth, not only for today\'s usage.');
            if (q && q.is_adjustable === false) steps.push('This quota is not adjustable. Reduce usage instead, or spread the workload across regions or accounts.');
            if (reg && !adj) steps.push('Automatic Management in this region is "' + am + '". With Notify and adjust, AWS can raise adjustable quotas on its own next time. Change it on the account\'s Regions tab.');
            steps.push('Tell the customer: share the Customer report from the account menu, or the Service Quotas request ID once filed.');
            if (he && he.details.status === 'closed') steps.push('AWS has already closed this Health event. QuotaWarden keeps the record as Action required until someone confirms the quota was handled.');
        } else if (r.path_status === 'happy_path_in_progress') {
            steps.push('Nothing to do now. AWS is processing an AWS-initiated increase.');
            steps.push('Track it under Service Quotas › Quota request history for this account and region. If it is denied, the record changes to Action required.');
        } else if (r.path_status === 'happy_path_resolved') {
            steps.push('Nothing to do. AWS raised the quota.');
            if (q && q.trend && q.trend !== 'insufficient_data' && q.trend !== 'flat') steps.push('Usage is still ' + q.trend + '. Review growth with the customer before the next limit is reached.');
        } else if (r.path_status === 'unhappy_path_resolved') {
            steps.push('Nothing to do. The quota was handled manually and the event is closed.');
        } else {
            steps.push('No action is needed for this record.');
        }
        out.push(html`<div class="rec"><b>What to do</b><ol style="margin:6px 0 0 18px;color:var(--muted);line-height:1.55">${steps.map(function (x) { return html`<li>${x}</li>`; })}</ol>`,
            html`<div class="row" style="margin:10px 0 0">${url ? html`<a class="btn pri" href="${url}" target="_blank" rel="noopener noreferrer">Open in Service Quotas ↗</a>` : ''}`,
            html`<a class="btn" href="${BASE}/accounts/${encodeURIComponent(r.account_id)}/report" download>⤓ Customer report</a>`,
            html`${r.path_status === 'unhappy_path_alert' ? html`<button class="btn ml" data-action="resolveRec" data-i="${id}"${adm()}>✓ Mark resolved</button>` : ''}</div></div>`);
        if (r.path_status === 'unhappy_path_resolved' && typeof r.resolved_at === 'string') {
            out.push(html`${[
                html`<div class="note2" style="margin-top:12px"><b>Marked resolved</b> by ${r.resolved_by || 'unknown'} · ${when(r.resolved_at)}`,
                r.resolved_note ? html`<div style="margin-top:4px;white-space:pre-wrap">${r.resolved_note}</div>` : '',
                html`<div class="hint" style="margin-top:4px">Stays resolved until AWS sends a new update for this event.</div>`,
                html`<div class="row" style="margin:8px 0 0"><button class="btn sm" data-action="reopenRec" data-i="${id}"${adm()}>↺ Reopen</button></div></div>`
            ]}`);
        } else if (r.path_status === 'unhappy_path_alert' && typeof r.reopened_at === 'string') {
            out.push(html`<p class="hint" style="margin-top:8px">Reopened ${when(r.reopened_at)}${r.reopened_by ? html` by ${r.reopened_by}` : ' because AWS sent a new update'}.</p>`);
        }
        // Notifications
        out.push(html`<h3 style="margin:16px 0 6px">Notifications</h3><div class="kv">${[
            kvRow('SNS', html`${snsTag(r.sns_delivery_status)}<div class="hint" style="margin-top:4px">${SNS_WHY[r.sns_delivery_status] || SNS_WHY.skipped}</div>`),
            kvRow('Slack', typeof r.slack_message_ts === 'string' && r.slack_message_ts ? 'Posted' : 'Not posted'),
            kvRow('Jira', typeof r.jira_ticket_key === 'string' && r.jira_ticket_key ? r.jira_ticket_key : 'No ticket'),
            kvRow('Checked', typeof r.notified_at === 'string' ? when(r.notified_at) : '')
        ]}</div>`);
        out.push(html`${[
            html`<div class="row" style="margin:14px 0 0">${he ? html`<button class="btn sm" data-event="${ref(he)}">Show the AWS Health event ›</button>` : ''}`,
            q ? html`<button class="btn sm" data-quota="${ref(q)}">Show quota trend ›</button>` : '',
            html`<button class="btn sm" data-action="evAcc" data-id="${r.account_id}">Open account</button></div>`
        ]}`);
        openDrawer('record:' + id, html`${out}`);
    }
    var RSEG = [['', 'All']].concat(Object.keys(PATH).filter(function (k) { return k !== 'healthy'; }).map(function (k) { return [k, PATH[k][0]]; }));
    function renderRecords() {
        if (current !== 'records') return;
        var pg = P.records, rb = S.F.account ? null : portfolio().records_by_path_status;
        setSafeHTML($('#rSeg'), html`${RSEG.map(function (x) {
            var n = '';
            if (rb) n = x[0] ? rb[x[0]] : RSEG.slice(1).reduce(function (s, y) { return s + Number(rb[y[0]] || 0); }, 0);
            else if (S.recF === x[0] && pg.total != null) n = pg.total;
            return html`<button class="${S.recF === x[0] ? 'on' : ''}" data-action="recF" data-v="${x[0]}">${x[1]}<span>${n === '' || n == null ? '' : fmt(n)}</span></button>`;
        })}`);
        var list = vlist('rRows', 60, recordRow, pg, '');
        list.empty = html`<div class="empty">${pg.loading || !pg.loaded ? 'Loading…' : pg.error ? pg.error : 'No quota records.'}</div>`;
        fill(list, pg);
        setSafeHTML($('#rCount'), html`${pg.footer('records')} · newest first`);
    }
    function recordRow(r) {
        var p = PATH[r.path_status] || [r.path_status || 'Unknown', '', false], acc = S.acc[r.account_id] || {};
        return html`${[
            html`<div class="li r-g" data-record="${ref(r)}" title="Show details and what to do">${dot('var(--warn)', p[2])}`,
            html`<div><div class="nm">${r.quota_name}</div><div class="sub">${r.service_name} · ${accName(r.account_id, r.customer_name)} · ${r.region}${acc.support_level ? html` · ${acc.support_level} support` : ''}</div></div>`,
            html`<div><div style="color:${p[2] ? 'var(--warn)' : 'var(--text)'}">${p[0]}${hasPct(r.utilization_pct) ? ' · ' + Math.round(r.utilization_pct) + '%' : ''}</div><div class="sub">${p[1]}</div></div>`,
            html`<div class="nts">${snsTag(r.sns_delivery_status)}${r.jira_ticket_key ? html`<span class="nt link">Jira ${r.jira_ticket_key}</span>` : ''}</div>`,
            html`<div class="hint">${when(r.last_event_time || r.last_updated)} ›</div></div>`
        ]}`;
    }

    // ----------------------------------------------------------- notifications
    function segPick(id) { var b = $('#' + id + ' button.on'); return b ? b.dataset.v : ''; }
    function renderSubs() {
        var d = S.subs;
        if (!d) { setSafeHTML($('#nList'), html`<div class="loading">Loading…</div>`); return; }
        if (d.configured === false) { setSafeHTML($('#nList'), html`<div class="empty">SNS topics are not configured for this deployment.</div>`); return; }
        var out = [];
        [['alerts', 'alerts_topic', 'Alerts · action required'], ['health', 'health_topic', 'Health events · informational']].forEach(function (t) {
            var subs = (d[t[1]] || {}).subscriptions || [];
            out.push(html`<div class="cg" style="padding-left:18px">${t[2]}</div>`);
            out.push(subs.length ? subs.map(function (s) {
                var ok = s.status === 'confirmed', ep = s.endpoint || '';
                if (s.protocol === 'email' && ep.indexOf('@') > 0) { var parts = ep.split('@'); ep = parts[0].substring(0, 3) + '***@' + parts[1]; }
                var canRemove = s.subscription_arn && s.subscription_arn.indexOf('arn:') === 0;
                return html`${[
                    html`<div class="li n-g" style="cursor:default">${dot(ok ? 'var(--ok)' : 'var(--warn)', true)}`,
                    html`<div><div class="nm" title="${s.endpoint}">${ep}</div><div class="sub">${s.protocol}</div></div>`,
                    html`<div style="color:${ok ? 'var(--muted)' : 'var(--warn)'}">${ok ? 'Confirmed' : 'Waiting for confirmation'}</div>`,
                    canRemove ? html`<button class="icon" data-action="unsub" data-arn="${s.subscription_arn}"${adm('Remove')}>✕</button>` : html`<span></span>`,
                    html`</div>`
                ]}`;
            }) : html`<div class="li n-g" style="cursor:default"><span></span><div class="hint">Nobody subscribed, so nobody is notified.</div></div>`);
        });
        setSafeHTML($('#nList'), html`${out}`);
    }

    // ------------------------------------------------------------------- render
    function renderNav() {
        var pf = portfolio(), ql = pf.quotas_by_level || {}, rb = pf.records_by_path_status || {}, cov = pf.coverage || {};
        $('#navAcc').textContent = pf.accounts ? fmt(pf.accounts) : '';
        var crit = Number(ql.critical || 0);
        $('#navCrit').textContent = crit ? fmt(crit) : ''; $('#navCrit').className = 'cnt' + (crit ? ' red' : '');
        var bad = Number(cov.incomplete || 0);
        $('#navCov').textContent = bad ? fmt(bad) : ''; $('#navCov').className = 'cnt' + (bad ? ' red' : '');
        $('#navEv').textContent = '';
        var un = Number(rb.unhappy_path_alert || 0);
        $('#navRec').textContent = un ? fmt(un) : ''; $('#navRec').className = 'cnt' + (un ? ' red' : '');
    }
    function renderPage(page) {
        renderNav();
        if (page === 'overview') renderOverview();
        else if (page === 'accounts') renderAccounts();
        else if (page === 'quotas') renderQuotas();
        else if (page === 'coverage') renderCoverage();
        else if (page === 'events') renderEvents();
        else if (page === 'records') renderRecords();
        else if (page === 'notifications') renderSubs();
    }
    // Menus sit inside cards with overflow:hidden (rounded corners), so a menu
    // on the last row was clipped and looked dead. Place it fixed to the
    // viewport, below the button, or above it when there is no room.
    function placeMenu(btn, mm) {
        var r = btn.getBoundingClientRect();
        mm.style.position = 'fixed'; mm.style.right = Math.max(8, window.innerWidth - r.right) + 'px';
        mm.style.top = '0px'; var h = mm.offsetHeight;
        var below = r.bottom + 6, above = r.top - 6 - h;
        mm.style.top = (below + h <= window.innerHeight - 8 || above < 8 ? below : above) + 'px';
    }
    window.addEventListener('scroll', function () { $$('.menu.open').forEach(function (x) { x.classList.remove('open'); }); }, true);
    window.addEventListener('resize', function () { $$('.menu.open').forEach(function (x) { x.classList.remove('open'); }); });

    // ------------------------------------------------------------------ actions
    // Every change is an AmRequests item the scheduler runs; poll bulk/<id>
    // for the real outcome instead of guessing from a timer.
    function pollRequest(requestId, opts) {
        var tries = 0, max = opts.max || 120, every = opts.every || 5000;
        function tick() {
            api('/bulk/' + encodeURIComponent(requestId)).then(function (d) {
                if (d.__ok) {
                    if (opts.onProgress) opts.onProgress(d);
                    if (d.complete) { opts.onDone(d); return; }
                }
                if (++tries >= max) { opts.onDone(null); return; }
                setTimeout(tick, every);
            }).catch(function () { if (++tries >= max) opts.onDone(null); else setTimeout(tick, every); });
        }
        setTimeout(tick, opts.first || 3000);
    }
    function outcome(d) {
        var c = d.counts || {}, f = (d.failed || [])[0];
        if (Number(c.failed)) return [fmt(c.failed) + ' of ' + fmt(d.total) + ' failed' + (f && f.result ? ': ' + f.result : ''), 'err'];
        if (Number(c.skipped) && !Number(c.done)) return ['Skipped by the scheduler' + (f && f.result ? ': ' + f.result : ''), 'info'];
        return ['Done' + (Number(c.skipped) ? ' (' + fmt(c.skipped) + ' skipped)' : ''), ''];
    }
    function progressText(d) {
        var c = d.counts || {};
        return ['done', 'failed', 'skipped', 'running', 'pending'].filter(function (k) { return Number(c[k]); })
            .map(function (k) { return fmt(c[k]) + ' ' + k; }).join(' · ');
    }
    var AM_LABEL = { notify_only: 'Notify only', notify_and_adjust: 'Notify and adjust', disable: 'Disable AM' };
    function amAction(id, region, mode) {
        var name = accName(id), text, title, yes, danger = false;
        if (mode === 'disable') { title = 'Disable Automatic Management?'; text = 'AWS stops watching and raising quotas in ' + region + ' for ' + name + '. Enforce is turned off too.'; yes = 'Disable'; danger = true; }
        else if (mode === 'notify_only') { title = 'Notify only?'; text = 'AWS watches quotas in ' + region + ' for ' + name + ' and sends notifications. Limits are not raised.'; yes = 'Apply'; }
        else { title = 'Notify and adjust?'; text = 'AWS watches quotas in ' + region + ' for ' + name + ' and can raise limits on its own. Use it only with the customer\'s written agreement.'; yes = 'Apply'; }
        confirmBox(title, text, yes, danger).then(function (ok) {
            if (!ok) return;
            var path = '/accounts/' + encodeURIComponent(id) + '/regions/' + encodeURIComponent(region) + (mode === 'disable' ? '/disable-am' : '/enable-am');
            api(path, { method: 'POST', body: mode === 'disable' ? {} : { mode: mode } }).then(function (d) {
                if (!(d.__status === 202 || d.__ok) || !d.request_id) { toast(errMsg(d, 'Request failed'), 'err'); return; }
                var key = id + '#' + region;
                S.pending[key] = { action: AM_LABEL[mode], status: 'pending', request_id: d.request_id };
                toast('Request queued. The scheduler applies it and reports back here.', 'info'); rerenderAccounts();
                pollRequest(d.request_id, {
                    onProgress: function (p) { if (S.pending[key] && Number((p.counts || {}).running)) { S.pending[key].status = 'running'; rerenderAccounts(); } },
                    onDone: function (p) {
                        delete S.pending[key];
                        if (!p) toast(AM_LABEL[mode] + ' in ' + region + ' is still waiting for the scheduler. Check again later.', 'info');
                        else { var o = outcome(p); toast(AM_LABEL[mode] + ' in ' + region + ': ' + o[0], o[1]); }
                        delete S.regions[id]; loadRegions(id);
                    }
                });
            });
        });
    }
    function toggleEnforce(id, region) {
        var r = (regionsOf(id) || []).filter(function (x) { return x.region === region; })[0]; if (!r) return;
        var val = r.enforce !== true;
        var p = val ? confirmBox('Enforce Automatic Management?', 'If AM is turned off in ' + region + ' outside QuotaWarden, QuotaWarden turns it back on in the next cycle.', 'Enforce') : Promise.resolve(true);
        p.then(function (ok) {
            if (!ok) return;
            api('/accounts/' + encodeURIComponent(id) + '/regions/' + encodeURIComponent(region) + '/enforce', { method: 'POST', body: { enforce: val } }).then(function (d) {
                if (d.status === 'updated') { r.enforce = val; rerenderAccounts(); toast('Enforce ' + (val ? 'on' : 'off') + ' for ' + region); }
                else toast(errMsg(d, 'Failed to update Enforce'), 'err');
            });
        });
    }
    function renameAccount(id) {
        var a = S.acc[id] || { account_id: id };
        renameBox('Rename account ' + id, a.custom_name || '').then(function (v) {
            if (v === null) return;
            api('/accounts/' + encodeURIComponent(id) + '/rename', { method: 'POST', body: { custom_name: v } }).then(function (d) {
                if (d.__ok) { a.custom_name = v; a.name = v || a.name; toast('Account renamed'); P.accounts.reload(); }
                else toast(errMsg(d, 'Rename failed'), 'err');
            });
        });
    }
    function renameTenant(tid) {
        var a = P.accounts.items.filter(function (x) { return x.tenant_id === tid; })[0] || {};
        renameBox('Rename customer', a.tenant_name || '').then(function (v) {
            if (v === null) return;
            api('/tenants/' + encodeURIComponent(tid) + '/rename', { method: 'POST', body: { custom_name: v } }).then(function (d) {
                if (d.__ok) { toast('Customer renamed'); P.accounts.reload(); } else toast(errMsg(d, 'Rename failed'), 'err');
            });
        });
    }
    function collectAccount(id) {
        var name = accName(id);
        confirmBox('Collect ' + name + ' now?', 'The scheduler collects every region of this account and reports the result here. It usually takes a few minutes.', 'Collect now').then(function (ok) {
            if (!ok) return;
            api('/accounts/' + encodeURIComponent(id) + '/collect-now', { method: 'POST', body: {} }).then(function (d) {
                if (!d.request_id) { toast(errMsg(d, 'Collection could not be requested'), 'err'); return; }
                toast('Collection queued for ' + name + '.', 'info');
                pollRequest(d.request_id, { every: 10000, max: 60, first: 5000, onDone: function (p) {
                    if (!p) { toast('Collection for ' + name + ' has not finished after 10 minutes. The scheduler may be busy; check again later.', 'info'); return; }
                    var o = outcome(p); toast('Collection for ' + name + ': ' + o[0], o[1]);
                    delete S.regions[id]; delete S.scan[id]; rerenderAccounts();
                } });
            });
        });
    }
    // Global Collect Now: the summary's collect_status is the scheduler's own
    // record of the request (pending, running, done), polled every 15 s.
    var COLLECT_TXT = { pending: 'Queued…', running: 'Running…' };
    function watchCollect(fromClick) {
        if (S.collectPoll) return;
        var tries = 0, seenActive = !fromClick;
        var b = $('#collectBtn');
        function step() {
            loadSummary().then(function (d) {
                var st = d && d.collect_status ? d.collect_status.status : '';
                if (st === 'pending' || st === 'running') { seenActive = true; b.textContent = COLLECT_TXT[st]; b.disabled = true; }
                else if (seenActive || tries > 2) {
                    S.collectPoll = null; b.textContent = 'Collect Now'; applyRole();
                    var cyc = d && d.freshness ? d.freshness.cycle_status : '';
                    if (st === 'done') {
                        toast(cyc === 'failed' ? 'Collection finished with errors. Check Scan coverage.' : cyc === 'partial' ? 'Collection finished; some regions were incomplete.' : 'Collection finished.', cyc === 'failed' ? 'err' : '');
                        refreshAll();
                    } else if (st) toast('Collection status: ' + st, 'info');
                    return;
                }
                if (++tries >= 40) { S.collectPoll = null; b.textContent = 'Collect Now'; applyRole(); toast('Collection is still running after 10 minutes. The page updates on the next refresh.', 'info'); return; }
                S.collectPoll = setTimeout(step, 15000);
            });
        }
        S.collectPoll = setTimeout(step, fromClick ? 5000 : 0);
    }
    function collectNow() {
        confirmBox('Collect now?', 'QuotaWarden collects quotas for every account and region. The button shows when it is queued, running and finished.', 'Collect now').then(function (ok) {
            if (!ok) return;
            var b = $('#collectBtn'); b.disabled = true; b.textContent = 'Queuing…';
            api('/collect', { method: 'POST', body: {} }).then(function (d) {
                if (d.__ok) { toast('Collection queued. The scheduler starts it within about 30 seconds.'); b.textContent = COLLECT_TXT.pending; watchCollect(true); return; }
                if (d.__status === 429) toast(errMsg(d, 'Collection on cooldown. Try again later.'), 'err');
                else if (d.__status === 409) { toast('A collection is already queued or running.', 'info'); watchCollect(false); return; }
                else toast(errMsg(d, 'Collection could not be started.'), 'err');
                b.textContent = 'Collect Now'; applyRole();
            });
        });
    }

    // -------------------------------------------------------------- bulk dialog
    var BULK_MODES = { enable: [['notify_only', 'Notify only'], ['notify_and_adjust', 'Notify and adjust']],
        set_mode: [['observe', 'Observe'], ['notify_only', 'Notify only'], ['notify_and_adjust', 'Notify and adjust']],
        enforce: [['on', 'On'], ['off', 'Off']] };
    var REGION_ACTIONS = { enable: 1, disable: 1, enforce: 1 };
    function bulkScopeLabel() {
        if (S.F.account) return html`The selected account (${accName(S.F.account)})`;
        if (S.F.search) return html`The ${fmt(P.accounts.items.length)} loaded account(s) matching "${S.F.search}"${P.accounts.next ? ' (load more to include others)' : ''}`;
        if (S.aStatus) return html`Every account at level ${S.aStatus.replace('_', ' ')}`;
        return html`Every registered account`;
    }
    function openBulk() {
        var nSel = Object.keys(S.sel).length;
        setSafeHTML($('#bkScope'), html`${nSel ? html`<label class="opt"><input type="radio" name="bkScope" value="selected" checked> Selected accounts (${nSel})</label>` : ''}<label class="opt"><input type="radio" name="bkScope" value="filter"${nSel ? '' : html` checked`}> ${bulkScopeLabel()}</label>`);
        var regOpts = S.regionsList.slice().sort().map(function (r) {
            return html`<label class="opt"><input type="checkbox" data-bkregion="${r}"${!S.F.region || S.F.region === r ? html` checked` : ''}> ${r}</label>`;
        });
        setSafeHTML($('#bkRegions'), regOpts.length ? html`${regOpts}` : html`<span class="hint">No regions configured.</span>`);
        bulkForm(); $('#bkProg').hidden = true; setSafeHTML($('#bkOut'), html``);
        $('#bulkDlg').classList.add('on'); $('#scrim').classList.add('on');
    }
    function bulkForm() {
        var act = $('#bkAction').value, modes = BULK_MODES[act];
        $('#bkModeF').hidden = !modes;
        if (modes) { var cur = $('#bkMode').value; setSafeHTML($('#bkMode'), html`${modes.map(function (m) { return html`<option value="${m[0]}">${m[1]}</option>`; })}`); if (modes.some(function (m) { return m[0] === cur; })) $('#bkMode').value = cur; }
        $('#bkRegF').hidden = !REGION_ACTIONS[act];
        $('#bkYes').disabled = true; setSafeHTML($('#bkOut'), html``); S.bulkDry = null;
    }
    function bulkBody(dry) {
        var act = $('#bkAction').value, body = { action: act, dry_run: dry, filter: {} };
        if (BULK_MODES[act]) body.mode = $('#bkMode').value;
        var scope = (document.querySelector('input[name="bkScope"]:checked') || {}).value;
        if (scope === 'selected') body.filter.account_ids = Object.keys(S.sel);
        else if (S.F.account) body.filter.account_ids = [S.F.account];
        else if (S.F.search) body.filter.account_ids = P.accounts.items.map(function (a) { return a.account_id; });
        else if (S.aStatus) body.filter.level = S.aStatus;
        if (body.filter.account_ids && !body.filter.account_ids.length) return null;
        if (REGION_ACTIONS[act]) {
            body.regions = $$('[data-bkregion]').filter(function (x) { return x.checked; }).map(function (x) { return x.dataset.bkregion; });
            if (!body.regions.length) return null;
        }
        return body;
    }
    function bulkDry() {
        var body = bulkBody(true);
        if (!body) { setSafeHTML($('#bkOut'), html`<span class="err">Pick at least one account and one region.</span>`); return; }
        $('#bkOut').textContent = 'Counting…';
        api('/bulk', { method: 'POST', body: body }).then(function (d) {
            if (!d.__ok) { setSafeHTML($('#bkOut'), html`<span class="err">${errMsg(d, 'Dry run failed')}</span>`); return; }
            S.bulkDry = body;
            setSafeHTML($('#bkOut'), html`${[
                html`<b>${fmt(d.accounts)} account${d.accounts === 1 ? '' : 's'}${d.regions ? ' × ' + fmt(d.regions) + ' region' + (d.regions === 1 ? '' : 's') : ''} = ${fmt(d.targets)} request${d.targets === 1 ? '' : 's'}</b>`,
                (d.sample_account_ids || []).length ? html`<div class="hint">For example: ${d.sample_account_ids.slice(0, 5).join(', ')}${d.accounts > 5 ? ', …' : ''}</div>` : '',
                d.targets ? html`<div class="hint">Nothing changes until you confirm.</div>` : ''
            ]}`);
            $('#bkYes').disabled = !d.targets;
        });
    }
    function bulkRun() {
        var body = S.bulkDry; if (!body) return;
        var run = {}; Object.keys(body).forEach(function (k) { run[k] = body[k]; }); run.dry_run = false;
        $('#bkYes').disabled = true; $('#bkDry').disabled = true;
        api('/bulk', { method: 'POST', body: run }).then(function (d) {
            $('#bkDry').disabled = false;
            if (!d.batch_id) { setSafeHTML($('#bkOut'), html`<span class="err">${errMsg(d, 'The request was not accepted')}</span>`); return; }
            S.bulkDry = null;
            $('#bkProg').hidden = false; $('#bkBar').style.width = '0%';
            $('#bkProgTxt').textContent = fmt(d.targets) + ' requests queued. Waiting for the scheduler…';
            pollRequest(d.batch_id, {
                onProgress: function (p) {
                    var c = p.counts || {}, fin = Number(c.done || 0) + Number(c.failed || 0) + Number(c.skipped || 0);
                    $('#bkBar').style.width = (p.total ? fin / p.total * 100 : 0) + '%';
                    $('#bkProgTxt').textContent = fmt(fin) + ' of ' + fmt(p.total) + ' finished · ' + progressText(p);
                },
                onDone: function (p) {
                    if (!p) { $('#bkProgTxt').textContent += ' · still running after 10 minutes; the scheduler keeps going.'; return; }
                    var o = outcome(p); toast('Bulk action: ' + o[0], o[1]);
                    if ((p.failed || []).length) setSafeHTML($('#bkOut'), html`<div class="err">Failed:</div><ul class="hint">${p.failed.slice(0, 10).map(function (f) { return html`<li>${f.target}: ${f.result}</li>`; })}</ul>`);
                    S.regions = {}; S.sel = {}; P.accounts.reload();
                }
            });
        });
    }

    function exportCsv(type) {
        type = type || 'records';
        var p = { type: type };
        if (type === 'quotas') { var o = P.quotas.params(); delete o.limit; Object.keys(o).forEach(function (k) { p[k] = o[k]; }); }
        else if (type === 'records') { p.path_status = S.recF; p.account_id = S.F.account; }
        else { p.account_id = S.F.account; p.q = S.F.search; p.level = S.aStatus; }
        toast('Preparing the CSV…', 'info');
        fetch(BASE + '/export' + qs(p), { credentials: 'same-origin' })
            .then(function (r) {
                // 429: an export of this user is running, or too many are (Retry-After).
                if (r.status === 429) return r.json().catch(function () { return null; }).then(function (d) { var e = new Error(errMsg(d, 'Too many exports are running; retry shortly')); e.busy = true; throw e; });
                if (!r.ok) throw new Error();
                return r.text();
            })
            .then(function (text) {
                var a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([text], { type: 'text/csv' }));
                a.download = 'quotawarden_' + type + '.csv'; a.click(); URL.revokeObjectURL(a.href);
                var st = QW.exportStatus(text);
                toast(st === 'complete' ? 'CSV exported' : 'CSV exported, but incomplete (' + (st === 'truncated' ? 'time limit or read error' : 'connection cut') + '). Narrow the filters for the rest.', st === 'complete' ? '' : 'err');
            })
            .catch(function (e) { toast(e && e.busy ? 'Export not started: ' + e.message : 'Export failed', 'err'); });
    }
    function subscribe() {
        var e = $('#nEnd').value.trim(); if (!e) { toast('Enter an address first', 'err'); return; }
        var b = $('#nAdd'); b.disabled = true;
        api('/notifications/subscribe', { method: 'POST', body: { topic: segPick('nTopicSeg'), protocol: segPick('nProtoSeg'), endpoint: e } }).then(function (d) {
            if (d.status === 'subscribed') { toast(d.message || 'Subscribed'); $('#nEnd').value = ''; loadSubs(); }
            else toast('Failed: ' + errMsg(d, 'unknown error'), 'err');
        }).then(function () { applyRole(); });
    }
    function unsubscribe(arn) {
        confirmBox('Remove subscriber?', 'This address stops receiving these notifications.', 'Remove', true).then(function (ok) {
            if (!ok) return;
            api('/notifications/unsubscribe', { method: 'POST', body: { subscription_arn: arn } }).then(function (d) {
                if (d.status === 'unsubscribed') { toast('Subscriber removed'); loadSubs(); } else toast('Failed: ' + errMsg(d, 'unknown error'), 'err');
            });
        });
    }

    // ------------------------------------------------------------------- events
    document.addEventListener('click', function (e) {
        var m = e.target.closest('[data-menu]');
        $$('.menu.open').forEach(function (x) { if (!m || x.id !== m.dataset.menu) x.classList.remove('open'); });
        if (m) { e.stopPropagation(); e.preventDefault(); var mm = document.getElementById(m.dataset.menu); if (mm) { if (mm.classList.toggle('open')) placeMenu(m, mm); } return; }
        if (e.target.closest('.pick')) return;
        var q = e.target.closest('[data-quota]'); if (q) { openQuota(Number(q.dataset.quota)); return; }
        var ev = e.target.closest('[data-event]'); if (ev) { openEvent(Number(ev.dataset.event)); return; }
        var rc = e.target.closest('[data-record]'); if (rc) { openRecord(Number(rc.dataset.record)); return; }
        var g = e.target.closest('[data-go]');
        if (g && !e.target.closest('[data-action]')) { if (g.dataset.rec !== undefined) S.recF = g.dataset.rec; go(g.dataset.go, g.dataset.util !== undefined ? g.dataset.util : undefined); return; }
        var a = e.target.closest('[data-action]'); if (!a) return;
        if (a.hasAttribute('data-admin') && !S.me.is_admin) { toast('Admins only', 'err'); return; }
        var act = a.dataset.action, id = a.dataset.id, v = a.dataset.v;
        if (act === 'refresh') refreshAll();
        else if (act === 'export') exportCsv(v);
        else if (act === 'close') closeAll();
        else if (act === 'retry') { P[v].reload(); }
        else if (act === 'more') { P[v].more(); }
        else if (act === 'toggleAcc') {
            if (e.target.closest('.edit,.ddw')) return;
            S.openAcc[id] = !S.openAcc[id]; rerenderAccounts();
        }
        else if (act === 'covOpen') { S.covOpen[id] = !S.covOpen[id]; renderCoverage(); }
        else if (act === 'tab') { S.accTab[id] = v; rerenderAccounts(); }
        else if (act === 'amSel') { S.amSel[id] = v; rerenderAccounts(); }
        else if (act === 'amMore') { var sel = S.amSel[id] || 'unmanaged_in_use', cur = S.assess[id + ':' + sel]; loadAssess(id, sel, (cur ? cur.page : 0) + 1); }
        else if (act === 'fold') { S.regOpen[a.dataset.k] = !S.regOpen[a.dataset.k]; rerenderAccounts(); }
        else if (act === 'am') amAction(id, a.dataset.r, v);
        else if (act === 'enforce') toggleEnforce(id, a.dataset.r);
        else if (act === 'renameAcc') { e.stopPropagation(); renameAccount(id); }
        else if (act === 'renameTenant') renameTenant(id);
        else if (act === 'collectAcc') collectAccount(id);
        else if (act === 'bulk') openBulk();
        else if (act === 'evAcc') { closeAll(); S.openAcc[id] = true; pickAccount(id); go('accounts'); }
        else if (act === 'resolveRec') recAction(Number(a.dataset.i), 'resolve');
        else if (act === 'reopenRec') recAction(Number(a.dataset.i), 'reopen');
        else if (act === 'showQuotas') { pickAccount(id); go('quotas'); }
        else if (act === 'aStatus') { S.aStatus = v; P.accounts.ensure(); renderAccounts(); }
        else if (act === 'qSeg') { $('#qUtil').value = v; P.quotas.ensure(); show(current); }
        else if (act === 'covF') { S.covF = v; P.coverage.ensure(); renderCoverage(); }
        else if (act === 'recF') { S.recF = v; P.records.ensure(); renderRecords(); }
        else if (act === 'unsub') unsubscribe(a.dataset.arn);
    });
    document.addEventListener('change', function (e) {
        var pk = e.target.dataset && e.target.dataset.pick;
        if (pk) { if (e.target.checked) S.sel[pk] = 1; else delete S.sel[pk]; renderSelInfo(); return; }
        if (e.target.id === 'selAll') {
            P.accounts.items.forEach(function (a) { if (e.target.checked) S.sel[a.account_id] = 1; else delete S.sel[a.account_id]; });
            rerenderAccounts(); renderSelInfo(); return;
        }
        if (e.target.dataset && e.target.dataset.bkregion !== undefined) bulkForm();
        if (e.target.name === 'bkScope') bulkForm();
    });
    // Filters: the account combobox writes the hidden #fAccount select.
    function filtersChanged() { S.ovTop = null; S.ovEvents = null; loadView(current); }
    var cbo = null;
    function pickAccount(id) {
        var a = S.acc[id];
        if (cbo) cbo.setValue(id, a && a.name && a.name !== id ? a.name + ' · ' + id : id, true);
        else { S.F.account = id; filtersChanged(); }
    }
    function recentStore() { try { return new QW.RecentStore(window.localStorage); } catch (err) { return new QW.RecentStore(null); } }
    cbo = new QW.Combobox($('#accInput'), $('#accList'), $('#fAccount'), function (q, signal) {
        return api('/accounts' + qs({ q: q, limit: 200 }), { signal: signal }).then(function (d) {
            if (!d.__ok) throw new Error(errMsg(d, 'Search failed'));
            (d.items || []).forEach(remember);
            return { items: d.items || [], total: d.total };
        });
    }, { recent: recentStore(), status: $('#accStatus') });
    $('#fAccount').addEventListener('change', function (e) { S.F.account = e.target.value; filtersChanged(); });
    $('#fRegion').addEventListener('change', function (e) { S.F.region = e.target.value; filtersChanged(); });
    var searchLater = QW.debounce(function () {
        if (current !== 'accounts' && current !== 'quotas') go('accounts'); else loadView(current);
    }, 250);
    $('#gSearch').addEventListener('input', function (e) { S.F.search = e.target.value.trim().slice(0, 200); searchLater(); });
    $('#attSort').addEventListener('change', renderOverview);
    ['#qUtil', '#qService'].forEach(function (s) { $(s).addEventListener('change', function () { P.quotas.ensure(); show(current); }); });
    $('#qSearch').addEventListener('input', QW.debounce(function () { P.quotas.ensure(); renderQuotas(); }, 250));
    document.addEventListener('input', function (e) {
        var id = e.target.dataset && e.target.dataset.amsearch; if (!id) return;
        S.assessPage[id] = S.assessPage[id] || {}; S.assessPage[id].q = e.target.value;
        var pos = e.target.selectionStart; rerenderAccounts();
        var el = document.querySelector('[data-amsearch="' + id + '"]'); if (el) { el.focus(); el.setSelectionRange(pos, pos); }
    });
    $$('.nav[data-page]').forEach(function (n) { n.addEventListener('click', function () { go(n.dataset.page); }); });
    $('#backBtn').addEventListener('click', goBack);
    $('#ctxClear').addEventListener('click', function () { $('#qUtil').value = ''; P.quotas.ensure(); show(current); });
    $('#scrim').addEventListener('click', closeAll);
    document.addEventListener('keydown', function (e) {
        if (e.key !== 'Escape' || e.target.matches('input,select')) return;
        if ($('#scrim').classList.contains('on')) closeAll(); else if (current !== 'overview') goBack();
    });
    $('#themeBtn').addEventListener('click', function () {
        var light = document.body.classList.toggle('light'); localStorage.setItem('qw-theme', light ? 'light' : 'dark');
        $('#themeLbl').textContent = light ? 'Dark mode' : 'Light mode';
    });
    if (localStorage.getItem('qw-theme') === 'light') { document.body.classList.add('light'); $('#themeLbl').textContent = 'Dark mode'; }
    $('#collectBtn').addEventListener('click', collectNow);
    $('#nAdd').addEventListener('click', subscribe);
    $('#bkAction').addEventListener('change', bulkForm);
    $('#bkMode').addEventListener('change', bulkForm);
    $('#bkDry').addEventListener('click', bulkDry);
    $('#bkYes').addEventListener('click', bulkRun);
    $('#bkNo').addEventListener('click', closeAll);
    ['nTopicSeg', 'nProtoSeg'].forEach(function (id) {
        $('#' + id).addEventListener('click', function (e) {
            var b = e.target.closest('button'); if (!b) return;
            $$('#' + id + ' button').forEach(function (x) { x.classList.toggle('on', x === b); });
            if (id === 'nProtoSeg') $('#nEnd').placeholder = b.dataset.v === 'email' ? 'name@example.com' : b.dataset.v === 'https' ? 'https://hooks.example.com/quotawarden' : '+44 7700 900123';
        });
    });

    var start = (location.hash || '').replace('#', '');
    // Deep link: /?open=<account_id>&tab=regions|am|scan opens that account.
    var qp = new URLSearchParams(location.search), openId = qp.get('open');
    if (openId && /^\d{12}$/.test(openId)) {
        S.openAcc[openId] = true; if (qp.get('tab')) S.accTab[openId] = qp.get('tab'); start = 'accounts';
        S.F.account = openId; cbo.setValue(openId, openId, false);
    }
    applyRole();
    history.replaceState({ page: 'overview' }, '', '#overview');
    loadMe();
    loadSummary().then(function (d) {
        var st = d && d.collect_status ? d.collect_status.status : '';
        if (st === 'pending' || st === 'running') watchCollect(false);
    });
    // A deep link opens its page directly (Back still returns to Overview).
    if (TITLES[start] && start !== 'overview') { trail.push('overview'); history.pushState({ page: start }, '', '#' + start); show(start); }
    else show('overview');
})();
