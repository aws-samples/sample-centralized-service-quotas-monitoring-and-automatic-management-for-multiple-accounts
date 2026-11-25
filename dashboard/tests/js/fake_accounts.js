/* 1,000 synthetic accounts for the combobox demo page and the node tests.
 * search() follows the server's account search: every word must match the
 * account ID, name or customer (case-insensitive), needs-attention first,
 * at most 200 items plus the total.
 */
(function (root, factory) {
    'use strict';
    if (typeof module === 'object' && module.exports) module.exports = factory();
    else root.FakeAccounts = factory();
}(typeof self !== 'undefined' ? self : this, function () {
    'use strict';
    var HEALTH = ['access', 'critical', 'warning', 'attention', 'ok'];
    var RANK = { access: 0, critical: 1, warning: 2, attention: 3, ok: 4 };
    var CUSTOMERS = ['Northwind Traders', 'Contoso Retail', 'Fabrikam Labs', 'Tailspin Toys', 'Wide World Importers',
        'Adventure Works', 'Litware Health', 'Proseware Media', 'Lucerne Publishing', 'Trey Research'];
    var ENVS = ['prod', 'staging', 'dev', 'sandbox', 'data', 'shared-services', 'analytics', 'security'];

    function make(n) {
        var out = [];
        for (var i = 0; i < n; i++) {
            var cust = CUSTOMERS[i % CUSTOMERS.length];
            var health = i % 97 === 0 ? 'access' : i % 41 === 0 ? 'critical' : i % 17 === 0 ? 'warning' : i % 9 === 0 ? 'attention' : 'ok';
            out.push({
                account_id: String(100000000000 + i * 7919),
                name: cust.split(' ')[0].toLowerCase() + '-' + ENVS[i % ENVS.length] + '-' + (i + 1),
                customer_name: cust,
                health: health,
                worst_level: health === 'access' || health === 'attention' ? 'watch' : health
            });
        }
        // One hostile name, so the demo shows escaping at work.
        out[3].name = '<img src=x onerror=alert(1)> test';
        return out;
    }

    var ACCOUNTS = make(1000);

    function search(q, limit) {
        var ws = String(q || '').toLowerCase().split(/\s+/).filter(Boolean);
        var hits = ACCOUNTS.filter(function (a) {
            var hay = (a.account_id + ' ' + a.name + ' ' + a.customer_name).toLowerCase();
            return ws.every(function (w) { return hay.indexOf(w) >= 0; });
        }).sort(function (a, b) {
            return (RANK[a.health] - RANK[b.health]) || a.name.toLowerCase().localeCompare(b.name.toLowerCase()) ||
                a.account_id.localeCompare(b.account_id);
        });
        return { items: hits.slice(0, limit || 200), total: hits.length };
    }

    return { accounts: ACCOUNTS, search: search, make: make, HEALTH: HEALTH };
}));
