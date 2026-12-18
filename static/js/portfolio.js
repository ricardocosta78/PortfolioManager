// ── State ────────────────────────────────────────────────────────────────────
let _sellRow = null;
let _editRow = null;
let _lastXirrSummary = null;

// ── Formatters ───────────────────────────────────────────────────────────────
function fmtMoney(v) {
    return pmFmtMoney(v, 'USD');
}
function sign(v) { return v >= 0 ? '+' : '-'; }

function fmtDisplayCell(valUsd) {
    const conv = pmConvertMoney(valUsd, 'USD');
    if (conv === null || isNaN(conv)) return '—';
    return pmGetCurrencySymbol() + conv.toLocaleString('pt-PT', {minimumFractionDigits: 2, maximumFractionDigits: 2});
}

function updatePortfolioCurrencyHeaders() {
    const sym = pmGetCurrencySymbol();
    document.querySelectorAll('.pm-ccy-sym').forEach(el => { el.textContent = sym; });
    const optPL = document.getElementById('optSortPL');
    if (optPL) optPL.textContent = `Ganho / Perda (${sym}) (Maior → Menor)`;
    const optInv = document.getElementById('optSortInv');
    if (optInv) optInv.textContent = `Investido (${sym}) (Maior → Menor)`;
    document.querySelectorAll('#portfolioBody tr[data-id]').forEach(row => {
        row.cells[2].setAttribute('data-label', `P. Médio (${sym})`);
        row.cells[3].setAttribute('data-label', `P. Atual (${sym})`);
        row.cells[4].setAttribute('data-label', `Investido (${sym})`);
        row.cells[5].setAttribute('data-label', `Ganho/Perda (${sym})`);
    });
}

function setRowCanonicalData(row, qty, avgUsd, curUsd, investedUsd, loading = false) {
    row.dataset.qty = String(qty);
    row.dataset.avgUsd = String(avgUsd);
    row.dataset.curUsd = (curUsd !== null && curUsd !== undefined && !isNaN(curUsd)) ? String(curUsd) : '';
    row.dataset.curLoading = loading ? '1' : '';
    row.dataset.investedUsd = String(investedUsd);
    formatRowMoneyCells(row);
}

function formatRowMoneyCells(row) {
    const avgUsd = parseFloat(row.dataset.avgUsd);
    const invUsd = parseFloat(row.dataset.investedUsd);
    row.cells[2].textContent = !isNaN(avgUsd) ? fmtDisplayCell(avgUsd) : '—';
    if (row.dataset.curLoading === '1') {
        row.cells[3].innerHTML = '<span class="spinner-sm"></span>';
    } else if (row.dataset.curUsd !== '' && row.dataset.curUsd !== undefined) {
        const curUsd = parseFloat(row.dataset.curUsd);
        row.cells[3].textContent = !isNaN(curUsd) ? fmtDisplayCell(curUsd) : '—';
    } else {
        row.cells[3].textContent = '—';
    }
    row.cells[4].textContent = !isNaN(invUsd) ? fmtDisplayCell(invUsd) : '—';
}

// ── Build table row HTML ─────────────────────────────────────────────────────
function buildRowHtml(symbol, quantity, purchasePrice, currentPriceHtml, totalPurchase) {
    const safeSym = escapeHtml(symbol);
    const encSym  = encodeURIComponent(symbol);
    const cSym    = pmGetCurrencySymbol();
    return `
        <td class="sym-cell" data-label="Ticker">
          <a class="sym-link" href="/stock_analysis?symbol=${encSym}" title="Ver análise de ${safeSym}">${safeSym}</a>
        </td>
        <td data-label="Qtd.">${quantity}</td>
        <td data-label="P. Médio (${cSym})">${fmtDisplayCell(purchasePrice)}</td>
        <td data-label="P. Atual (${cSym})">${currentPriceHtml}</td>
        <td data-label="Investido (${cSym})">${fmtDisplayCell(totalPurchase)}</td>
        <td data-label="Ganho/Perda (${cSym})">—</td>
        <td data-label="G/P (%)">—</td>
        <td data-label="% Port.">—</td>
        <td data-label="Ações">
          <div class="row-actions">
            <button class="btn-edit-row" onclick="openEditModal(this)" title="Editar posição">✏️</button>
            <button class="btn-sell-row" onclick="openSellModal(this)">Vender</button>
            <button class="btn-del-row"  onclick="removeStock(this)" title="Remover">🗑️</button>
          </div>
        </td>`;
}

