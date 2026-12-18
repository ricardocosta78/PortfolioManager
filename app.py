from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from urllib.parse import urlsplit
import bisect
import csv
import hmac
import io
import json
import math
import os
import re
import smtplib
import time

import requests as http_requests

from flask import Flask, Response, flash, jsonify, redirect, render_template, request, url_for
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

# Importar market_data primeiro para configurar SSL_CERT_FILE/cache do yfinance no Render
from market_data import (
    MarketDataUnavailableError,
    SymbolNotFoundError,
    fetch_history_df,
    fetch_latest_price,
    fetch_ticker_info,
    search_yahoo_symbols,
)
from calculos import calculate_stock_metrics
from t212_importer import parse_t212_csv_texts
from valuation import calculate_stock_valuation

def _utcnow():
    """UTC naive datetime compatível com Python 3.13 (sem DeprecationWarning) e colunas existentes."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


app = Flask(__name__)
_IS_RENDER = bool(os.environ.get('RENDER') or os.environ.get('RENDER_SERVICE_ID'))
_IS_PROD = _IS_RENDER or os.environ.get('FLASK_ENV', '').strip().lower() == 'production'

_DEFAULT_SECRET = 'dev-key-change-in-production'
_DEFAULT_ADMIN_PASS = 'portfolio2026'
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', '').strip() or _DEFAULT_SECRET
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = _IS_PROD
app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=30)
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_SECURE'] = _IS_PROD

# Flask-Login
login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Faz login para aceder à app.'
login_manager.login_message_category = 'info'

# Configuração da base de dados
# Render/Heroku podem fornecer "postgres://" mas SQLAlchemy requer "postgresql://"
_raw_db_url = os.environ.get('DATABASE_URL', '').strip()
if not _raw_db_url:
    _raw_db_url = 'sqlite:///portfolio.db'
elif _raw_db_url.startswith('postgres://'):
    _raw_db_url = _raw_db_url.replace('postgres://', 'postgresql://', 1)

DATABASE_URL = _raw_db_url
_DB_BACKEND = 'postgresql' if DATABASE_URL.startswith('postgresql://') else 'sqlite'
_PERSISTENT_DB = _DB_BACKEND != 'sqlite'
_EPHEMERAL_DB_WARNING = _IS_RENDER and not _PERSISTENT_DB

app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
if _DB_BACKEND == 'postgresql':
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_pre_ping': True,
        'pool_recycle': 300,
    }
db = SQLAlchemy(app)

if _IS_PROD:
    if app.config['SECRET_KEY'] == _DEFAULT_SECRET:
        app.logger.warning("SECRET_KEY não configurada em produção — define uma chave aleatória forte no Render.")
    if not os.environ.get('ADMIN_PASS', '').strip() or os.environ.get('ADMIN_PASS', '').strip() == _DEFAULT_ADMIN_PASS:
        app.logger.warning("ADMIN_PASS está ausente ou usa o valor padrão em produção — altera a password nas Env Vars.")
    if _EPHEMERAL_DB_WARNING:
        app.logger.warning("DATABASE_URL está a usar SQLite efémero no Render; os dados serão apagados em redeploys!")

# ── Modelos ──────────────────────────────────────────────────────────────────


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)

    def set_password(self, pw):
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw)


class Stock(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    symbol = db.Column(db.String(15), nullable=False)
    quantity = db.Column(db.Float, nullable=False)
    purchase_price = db.Column(db.Float, nullable=False)


class PriceAlert(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    symbol = db.Column(db.String(15), nullable=False)
    target_price = db.Column(db.Float, nullable=False)
    direction = db.Column(db.String(5), nullable=False)  # 'above' or 'below'
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    triggered_at = db.Column(db.DateTime, nullable=True)


class Transaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    symbol = db.Column(db.String(15), nullable=False)
    action = db.Column(db.String(10), nullable=False)  # 'compra' ou 'venda'
    quantity = db.Column(db.Float, nullable=False)
    price = db.Column(db.Float, nullable=False)
    total = db.Column(db.Float, nullable=False)
    date = db.Column(db.DateTime, nullable=False, default=_utcnow)


class Watchlist(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    symbol = db.Column(db.String(15), nullable=False, unique=True)
    note = db.Column(db.String(120), nullable=True)
    added_at = db.Column(db.DateTime, nullable=False, default=_utcnow)


class CashFlow(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    action = db.Column(db.String(15), nullable=False)  # 'deposito' ou 'levantamento'
    amount = db.Column(db.Float, nullable=False)
    currency = db.Column(db.String(5), nullable=False, default='EUR')  # 'EUR' ou 'USD'
    note = db.Column(db.String(160), nullable=True)
    date = db.Column(db.DateTime, nullable=False, default=_utcnow)


class AccountState(db.Model):
    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.String(120), nullable=False)


class IncomeEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    event_type = db.Column(db.String(20), nullable=False)  # dividendo, juro_caixa, lending, taxa_adr, mais_valia
    symbol = db.Column(db.String(20), nullable=True)
    amount = db.Column(db.Float, nullable=False)
    currency = db.Column(db.String(5), nullable=False, default='EUR')
    withholding_tax = db.Column(db.Float, nullable=True, default=0.0)
    note = db.Column(db.String(160), nullable=True)
    date = db.Column(db.DateTime, nullable=False, default=_utcnow)


class SymbolMeta(db.Model):
    symbol = db.Column(db.String(20), primary_key=True)
    sector = db.Column(db.String(80), nullable=True)
    industry = db.Column(db.String(120), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow)


class DailySnapshot(db.Model):
    date = db.Column(db.Date, primary_key=True)
    portfolio_value_usd = db.Column(db.Float, nullable=False)
    free_cash_eur = db.Column(db.Float, nullable=False, default=0.0)
    free_cash_usd = db.Column(db.Float, nullable=False, default=0.0)
    total_account_value_eur = db.Column(db.Float, nullable=False)
    net_deposited_eur = db.Column(db.Float, nullable=False, default=0.0)
    xirr_pct = db.Column(db.Float, nullable=True)
    eurusd_rate = db.Column(db.Float, nullable=False, default=1.08)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow)


class PriceCache(db.Model):
    symbol = db.Column(db.String(20), primary_key=True)
    price = db.Column(db.Float, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=_utcnow)


@app.context_processor
def inject_app_status():
    return {
        'pm_ephemeral_db': _EPHEMERAL_DB_WARNING,
        'pm_db_backend': _DB_BACKEND,
    }


@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None


@login_manager.unauthorized_handler
def unauthorized():
    api_prefixes = ('/api/', '/get_', '/add_stock', '/update_stock/', '/remove_stock/')
    is_api = (
        request.path.startswith(api_prefixes)
        or request.is_json
        or (request.path == '/stock_analysis' and request.method == 'POST')
    )
    if is_api:
        return jsonify({'error': 'Autenticação necessária.'}), 401
    next_url = request.full_path.rstrip('?')
    return redirect(url_for('login', next=next_url))


# Criação de todas as tabelas e utilizador inicial
with app.app_context():
    db.create_all()
    default_user = os.environ.get('ADMIN_USER', 'admin').strip() or 'admin'
    default_pass = os.environ.get('ADMIN_PASS', '').strip() or _DEFAULT_ADMIN_PASS
    if not User.query.filter_by(username=default_user).first():
        u = User(username=default_user)
        u.set_password(default_pass)
        db.session.add(u)
        try:
            db.session.commit()
            app.logger.info("Utilizador inicial criado: %s", default_user)
        except Exception:
            db.session.rollback()
    db.session.remove()
    if _DB_BACKEND == 'sqlite':
        db.engine.dispose()

# ── Helpers de validação e cache TTL ─────────────────────────────────────────

_SYMBOL_RE = re.compile(r'^[A-Z0-9.\-^=]{1,15}$')
_PRICE_CACHE = {}
_PRICE_TTL = 60  # segundos


def get_json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def clean_symbol(raw):
    if not isinstance(raw, str):
        return ''
    sym = raw.strip().upper()
    return sym if _SYMBOL_RE.match(sym) else ''


def parse_positive_float(val):
    try:
        num = float(val)
        if math.isnan(num) or math.isinf(num) or num <= 0:
            return None
        return num
    except (TypeError, ValueError):
        return None


def parse_optional_float(val):
    if val is None or val == '':
        return None
    try:
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except (TypeError, ValueError):
        return None


def is_safe_next_url(target):
    if not target:
        return False
    parts = urlsplit(target)
    return not parts.scheme and not parts.netloc and target.startswith('/') and not target.startswith('//')


_SHARED_PRICE_TTL = 90  # segundos (partilhado entre workers via tabela PriceCache)


def _fetch_latest_price(symbol):
    """Obtém o último preço de fecho com cache em memória (60s) e partilhado em BD (90s)."""
    sym = (symbol or '').strip().upper()
    if not sym:
        return None
    now_ts = time.time()
    mem = _PRICE_CACHE.get(('p', sym))
    if mem and (now_ts - mem[1]) < _PRICE_TTL:
        return mem[0]
    try:
        row = db.session.get(PriceCache, sym)
        if row and row.updated_at and (_utcnow() - row.updated_at).total_seconds() < _SHARED_PRICE_TTL:
            _PRICE_CACHE[('p', sym)] = (float(row.price), now_ts)
            return float(row.price)
    except Exception:
        pass
    price = fetch_latest_price(sym)
    if price is not None:
        val = float(price)
        _PRICE_CACHE[('p', sym)] = (val, now_ts)
        try:
            row = db.session.get(PriceCache, sym)
            if row:
                row.price = val
                row.updated_at = _utcnow()
            else:
                db.session.add(PriceCache(symbol=sym, price=val, updated_at=_utcnow()))
            db.session.commit()
        except Exception:
            db.session.rollback()
        return val
    return None


def _fetch_prices_parallel(symbols):
    unique = list(dict.fromkeys((s or '').strip().upper() for s in symbols if s))
    if not unique:
        return {}

    now_ts = time.time()
    cutoff = _utcnow() - timedelta(seconds=_SHARED_PRICE_TTL)
    prices = {}
    missing = []

    for sym in unique:
        mem = _PRICE_CACHE.get(('p', sym))
        if mem and (now_ts - mem[1]) < _PRICE_TTL:
            prices[sym] = mem[0]
        else:
            missing.append(sym)

    if missing:
        try:
            cached_rows = PriceCache.query.filter(PriceCache.symbol.in_(missing)).all()
            still_missing = []
            found_map = {}
            for r in cached_rows:
                if r.updated_at and r.updated_at >= cutoff:
                    val = float(r.price)
                    found_map[r.symbol] = val
                    _PRICE_CACHE[('p', r.symbol)] = (val, now_ts)
            for sym in missing:
                if sym in found_map:
                    prices[sym] = found_map[sym]
                else:
                    still_missing.append(sym)
            missing = still_missing
        except Exception:
            db.session.rollback()

    if missing:
        workers = min(3, len(missing))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fetched = list(pool.map(fetch_latest_price, missing))
        now_dt = _utcnow()
        to_upsert = []
        for sym, p in zip(missing, fetched):
            if p is not None:
                val = float(p)
                prices[sym] = val
                _PRICE_CACHE[('p', sym)] = (val, now_ts)
                to_upsert.append((sym, val))
            else:
                prices[sym] = None
        if to_upsert:
            try:
                existing = {
                    r.symbol: r
                    for r in PriceCache.query.filter(PriceCache.symbol.in_([s for s, _ in to_upsert])).all()
                }
                for sym, val in to_upsert:
                    row = existing.get(sym)
                    if row:
                        row.price = val
                        row.updated_at = now_dt
                    else:
                        db.session.add(PriceCache(symbol=sym, price=val, updated_at=now_dt))
                db.session.commit()
            except Exception:
                db.session.rollback()

    return {s: prices.get(s) for s in unique}


def _record_daily_snapshot(current_portfolio_value_usd, xirr_summary):
    """Guarda/atualiza 1 snapshot diário do valor real da conta para o gráfico histórico."""
    if not isinstance(xirr_summary, dict):
        return
    total_eur = float(xirr_summary.get('total_account_value_eur') or 0.0)
    net_dep = float(xirr_summary.get('net_deposited') or 0.0)
    if total_eur <= 0 and net_dep <= 0:
        return
    today = _utcnow().date()
    try:
        row = db.session.get(DailySnapshot, today)
        if row:
            row.portfolio_value_usd = round(float(current_portfolio_value_usd or 0.0), 2)
            row.free_cash_eur = round(float(xirr_summary.get('free_cash_eur') or 0.0), 2)
            row.free_cash_usd = round(float(xirr_summary.get('free_cash_usd') or 0.0), 2)
            row.total_account_value_eur = round(total_eur, 2)
            row.net_deposited_eur = round(net_dep, 2)
            row.xirr_pct = xirr_summary.get('xirr_pct')
            row.eurusd_rate = round(float(xirr_summary.get('eurusd_rate') or 1.08), 4)
            row.updated_at = _utcnow()
        else:
            db.session.add(DailySnapshot(
                date=today,
                portfolio_value_usd=round(float(current_portfolio_value_usd or 0.0), 2),
                free_cash_eur=round(float(xirr_summary.get('free_cash_eur') or 0.0), 2),
                free_cash_usd=round(float(xirr_summary.get('free_cash_usd') or 0.0), 2),
                total_account_value_eur=round(total_eur, 2),
                net_deposited_eur=round(net_dep, 2),
                xirr_pct=xirr_summary.get('xirr_pct'),
                eurusd_rate=round(float(xirr_summary.get('eurusd_rate') or 1.08), 4),
                updated_at=_utcnow(),
            ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.debug("Falha ao gravar DailySnapshot: %s", exc)


def _get_historical_eurusd_lookup(fallback_rate):
    """Devolve (lookup_fn(dt_or_date)->float, fx_mode) com câmbio histórico diário EURUSD=X."""
    fb = float(fallback_rate) if (fallback_rate and float(fallback_rate) > 0.2) else 1.08
    try:
        hist, _ = fetch_history_df('EURUSD=X', period='5y', interval='1d')
        if hist is not None and not hist.empty and 'Close' in hist.columns:
            closes = hist['Close'].dropna()
            if not closes.empty:
                pts = []
                for idx, val in closes.items():
                    r = float(val)
                    if r > 0.2 and not math.isnan(r):
                        d_obj = idx.date() if hasattr(idx, 'date') else datetime.fromisoformat(str(idx)[:10]).date()
                        pts.append((d_obj, r))
                if pts:
                    pts.sort(key=lambda x: x[0])
                    fx_dates = [p[0] for p in pts]
                    fx_rates = [p[1] for p in pts]

                    def lookup(dt_or_date):
                        if dt_or_date is None:
                            return fb
                        d = dt_or_date.date() if hasattr(dt_or_date, 'date') else dt_or_date
                        pos = bisect.bisect_right(fx_dates, d) - 1
                        if pos >= 0:
                            return fx_rates[pos]
                        return fx_rates[0]

                    return lookup, 'historical'
    except Exception as exc:
        app.logger.debug("Fallback para EUR/USD atual (histórico indisponível): %s", exc)
    return (lambda _dt: fb), 'current'


def _get_cash_balance():
    res = {'eur': 0.0, 'usd': 0.0}
    for field, key in (('eur', 'free_cash_eur'), ('usd', 'free_cash_usd')):
        row = db.session.get(AccountState, key)
        if row:
            val = parse_optional_float(row.value)
            if val is not None and val >= 0:
                res[field] = round(val, 2)
    return res


def _set_cash_balance(eur, usd):
    for key, val in (('free_cash_eur', max(0.0, float(eur))), ('free_cash_usd', max(0.0, float(usd)))):
        row = db.session.get(AccountState, key)
        if row:
            row.value = f"{val:.2f}"
        else:
            db.session.add(AccountState(key=key, value=f"{val:.2f}"))


def _get_eurusd_rate():
    rate = _fetch_latest_price('EURUSD=X')
    if rate is not None and rate > 0.2:
        return float(rate)
    return 1.08


def calculate_xirr(cashflows):
    """Calcula XIRR (TIR anualizada em %) via bissecção robusta.

    cashflows: lista de (datetime, amount). Saídas do investidor (depósitos/compras)
    negativas; entradas (levantamentos/vendas/valor atual) positivas.
    """
    if not cashflows or len(cashflows) < 2:
        return None
    ordered = sorted(cashflows, key=lambda x: x[0])
    if (ordered[-1][0] - ordered[0][0]).total_seconds() < 86400:
        return None
    has_neg = any(a < 0 for _, a in ordered)
    has_pos = any(a > 0 for _, a in ordered)
    if not (has_neg and has_pos):
        return None

    d0 = ordered[0][0]
    years = [((d - d0).total_seconds() / 86400.0) / 365.0 for d, _ in ordered]
    amts = [float(a) for _, a in ordered]

    def npv(r):
        return sum(a / ((1.0 + r) ** t) for a, t in zip(amts, years))

    lo, hi = -0.9999, 10.0
    try:
        f_lo, f_hi = npv(lo), npv(hi)
        while f_lo * f_hi > 0 and hi < 1000.0:
            hi *= 2.0
            f_hi = npv(hi)
        if f_lo * f_hi > 0:
            return None
        for _ in range(100):
            mid = (lo + hi) / 2.0
            f_mid = npv(mid)
            if abs(f_mid) < 1e-7 or (hi - lo) < 1e-9:
                return round(mid * 100.0, 2)
            if f_lo * f_mid <= 0:
                hi, f_hi = mid, f_mid
            else:
                lo, f_lo = mid, f_mid
        return round(((lo + hi) / 2.0) * 100.0, 2)
    except (OverflowError, ZeroDivisionError, ValueError):
        return None


def _compute_xirr_summary(current_portfolio_value_usd):
    eurusd = _get_eurusd_rate()
    cash_bal = _get_cash_balance()
    cur_usd = float(current_portfolio_value_usd or 0.0)
    cfs = CashFlow.query.order_by(CashFlow.date.asc()).all()

    if cfs:
        total_dep = 0.0
        total_wd = 0.0
        dep_count = 0
        wd_count = 0
        flows = []
        for cf in cfs:
            amt_eur = cf.amount if (cf.currency or 'EUR').upper() == 'EUR' else (cf.amount / eurusd)
            if cf.action == 'deposito':
                total_dep += amt_eur
                dep_count += 1
                flows.append((cf.date, -amt_eur))
            elif cf.action == 'levantamento':
                total_wd += amt_eur
                wd_count += 1
                flows.append((cf.date, amt_eur))

        portfolio_value_eur = cur_usd / eurusd
        free_cash_total_eur = cash_bal['eur'] + (cash_bal['usd'] / eurusd)
        total_account_value_eur = portfolio_value_eur + free_cash_total_eur
        flows.append((_utcnow(), total_account_value_eur))

        xirr_pct = calculate_xirr(flows)
        net_deposited = total_dep - total_wd
        total_profit_eur = total_account_value_eur - net_deposited
        total_profit_pct = (total_profit_eur / net_deposited * 100.0) if net_deposited > 0 else 0.0

        return {
            'source': 'cashflows',
            'currency': 'EUR',
            'eurusd_rate': round(eurusd, 4),
            'xirr_pct': xirr_pct,
            'total_deposited': round(total_dep, 2),
            'total_withdrawn': round(total_wd, 2),
            'net_deposited': round(net_deposited, 2),
            'portfolio_value_eur': round(portfolio_value_eur, 2),
            'free_cash_eur': round(cash_bal['eur'], 2),
            'free_cash_usd': round(cash_bal['usd'], 2),
            'total_account_value_eur': round(total_account_value_eur, 2),
            'total_profit_eur': round(total_profit_eur, 2),
            'total_profit_pct': round(total_profit_pct, 2),
            'deposits_count': dep_count,
            'withdrawals_count': wd_count,
        }

    # Fallback: XIRR baseado nas transações de compra/venda em USD
    txs = Transaction.query.order_by(Transaction.date.asc()).all()
    flows = []
    for t in txs:
        if t.action == 'compra':
            flows.append((t.date, -float(t.total)))
        elif t.action == 'venda':
            flows.append((t.date, float(t.total)))
    if flows:
        flows.append((_utcnow(), cur_usd))
    return {
        'source': 'transactions',
        'currency': 'USD',
        'eurusd_rate': round(eurusd, 4),
        'xirr_pct': calculate_xirr(flows),
        'total_deposited': 0.0,
        'total_withdrawn': 0.0,
        'net_deposited': 0.0,
        'portfolio_value_eur': round(cur_usd / eurusd, 2),
        'free_cash_eur': round(cash_bal['eur'], 2),
        'free_cash_usd': round(cash_bal['usd'], 2),
        'total_account_value_eur': round((cur_usd + cash_bal['usd']) / eurusd + cash_bal['eur'], 2),
        'total_profit_eur': 0.0,
        'total_profit_pct': 0.0,
        'deposits_count': 0,
        'withdrawals_count': 0,
    }


# ── Healthcheck (público para Render) ────────────────────────────────────────

@app.route('/health', methods=['GET'])
def health():
    return jsonify({
        'status': 'ok',
        'app': 'PortfolioManager',
        'db_backend': _DB_BACKEND,
        'persistent_db': _PERSISTENT_DB,
    }), 200


# ── Autenticação ─────────────────────────────────────────────────────────────

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            login_user(user, remember=request.form.get('remember') == 'on')
            next_page = request.form.get('next') or request.args.get('next')
            if is_safe_next_url(next_page):
                return redirect(next_page)
            return redirect(url_for('index'))
        flash('Utilizador ou palavra-passe incorretos.', 'error')
    return render_template('login.html', next_url=request.args.get('next', ''))


@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('Sessão terminada com sucesso.', 'info')
    return redirect(url_for('login'))


@app.route('/change_password', methods=['POST'])
@login_required
def change_password():
    is_json = request.is_json
    data = get_json_body() if is_json else request.form
    old_pw = data.get('old_password', '')
    new_pw = data.get('new_password', '')
    confirm_pw = data.get('confirm_password')

    if not current_user.check_password(old_pw):
        msg = 'Palavra-passe atual incorreta.'
        if is_json:
            return jsonify({'error': msg}), 400
        flash(msg, 'error')
    elif len(new_pw) < 6:
        msg = 'A nova palavra-passe deve ter pelo menos 6 caracteres.'
        if is_json:
            return jsonify({'error': msg}), 400
        flash(msg, 'error')
    elif confirm_pw is not None and new_pw != confirm_pw:
        msg = 'As novas palavras-passe não coincidem.'
        if is_json:
            return jsonify({'error': msg}), 400
        flash(msg, 'error')
    else:
        current_user.set_password(new_pw)
        db.session.commit()
        msg = 'Palavra-passe alterada com sucesso.'
        if is_json:
            return jsonify({'message': msg}), 200
        flash(msg, 'success')
    return redirect(request.referrer if is_safe_next_url(urlsplit(request.referrer or '').path) else url_for('index'))


# ── Páginas HTML ─────────────────────────────────────────────────────────────

@app.route('/')
@login_required
def index():
    return render_template('index.html')


@app.route('/portfolio')
@login_required
def portfolio():
    return render_template('portfolio.html')


@app.route('/stock_analysis', methods=['GET'])
@login_required
def stock_analysis():
    return render_template('stock_analysis.html')


@app.route('/dcf')
@login_required
def dcf():
    return render_template('dcf.html')


@app.route('/transactions')
@login_required
def transactions():
    return render_template('transactions.html')


@app.route('/watchlist')
@login_required
def watchlist():
    return render_template('watchlist.html')


@app.route('/chart')
@login_required
def chart_page():
    return render_template('chart.html')


@app.route('/comparator')
@login_required
def comparator():
    return render_template('comparator.html')


@app.route('/alerts')
@login_required
def alerts():
    return render_template('alerts.html')


@app.route('/analytics')
@login_required
def analytics():
    return render_template('analytics.html')


# ── API de Pesquisa / Autocomplete de Tickers ────────────────────────────────

@app.route('/api/search', methods=['GET'])
@login_required
def search_tickers():
    q = request.args.get('q', '').strip()
    if len(q) < 1:
        return jsonify([])
    return jsonify(search_yahoo_symbols(q, limit=8))


# ── APIs de Avaliação e Análise ──────────────────────────────────────────────

@app.route('/api/calculate_valuation', methods=['POST'])
@login_required
def calculate_valuation():
    data = get_json_body()
    ticker = clean_symbol(data.get('symbol', ''))
    if not ticker:
        return jsonify({'error': 'Ticker inválido ou em falta.'}), 400

    overrides = {}
    for key in ('market_return', 'growth_rate', 'terminal_growth_rate'):
        if data.get(key) is not None:
            val = parse_optional_float(data.get(key))
            if val is None:
                return jsonify({'error': f'Parâmetro inválido: {key}.'}), 400
            overrides[key] = val

    try:
        result = calculate_stock_valuation(ticker, **overrides)
        return jsonify(result)
    except SymbolNotFoundError as e:
        return jsonify({'error': str(e)}), 404
    except MarketDataUnavailableError as e:
        app.logger.warning("DCF indisponível para %s: %s", ticker, e)
        return jsonify({'error': str(e)}), 503
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        app.logger.exception("Erro no cálculo DCF para %s", ticker)
        return jsonify({'error': f'Erro no cálculo DCF: {e}'}), 500


@app.route('/stock_analysis', methods=['POST'])
@login_required
def stock_info():
    data = get_json_body()
    symbol = clean_symbol(data.get('symbol', ''))
    if not symbol:
        return jsonify({'error': 'Símbolo inválido ou em falta.'}), 400

    try:
        stock_data = calculate_stock_metrics(symbol)
        return jsonify(stock_data)
    except SymbolNotFoundError as e:
        return jsonify({'error': str(e)}), 404
    except MarketDataUnavailableError as e:
        app.logger.warning("Análise indisponível para %s: %s", symbol, e)
        return jsonify({'error': str(e)}), 503
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        app.logger.exception("Erro ao analisar %s", symbol)
        return jsonify({'error': f'Erro ao analisar {symbol}: {e}'}), 500


@app.route('/get_price', methods=['POST'])
@login_required
def get_price():
    data = get_json_body()
    symbol = clean_symbol(data.get('symbol', ''))
    if not symbol:
        return jsonify({'error': 'Símbolo inválido ou em falta.'}), 400

    try:
        hist, meta = fetch_history_df(symbol, period='5d', interval='1d')
        price = meta.get('regularMarketPrice')
        if price is None and hist is not None and not hist.empty:
            closes = hist['Close'].dropna()
            if not closes.empty:
                price = float(closes.iloc[-1])
        if price is None:
            return jsonify({'error': f"Sem cotação disponível para '{symbol}'."}), 404
        return jsonify({'price': float(price)})
    except SymbolNotFoundError as e:
        return jsonify({'error': str(e)}), 404
    except MarketDataUnavailableError as e:
        return jsonify({'error': str(e)}), 503
    except Exception as e:
        app.logger.warning("Erro em /get_price para %s: %s", symbol, e)
        return jsonify({'error': 'Não foi possível obter o preço neste momento.'}), 503


@app.route('/api/prices_batch', methods=['POST'])
@login_required
def prices_batch():
    data = get_json_body()
    raw = data.get('symbols')
    if not isinstance(raw, list):
        return jsonify({'error': 'Lista de símbolos inválida.'}), 400
    symbols = list(dict.fromkeys(s for s in (clean_symbol(x) for x in raw) if s))[:150]
    if not symbols:
        return jsonify({})
    prices = _fetch_prices_parallel(symbols)
    return jsonify({
        sym: (round(float(p), 4) if p is not None else None)
        for sym, p in prices.items()
    })


# ── APIs de Portfólio ────────────────────────────────────────────────────────

@app.route('/add_stock', methods=['POST'])
@login_required
def add_stock():
    data = get_json_body()
    symbol = clean_symbol(data.get('symbol', ''))
    quantity = parse_positive_float(data.get('quantity'))
    purchase_price = parse_positive_float(data.get('purchase_price'))

    if not symbol or quantity is None or purchase_price is None:
        return jsonify({'error': 'Dados inválidos (ticker, quantidade > 0 e preço > 0 são obrigatórios).'}), 400

    try:
        new_stock = Stock(symbol=symbol, quantity=quantity, purchase_price=purchase_price)
        db.session.add(new_stock)
        db.session.commit()
        return jsonify({'message': 'Ação adicionada com sucesso!', 'id': new_stock.id}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/update_stock/<int:stock_id>', methods=['PUT'])
@login_required
def update_stock(stock_id):
    stock = db.session.get(Stock, stock_id)
    if not stock:
        return jsonify({'error': 'Ação não encontrada.'}), 404

    data = get_json_body()
    if 'quantity' in data:
        qty = parse_positive_float(data.get('quantity'))
        if qty is None:
            return jsonify({'error': 'Quantidade inválida (deve ser > 0).'}), 400
        stock.quantity = qty
    if 'purchase_price' in data:
        price = parse_positive_float(data.get('purchase_price'))
        if price is None:
            return jsonify({'error': 'Preço inválido (deve ser > 0).'}), 400
        stock.purchase_price = price

    try:
        db.session.commit()
        return jsonify({'message': 'Ação atualizada com sucesso!'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/remove_stock/<int:stock_id>', methods=['DELETE'])
@login_required
def remove_stock(stock_id):
    stock_to_remove = db.session.get(Stock, stock_id)
    if not stock_to_remove:
        return jsonify({'error': 'Ação não encontrada.'}), 404
    try:
        db.session.delete(stock_to_remove)
        db.session.commit()
        return jsonify({'message': 'Ação removida com sucesso!'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/get_portfolio', methods=['GET'])
@login_required
def get_portfolio():
    stocks = Stock.query.order_by(Stock.symbol.asc()).all()
    return jsonify([{
        'id': s.id,
        'symbol': s.symbol,
        'quantity': s.quantity,
        'purchase_price': s.purchase_price,
    } for s in stocks])


@app.route('/api/portfolio_summary', methods=['GET'])
@login_required
def portfolio_summary():
    stocks = Stock.query.all()
    if not stocks:
        return jsonify({
            'total_invested': 0, 'current_value': 0,
            'profit_loss': 0, 'profit_loss_pct': 0, 'stocks': [],
            'xirr_summary': _compute_xirr_summary(0.0),
        })

    grouped = defaultdict(lambda: {'quantity': 0.0, 'total_cost': 0.0})
    for stock in stocks:
        sym = stock.symbol.upper()
        grouped[sym]['quantity'] += stock.quantity
        grouped[sym]['total_cost'] += stock.quantity * stock.purchase_price

    prices = _fetch_prices_parallel(list(grouped.keys()))

    stock_list = []
    total_invested = 0.0
    current_value = 0.0

    for sym, data in grouped.items():
        avg_price = data['total_cost'] / data['quantity'] if data['quantity'] else 0.0
        invested = data['total_cost']
        price = prices.get(sym)
        cur = data['quantity'] * price if price is not None else None
        pl = (cur - invested) if cur is not None else None
        pl_pct = (pl / invested * 100) if (pl is not None and invested > 0) else None

        total_invested += invested
        current_value += cur if cur is not None else invested

        stock_list.append({
            'symbol': sym,
            'quantity': data['quantity'],
            'avg_price': round(avg_price, 2),
            'current_price': round(price, 2) if price is not None else None,
            'invested': round(invested, 2),
            'current_value': round(cur, 2) if cur is not None else None,
            'profit_loss': round(pl, 2) if pl is not None else None,
            'profit_loss_pct': round(pl_pct, 2) if pl_pct is not None else None,
        })

    profit_loss = current_value - total_invested
    profit_loss_pct = (profit_loss / total_invested * 100) if total_invested > 0 else 0.0
    stock_list.sort(key=lambda x: x['profit_loss_pct'] if x['profit_loss_pct'] is not None else -999999, reverse=True)

    xs = _compute_xirr_summary(current_value)
    _record_daily_snapshot(current_value, xs)

    return jsonify({
        'total_invested': round(total_invested, 2),
        'current_value': round(current_value, 2),
        'profit_loss': round(profit_loss, 2),
        'profit_loss_pct': round(profit_loss_pct, 2),
        'stocks': stock_list,
        'xirr_summary': xs,
    })


# ── APIs de XIRR, Depósitos em Numerário & Caixa Livre ───────────────────────

@app.route('/api/xirr', methods=['POST'])
@login_required
def api_xirr():
    data = get_json_body()
    val = parse_optional_float(data.get('current_value_usd'))
    if val is None or val < 0:
        val = 0.0
    return jsonify(_compute_xirr_summary(val))


@app.route('/api/fx_rate', methods=['GET'])
@login_required
def api_fx_rate():
    return jsonify({'eurusd': round(_get_eurusd_rate(), 4)})


@app.route('/api/cashflows', methods=['GET'])
@login_required
def get_cashflows():
    eurusd = _get_eurusd_rate()
    cash_bal = _get_cash_balance()
    cfs = CashFlow.query.order_by(CashFlow.date.desc()).all()
    total_dep_eur = 0.0
    total_wd_eur = 0.0
    rows = []
    for cf in cfs:
        ccy = (cf.currency or 'EUR').upper()
        amt_eur = cf.amount if ccy == 'EUR' else (cf.amount / eurusd)
        if cf.action == 'deposito':
            total_dep_eur += amt_eur
        elif cf.action == 'levantamento':
            total_wd_eur += amt_eur
        rows.append({
            'id': cf.id,
            'action': cf.action,
            'amount': round(cf.amount, 2),
            'currency': ccy,
            'note': cf.note or '',
            'date': cf.date.strftime('%d/%m/%Y %H:%M'),
            'date_iso': cf.date.strftime('%Y-%m-%dT%H:%M:%S'),
        })
    return jsonify({
        'cashflows': rows,
        'total_deposited_eur': round(total_dep_eur, 2),
        'total_withdrawn_eur': round(total_wd_eur, 2),
        'net_deposited_eur': round(total_dep_eur - total_wd_eur, 2),
        'free_cash_eur': cash_bal['eur'],
        'free_cash_usd': cash_bal['usd'],
        'eurusd_rate': round(eurusd, 4),
    })


@app.route('/api/cashflows', methods=['POST'])
@login_required
def add_cashflow():
    data = get_json_body()
    action = str(data.get('action', '')).strip().lower()
    amount = parse_positive_float(data.get('amount'))
    currency = str(data.get('currency', 'EUR')).strip().upper()
    note = str(data.get('note', '')).strip()[:160]

    if action not in ('deposito', 'levantamento') or amount is None or currency not in ('EUR', 'USD'):
        return jsonify({'error': 'Dados inválidos (tipo deposito/levantamento, valor > 0 e moeda EUR/USD).'}), 400

    cf_date = _utcnow()
    if data.get('date'):
        try:
            cf_date = datetime.fromisoformat(str(data['date']).replace('Z', ''))
        except ValueError:
            return jsonify({'error': 'Formato de data inválido.'}), 400

    try:
        cf = CashFlow(action=action, amount=round(amount, 4), currency=currency, note=note, date=cf_date)
        db.session.add(cf)
        db.session.commit()
        return jsonify({'message': 'Movimento de numerário registado.', 'id': cf.id}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/api/cashflows/<int:cf_id>', methods=['DELETE'])
@login_required
def delete_cashflow(cf_id):
    cf = db.session.get(CashFlow, cf_id)
    if not cf:
        return jsonify({'error': 'Movimento não encontrado.'}), 404
    try:
        db.session.delete(cf)
        db.session.commit()
        return jsonify({'message': 'Movimento removido.'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/api/cash_balance', methods=['PUT'])
@login_required
def update_cash_balance():
    data = get_json_body()
    eur = parse_optional_float(data.get('free_cash_eur'))
    usd = parse_optional_float(data.get('free_cash_usd'))
    if eur is None or eur < 0 or usd is None or usd < 0:
        return jsonify({'error': 'Valores de caixa inválidos (devem ser >= 0).'}), 400
    try:
        _set_cash_balance(eur, usd)
        db.session.commit()
        return jsonify({'message': 'Saldo de caixa atualizado.', **_get_cash_balance()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


# ── APIs de Transações ───────────────────────────────────────────────────────

@app.route('/api/add_transaction', methods=['POST'])
@login_required
def add_transaction():
    data = get_json_body()
    symbol = clean_symbol(data.get('symbol', ''))
    action = str(data.get('action', '')).strip().lower()
    quantity = parse_positive_float(data.get('quantity'))
    price = parse_positive_float(data.get('price'))

    if not symbol or action not in ('compra', 'venda') or quantity is None or price is None:
        return jsonify({'error': 'Dados de transação inválidos.'}), 400

    tx_date = _utcnow()
    if data.get('date'):
        try:
            tx_date = datetime.fromisoformat(str(data['date']))
        except ValueError:
            return jsonify({'error': 'Formato de data inválido.'}), 400

    try:
        t = Transaction(
            symbol=symbol,
            action=action,
            quantity=quantity,
            price=price,
            total=round(quantity * price, 4),
            date=tx_date,
        )
        db.session.add(t)
        db.session.commit()
        return jsonify({'message': 'Transação registada com sucesso!', 'id': t.id}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions', methods=['GET'])
@login_required
def get_transactions():
    symbol = clean_symbol(request.args.get('symbol', ''))
    query = Transaction.query
    if symbol:
        query = query.filter_by(symbol=symbol)
    txs = query.order_by(Transaction.date.desc()).all()
    return jsonify([{
        'id': t.id,
        'symbol': t.symbol,
        'action': t.action,
        'quantity': t.quantity,
        'price': t.price,
        'total': t.total,
        'date': t.date.strftime('%d/%m/%Y %H:%M'),
        'date_iso': t.date.strftime('%Y-%m-%dT%H:%M:%S'),
    } for t in txs])


@app.route('/api/transactions/<int:tx_id>', methods=['DELETE'])
@login_required
def delete_transaction(tx_id):
    t = db.session.get(Transaction, tx_id)
    if not t:
        return jsonify({'error': 'Transação não encontrada.'}), 404
    try:
        db.session.delete(t)
        db.session.commit()
        return jsonify({'message': 'Transação removida.'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


# ── APIs de Watchlist ────────────────────────────────────────────────────────

@app.route('/api/watchlist', methods=['GET'])
@login_required
def get_watchlist():
    items = Watchlist.query.order_by(Watchlist.added_at.desc()).all()
    return jsonify([{
        'id': w.id,
        'symbol': w.symbol,
        'note': w.note or '',
        'added_at': w.added_at.strftime('%d/%m/%Y'),
    } for w in items])


@app.route('/api/watchlist', methods=['POST'])
@login_required
def add_watchlist():
    data = get_json_body()
    symbol = clean_symbol(data.get('symbol', ''))
    note = str(data.get('note', '')).strip()[:120]
    if not symbol:
        return jsonify({'error': 'Símbolo inválido ou em falta.'}), 400
    if Watchlist.query.filter_by(symbol=symbol).first():
        return jsonify({'error': f'{symbol} já está na watchlist.'}), 409
    try:
        w = Watchlist(symbol=symbol, note=note)
        db.session.add(w)
        db.session.commit()
        return jsonify({'message': 'Adicionado à watchlist.', 'id': w.id}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/api/watchlist/<int:wid>', methods=['DELETE'])
@login_required
def delete_watchlist(wid):
    w = db.session.get(Watchlist, wid)
    if not w:
        return jsonify({'error': 'Não encontrado.'}), 404
    try:
        db.session.delete(w)
        db.session.commit()
        return jsonify({'message': 'Removido.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


def _fetch_watchlist_item(sym):
    now = time.time()
    cached = _PRICE_CACHE.get(('wl', sym))
    if cached and (now - cached[1]) < _PRICE_TTL:
        return sym, cached[0]
    try:
        hist, meta = fetch_history_df(sym, period='5d', interval='1d')
        closes = hist['Close'].dropna() if hist is not None and not hist.empty else []
        prev = float(closes.iloc[-2]) if len(closes) >= 2 else meta.get('chartPreviousClose')
        price = meta.get('regularMarketPrice') or (float(closes.iloc[-1]) if len(closes) >= 1 else None)
        chg_pct = round((float(price) - float(prev)) / float(prev) * 100, 2) if (price is not None and prev) else None

        info = {}
        try:
            info, _ = fetch_ticker_info(sym)
        except Exception:
            info = {}

        data = {
            'price': round(float(price), 2) if price is not None else None,
            'chg_pct': chg_pct,
            'market_cap': info.get('marketCap'),
            'pe': info.get('trailingPE'),
            'week52_high': info.get('fiftyTwoWeekHigh') or meta.get('fiftyTwoWeekHigh'),
            'week52_low': info.get('fiftyTwoWeekLow') or meta.get('fiftyTwoWeekLow'),
            'volume': info.get('regularMarketVolume') or meta.get('regularMarketVolume'),
            'name': info.get('longName') or info.get('shortName') or meta.get('longName') or meta.get('shortName') or sym,
        }
        _PRICE_CACHE[('wl', sym)] = (data, now)
        return sym, data
    except Exception:
        return sym, {'error': True}


@app.route('/api/watchlist/prices', methods=['POST'])
@login_required
def watchlist_prices():
    data = get_json_body()
    raw_symbols = data.get('symbols', [])
    if not isinstance(raw_symbols, list):
        return jsonify({'error': 'Lista de símbolos inválida.'}), 400
    symbols = [s for s in (clean_symbol(x) for x in raw_symbols) if s][:30]
    if not symbols:
        return jsonify({})

    workers = min(3, len(symbols))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pairs = list(pool.map(_fetch_watchlist_item, symbols))
    return jsonify(dict(pairs))


# ── API de Gráfico Histórico ─────────────────────────────────────────────────

@app.route('/api/history', methods=['GET'])
@login_required
def get_history():
    symbol = clean_symbol(request.args.get('symbol', ''))
    period = request.args.get('period', '1y').strip()
    if not symbol:
        return jsonify({'error': 'Símbolo inválido ou em falta.'}), 400

    period_map = {
        '1w': '5d', '1mo': '1mo', '3mo': '3mo',
        '6mo': '6mo', '1y': '1y', '2y': '2y', '5y': '5y',
    }
    if period not in period_map:
        period = '1y'
    yf_period = period_map[period]
    interval = '1h' if period == '1w' else '1d'

    try:
        hist, meta = fetch_history_df(symbol, period=yf_period, interval=interval)
        if hist is None or hist.empty:
            return jsonify({'error': f'Sem dados para {symbol}.'}), 404

        closes = [float(v) for v in hist['Close'].tolist()]

        def ma(values, n):
            res = [None] * len(values)
            for i in range(n - 1, len(values)):
                res[i] = round(sum(values[i - n + 1:i + 1]) / n, 4)
            return res

        if period == '1w':
            dates = [d.strftime('%d/%m %H:%M') if hasattr(d, 'strftime') else str(d)[:16] for d in hist.index]
        else:
            dates = [str(d.date()) if hasattr(d, 'date') else str(d)[:10] for d in hist.index]

        cur_price = meta.get('regularMarketPrice') or round(closes[-1], 2)
        payload = {
            'symbol': symbol,
            'name': meta.get('longName') or meta.get('shortName') or symbol,
            'currency': meta.get('currency', 'USD'),
            'period': period,
            'dates': dates,
            'close': [round(v, 4) for v in closes],
            'open': [round(float(v), 4) if v is not None and not math.isnan(v) else None for v in hist['Open'].tolist()],
            'high': [round(float(v), 4) if v is not None and not math.isnan(v) else None for v in hist['High'].tolist()],
            'low': [round(float(v), 4) if v is not None and not math.isnan(v) else None for v in hist['Low'].tolist()],
            'volume': [int(v) if v is not None and not math.isnan(v) else 0 for v in hist['Volume'].tolist()],
            'ma50': ma(closes, 50),
            'ma200': ma(closes, 200),
            'week52_high': meta.get('fiftyTwoWeekHigh'),
            'week52_low': meta.get('fiftyTwoWeekLow'),
            'current_price': round(float(cur_price), 2),
            'chg': round((closes[-1] - closes[0]) / closes[0] * 100, 2) if closes and closes[0] else 0.0,
        }
        return jsonify(payload)
    except SymbolNotFoundError as e:
        return jsonify({'error': str(e)}), 404
    except MarketDataUnavailableError as e:
        return jsonify({'error': str(e)}), 503
    except Exception as e:
        app.logger.exception("Erro em /api/history para %s", symbol)
        return jsonify({'error': str(e)}), 500


# ── API de Comparador de Ações ───────────────────────────────────────────────

def _fetch_compare_item(sym):
    try:
        info, _ = fetch_ticker_info(sym)
        hist, _ = fetch_history_df(sym, period='1y', interval='1d')

        def g(key, default=None):
            v = info.get(key)
            return v if v is not None else default

        chg_1y = None
        if hist is not None and len(hist) >= 2:
            start = float(hist['Close'].iloc[0])
            end = float(hist['Close'].iloc[-1])
            chg_1y = round((end - start) / start * 100, 2) if start else None

        div_yield = g('trailingAnnualDividendYield')
        if div_yield is None and g('dividendYield') is not None:
            div_yield = float(g('dividendYield')) / 100.0

        return {
            'symbol': sym,
            'name': g('longName') or g('shortName') or sym,
            'price': g('currentPrice') or g('regularMarketPrice'),
            'market_cap': g('marketCap'),
            'pe': g('trailingPE'),
            'forward_pe': g('forwardPE'),
            'pb': g('priceToBook'),
            'ps': g('priceToSalesTrailing12Months'),
            'peg': g('trailingPegRatio') or g('pegRatio'),
            'eps': g('trailingEps'),
            'roe': g('returnOnEquity'),
            'roa': g('returnOnAssets'),
            'profit_margin': g('profitMargins'),
            'gross_margin': g('grossMargins'),
            'op_margin': g('operatingMargins'),
            'revenue_growth': g('revenueGrowth'),
            'earnings_growth': g('earningsGrowth'),
            'dividend_yield': div_yield,
            'beta': g('beta'),
            'week52_high': g('fiftyTwoWeekHigh'),
            'week52_low': g('fiftyTwoWeekLow'),
            'debt_to_equity': g('debtToEquity'),
            'current_ratio': g('currentRatio'),
            'chg_1y': chg_1y,
        }
    except Exception as e:
        return {'symbol': sym, 'error': str(e)}


@app.route('/api/compare', methods=['POST'])
@login_required
def compare_stocks():
    data = get_json_body()
    raw = data.get('symbols', [])
    if not isinstance(raw, list):
        return jsonify({'error': 'Lista de símbolos inválida.'}), 400
    symbols = list(dict.fromkeys(s for s in (clean_symbol(x) for x in raw) if s))[:4]
    if not symbols:
        return jsonify({'error': 'Sem símbolos válidos.'}), 400

    with ThreadPoolExecutor(max_workers=len(symbols)) as pool:
        results = list(pool.map(_fetch_compare_item, symbols))
    return jsonify(results)


# ── APIs de Analytics, IRS, Benchmark & Setores ─────────────────────────────

def _empty_irs_bucket(year=None):
    b = {
        'dividends_eur': 0.0,
        'withholding_tax_usd': 0.0,
        'interest_eur': 0.0,
        'adr_fees_eur': 0.0,
        'realized_gains_eur': 0.0,
        'realized_losses_eur': 0.0,
        'net_realized_eur': 0.0,
        'total_eur': 0.0,
        'sells_count': 0,
        'dividends_count': 0,
    }
    if year is not None:
        b['year'] = year
    return b


def _finalize_irs_bucket(b):
    b['net_realized_eur'] = round(b['realized_gains_eur'] + b['realized_losses_eur'], 2)
    b['dividends_eur'] = round(b['dividends_eur'], 2)
    b['withholding_tax_usd'] = round(b['withholding_tax_usd'], 2)
    b['interest_eur'] = round(b['interest_eur'], 2)
    b['adr_fees_eur'] = round(b['adr_fees_eur'], 2)
    b['realized_gains_eur'] = round(b['realized_gains_eur'], 2)
    b['realized_losses_eur'] = round(b['realized_losses_eur'], 2)
    b['total_eur'] = round(
        b['dividends_eur'] + b['interest_eur'] + b['net_realized_eur'] + b['adr_fees_eur'],
        2,
    )
    return b


@app.route('/api/analytics/irs', methods=['GET'])
@login_required
def analytics_irs():
    raw_year = (request.args.get('year') or '').strip()
    fx_req = (request.args.get('fx') or 'historical').strip().lower()
    selected_year = None
    if raw_year.isdigit() and len(raw_year) == 4:
        selected_year = int(raw_year)

    eurusd = _get_eurusd_rate()
    if fx_req == 'current':
        fx_lookup, fx_mode = (lambda _dt: eurusd), 'current'
    else:
        fx_lookup, fx_mode = _get_historical_eurusd_lookup(eurusd)

    all_events = IncomeEvent.query.order_by(IncomeEvent.date.asc()).all()
    available_years = sorted({e.date.year for e in all_events if e.date}, reverse=True)

    events = [e for e in all_events if e.date and (selected_year is None or e.date.year == selected_year)]

    by_year_map = {}
    totals = _empty_irs_bucket()
    monthly_map = defaultdict(lambda: {'dividends_eur': 0.0, 'interest_eur': 0.0})
    sym_pnl = defaultdict(lambda: {'net_eur': 0.0, 'trades': 0})

    for ev in events:
        yr = ev.date.year
        if yr not in by_year_map:
            by_year_map[yr] = _empty_irs_bucket(year=yr)
        yb = by_year_map[yr]

        ccy = (ev.currency or 'EUR').upper()
        amt = float(ev.amount or 0.0)
        ev_fx = fx_lookup(ev.date)
        amt_eur = amt if ccy == 'EUR' else (amt / ev_fx)
        ym = ev.date.strftime('%Y-%m')

        ev_type = (ev.event_type or '').lower()
        if ev_type == 'dividendo':
            wht = abs(float(ev.withholding_tax or 0.0))
            yb['dividends_eur'] += amt_eur
            yb['withholding_tax_usd'] += wht
            yb['dividends_count'] += 1
            totals['dividends_eur'] += amt_eur
            totals['withholding_tax_usd'] += wht
            totals['dividends_count'] += 1
            monthly_map[ym]['dividends_eur'] += amt_eur
        elif ev_type in ('juro_caixa', 'lending'):
            yb['interest_eur'] += amt_eur
            totals['interest_eur'] += amt_eur
            monthly_map[ym]['interest_eur'] += amt_eur
        elif ev_type == 'taxa_adr':
            fee_eur = -abs(amt_eur) if amt_eur > 0 else amt_eur
            yb['adr_fees_eur'] += fee_eur
            totals['adr_fees_eur'] += fee_eur
        elif ev_type == 'mais_valia':
            yb['sells_count'] += 1
            totals['sells_count'] += 1
            if amt_eur >= 0:
                yb['realized_gains_eur'] += amt_eur
                totals['realized_gains_eur'] += amt_eur
            else:
                yb['realized_losses_eur'] += amt_eur
                totals['realized_losses_eur'] += amt_eur
            sym = (ev.symbol or 'N/D').strip().upper() or 'N/D'
            sym_pnl[sym]['net_eur'] += amt_eur
            sym_pnl[sym]['trades'] += 1

    by_year = [_finalize_irs_bucket(by_year_map[y]) for y in sorted(by_year_map.keys(), reverse=True)]
    totals = _finalize_irs_bucket(totals)

    monthly_keys = sorted(monthly_map.keys())[-24:]
    monthly_passive = [{
        'month': m,
        'dividends_eur': round(monthly_map[m]['dividends_eur'], 2),
        'interest_eur': round(monthly_map[m]['interest_eur'], 2),
    } for m in monthly_keys]

    winners = sorted(
        [{'symbol': s, 'net_eur': round(v['net_eur'], 2), 'trades': v['trades']}
         for s, v in sym_pnl.items() if v['net_eur'] > 0],
        key=lambda x: x['net_eur'],
        reverse=True,
    )[:8]
    losers = sorted(
        [{'symbol': s, 'net_eur': round(v['net_eur'], 2), 'trades': v['trades']}
         for s, v in sym_pnl.items() if v['net_eur'] < 0],
        key=lambda x: x['net_eur'],
    )[:8]

    return jsonify({
        'by_year': by_year,
        'totals': totals,
        'monthly_passive': monthly_passive,
        'top_winners': winners,
        'top_losers': losers,
        'available_years': available_years,
        'selected_year': selected_year,
        'eurusd_rate': round(eurusd, 4),
        'fx_mode': fx_mode,
    })


@app.route('/api/analytics/benchmark', methods=['GET'])
@login_required
def analytics_benchmark():
    cfs = CashFlow.query.order_by(CashFlow.date.asc()).all()
    stocks = Stock.query.all()

    grouped = defaultdict(lambda: {'quantity': 0.0, 'total_cost': 0.0})
    for s in stocks:
        sym = s.symbol.upper()
        grouped[sym]['quantity'] += s.quantity
        grouped[sym]['total_cost'] += s.quantity * s.purchase_price

    prices = _fetch_prices_parallel(list(grouped.keys())) if grouped else {}
    current_value_usd = 0.0
    for sym, data in grouped.items():
        p = prices.get(sym)
        current_value_usd += (data['quantity'] * p) if p is not None else data['total_cost']

    xs = _compute_xirr_summary(current_value_usd)
    _record_daily_snapshot(current_value_usd, xs)
    eurusd = float(xs.get('eurusd_rate') or 1.08)
    snaps = DailySnapshot.query.order_by(DailySnapshot.date.asc()).all()
    snap_list = [{
        'date': s.date.isoformat(),
        'total_account_value_eur': round(float(s.total_account_value_eur), 2),
        'net_deposited_eur': round(float(s.net_deposited_eur), 2),
        'xirr_pct': s.xirr_pct,
    } for s in snaps]

    if not cfs:
        return jsonify({
            'has_cashflows': False,
            'has_benchmark': False,
            'message': 'Adiciona ou importa depósitos em numerário para comparar com o S&P 500.',
            'your_xirr_pct': xs.get('xirr_pct'),
            'your_value_eur': xs.get('total_account_value_eur', 0.0),
            'net_deposited_eur': xs.get('net_deposited', 0.0),
            'sp500_xirr_pct': None,
            'sp500_terminal_eur': None,
            'alpha_xirr_pp': None,
            'diff_eur': None,
            'dates': [],
            'net_deposited_series': [],
            'sp500_clone_series': [],
            'your_account_series': [],
            'snapshots': snap_list,
            'eurusd_rate': round(eurusd, 4),
        })

    sp_df = None
    sp_error = None
    try:
        hist, _ = fetch_history_df('^GSPC', period='5y', interval='1d')
        if hist is not None and not hist.empty and 'Close' in hist.columns:
            sp_df = hist['Close'].dropna()
    except Exception as exc:
        sp_error = str(exc)

    if sp_df is None or sp_df.empty:
        return jsonify({
            'has_cashflows': True,
            'has_benchmark': False,
            'message': f'Histórico do S&P 500 (^GSPC) temporariamente indisponível. {sp_error or ""}'.strip(),
            'your_xirr_pct': xs.get('xirr_pct'),
            'your_value_eur': xs.get('total_account_value_eur', 0.0),
            'net_deposited_eur': xs.get('net_deposited', 0.0),
            'sp500_xirr_pct': None,
            'sp500_terminal_eur': None,
            'alpha_xirr_pp': None,
            'diff_eur': None,
            'dates': [],
            'net_deposited_series': [],
            'sp500_clone_series': [],
            'eurusd_rate': round(eurusd, 4),
        })

    # Normalizar datas de fecho do S&P 500 para datetime.date (evita conflitos tz-aware vs naive)
    sp_points = []
    for idx, val in sp_df.items():
        d_obj = idx.date() if hasattr(idx, 'date') else datetime.fromisoformat(str(idx)[:10]).date()
        sp_points.append((d_obj, float(val)))
    sp_points.sort(key=lambda x: x[0])
    sp_dates = [p[0] for p in sp_points]
    sp_closes = [p[1] for p in sp_points]

    def sp_price_on_or_before(target_date):
        pos = bisect.bisect_right(sp_dates, target_date) - 1
        if pos >= 0:
            return sp_closes[pos]
        return sp_closes[0]

    units = 0.0
    cum_deposited = 0.0
    cf_events = []
    sp_flows = []

    for cf in cfs:
        ccy = (cf.currency or 'EUR').upper()
        amt_eur = float(cf.amount) if ccy == 'EUR' else (float(cf.amount) / eurusd)
        cf_date_obj = cf.date.date()
        px = sp_price_on_or_before(cf_date_obj)
        if cf.action == 'deposito':
            units += amt_eur / px
            cum_deposited += amt_eur
            sp_flows.append((cf.date, -amt_eur))
            cf_events.append((cf_date_obj, amt_eur, amt_eur / px))
        elif cf.action == 'levantamento':
            units -= amt_eur / px
            cum_deposited -= amt_eur
            sp_flows.append((cf.date, amt_eur))
            cf_events.append((cf_date_obj, -amt_eur, -(amt_eur / px)))

    latest_sp_price = sp_closes[-1]
    sp500_terminal_eur = max(0.0, units * latest_sp_price)
    now_dt = _utcnow()
    sp500_xirr_pct = calculate_xirr(sp_flows + [(now_dt, sp500_terminal_eur)])

    # Série mensal do primeiro depósito até ao mês atual
    first_d = cfs[0].date.date()
    today_d = now_dt.date()
    ym_cursor = (first_d.year, first_d.month)
    ym_end = (today_d.year, today_d.month)

    months = []
    while ym_cursor <= ym_end:
        months.append(ym_cursor)
        y, m = ym_cursor
        ym_cursor = (y + 1, 1) if m == 12 else (y, m + 1)

    dates_out = []
    net_dep_series = []
    sp_clone_series = []
    ev_idx = 0
    running_dep = 0.0
    running_units = 0.0

    for y, m in months:
        # Fim do mês (ou hoje para o mês corrente)
        if (y, m) == ym_end:
            cutoff = today_d
        else:
            next_m = datetime(y + 1, 1, 1).date() if m == 12 else datetime(y, m + 1, 1).date()
            cutoff = next_m - timedelta(days=1)

        while ev_idx < len(cf_events) and cf_events[ev_idx][0] <= cutoff:
            running_dep += cf_events[ev_idx][1]
            running_units += cf_events[ev_idx][2]
            ev_idx += 1

        px_cut = sp_price_on_or_before(cutoff)
        dates_out.append(f'{y:04d}-{m:02d}')
        net_dep_series.append(round(running_dep, 2))
        sp_clone_series.append(round(max(0.0, running_units * px_cut), 2))

    your_val = float(xs.get('total_account_value_eur') or 0.0)
    your_xirr = xs.get('xirr_pct')
    alpha_pp = round(your_xirr - sp500_xirr_pct, 2) if (your_xirr is not None and sp500_xirr_pct is not None) else None
    diff_eur = round(your_val - sp500_terminal_eur, 2)

    snap_by_month = {}
    for s in snap_list:
        snap_by_month[s['date'][:7]] = s['total_account_value_eur']
    your_account_series = [snap_by_month.get(ym) for ym in dates_out]
    if your_account_series:
        your_account_series[-1] = round(your_val, 2)

    return jsonify({
        'has_cashflows': True,
        'has_benchmark': True,
        'your_xirr_pct': your_xirr,
        'your_value_eur': round(your_val, 2),
        'net_deposited_eur': round(cum_deposited, 2),
        'sp500_xirr_pct': sp500_xirr_pct,
        'sp500_terminal_eur': round(sp500_terminal_eur, 2),
        'alpha_xirr_pp': alpha_pp,
        'diff_eur': diff_eur,
        'dates': dates_out,
        'net_deposited_series': net_dep_series,
        'sp500_clone_series': sp_clone_series,
        'your_account_series': your_account_series,
        'snapshots': snap_list,
        'eurusd_rate': round(eurusd, 4),
    })


def _lookup_symbol_sector(sym):
    try:
        hits = search_yahoo_symbols(sym, limit=3) or []
        exact = next((h for h in hits if (h.get('symbol') or '').upper() == sym), None)
        pick = exact or (hits[0] if hits else None)
        if pick:
            return sym, (pick.get('sector') or None), (pick.get('industry') or None)
    except Exception as exc:
        app.logger.debug("Sector lookup falhou para %s: %s", sym, exc)
    return sym, None, None


@app.route('/api/analytics/sectors', methods=['GET'])
@login_required
def analytics_sectors():
    stocks = Stock.query.all()
    if not stocks:
        return jsonify({
            'sectors': [],
            'industries': [],
            'total_value_usd': 0.0,
            'total_positions': 0,
            'cached_count': 0,
            'fetched_count': 0,
        })

    grouped = defaultdict(lambda: {'quantity': 0.0, 'invested': 0.0})
    for s in stocks:
        sym = s.symbol.upper()
        grouped[sym]['quantity'] += s.quantity
        grouped[sym]['invested'] += s.quantity * s.purchase_price

    symbols = list(grouped.keys())
    prices = _fetch_prices_parallel(symbols)

    cutoff = _utcnow() - timedelta(days=30)
    existing_rows = {m.symbol: m for m in SymbolMeta.query.filter(SymbolMeta.symbol.in_(symbols)).all()}
    stale_or_missing = [
        sym for sym in symbols
        if sym not in existing_rows or not existing_rows[sym].updated_at or existing_rows[sym].updated_at < cutoff
    ]

    fetched_count = 0
    if stale_or_missing:
        workers = min(4, len(stale_or_missing))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            lookups = list(pool.map(_lookup_symbol_sector, stale_or_missing))
        now_dt = _utcnow()
        for sym, sec, ind in lookups:
            fetched_count += 1
            row = existing_rows.get(sym)
            if row:
                row.sector = sec
                row.industry = ind
                row.updated_at = now_dt
            else:
                row = SymbolMeta(symbol=sym, sector=sec, industry=ind, updated_at=now_dt)
                db.session.add(row)
                existing_rows[sym] = row
        try:
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            app.logger.warning("Erro ao guardar cache SymbolMeta: %s", exc)

    sector_agg = defaultdict(lambda: {'value_usd': 0.0, 'count': 0, 'symbols': []})
    industry_agg = defaultdict(lambda: {'value_usd': 0.0, 'count': 0})
    total_value_usd = 0.0

    for sym, pos in grouped.items():
        price = prices.get(sym)
        val = (pos['quantity'] * price) if price is not None else pos['invested']
        total_value_usd += val
        meta = existing_rows.get(sym)
        sec = (meta.sector if meta and meta.sector else 'Outros / N/D')
        ind = (meta.industry if meta and meta.industry else 'Outros / N/D')

        sector_agg[sec]['value_usd'] += val
        sector_agg[sec]['count'] += 1
        sector_agg[sec]['symbols'].append((sym, val))

        industry_agg[ind]['value_usd'] += val
        industry_agg[ind]['count'] += 1

    sectors_out = []
    for sec, agg in sorted(sector_agg.items(), key=lambda kv: kv[1]['value_usd'], reverse=True):
        top_syms = [s for s, _ in sorted(agg['symbols'], key=lambda x: x[1], reverse=True)[:4]]
        sectors_out.append({
            'sector': sec,
            'value_usd': round(agg['value_usd'], 2),
            'weight_pct': round((agg['value_usd'] / total_value_usd * 100.0) if total_value_usd > 0 else 0.0, 2),
            'count': agg['count'],
            'top_symbols': top_syms,
        })

    industries_out = []
    for ind, agg in sorted(industry_agg.items(), key=lambda kv: kv[1]['value_usd'], reverse=True)[:12]:
        industries_out.append({
            'industry': ind,
            'value_usd': round(agg['value_usd'], 2),
            'weight_pct': round((agg['value_usd'] / total_value_usd * 100.0) if total_value_usd > 0 else 0.0, 2),
            'count': agg['count'],
        })

    return jsonify({
        'sectors': sectors_out,
        'industries': industries_out,
        'total_value_usd': round(total_value_usd, 2),
        'total_positions': len(symbols),
        'cached_count': len(symbols) - len(stale_or_missing),
        'fetched_count': fetched_count,
    })


# ── APIs de Alertas de Preço ─────────────────────────────────────────────────

@app.route('/api/alerts', methods=['GET'])
@login_required
def get_alerts():
    alerts_list = PriceAlert.query.order_by(PriceAlert.active.desc(), PriceAlert.created_at.desc()).all()
    return jsonify([{
        'id': a.id,
        'symbol': a.symbol,
        'target_price': a.target_price,
        'direction': a.direction,
        'active': a.active,
        'created_at': a.created_at.strftime('%d/%m/%Y %H:%M'),
        'triggered_at': a.triggered_at.strftime('%d/%m/%Y %H:%M') if a.triggered_at else None,
    } for a in alerts_list])


@app.route('/api/alerts', methods=['POST'])
@login_required
def add_alert():
    data = get_json_body()
    symbol = clean_symbol(data.get('symbol', ''))
    target_price = parse_positive_float(data.get('target_price'))
    direction = str(data.get('direction', '')).strip().lower()

    if not symbol or target_price is None or direction not in ('above', 'below'):
        return jsonify({'error': 'Dados inválidos (ticker, preço alvo > 0 e direção above/below).'}), 400

    try:
        alert = PriceAlert(symbol=symbol, target_price=target_price, direction=direction)
        db.session.add(alert)
        db.session.commit()
        return jsonify({'message': 'Alerta criado.', 'id': alert.id}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@app.route('/api/alerts/<int:alert_id>', methods=['DELETE'])
@login_required
def delete_alert(alert_id):
    alert = db.session.get(PriceAlert, alert_id)
    if not alert:
        return jsonify({'error': 'Alerta não encontrado.'}), 404
    try:
        db.session.delete(alert)
        db.session.commit()
        return jsonify({'message': 'Alerta removido.'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


def _get_alert_channels():
    tg_token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    tg_chat = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
    webhook_url = os.environ.get('ALERT_WEBHOOK_URL', '').strip()
    smtp_host = os.environ.get('SMTP_HOST', '').strip()
    smtp_user = os.environ.get('SMTP_USER', '').strip()
    smtp_pass = os.environ.get('SMTP_PASS', '').strip()
    email_to = os.environ.get('ALERT_EMAIL_TO', '').strip()
    cron_token = os.environ.get('ALERT_CRON_TOKEN', '').strip()
    return {
        'telegram': bool(tg_token and tg_chat),
        'webhook': bool(webhook_url),
        'email': bool(smtp_host and smtp_user and smtp_pass and email_to),
        'cron_enabled': bool(cron_token),
    }


def _notify_triggered_alerts(triggered):
    """Envia alertas disparados para canais configurados via variáveis de ambiente."""
    if not triggered:
        return []
    lines = [
        f"• {a['symbol']}: ${a['current_price']:.2f} "
        f"({'subiu acima de' if a['direction'] == 'above' else 'desceu abaixo de'} ${a['target_price']:.2f})"
        for a in triggered
    ]
    text_msg = "🔔 PortfolioManager — Alertas Disparados:\n" + "\n".join(lines)
    sent = []

    tg_token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    tg_chat = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
    if tg_token and tg_chat:
        try:
            r = http_requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={'chat_id': tg_chat, 'text': text_msg},
                timeout=8,
            )
            sent.append({'channel': 'telegram', 'ok': r.ok, 'status': r.status_code})
        except Exception as exc:
            app.logger.warning("Falha ao enviar alerta Telegram: %s", exc)
            sent.append({'channel': 'telegram', 'ok': False})

    webhook_url = os.environ.get('ALERT_WEBHOOK_URL', '').strip()
    if webhook_url:
        try:
            r = http_requests.post(
                webhook_url,
                json={'text': text_msg, 'content': text_msg, 'alerts': triggered},
                timeout=8,
            )
            sent.append({'channel': 'webhook', 'ok': r.ok, 'status': r.status_code})
        except Exception as exc:
            app.logger.warning("Falha ao enviar alerta Webhook: %s", exc)
            sent.append({'channel': 'webhook', 'ok': False})

    smtp_host = os.environ.get('SMTP_HOST', '').strip()
    smtp_user = os.environ.get('SMTP_USER', '').strip()
    smtp_pass = os.environ.get('SMTP_PASS', '').strip()
    email_to = os.environ.get('ALERT_EMAIL_TO', '').strip()
    if smtp_host and smtp_user and smtp_pass and email_to:
        try:
            smtp_port = int(os.environ.get('SMTP_PORT', '587'))
            msg = EmailMessage()
            msg['Subject'] = f"PortfolioManager: {len(triggered)} alerta(s) de preço disparado(s)"
            msg['From'] = os.environ.get('SMTP_FROM', smtp_user).strip() or smtp_user
            msg['To'] = email_to
            msg.set_content(text_msg)
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as srv:
                srv.starttls()
                srv.login(smtp_user, smtp_pass)
                srv.send_message(msg)
            sent.append({'channel': 'email', 'ok': True})
        except Exception as exc:
            app.logger.warning("Falha ao enviar alerta Email: %s", exc)
            sent.append({'channel': 'email', 'ok': False})

    return sent


def _evaluate_active_alerts():
    active_alerts = PriceAlert.query.filter_by(active=True).all()
    if not active_alerts:
        return []

    prices = _fetch_prices_parallel([a.symbol for a in active_alerts])
    triggered = []
    for a in active_alerts:
        price = prices.get(a.symbol)
        if price is None:
            continue
        hit = (
            (a.direction == 'above' and price >= a.target_price)
            or (a.direction == 'below' and price <= a.target_price)
        )
        if hit:
            a.active = False
            a.triggered_at = _utcnow()
            triggered.append({
                'id': a.id,
                'symbol': a.symbol,
                'target_price': a.target_price,
                'direction': a.direction,
                'current_price': round(price, 2),
            })

    if triggered:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return []
        _notify_triggered_alerts(triggered)

    return triggered


@app.route('/api/alerts/channels', methods=['GET'])
@login_required
def alert_channels():
    return jsonify(_get_alert_channels())


@app.route('/api/alerts/check', methods=['GET'])
@login_required
def check_alerts():
    """Verifica alertas ativos contra preços atuais e marca os disparados."""
    return jsonify(_evaluate_active_alerts())


@app.route('/api/alerts/check_cron', methods=['POST', 'GET'])
def check_alerts_cron():
    """Endpoint opcional protegido por ALERT_CRON_TOKEN para verificação periódica externa."""
    expected = os.environ.get('ALERT_CRON_TOKEN', '').strip()
    provided = (request.headers.get('X-Cron-Token') or request.args.get('token') or '').strip()
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        return jsonify({'error': 'Token inválido ou ALERT_CRON_TOKEN não configurado.'}), 403
    triggered = _evaluate_active_alerts()
    return jsonify({'checked': True, 'triggered_count': len(triggered), 'triggered': triggered}), 200


# ── Backup & Restauro JSON Completo ──────────────────────────────────────────

@app.route('/api/backup', methods=['GET'])
@login_required
def export_backup():
    payload = {
        'version': 2,
        'app': 'PortfolioManager',
        'exported_at': _utcnow().isoformat() + 'Z',
        'stocks': [{
            'symbol': s.symbol,
            'quantity': s.quantity,
            'purchase_price': s.purchase_price,
        } for s in Stock.query.all()],
        'transactions': [{
            'symbol': t.symbol,
            'action': t.action,
            'quantity': t.quantity,
            'price': t.price,
            'total': t.total,
            'date': t.date.isoformat(),
        } for t in Transaction.query.order_by(Transaction.date.asc()).all()],
        'watchlist': [{
            'symbol': w.symbol,
            'note': w.note or '',
            'added_at': w.added_at.isoformat(),
        } for w in Watchlist.query.all()],
        'alerts': [{
            'symbol': a.symbol,
            'target_price': a.target_price,
            'direction': a.direction,
            'active': a.active,
            'created_at': a.created_at.isoformat(),
            'triggered_at': a.triggered_at.isoformat() if a.triggered_at else None,
        } for a in PriceAlert.query.all()],
        'cashflows': [{
            'action': cf.action,
            'amount': cf.amount,
            'currency': cf.currency,
            'note': cf.note or '',
            'date': cf.date.isoformat(),
        } for cf in CashFlow.query.order_by(CashFlow.date.asc()).all()],
        'cash_balance': _get_cash_balance(),
        'income_events': [{
            'event_type': ie.event_type,
            'symbol': ie.symbol or '',
            'amount': ie.amount,
            'currency': ie.currency,
            'withholding_tax': ie.withholding_tax or 0.0,
            'note': ie.note or '',
            'date': ie.date.isoformat(),
        } for ie in IncomeEvent.query.order_by(IncomeEvent.date.asc()).all()],
        'daily_snapshots': [{
            'date': s.date.isoformat(),
            'portfolio_value_usd': s.portfolio_value_usd,
            'free_cash_eur': s.free_cash_eur,
            'free_cash_usd': s.free_cash_usd,
            'total_account_value_eur': s.total_account_value_eur,
            'net_deposited_eur': s.net_deposited_eur,
            'xirr_pct': s.xirr_pct,
            'eurusd_rate': s.eurusd_rate,
        } for s in DailySnapshot.query.order_by(DailySnapshot.date.asc()).all()],
    }
    filename = f"portfoliomanager-backup-{_utcnow().strftime('%Y%m%d')}.json"
    return Response(
        json.dumps(payload, indent=2, ensure_ascii=False),
        mimetype='application/json',
        headers={'Content-Disposition': f'attachment; filename={filename}'},
    )


@app.route('/api/restore', methods=['POST'])
@login_required
def import_backup():
    data = get_json_body()
    if not data or not any(k in data for k in ('stocks', 'transactions', 'watchlist', 'alerts', 'cashflows', 'cash_balance', 'income_events', 'daily_snapshots')):
        return jsonify({'error': 'Ficheiro de backup JSON inválido.'}), 400

    mode = str(data.get('mode', 'replace')).lower()
    if mode not in ('replace', 'merge'):
        mode = 'replace'

    counts = {'stocks': 0, 'transactions': 0, 'watchlist': 0, 'alerts': 0, 'cashflows': 0, 'income_events': 0, 'daily_snapshots': 0}

    try:
        if mode == 'replace':
            Stock.query.delete()
            Transaction.query.delete()
            Watchlist.query.delete()
            PriceAlert.query.delete()
            if 'cashflows' in data:
                CashFlow.query.delete()
            if 'income_events' in data:
                IncomeEvent.query.delete()
            if 'daily_snapshots' in data:
                DailySnapshot.query.delete()

        for item in data.get('stocks', []) or []:
            if not isinstance(item, dict):
                continue
            sym = clean_symbol(item.get('symbol', ''))
            qty = parse_positive_float(item.get('quantity'))
            price = parse_positive_float(item.get('purchase_price'))
            if sym and qty is not None and price is not None:
                db.session.add(Stock(symbol=sym, quantity=qty, purchase_price=price))
                counts['stocks'] += 1

        for item in data.get('transactions', []) or []:
            if not isinstance(item, dict):
                continue
            sym = clean_symbol(item.get('symbol', ''))
            action = str(item.get('action', '')).lower()
            qty = parse_positive_float(item.get('quantity'))
            price = parse_positive_float(item.get('price'))
            if sym and action in ('compra', 'venda') and qty is not None and price is not None:
                dt = _utcnow()
                if item.get('date'):
                    try:
                        dt = datetime.fromisoformat(str(item['date']).replace('Z', ''))
                    except ValueError:
                        pass
                db.session.add(Transaction(
                    symbol=sym, action=action, quantity=qty,
                    price=price, total=round(qty * price, 4), date=dt,
                ))
                counts['transactions'] += 1

        existing_wl = {w.symbol for w in Watchlist.query.all()} if mode == 'merge' else set()
        for item in data.get('watchlist', []) or []:
            if not isinstance(item, dict):
                continue
            sym = clean_symbol(item.get('symbol', ''))
            if sym and sym not in existing_wl:
                dt = _utcnow()
                if item.get('added_at'):
                    try:
                        dt = datetime.fromisoformat(str(item['added_at']).replace('Z', ''))
                    except ValueError:
                        pass
                db.session.add(Watchlist(
                    symbol=sym,
                    note=str(item.get('note', '')).strip()[:120],
                    added_at=dt,
                ))
                existing_wl.add(sym)
                counts['watchlist'] += 1

        for item in data.get('alerts', []) or []:
            if not isinstance(item, dict):
                continue
            sym = clean_symbol(item.get('symbol', ''))
            tp = parse_positive_float(item.get('target_price'))
            direction = str(item.get('direction', '')).lower()
            if sym and tp is not None and direction in ('above', 'below'):
                created = _utcnow()
                triggered = None
                if item.get('created_at'):
                    try:
                        created = datetime.fromisoformat(str(item['created_at']).replace('Z', ''))
                    except ValueError:
                        pass
                if item.get('triggered_at'):
                    try:
                        triggered = datetime.fromisoformat(str(item['triggered_at']).replace('Z', ''))
                    except ValueError:
                        pass
                db.session.add(PriceAlert(
                    symbol=sym,
                    target_price=tp,
                    direction=direction,
                    active=bool(item.get('active', True)),
                    created_at=created,
                    triggered_at=triggered,
                ))
                counts['alerts'] += 1

        for item in data.get('cashflows', []) or []:
            if not isinstance(item, dict):
                continue
            action = str(item.get('action', '')).strip().lower()
            amount = parse_positive_float(item.get('amount'))
            currency = str(item.get('currency', 'EUR')).strip().upper()
            if action in ('deposito', 'levantamento') and amount is not None and currency in ('EUR', 'USD'):
                dt = _utcnow()
                if item.get('date'):
                    try:
                        dt = datetime.fromisoformat(str(item['date']).replace('Z', ''))
                    except ValueError:
                        pass
                db.session.add(CashFlow(
                    action=action,
                    amount=round(amount, 4),
                    currency=currency,
                    note=str(item.get('note', '')).strip()[:160],
                    date=dt,
                ))
                counts['cashflows'] += 1

        cb = data.get('cash_balance')
        if isinstance(cb, dict):
            cb_eur = parse_optional_float(cb.get('eur'))
            cb_usd = parse_optional_float(cb.get('usd'))
            if cb_eur is not None and cb_eur >= 0 and cb_usd is not None and cb_usd >= 0:
                _set_cash_balance(cb_eur, cb_usd)

        for item in data.get('income_events', []) or []:
            if not isinstance(item, dict):
                continue
            ev_type = str(item.get('event_type', '')).strip().lower()[:20]
            amt = parse_optional_float(item.get('amount'))
            ccy = str(item.get('currency', 'EUR')).strip().upper()[:5]
            if ev_type in ('dividendo', 'juro_caixa', 'lending', 'taxa_adr', 'mais_valia') and amt is not None:
                dt = _utcnow()
                if item.get('date'):
                    try:
                        dt = datetime.fromisoformat(str(item['date']).replace('Z', ''))
                    except ValueError:
                        pass
                wht = parse_optional_float(item.get('withholding_tax')) or 0.0
                db.session.add(IncomeEvent(
                    event_type=ev_type,
                    symbol=str(item.get('symbol', '')).strip().upper()[:20],
                    amount=round(amt, 4),
                    currency=ccy or 'EUR',
                    withholding_tax=round(abs(wht), 4),
                    note=str(item.get('note', '')).strip()[:160],
                    date=dt,
                ))
                counts['income_events'] += 1

        for item in data.get('daily_snapshots', []) or []:
            if not isinstance(item, dict) or not item.get('date'):
                continue
            try:
                snap_d = datetime.fromisoformat(str(item['date'])[:10]).date()
            except ValueError:
                continue
            tot_eur = parse_optional_float(item.get('total_account_value_eur'))
            val_usd = parse_optional_float(item.get('portfolio_value_usd'))
            if tot_eur is None or val_usd is None:
                continue
            existing_snap = db.session.get(DailySnapshot, snap_d)
            if existing_snap:
                if mode == 'merge':
                    continue
                existing_snap.portfolio_value_usd = round(val_usd, 2)
                existing_snap.free_cash_eur = round(parse_optional_float(item.get('free_cash_eur')) or 0.0, 2)
                existing_snap.free_cash_usd = round(parse_optional_float(item.get('free_cash_usd')) or 0.0, 2)
                existing_snap.total_account_value_eur = round(tot_eur, 2)
                existing_snap.net_deposited_eur = round(parse_optional_float(item.get('net_deposited_eur')) or 0.0, 2)
                existing_snap.xirr_pct = parse_optional_float(item.get('xirr_pct'))
                existing_snap.eurusd_rate = round(parse_optional_float(item.get('eurusd_rate')) or 1.08, 4)
                existing_snap.updated_at = _utcnow()
            else:
                db.session.add(DailySnapshot(
                    date=snap_d,
                    portfolio_value_usd=round(val_usd, 2),
                    free_cash_eur=round(parse_optional_float(item.get('free_cash_eur')) or 0.0, 2),
                    free_cash_usd=round(parse_optional_float(item.get('free_cash_usd')) or 0.0, 2),
                    total_account_value_eur=round(tot_eur, 2),
                    net_deposited_eur=round(parse_optional_float(item.get('net_deposited_eur')) or 0.0, 2),
                    xirr_pct=parse_optional_float(item.get('xirr_pct')),
                    eurusd_rate=round(parse_optional_float(item.get('eurusd_rate')) or 1.08, 4),
                    updated_at=_utcnow(),
                ))
            counts['daily_snapshots'] += 1

        db.session.commit()
        return jsonify({'message': 'Backup restaurado com sucesso!', 'imported': counts}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Erro ao restaurar backup: {e}'}), 500


# ── Importação Direta CSV Trading 212 (replace ou incremental merge) ────────

def _parse_iso_dt(raw):
    if raw:
        try:
            return datetime.fromisoformat(str(raw).replace('Z', ''))
        except ValueError:
            pass
    return _utcnow()


def _tx_dedup_key(dt, symbol, action, qty, price):
    return (dt.strftime('%Y-%m-%dT%H:%M:%S'), symbol, action, round(float(qty), 6), round(float(price), 4))


def _cf_dedup_key(dt, action, amount, currency):
    return (dt.strftime('%Y-%m-%dT%H:%M:%S'), action, round(float(amount), 2), (currency or 'EUR').upper())


def _ie_dedup_key(dt, event_type, symbol, amount, currency):
    return (dt.strftime('%Y-%m-%dT%H:%M:%S'), event_type, (symbol or '').upper(), round(float(amount), 4), (currency or 'EUR').upper())


@app.route('/api/import_t212', methods=['POST'])
@login_required
def import_t212():
    files = request.files.getlist('files')
    if not files or not any(f and f.filename for f in files):
        return jsonify({'error': 'Seleciona pelo menos um ficheiro CSV da Trading 212.'}), 400
    if len(files) > 15:
        return jsonify({'error': 'Máximo de 15 ficheiros CSV por importação.'}), 400

    mode = (request.form.get('mode') or 'replace').strip().lower()
    if mode not in ('replace', 'merge'):
        mode = 'replace'

    texts = []
    total_bytes = 0
    for f in files:
        if not f or not f.filename:
            continue
        raw = f.read()
        total_bytes += len(raw)
        if total_bytes > 15 * 1024 * 1024:
            return jsonify({'error': 'Tamanho total dos ficheiros excede o limite de 15 MB.'}), 400
        try:
            texts.append(raw.decode('utf-8-sig'))
        except UnicodeDecodeError:
            texts.append(raw.decode('latin-1', errors='replace'))

    try:
        parsed = parse_t212_csv_texts(texts, clean_symbol)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    is_preview = request.form.get('preview') == '1'

    if mode == 'merge':
        existing_tx_keys = {
            _tx_dedup_key(t.date, t.symbol, t.action, t.quantity, t.price)
            for t in Transaction.query.all()
        }
        existing_cf_keys = {
            _cf_dedup_key(cf.date, cf.action, cf.amount, cf.currency)
            for cf in CashFlow.query.all()
        }
        existing_ie_keys = {
            _ie_dedup_key(ie.date, ie.event_type, ie.symbol, ie.amount, ie.currency)
            for ie in IncomeEvent.query.all()
        }

        new_txs = []
        dup_tx = 0
        for t in parsed['transactions']:
            dt = _parse_iso_dt(t.get('date'))
            k = _tx_dedup_key(dt, t['symbol'], t['action'], t['quantity'], t['price'])
            if k in existing_tx_keys:
                dup_tx += 1
            else:
                existing_tx_keys.add(k)
                new_txs.append((t, dt))

        new_cfs = []
        dup_cf = 0
        for cf in parsed['cashflows']:
            dt = _parse_iso_dt(cf.get('date'))
            k = _cf_dedup_key(dt, cf['action'], cf['amount'], cf['currency'])
            if k in existing_cf_keys:
                dup_cf += 1
            else:
                existing_cf_keys.add(k)
                new_cfs.append((cf, dt))

        new_ies = []
        dup_ie = 0
        for ie in parsed['income_events']:
            dt = _parse_iso_dt(ie.get('date'))
            k = _ie_dedup_key(dt, ie['event_type'], ie['symbol'], ie['amount'], ie['currency'])
            if k in existing_ie_keys:
                dup_ie += 1
            else:
                existing_ie_keys.add(k)
                new_ies.append((ie, dt))

        merge_stats = {
            'mode': 'merge',
            'added_transactions': len(new_txs),
            'added_cashflows': len(new_cfs),
            'added_income_events': len(new_ies),
            'skipped_duplicates': dup_tx + dup_cf + dup_ie,
            'stocks_count': Stock.query.count(),
            'transactions_count': len(new_txs),
            'cashflows_count': len(new_cfs),
            'income_events_count': len(new_ies),
            'total_invested_usd': parsed['summary'].get('total_invested_usd', 0.0),
            'net_deposited_eur': parsed['summary'].get('net_deposited_eur', 0.0),
            'cash_balance': _get_cash_balance(),
        }

        if is_preview:
            return jsonify({'preview': True, 'mode': 'merge', 'summary': merge_stats}), 200

        try:
            # Aplicar apenas transações novas às posições abertas (preço médio ponderado)
            pos_map = {}
            for s in Stock.query.all():
                sym = s.symbol.upper()
                if sym in pos_map:
                    prev = pos_map[sym]
                    tot_q = prev['qty'] + s.quantity
                    prev['cost'] += s.quantity * s.purchase_price
                    prev['qty'] = tot_q
                    prev['extra_rows'].append(s)
                else:
                    pos_map[sym] = {
                        'row': s,
                        'extra_rows': [],
                        'qty': float(s.quantity),
                        'cost': float(s.quantity * s.purchase_price),
                    }

            updated_syms = set()
            for t, dt in sorted(new_txs, key=lambda x: x[1]):
                sym = t['symbol'].upper()
                qty = float(t['quantity'])
                px = float(t['price'])
                db.session.add(Transaction(
                    symbol=sym, action=t['action'], quantity=qty,
                    price=px, total=t['total'], date=dt,
                ))
                entry = pos_map.get(sym)
                if t['action'] == 'compra':
                    if entry:
                        entry['qty'] += qty
                        entry['cost'] += qty * px
                    else:
                        new_row = Stock(symbol=sym, quantity=qty, purchase_price=px)
                        db.session.add(new_row)
                        pos_map[sym] = {'row': new_row, 'extra_rows': [], 'qty': qty, 'cost': qty * px}
                    updated_syms.add(sym)
                elif t['action'] == 'venda' and entry:
                    avg = (entry['cost'] / entry['qty']) if entry['qty'] > 1e-9 else 0.0
                    entry['qty'] -= qty
                    if entry['qty'] <= 1e-5:
                        entry['qty'] = 0.0
                        entry['cost'] = 0.0
                    else:
                        entry['cost'] = max(0.0, entry['qty'] * avg)
                    updated_syms.add(sym)

            for sym in updated_syms:
                entry = pos_map[sym]
                for extra in entry['extra_rows']:
                    db.session.delete(extra)
                if entry['qty'] <= 1e-5:
                    db.session.delete(entry['row'])
                else:
                    entry['row'].quantity = round(entry['qty'], 6)
                    entry['row'].purchase_price = round(entry['cost'] / entry['qty'], 4)

            for cf, dt in new_cfs:
                db.session.add(CashFlow(
                    action=cf['action'], amount=cf['amount'], currency=cf['currency'],
                    note=cf['note'], date=dt,
                ))

            for ie, dt in new_ies:
                db.session.add(IncomeEvent(
                    event_type=ie['event_type'], symbol=ie['symbol'], amount=ie['amount'],
                    currency=ie['currency'], withholding_tax=ie['withholding_tax'],
                    note=ie['note'], date=dt,
                ))

            db.session.commit()
            merge_stats['updated_positions'] = len(updated_syms)
            merge_stats['stocks_count'] = Stock.query.count()
            return jsonify({
                'message': 'Importação incremental Trading 212 concluída!',
                'mode': 'merge',
                'imported': merge_stats,
            }), 200
        except Exception as e:
            db.session.rollback()
            app.logger.exception("Erro no merge CSV Trading 212")
            return jsonify({'error': f'Erro ao fundir CSV Trading 212: {e}'}), 500

    if is_preview:
        return jsonify({'preview': True, 'mode': 'replace', 'summary': parsed['summary']}), 200

    try:
        # Preserva Watchlist, Alertas e DailySnapshot!
        Stock.query.delete()
        Transaction.query.delete()
        CashFlow.query.delete()
        IncomeEvent.query.delete()

        for s in parsed['stocks']:
            db.session.add(Stock(
                symbol=s['symbol'],
                quantity=s['quantity'],
                purchase_price=s['purchase_price'],
            ))

        for t in parsed['transactions']:
            dt = _parse_iso_dt(t.get('date'))
            db.session.add(Transaction(
                symbol=t['symbol'],
                action=t['action'],
                quantity=t['quantity'],
                price=t['price'],
                total=t['total'],
                date=dt,
            ))

        for cf in parsed['cashflows']:
            dt = _parse_iso_dt(cf.get('date'))
            db.session.add(CashFlow(
                action=cf['action'],
                amount=cf['amount'],
                currency=cf['currency'],
                note=cf['note'],
                date=dt,
            ))

        for ie in parsed['income_events']:
            dt = _parse_iso_dt(ie.get('date'))
            db.session.add(IncomeEvent(
                event_type=ie['event_type'],
                symbol=ie['symbol'],
                amount=ie['amount'],
                currency=ie['currency'],
                withholding_tax=ie['withholding_tax'],
                note=ie['note'],
                date=dt,
            ))

        cb = parsed['cash_balance']
        _set_cash_balance(cb['eur'], cb['usd'])

        db.session.commit()
        return jsonify({
            'message': 'Importação Trading 212 concluída com sucesso!',
            'mode': 'replace',
            'imported': parsed['summary'],
        }), 200
    except Exception as e:
        db.session.rollback()
        app.logger.exception("Erro ao importar CSV Trading 212")
        return jsonify({'error': f'Erro ao importar CSV Trading 212: {e}'}), 500


# ── Exportar CSV ─────────────────────────────────────────────────────────────

def make_csv(headers, rows, filename):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(headers)
    w.writerows(rows)
    return Response(
        '\ufeff' + out.getvalue(),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename={filename}'},
    )


@app.route('/export/portfolio')
@login_required
def export_portfolio():
    stocks = Stock.query.order_by(Stock.symbol.asc()).all()
    headers = ['Símbolo', 'Quantidade', 'Preço Compra', 'Total Investido']
    rows = [(s.symbol, s.quantity, s.purchase_price,
             round(s.quantity * s.purchase_price, 2)) for s in stocks]
    return make_csv(headers, rows, 'portfolio.csv')


@app.route('/export/transactions')
@login_required
def export_transactions():
    symbol = clean_symbol(request.args.get('symbol', ''))
    q = Transaction.query
    if symbol:
        q = q.filter_by(symbol=symbol)
    txs = q.order_by(Transaction.date.desc()).all()
    headers = ['Data', 'Ticker', 'Tipo', 'Quantidade', 'Preço', 'Total']
    rows = [(t.date.strftime('%d/%m/%Y %H:%M'), t.symbol, t.action,
             t.quantity, t.price, t.total) for t in txs]
    return make_csv(headers, rows, 'transacoes.csv')


@app.route('/export/watchlist')
@login_required
def export_watchlist():
    items = Watchlist.query.order_by(Watchlist.added_at.desc()).all()
    headers = ['Ticker', 'Nota', 'Adicionado em']
    rows = [(w.symbol, w.note or '', w.added_at.strftime('%d/%m/%Y')) for w in items]
    return make_csv(headers, rows, 'watchlist.csv')


@app.route('/export/alerts')
@login_required
def export_alerts():
    alerts_list = PriceAlert.query.order_by(PriceAlert.created_at.desc()).all()
    headers = ['Ticker', 'Preço Alvo', 'Condição', 'Estado', 'Criado em', 'Disparado em']
    rows = [(
        a.symbol, a.target_price, a.direction,
        'Ativo' if a.active else 'Disparado',
        a.created_at.strftime('%d/%m/%Y %H:%M'),
        a.triggered_at.strftime('%d/%m/%Y %H:%M') if a.triggered_at else '',
    ) for a in alerts_list]
    return make_csv(headers, rows, 'alertas.csv')


@app.route('/export/cashflows')
@login_required
def export_cashflows():
    cfs = CashFlow.query.order_by(CashFlow.date.desc()).all()
    headers = ['Data', 'Tipo', 'Valor', 'Moeda', 'Nota']
    rows = [(cf.date.strftime('%d/%m/%Y %H:%M'), cf.action, cf.amount, cf.currency, cf.note or '') for cf in cfs]
    return make_csv(headers, rows, 'depositos.csv')


@app.route('/export/irs')
@login_required
def export_irs():
    raw_year = (request.args.get('year') or '').strip()
    fx_req = (request.args.get('fx') or 'historical').strip().lower()
    eurusd = _get_eurusd_rate()
    if fx_req == 'current':
        fx_lookup = lambda _dt: eurusd
    else:
        fx_lookup, _ = _get_historical_eurusd_lookup(eurusd)

    events = IncomeEvent.query.order_by(IncomeEvent.date.asc()).all()
    if raw_year.isdigit() and len(raw_year) == 4:
        yr_filter = int(raw_year)
        events = [e for e in events if e.date and e.date.year == yr_filter]
        label = str(yr_filter)
    else:
        label = 'todos'
    headers = ['Data', 'Ano', 'Tipo', 'Ticker', 'Valor', 'Moeda', 'Retencao_Fonte', 'EURUSD_Historico', 'Valor_EUR_Est', 'Nota']
    rows = []
    for e in events:
        amt = float(e.amount or 0.0)
        ccy = (e.currency or 'EUR').upper()
        rate = fx_lookup(e.date) if e.date else eurusd
        eur_est = amt if ccy == 'EUR' else (amt / rate)
        rows.append((
            e.date.strftime('%Y-%m-%d %H:%M:%S') if e.date else '',
            e.date.year if e.date else '',
            e.event_type,
            e.symbol or '',
            round(amt, 4),
            ccy,
            round(float(e.withholding_tax or 0.0), 4),
            round(rate, 4) if ccy != 'EUR' else '',
            round(eur_est, 4),
            e.note or '',
        ))
    return make_csv(headers, rows, f'irs-rendimentos-{label}.csv')


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', '0') == '1'
    app.run(host='0.0.0.0', port=port, debug=debug)
