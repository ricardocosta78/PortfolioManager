/* ── Utilitários globais do PortfolioManager ─────────────────────────────── */

function escapeHtml(val) {
  if (val === null || val === undefined) return '';
  return String(val)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

const pmStorage = {
  get(key) {
    try { return localStorage.getItem('pm_' + key); } catch { return null; }
  },
  set(key, val) {
    try { localStorage.setItem('pm_' + key, val); } catch {}
  },
  remove(key) {
    try { localStorage.removeItem('pm_' + key); } catch {}
  },
  getSession(key) {
    try { return sessionStorage.getItem('pm_' + key); } catch { return null; }
  },
  setSession(key, val) {
    try { sessionStorage.setItem('pm_' + key, val); } catch {}
  },
  removeSession(key) {
    try { sessionStorage.removeItem('pm_' + key); } catch {}
  },
};

async function apiFetch(url, options = {}) {
  const res = await fetch(url, options);
  if (res.status === 401) {
    window.location.href = '/login?next=' + encodeURIComponent(window.location.pathname + window.location.search);
    throw new Error('Sessão expirada. A redirecionar para login...');
  }
  return res;
}

/* ── Moeda Global (USD / EUR) & Câmbio EUR/USD ───────────────────────────── */
const PM_FX_TTL_MS = 5 * 60 * 1000;
let _pmFxRate = 1.08;
let _pmFxPromise = null;

(function initPmFxCache() {
  const saved = parseFloat(pmStorage.getSession('fx_eurusd'));
  if (!isNaN(saved) && saved > 0.2) _pmFxRate = saved;
})();

function pmGetCurrency() {
  return pmStorage.get('currency') === 'EUR' ? 'EUR' : 'USD';
}

function pmGetCurrencySymbol() {
  return pmGetCurrency() === 'EUR' ? '€' : '$';
}

function pmGetFxRate() {
  return _pmFxRate > 0.2 ? _pmFxRate : 1.08;
}

function pmSetFxRate(rate) {
  const n = parseFloat(rate);
  if (!isNaN(n) && n > 0.2) {
    _pmFxRate = n;
    pmStorage.setSession('fx_eurusd', String(n));
    pmStorage.setSession('fx_eurusd_ts', String(Date.now()));
    pmUpdateCurrencyButton();
  }
}

async function pmEnsureFxRate(force = false) {
  const ts = parseInt(pmStorage.getSession('fx_eurusd_ts') || '0', 10);
  const saved = parseFloat(pmStorage.getSession('fx_eurusd'));
  if (!force && !isNaN(saved) && saved > 0.2 && (Date.now() - ts) < PM_FX_TTL_MS) {
    _pmFxRate = saved;
    return _pmFxRate;
  }
  if (_pmFxPromise) return _pmFxPromise;
  _pmFxPromise = apiFetch('/api/fx_rate')
    .then(r => (r.ok ? r.json() : null))
    .then(d => {
      if (d && d.eurusd > 0.2) pmSetFxRate(d.eurusd);
      return pmGetFxRate();
    })
    .catch(() => pmGetFxRate())
    .finally(() => { _pmFxPromise = null; });
  return _pmFxPromise;
}

function pmConvertMoney(val, sourceCcy = 'USD') {
  if (val === null || val === undefined || val === '') return null;
  const num = Number(val);
  if (isNaN(num)) return null;
  const src = String(sourceCcy || 'USD').toUpperCase();
  const target = pmGetCurrency();
  if (src === target) return num;
  const rate = pmGetFxRate();
  if (src === 'USD' && target === 'EUR') return num / rate;
  if (src === 'EUR' && target === 'USD') return num * rate;
  return num;
}

function pmFmtMoney(val, sourceCcy = 'USD', opts = {}) {
  const conv = pmConvertMoney(val, sourceCcy);
  if (conv === null) return '—';
  const decimals = typeof opts.decimals === 'number' ? opts.decimals : 2;
  const signed = Boolean(opts.signed);
  const sym = pmGetCurrencySymbol();
  const prefix = conv < 0 ? '-' : (signed && conv > 0 ? '+' : '');
  const numStr = Math.abs(conv).toLocaleString('pt-PT', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
  return prefix + sym + numStr;
}

function pmUpdateCurrencyButton() {
  const btn = document.getElementById('pmCurrencyToggle');
  if (!btn) return;
  const ccy = pmGetCurrency();
  const isEur = ccy === 'EUR';
  btn.textContent = isEur ? '€ EUR' : '$ USD';
  btn.classList.toggle('is-eur', isEur);
  btn.title = `Moeda ativa: ${ccy} (EUR/USD ${pmGetFxRate().toFixed(4)}) — clicar para alternar`;
}

async function pmToggleCurrency() {
  const next = pmGetCurrency() === 'USD' ? 'EUR' : 'USD';
  pmStorage.set('currency', next);
  pmUpdateCurrencyButton();
  await pmEnsureFxRate();
  pmUpdateCurrencyButton();
  window.dispatchEvent(new CustomEvent('pm:currency-change', {
    detail: { currency: next, rate: pmGetFxRate() },
  }));
}

/* ── Modal Alterar Password ──────────────────────────────────────────────── */
function pmOpenPasswordModal() {
  const modal = document.getElementById('pmModalPassword');
  if (!modal) return;
  document.getElementById('pmPwForm').reset();
  const fb = document.getElementById('pmPwFeedback');
  fb.style.display = 'none';
  fb.textContent = '';
  modal.style.display = 'flex';
  document.getElementById('pmOldPw').focus();
}

function pmClosePasswordModal() {
  const modal = document.getElementById('pmModalPassword');
  if (modal) modal.style.display = 'none';
}

async function pmSubmitPassword(e) {
  e.preventDefault();
  const old_password = document.getElementById('pmOldPw').value;
  const new_password = document.getElementById('pmNewPw').value;
  const confirm_password = document.getElementById('pmConfirmPw').value;
  const fb = document.getElementById('pmPwFeedback');

  try {
    const res = await apiFetch('/change_password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_password, new_password, confirm_password }),
    });
    const data = await res.json();
    fb.style.display = 'block';
    if (!res.ok || data.error) {
      fb.className = 'pm-pw-feedback error';
      fb.textContent = data.error || 'Erro ao alterar palavra-passe.';
    } else {
      fb.className = 'pm-pw-feedback success';
      fb.textContent = data.message || 'Palavra-passe alterada com sucesso.';
      document.getElementById('pmPwForm').reset();
      setTimeout(pmClosePasswordModal, 1200);
    }
  } catch (err) {
    fb.style.display = 'block';
    fb.className = 'pm-pw-feedback error';
    fb.textContent = err.message || 'Erro de rede.';
  }
}

/* ── Modal Restaurar Backup JSON ─────────────────────────────────────────── */
function pmOpenRestoreModal() {
  const modal = document.getElementById('pmModalRestore');
  if (!modal) return;
  document.getElementById('pmRestoreFile').value = '';
  const fb = document.getElementById('pmRestoreFeedback');
  fb.style.display = 'none';
  fb.textContent = '';
  modal.style.display = 'flex';
}

function pmCloseRestoreModal() {
  const modal = document.getElementById('pmModalRestore');
  if (modal) modal.style.display = 'none';
}

async function pmRunRestore() {
  const fileInput = document.getElementById('pmRestoreFile');
  const mode = document.getElementById('pmRestoreMode').value;
  const fb = document.getElementById('pmRestoreFeedback');

  if (!fileInput.files || !fileInput.files.length) {
    fb.style.display = 'block';
    fb.className = 'pm-pw-feedback error';
    fb.textContent = 'Seleciona primeiro um ficheiro .json.';
    return;
  }

  if (mode === 'replace' && !confirm('Substituir todos os dados atuais pelo conteúdo deste backup?')) {
    return;
  }

  try {
    const text = await fileInput.files[0].text();
    const parsed = JSON.parse(text);
    parsed.mode = mode;

    const res = await apiFetch('/api/restore', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(parsed),
    });
    const data = await res.json();
    fb.style.display = 'block';
    if (!res.ok || data.error) {
      fb.className = 'pm-pw-feedback error';
      fb.textContent = data.error || 'Erro ao restaurar backup.';
    } else {
      const c = data.imported || {};
      fb.className = 'pm-pw-feedback success';
      fb.textContent = `Restaurado: ${c.stocks || 0} ações, ${c.transactions || 0} transações, ${c.cashflows || 0} depósitos, ${c.income_events || 0} rendimentos, ${c.watchlist || 0} watchlist, ${c.alerts || 0} alertas.`;
      setTimeout(() => window.location.reload(), 1100);
    }
  } catch (err) {
    fb.style.display = 'block';
    fb.className = 'pm-pw-feedback error';
    fb.textContent = 'Ficheiro JSON inválido ou erro de rede.';
  }
}