// ── Summary KPI cards ─────────────────────────────────────────────────────────
function updateSummaryCards() {
    const rows = Array.from(document.querySelectorAll('#portfolioBody tr[data-id]'));

    let totalInvested = 0, totalCurrent = 0;
    rows.forEach(row => {
        const qty          = parseFloat(row.dataset.qty) || 0;
        const curRaw       = row.dataset.curUsd;
        const currentPrice = (curRaw !== '' && curRaw !== undefined) ? parseFloat(curRaw) : NaN;
        const invested     = parseFloat(row.dataset.investedUsd) || 0;
        totalInvested += invested;
        totalCurrent  += !isNaN(currentPrice) ? (qty * currentPrice) : invested;
    });

    const pl  = totalCurrent - totalInvested;
    const pct = totalInvested > 0 ? (pl / totalInvested * 100) : 0;

    document.getElementById('kpiInvested').textContent = fmtMoney(totalInvested);
    document.getElementById('kpiCurrent').textContent  = fmtMoney(totalCurrent);

    const plEl = document.getElementById('kpiPL');
    plEl.textContent = pmFmtMoney(pl, 'USD', { signed: true });
    plEl.className   = 'kpi-value ' + (pl >= 0 ? 'pos' : 'neg');

    const pctEl = document.getElementById('kpiPct');
    pctEl.textContent = sign(pct) + Math.abs(pct).toFixed(2) + '%';
    pctEl.className   = 'kpi-value ' + (pct >= 0 ? 'pos' : 'neg');
    return totalCurrent;
}

function renderPortfolioXirr() {
    const xEl = document.getElementById('kpiXirr');
    const subEl = document.getElementById('kpiXirrSub');
    const xs = _lastXirrSummary;
    if (!xEl || !xs) return;
    if (xs.xirr_pct !== null && xs.xirr_pct !== undefined && !isNaN(xs.xirr_pct)) {
        const pos = xs.xirr_pct >= 0;
        xEl.textContent = (pos ? '+' : '') + xs.xirr_pct.toFixed(2) + '%';
        xEl.className = 'kpi-value ' + (pos ? 'pos' : 'neg');
    } else {
        xEl.textContent = '—';
        xEl.className = 'kpi-value';
    }
    if (xs.source === 'cashflows') {
        subEl.textContent = `Dep. líq: ${pmFmtMoney(Math.abs(xs.net_deposited || 0), 'EUR')}`;
    } else {
        subEl.textContent = 'Via transações (USD)';
    }
}

let _lastXirrVal = null;
async function updatePortfolioXirr(totalCurrentUsd) {
    const xEl = document.getElementById('kpiXirr');
    if (!xEl) return;
    if (_lastXirrVal === totalCurrentUsd) return;
    _lastXirrVal = totalCurrentUsd;
    try {
        const res = await apiFetch('/api/xirr', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ current_value_usd: totalCurrentUsd }),
        });
        const xs = await res.json();
        _lastXirrSummary = xs;
        if (xs && xs.eurusd_rate) pmSetFxRate(xs.eurusd_rate);
        renderPortfolioXirr();
    } catch {
        xEl.textContent = '—';
    }
}

