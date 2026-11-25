/* Wiring for combobox_1000.html (kept out of the page so it needs no inline script). */
(function () {
    'use strict';
    var QW = window.QW, FA = window.FakeAccounts;
    var sel = document.getElementById('fAccount');
    var cbo = new QW.Combobox(document.getElementById('cboInput'), document.getElementById('cboList'), sel,
        function (q) {
            // Simulate the server: answer after a short delay.
            return new Promise(function (res) { setTimeout(function () { res(FA.search(q, 200)); }, 30); });
        },
        { recent: new QW.RecentStore(window.localStorage), status: document.getElementById('cboStatus') });
    sel.addEventListener('change', function () {
        document.getElementById('picked').textContent = 'Selected: ' + (sel.value || 'all accounts');
    });
    window.demoCombobox = cbo;

    var rows = [];
    for (var i = 0; i < 10000; i++) {
        var a = FA.accounts[i % FA.accounts.length];
        rows.push({ n: i + 1, a: a, pct: (i * 37) % 101 });
    }
    var open = {};
    var vl = new QW.VirtualList(document.getElementById('vTable'), {
        rowHeight: 44,
        renderRow: function (r) {
            var html = QW.html;
            return html`<div class="li q-g" data-n="${r.n}"><span class="dot h-${r.a.health}"></span><div><div class="nm">#${r.n} ${r.a.name}</div></div><div>${r.pct}%</div><div class="sub">${r.a.customer_name}</div><span class="tw">›</span></div>${open[r.n] ? html`<div class="note2">Expanded row ${r.n}. Its measured height is kept while scrolling.</div>` : ''}`;
        }
    });
    vl.setItems(rows);
    document.getElementById('vTable').addEventListener('click', function (e) {
        var li = e.target.closest('[data-n]'); if (!li) return;
        var n = Number(li.getAttribute('data-n')); open[n] = !open[n]; vl.render();
    });
    setInterval(function () {
        document.getElementById('vInfo').textContent = rows.length.toLocaleString('en-US') + ' rows, ' +
            document.querySelectorAll('#vTable .vl-row').length + ' in the DOM. Click a row to expand it.';
    }, 500);
})();