/* ── Modal Importar CSV Trading 212 ──────────────────────────────────────── */
function pmOpenT212Modal() {
  const modal = document.getElementById('pmModalT212');
  if (!modal) return;
  document.getElementById('pmT212Files').value = '';
  const fb = document.getElementById('pmT212Feedback');
  fb.style.display = 'none';
  fb.textContent = '';
  modal.style.display = 'flex';
}

function pmCloseT212Modal() {
  const modal = document.getElementById('pmModalT212');
  if (modal) modal.style.display = 'none';
}

async function pmRunT212Import(previewOnly) {
  const fileInput = document.getElementById('pmT212Files');
  const fb = document.getElementById('pmT212Feedback');
  const btnPrev = document.getElementById('pmBtnT212Preview');
  const btnImp = document.getElementById('pmBtnT212Import');

  if (!fileInput.files || !fileInput.files.length) {
    fb.style.display = 'block';
    fb.className = 'pm-pw-feedback error';
    fb.textContent = 'Seleciona primeiro pelo menos um ficheiro .csv da Trading 212.';
    return;
  }

  const modeEl = document.getElementById('pmT212Mode');
  const mode = modeEl ? modeEl.value : 'replace';

  if (!previewOnly) {
    const confirmMsg = mode === 'merge'
      ? 'Fundir apenas os novos movimentos destes CSV(s) sem duplicar registos existentes?'
      : 'Substituir posições, transações, depósitos e rendimentos pelos ficheiros CSV da Trading 212? (Watchlist, Alertas e Snapshots são mantidos.)';
    if (!confirm(confirmMsg)) return;
  }

  const fd = new FormData();
  for (const file of fileInput.files) fd.append('files', file);
  fd.append('mode', mode);
  if (previewOnly) fd.append('preview', '1');

  if (btnPrev) btnPrev.disabled = true;
  if (btnImp) btnImp.disabled = true;
  fb.style.display = 'block';
  fb.className = 'pm-pw-feedback';
  fb.textContent = previewOnly ? 'A analisar CSV(s)...' : 'A importar CSV(s)...';

  try {
    const res = await apiFetch('/api/import_t212', { method: 'POST', body: fd });
    const data = await res.json();
    if (!res.ok || data.error) {
      fb.className = 'pm-pw-feedback error';
      fb.textContent = data.error || 'Erro ao importar CSV da Trading 212.';
      return;
    }
    const s = (previewOnly ? data.summary : data.imported) || {};
    const cb = s.cash_balance || { eur: 0, usd: 0 };
    fb.className = 'pm-pw-feedback success';
    const prefix = previewOnly ? 'Pré-visualização' : 'Importado';
    if ((data.mode || mode) === 'merge') {
      fb.textContent = `${prefix} (incremental): +${s.added_transactions || 0} transações, +${s.added_cashflows || 0} depósitos/levantamentos, +${s.added_income_events || 0} rendimentos (${s.skipped_duplicates || 0} duplicados ignorados).`;
    } else {
      fb.textContent = `${prefix}: ${s.stocks_count || 0} ações ($${Number(s.total_invested_usd || 0).toLocaleString('pt-PT', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}), ${s.transactions_count || 0} transações, ${s.cashflows_count || 0} depósitos/levantamentos (€${Number(s.net_deposited_eur || 0).toLocaleString('pt-PT', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}), ${s.income_events_count || 0} rendimentos/mais-valias · Caixa: €${Number(cb.eur || 0).toFixed(2)} + $${Number(cb.usd || 0).toFixed(2)}.`;
    }
    if (!previewOnly) {
      setTimeout(() => window.location.reload(), 1300);
    }
  } catch (err) {
    fb.className = 'pm-pw-feedback error';
    fb.textContent = err.message || 'Erro de rede ao importar CSV.';
  } finally {
    if (btnPrev) btnPrev.disabled = false;
    if (btnImp) btnImp.disabled = false;
  }
}