// ── Portfolio percentages (P/L + % Port.) ────────────────────────────────────
function updatePortfolioPercentages() {
    const tbody = document.getElementById('portfolioBody');
    const rows  = Array.from(tbody.querySelectorAll('tr[data-id]'));

    if (!rows.length && !tbody.querySelector('.loading-cell')) {
        tbody.innerHTML = '<tr><td colspan="9" class="empty-cell">Portfólio vazio. Clica em "+ Adicionar Ação" para começar.</td></tr>';
        const cnt = document.getElementById('portfolioCount');
        if (cnt) cnt.textContent = '';
        updateSummaryCards();
        updateChartFromTable();
        return;
    }

    const totalInvestment = rows.reduce((acc, row) => {
        return acc + (parseFloat(row.dataset.investedUsd) || 0);
    }, 0);

    const totalCurrentVal = rows.reduce((acc, row) => {
        const qty = parseFloat(row.dataset.qty) || 0;
        const cp  = (row.dataset.curUsd !== '' && row.dataset.curUsd !== undefined) ? parseFloat(row.dataset.curUsd) : NaN;
        const inv = parseFloat(row.dataset.investedUsd) || 0;
        return acc + (!isNaN(cp) ? (qty * cp) : inv);
    }, 0);

    rows.forEach(row => {
        formatRowMoneyCells(row);
        const qty          = parseFloat(row.dataset.qty) || 0;
        const currentPrice = (row.dataset.curUsd !== '' && row.dataset.curUsd !== undefined) ? parseFloat(row.dataset.curUsd) : NaN;
        const invested     = parseFloat(row.dataset.investedUsd) || 0;
        const curVal       = !isNaN(currentPrice) ? (qty * currentPrice) : invested;

        if (isNaN(currentPrice)) {
            row.cells[5].textContent = '—';
            row.cells[6].textContent = '—';
            row.setAttribute('data-pl', '');
            row.setAttribute('data-pl-pct', '');
        } else {
            const pl    = curVal - invested;
            const plPct = invested > 0 ? (pl / invested * 100) : 0;
            row.cells[5].innerHTML = `<span class="${pl >= 0 ? 'pos' : 'neg'}">${pmFmtMoney(pl, 'USD', { signed: true })}</span>`;
            row.cells[6].innerHTML = `<span class="${plPct >= 0 ? 'pos' : 'neg'}">${plPct >= 0 ? '+' : ''}${plPct.toFixed(2)}%</span>`;
            row.setAttribute('data-pl', String(pl));
            row.setAttribute('data-pl-pct', String(plPct));
        }

        const portPct = totalCurrentVal > 0
            ? (curVal / totalCurrentVal * 100)
            : (totalInvestment > 0 ? (invested / totalInvestment * 100) : 0);
        row.cells[7].textContent = portPct.toFixed(2) + '%';
        row.setAttribute('data-weight', String(portPct));
        row.setAttribute('data-invested', String(invested));
    });

    const totalCurrent = updateSummaryCards();
    applyPortfolioFilterAndSort();
    updateChartFromTable();
    if (rows.length && !tbody.querySelector('.spinner-sm')) {
        updatePortfolioXirr(totalCurrent);
    }
}

// ── Filter & Sort rows without removing them (keeps KPIs/charts accurate) ───
function applyPortfolioFilterAndSort() {
    const tbody = document.getElementById('portfolioBody');
    const rows  = Array.from(tbody.querySelectorAll('tr[data-id]'));
    if (!rows.length) return;

    const searchEl = document.getElementById('portfolioSearch');
    const sortEl   = document.getElementById('portfolioSort');
    const countEl  = document.getElementById('portfolioCount');

    const query  = searchEl ? searchEl.value.trim().toUpperCase() : '';
    const sortBy = sortEl ? sortEl.value : 'weight_desc';

    const numAttr = (row, attr, fallback) => {
        const raw = row.getAttribute(attr);
        if (raw === null || raw === '') return fallback;
        const n = parseFloat(raw);
        return isNaN(n) ? fallback : n;
    };

    rows.sort((a, b) => {
        const symA = (a.getAttribute('data-symbol') || a.cells[0].textContent.trim()).toUpperCase();
        const symB = (b.getAttribute('data-symbol') || b.cells[0].textContent.trim()).toUpperCase();
        switch (sortBy) {
            case 'symbol_asc':
                return symA.localeCompare(symB);
            case 'pl_pct_desc':
                return numAttr(b, 'data-pl-pct', -1e12) - numAttr(a, 'data-pl-pct', -1e12);
            case 'pl_pct_asc':
                return numAttr(a, 'data-pl-pct', 1e12) - numAttr(b, 'data-pl-pct', 1e12);
            case 'pl_desc':
                return numAttr(b, 'data-pl', -1e12) - numAttr(a, 'data-pl', -1e12);
            case 'invested_desc':
                return numAttr(b, 'data-invested', 0) - numAttr(a, 'data-invested', 0);
            case 'weight_desc':
            default:
                return numAttr(b, 'data-weight', 0) - numAttr(a, 'data-weight', 0);
        }
    });

    const frag = document.createDocumentFragment();
    let visible = 0;
    rows.forEach(row => {
        const sym = (row.getAttribute('data-symbol') || row.cells[0].textContent.trim()).toUpperCase();
        const match = !query || sym.includes(query);
        row.style.display = match ? '' : 'none';
        if (match) visible++;
        frag.appendChild(row);
    });
    tbody.appendChild(frag);

    if (countEl) {
        countEl.textContent = query
            ? `${visible} de ${rows.length} posições`
            : `${rows.length} posiç${rows.length === 1 ? 'ão' : 'ões'}`;
    }
}

