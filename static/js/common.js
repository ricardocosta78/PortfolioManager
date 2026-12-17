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
      fb.textContent = `Restaurado: ${c.stocks || 0} ações, ${c.transactions || 0} transações, ${c.watchlist || 0} watchlist, ${c.alerts || 0} alertas.`;
      setTimeout(() => window.location.reload(), 1100);
    }
  } catch (err) {
    fb.style.display = 'block';
    fb.className = 'pm-pw-feedback error';
    fb.textContent = 'Ficheiro JSON inválido ou erro de rede.';
  }
}

/* ── Navegação mobile + tecla Escape ─────────────────────────────────────── */
document.addEventListener('DOMContentLoaded', () => {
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

  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      document.querySelectorAll('.modal-overlay, .pm-modal-overlay').forEach(m => {
        m.style.display = 'none';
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