/* ── Navegação mobile + tecla Escape ─────────────────────────────────────── */
document.addEventListener('DOMContentLoaded', () => {
  pmUpdateCurrencyButton();
  const initialRate = pmGetFxRate();
  pmEnsureFxRate().then(rate => {
    pmUpdateCurrencyButton();
    if (pmGetCurrency() === 'EUR' || Math.abs(rate - initialRate) > 0.0005) {
      window.dispatchEvent(new CustomEvent('pm:currency-change', {
        detail: { currency: pmGetCurrency(), rate },
      }));
    }
  });

  const toggle = document.getElementById('navToggle');
  const drawer = document.getElementById('navDrawer');
  if (toggle && drawer) {
    toggle.addEventListener('click', () => {
      const isOpen = drawer.classList.toggle('open');
      toggle.classList.toggle('open', isOpen);
      toggle.setAttribute('aria-expanded', String(isOpen));
    });
  }

  const pwModal = document.getElementById('pmModalPassword');
  if (pwModal) {
    pwModal.addEventListener('click', e => {
      if (e.target === pwModal) pmClosePasswordModal();
    });
  }
  const restoreModal = document.getElementById('pmModalRestore');
  if (restoreModal) {
    restoreModal.addEventListener('click', e => {
      if (e.target === restoreModal) pmCloseRestoreModal();
    });
  }
  const t212Modal = document.getElementById('pmModalT212');
  if (t212Modal) {
    t212Modal.addEventListener('click', e => {
      if (e.target === t212Modal) pmCloseT212Modal();
    });
  }

  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      document.querySelectorAll('.modal-overlay, .pm-modal-overlay').forEach(m => {
        m.style.display = 'none';
      });
      document.querySelectorAll('.pm-ac-dropdown').forEach(d => {
        d.style.display = 'none';
      });
      if (drawer && drawer.classList.contains('open')) {
        drawer.classList.remove('open');
        if (toggle) {
          toggle.classList.remove('open');
          toggle.setAttribute('aria-expanded', 'false');
        }
      }
    }
  });
});