// ── Modal helpers ─────────────────────────────────────────────────────────────
function openModal(id)  { document.getElementById(id).style.display = 'flex'; }
function closeModal(id) { document.getElementById(id).style.display = 'none'; }

// ── Init listeners ────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
    if (typeof pmAttachTickerAutocomplete === 'function') {
        pmAttachTickerAutocomplete('mSym', () => {
            document.getElementById('mSym').dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
        });
    }
    document.getElementById('btnAddStock').addEventListener('click', () => {
        document.getElementById('mSym').value   = '';
        document.getElementById('mQty').value   = '';
        document.getElementById('mPrice').value = '';
        document.getElementById('mPriceHint').textContent = '';
        openModal('modalAdd');
        document.getElementById('mSym').focus();
    });

    document.getElementById('mSym').addEventListener('keydown', async e => {
        if (e.key !== 'Enter') return;
        const sym = document.getElementById('mSym').value.trim().toUpperCase();
        if (!sym) return;
        document.getElementById('mSym').value = sym;
        const hint = document.getElementById('mPriceHint');
        hint.textContent = 'A obter preço atual...';
        try {
            const r = await apiFetch('/get_price', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({symbol: sym})
            });
            const d = await r.json();
            if (d.price) {
                const p = parseFloat(d.price).toFixed(2);
                hint.textContent = `Preço atual: $${p}`;
                document.getElementById('mPrice').value = p;
            } else {
                hint.textContent = d.error || 'Preço não disponível';
            }
        } catch {
            hint.textContent = 'Erro ao obter preço';
        }
        document.getElementById('mQty').focus();
    });

    document.getElementById('mQty').addEventListener('keydown', e => {
        if (e.key === 'Enter') document.getElementById('mPrice').focus();
    });
    document.getElementById('mPrice').addEventListener('keydown', e => {
        if (e.key === 'Enter') confirmAddStock();
    });

    document.getElementById('sQty').addEventListener('keydown', e => {
        if (e.key === 'Enter') document.getElementById('sPrice').focus();
    });
    document.getElementById('sPrice').addEventListener('keydown', e => {
        if (e.key === 'Enter') confirmSell();
    });

    document.getElementById('eQty').addEventListener('keydown', e => {
        if (e.key === 'Enter') document.getElementById('ePrice').focus();
    });
    document.getElementById('ePrice').addEventListener('keydown', e => {
        if (e.key === 'Enter') confirmEditStock();
    });

    ['modalAdd', 'modalSell', 'modalEdit'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener('click', e => { if (e.target === e.currentTarget) closeModal(id); });
    });

    const pSearch = document.getElementById('portfolioSearch');
    if (pSearch) pSearch.addEventListener('input', applyPortfolioFilterAndSort);
    const pSort = document.getElementById('portfolioSort');
    if (pSort) pSort.addEventListener('change', applyPortfolioFilterAndSort);

    updatePortfolioCurrencyHeaders();
    window.addEventListener('pm:currency-change', () => {
        updatePortfolioCurrencyHeaders();
        updatePortfolioPercentages();
        renderPortfolioXirr();
    });

    loadPortfolio();
    checkPriceAlerts();
});

// ── Add Stock ─────────────────────────────────────────────────────────────────
async function confirmAddStock() {
    const symbol        = document.getElementById('mSym').value.trim().toUpperCase();
    const quantity      = parseFloat(document.getElementById('mQty').value);
    const purchasePrice = parseFloat(document.getElementById('mPrice').value);

    if (!symbol)                                   { alert('Introduz o ticker.');  return; }
    if (isNaN(quantity) || quantity <= 0)          { alert('Quantidade inválida.'); return; }
    if (isNaN(purchasePrice) || purchasePrice <= 0){ alert('Preço inválido.');      return; }

    let currentPrice = purchasePrice;
    try {
        const r = await apiFetch('/get_price', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({symbol})
        });
        const d = await r.json();
        if (d.price) currentPrice = parseFloat(d.price);
    } catch { /* fallback para preço de compra */ }

    const tbody = document.getElementById('portfolioBody');
    const emptyRow = tbody.querySelector('.empty-cell');
    if (emptyRow) emptyRow.closest('tr').remove();

    const existingRow = Array.from(tbody.querySelectorAll('tr[data-id]'))
        .find(r => (r.getAttribute('data-symbol') || r.cells[0].textContent.trim()) === symbol);

    if (existingRow) {
        const existingQty   = parseFloat(existingRow.dataset.qty) || 0;
        const existingTotal = parseFloat(existingRow.dataset.investedUsd) || 0;
        const newQty        = +(existingQty + quantity).toFixed(8);
        const newTotal      = existingTotal + (quantity * purchasePrice);
        const newAvgPrice   = newTotal / newQty;

        const stockId = existingRow.getAttribute('data-id');
        try {
            const res = await apiFetch(`/update_stock/${stockId}`, {
                method: 'PUT',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({quantity: newQty, purchase_price: newAvgPrice})
            });
            const data = await res.json();
            if (!res.ok || data.error) { alert(data.error || 'Erro ao atualizar posição.'); return; }

            existingRow.cells[1].textContent = newQty;
            setRowCanonicalData(existingRow, newQty, newAvgPrice, currentPrice, newTotal, false);
            await registerTransaction(symbol, 'compra', quantity, purchasePrice);
        } catch {
            alert('Erro de rede ao atualizar posição.');
            return;
        }
    } else {
        try {
            const res = await apiFetch('/add_stock', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({symbol, quantity, purchase_price: purchasePrice})
            });
            const data = await res.json();
            if (!res.ok || data.error) { alert(data.error || 'Erro ao adicionar ação.'); return; }

            const row = tbody.insertRow();
            const totalPurchase = purchasePrice * quantity;
            row.setAttribute('data-id', String(data.id));
            row.setAttribute('data-symbol', symbol);
            row.innerHTML = buildRowHtml(symbol, quantity, purchasePrice, fmtDisplayCell(currentPrice), totalPurchase);
            setRowCanonicalData(row, quantity, purchasePrice, currentPrice, totalPurchase, false);
            await registerTransaction(symbol, 'compra', quantity, purchasePrice);
        } catch {
            alert('Erro de rede ao adicionar ação.');
            return;
        }
    }

    updatePortfolioPercentages();
    closeModal('modalAdd');
}

// ── Edit Position modal ───────────────────────────────────────────────────────
function openEditModal(btn) {
    _editRow = btn.closest('tr');
    const symbol   = _editRow.getAttribute('data-symbol') || _editRow.cells[0].textContent.trim();
    const qty      = parseFloat(_editRow.dataset.qty) || 0;
    const avgPrice = parseFloat(_editRow.dataset.avgUsd) || 0;

    document.getElementById('editSymLabel').textContent = symbol;
    document.getElementById('eQty').value   = qty;
    document.getElementById('ePrice').value = avgPrice.toFixed(2);
    openModal('modalEdit');
    document.getElementById('eQty').focus();
}

async function confirmEditStock() {
    if (!_editRow) return;
    const stockId = _editRow.getAttribute('data-id');
    const newQty  = parseFloat(document.getElementById('eQty').value);
    const newAvg  = parseFloat(document.getElementById('ePrice').value);

    if (isNaN(newQty) || newQty <= 0) { alert('Quantidade inválida.'); return; }
    if (isNaN(newAvg) || newAvg <= 0) { alert('Preço médio inválido.'); return; }

    try {
        const res = await apiFetch(`/update_stock/${stockId}`, {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({quantity: newQty, purchase_price: newAvg})
        });
        const data = await res.json();
        if (!res.ok || data.error) { alert(data.error || 'Erro ao atualizar.'); return; }

        const existingCur = (_editRow.dataset.curUsd !== '' && _editRow.dataset.curUsd !== undefined)
            ? parseFloat(_editRow.dataset.curUsd) : null;
        _editRow.cells[1].textContent = newQty;
        setRowCanonicalData(_editRow, newQty, newAvg, existingCur, newQty * newAvg, false);
        updatePortfolioPercentages();
        closeModal('modalEdit');
        _editRow = null;
    } catch {
        alert('Erro de rede ao guardar alterações.');
    }
}