/* ── Autocomplete global de tickers (/api/search) ────────────────────────── */
function pmAttachTickerAutocomplete(inputId, onSelect) {
  const input = document.getElementById(inputId);
  if (!input || input.dataset.pmAcBound) return;
  input.dataset.pmAcBound = '1';

  // Força atributos amigáveis para teclado mobile (sem autocorretor)
  input.setAttribute('autocomplete', 'off');
  input.setAttribute('autocorrect', 'off');
  input.setAttribute('autocapitalize', 'characters');
  input.setAttribute('spellcheck', 'false');

  const dropdown = document.createElement('div');
  dropdown.className = 'pm-ac-dropdown';
  document.body.appendChild(dropdown);

  let timer = null;
  let items = [];
  let activeIdx = -1;
  let lastQuery = '';

  function positionDropdown() {
    const rect = input.getBoundingClientRect();
    const width = Math.max(rect.width, 250);
    const left = Math.min(rect.left, Math.max(8, window.innerWidth - width - 8));
    dropdown.style.left = left + 'px';
    dropdown.style.top = (rect.bottom + 4) + 'px';
    dropdown.style.width = Math.min(width, window.innerWidth - 16) + 'px';
  }

  function hide() {
    dropdown.style.display = 'none';
    activeIdx = -1;
  }

  function selectItem(item) {
    input.value = item.symbol;
    hide();
    if (typeof onSelect === 'function') onSelect(item.symbol, item);
  }

  function render(list) {
    items = list;
    activeIdx = -1;
    if (!list.length) {
      hide();
      return;
    }
    dropdown.innerHTML = list.map((it, idx) => `
      <div class="pm-ac-item" data-idx="${idx}">
        <div class="pm-ac-left">
          <span class="pm-ac-sym">${escapeHtml(it.symbol)}</span>
          <span class="pm-ac-name">${escapeHtml(it.name || '')}</span>
        </div>
        ${it.exchange ? `<span class="pm-ac-exch">${escapeHtml(it.exchange)}</span>` : ''}
      </div>
    `).join('');

    dropdown.querySelectorAll('.pm-ac-item').forEach(el => {
      el.addEventListener('pointerdown', e => {
        e.preventDefault();
        const idx = parseInt(el.dataset.idx, 10);
        if (!isNaN(idx) && items[idx]) selectItem(items[idx]);
      });
    });

    positionDropdown();
    dropdown.style.display = 'block';
  }

  input.addEventListener('input', () => {
    const q = input.value.trim();
    if (timer) clearTimeout(timer);
    if (!q || q.length < 1) {
      hide();
      return;
    }
    timer = setTimeout(async () => {
      if (q === lastQuery && items.length) {
        positionDropdown();
        dropdown.style.display = 'block';
        return;
      }
      lastQuery = q;
      try {
        const res = await apiFetch(`/api/search?q=${encodeURIComponent(q)}`);
        if (!res.ok) return;
        const data = await res.json();
        if (input.value.trim() !== q) return;
        render(Array.isArray(data) ? data : []);
      } catch {
        /* silencioso */
      }
    }, 240);
  });

  input.addEventListener('keydown', e => {
    if (dropdown.style.display !== 'block' || !items.length) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      activeIdx = (activeIdx + 1) % items.length;
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      activeIdx = (activeIdx - 1 + items.length) % items.length;
    } else if (e.key === 'Enter' && activeIdx >= 0 && items[activeIdx]) {
      e.preventDefault();
      e.stopImmediatePropagation();
      selectItem(items[activeIdx]);
      return;
    } else {
      return;
    }
    dropdown.querySelectorAll('.pm-ac-item').forEach((el, i) => {
      el.classList.toggle('active', i === activeIdx);
    });
  });

  input.addEventListener('blur', () => setTimeout(hide, 150));
  window.addEventListener('resize', () => { if (dropdown.style.display === 'block') positionDropdown(); });
  window.addEventListener('scroll', () => { if (dropdown.style.display === 'block') positionDropdown(); }, true);
}