// ── Sell modal (persiste venda parcial e venda total na BD) ──────────────────
function openSellModal(btn) {
    _sellRow = btn.closest('tr');
    const symbol   = _sellRow.getAttribute('data-symbol') || _sellRow.cells[0].textContent.trim();
    const maxQty   = parseFloat(_sellRow.dataset.qty) || 0;
    const curUsd   = (_sellRow.dataset.curUsd !== '' && _sellRow.dataset.curUsd !== undefined)
        ? parseFloat(_sellRow.dataset.curUsd) : NaN;
    const curStr   = !isNaN(curUsd) ? curUsd.toFixed(2) : '';

    document.getElementById('sellSymLabel').textContent = symbol;
    document.getElementById('sQty').value   = '';
    document.getElementById('sPrice').value = curStr;
    document.getElementById('sMaxHint').textContent = `Máximo disponível: ${maxQty}`;
    document.getElementById('sCurHint').textContent =
        curStr ? `Preço atual de mercado: $${curStr}` : '';

    openModal('modalSell');
    document.getElementById('sQty').focus();
}

async function confirmSell() {
    if (!_sellRow) return;

    const row        = _sellRow;
    const stockId    = row.getAttribute('data-id');
    const symbol     = row.getAttribute('data-symbol') || row.cells[0].textContent.trim();
    const currentQty = parseFloat(row.dataset.qty) || 0;
    const avgPrice   = parseFloat(row.dataset.avgUsd) || 0;
    const sellQty    = parseFloat(document.getElementById('sQty').value);
    const sellPrice  = parseFloat(document.getElementById('sPrice').value);

    if (isNaN(sellQty) || sellQty <= 0 || sellQty > currentQty) {
        alert(`Quantidade inválida. Máximo: ${currentQty}`); return;
    }
    if (isNaN(sellPrice) || sellPrice <= 0) {
        alert('Preço inválido.'); return;
    }

    const newQty   = +(currentQty - sellQty).toFixed(8);
    const newTotal = newQty * avgPrice;

    try {
        if (newQty <= 0) {
            const res = await apiFetch(`/remove_stock/${stockId}`, {method: 'DELETE'});
            const d   = await res.json();
            if (!res.ok || d.error) { alert(d.error || 'Erro ao fechar posição.'); return; }
            row.remove();
        } else {
            const res = await apiFetch(`/update_stock/${stockId}`, {
                method: 'PUT',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({quantity: newQty, purchase_price: avgPrice})
            });
            const d = await res.json();
            if (!res.ok || d.error) { alert(d.error || 'Erro ao atualizar posição.'); return; }
            const existingCur = (row.dataset.curUsd !== '' && row.dataset.curUsd !== undefined)
                ? parseFloat(row.dataset.curUsd) : null;
            row.cells[1].textContent = newQty;
            setRowCanonicalData(row, newQty, avgPrice, existingCur, newTotal, false);
        }

        await registerTransaction(symbol, 'venda', sellQty, sellPrice);
        updatePortfolioPercentages();
        closeModal('modalSell');
        _sellRow = null;
    } catch {
        alert('Erro de rede ao registar a venda.');
    }
}

// ── Remove stock ──────────────────────────────────────────────────────────────
async function removeStock(button) {
    const row     = button.closest('tr');
    const stockId = row.getAttribute('data-id');

    if (!confirm('Remover esta ação do portfólio?')) return;

    try {
        const res = await apiFetch(`/remove_stock/${stockId}`, {method: 'DELETE'});
        const d   = await res.json();
        if (res.ok && d.message) {
            row.remove();
            updatePortfolioPercentages();
        } else {
            alert(d.error || 'Erro ao remover a ação.');
        }
    } catch {
        alert('Erro ao remover a ação.');
    }
}

// ── Register transaction ──────────────────────────────────────────────────────
async function registerTransaction(symbol, action, quantity, price) {
    try {
        await apiFetch('/api/add_transaction', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({symbol, action, quantity, price})
        });
    } catch (err) {
        console.error('Erro ao registar transação:', err);
    }
}

// ── Fetch current price ───────────────────────────────────────────────────────
async function getCurrentPrice(symbol) {
    try {
        const r = await apiFetch('/get_price', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({symbol})
        });
        const d = await r.json();
        return d.error ? null : parseFloat(d.price);
    } catch {
        return null;
    }
}

// ── Fetch prices in a single batch request ──────────────────────────────────
async function getPricesBatch(symbols) {
    if (!symbols || !symbols.length) return {};
    try {
        const r = await apiFetch('/api/prices_batch', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({symbols})
        });
        if (!r.ok) return {};
        const d = await r.json();
        return (d && typeof d === 'object' && !d.error) ? d : {};
    } catch {
        return {};
    }
}

// ── Refresh live prices without reloading ────────────────────────────────────
async function refreshPortfolioPrices() {
    const rows = Array.from(document.querySelectorAll('#portfolioBody tr[data-id]'));
    if (!rows.length) return;
    rows.forEach(row => {
        row.dataset.curLoading = '1';
        row.cells[3].innerHTML = '<span class="spinner-sm"></span>';
    });
    const symbols = rows.map(r => (r.getAttribute('data-symbol') || r.cells[0].textContent.trim()).toUpperCase());
    const prices = await getPricesBatch(symbols);
    rows.forEach(row => {
        const sym = (row.getAttribute('data-symbol') || row.cells[0].textContent.trim()).toUpperCase();
        const price = prices[sym];
        row.dataset.curLoading = '';
        row.dataset.curUsd = (price !== null && price !== undefined && !isNaN(price)) ? String(parseFloat(price)) : '';
        formatRowMoneyCells(row);
    });
    _lastXirrVal = null;
    updatePortfolioPercentages();
}

// ── Load portfolio from DB ────────────────────────────────────────────────────
async function loadPortfolio() {
    const tbody = document.getElementById('portfolioBody');
    tbody.innerHTML = '<tr><td colspan="9" class="loading-cell"><span class="spinner-sm"></span>A carregar portfólio...</td></tr>';

    try {
        const r    = await apiFetch('/get_portfolio');
        const data = await r.json();
        tbody.innerHTML = '';

        if (!data.length) {
            tbody.innerHTML = '<tr><td colspan="9" class="empty-cell">Portfólio vazio. Clica em "+ Adicionar Ação" para começar.</td></tr>';
            updateSummaryCards();
            updateChartFromTable();
            return;
        }

        for (const stock of data) {
            const sym   = stock.symbol.toUpperCase();
            const total = stock.quantity * stock.purchase_price;
            const row   = tbody.insertRow();
            row.setAttribute('data-id', String(stock.id));
            row.setAttribute('data-symbol', sym);
            row.innerHTML = buildRowHtml(sym, stock.quantity, stock.purchase_price, '<span class="spinner-sm"></span>', total);
            setRowCanonicalData(row, stock.quantity, stock.purchase_price, null, total, true);
        }

        const symbols = data.map(s => s.symbol.toUpperCase());
        const prices = await getPricesBatch(symbols);
        for (const stock of data) {
            const sym = stock.symbol.toUpperCase();
            const price = prices[sym];
            const row   = tbody.querySelector(`tr[data-id="${stock.id}"]`);
            if (!row) continue;
            row.dataset.curLoading = '';
            row.dataset.curUsd = (price !== null && price !== undefined && !isNaN(price)) ? String(parseFloat(price)) : '';
            formatRowMoneyCells(row);
        }

        _lastXirrVal = null;
        updatePortfolioPercentages();
    } catch (err) {
        tbody.innerHTML = `<tr><td colspan="9" class="empty-cell" style="color:#e74c3c">Erro ao carregar portfólio: ${escapeHtml(err.message)}</td></tr>`;
    }
}

// ── Price alerts banner ───────────────────────────────────────────────────────
function checkPriceAlerts() {
    const banner = document.getElementById('alertBanner');
    if (!banner) return;
    apiFetch('/api/alerts/check')
        .then(r => r.json())
        .then(triggered => {
            if (!Array.isArray(triggered) || !triggered.length) return;
            const fmt = v => '$' + parseFloat(v).toLocaleString('pt-PT', {
                minimumFractionDigits: 2, maximumFractionDigits: 2
            });
            const items = triggered.map(a =>
                `<li>${escapeHtml(a.symbol)}: ${fmt(a.current_price)} ${a.direction === 'above' ? 'subiu acima' : 'desceu abaixo'} de ${fmt(a.target_price)}</li>`
            ).join('');
            banner.innerHTML = `Alertas Disparados! <a href="/alerts" style="color:#fff;text-decoration:underline">Ver todos</a><ul>${items}</ul>`;
            banner.style.display = 'block';
        })
        .catch(() => {});
}
