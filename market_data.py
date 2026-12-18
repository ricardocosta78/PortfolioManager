"""Camada resiliente de acesso a dados de mercado (Yahoo Finance).

Resolve os bloqueios habituais do Yahoo Finance em servidores cloud (Render, AWS, etc.):
- Configura SSL_CERT_FILE/REQUESTS_CA_BUNDLE via certifi antes de carregar curl_cffi/yfinance.
- Usa cache TTL em memória para evitar pedidos repetidos e rate-limits (HTTP 429).
- Usa os endpoints públicos v8/finance/chart e v1/finance/search (sem necessidade de cookie/crumb)
  como fonte primária de preços/histórico e como fallback quando quoteSummary falha.
- Distingue claramente símbolo inexistente (SymbolNotFoundError) de bloqueio/rate-limit
  temporário do Yahoo Finance (MarketDataUnavailableError).
"""

import logging
import math
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote as url_quote

try:
    import certifi

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
except Exception:
    pass

import pandas as pd
import requests as std_requests
import yfinance as yf

try:
    from curl_cffi import requests as cffi_requests
except Exception:
    cffi_requests = None

logger = logging.getLogger("PortfolioManager.market_data")

# Garantir diretório de cache gravável no Render / Linux
try:
    _cache_dir = os.path.join(tempfile.gettempdir(), "pm_yfinance_cache")
    os.makedirs(_cache_dir, exist_ok=True)
    if hasattr(yf, "set_tz_cache_location"):
        yf.set_tz_cache_location(_cache_dir)
except Exception:
    pass

try:
    if hasattr(yf, "config") and hasattr(yf.config, "network"):
        yf.config.network.retries = 2
except Exception:
    pass


class SymbolNotFoundError(ValueError):
    """Lançado quando o Yahoo Finance confirma que o símbolo não existe."""


class MarketDataUnavailableError(RuntimeError):
    """Lançado quando o Yahoo Finance bloqueia/limita (429/rede) o pedido."""


_CACHE = {}
_CACHE_LOCK = threading.Lock()
_YF_RESET_LOCK = threading.Lock()

_TTL_PRICE = 60          # 1 min
_TTL_HISTORY = 180       # 3 min
_TTL_INFO = 300          # 5 min
_TTL_STATEMENTS = 900    # 15 min
_TTL_SEARCH = 600        # 10 min

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

_IMPERSONATIONS = ("chrome", "safari", "edge")
_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")


def _cache_get(key, ttl):
    now = time.time()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry and (now - entry[1]) < ttl:
            return entry[0]
    return None


def _cache_set(key, value):
    now = time.time()
    with _CACHE_LOCK:
        if len(_CACHE) > 600:
            # Limpeza simples das entradas mais antigas
            oldest = sorted(_CACHE.items(), key=lambda kv: kv[1][1])[:150]
            for k, _ in oldest:
                _CACHE.pop(k, None)
        _CACHE[key] = (value, now)


def _clean_float(val):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except (TypeError, ValueError):
        return None


def _http_get_json(path, params=None, timeout=12):
    """Faz GET aos hosts Yahoo Finance rodando curl_cffi (impersonate) e requests.

    Devolve (status_code, json_dict_ou_None, last_error_str).
    """
    last_status = None
    last_err = None

    # 1. Tenta com curl_cffi (fingerprint TLS de browser)
    if cffi_requests is not None:
        for idx, host in enumerate(_HOSTS):
            url = f"https://{host}{path}"
            imp = _IMPERSONATIONS[idx % len(_IMPERSONATIONS)]
            try:
                resp = cffi_requests.get(
                    url,
                    params=params,
                    headers=_BROWSER_HEADERS,
                    impersonate=imp,
                    timeout=timeout,
                )
                last_status = resp.status_code
                if resp.status_code == 200:
                    return 200, resp.json(), None
                if resp.status_code == 404:
                    try:
                        return 404, resp.json(), "HTTP 404"
                    except Exception:
                        return 404, None, "HTTP 404"
                last_err = f"HTTP {resp.status_code}"
                if resp.status_code == 429:
                    time.sleep(0.4)
            except Exception as exc:
                last_err = str(exc)

    # 2. Fallback para requests padrão (caso curl_cffi tenha erro SSL/libcurl no container)
    for host in _HOSTS:
        url = f"https://{host}{path}"
        try:
            resp = std_requests.get(
                url,
                params=params,
                headers=_BROWSER_HEADERS,
                timeout=timeout,
            )
            last_status = resp.status_code
            if resp.status_code == 200:
                return 200, resp.json(), None
            if resp.status_code == 404:
                try:
                    return 404, resp.json(), "HTTP 404"
                except Exception:
                    return 404, None, "HTTP 404"
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)

    return last_status, None, last_err


def _reset_yf_session(impersonate="safari"):
    """Limpa cookie/crumb em cache do singleton YfData do yfinance e cria nova sessão."""
    if cffi_requests is None:
        return
    try:
        from yfinance.data import YfData

        with _YF_RESET_LOCK:
            yd = YfData()
            new_sess = cffi_requests.Session(impersonate=impersonate)
            yd._set_session(new_sess)
            yd._cookie = None
            yd._crumb = None
            yd._cookie_strategy = "basic"
    except Exception as exc:
        logger.debug("Não foi possível reiniciar sessão YfData: %s", exc)


def _info_has_core_data(info):
    if not isinstance(info, dict) or not info:
        return False
    return any(
        info.get(k) is not None
        for k in ("regularMarketPrice", "currentPrice", "shortName", "longName", "marketCap")
    )


def search_yahoo_symbols(query, limit=8):
    """Pesquisa símbolos/empresas via Yahoo Finance v1/finance/search (não requer crumb)."""
    q = (query or "").strip()
    if not q:
        return []

    cache_key = ("search", q.upper(), limit)
    cached = _cache_get(cache_key, _TTL_SEARCH)
    if cached is not None:
        return cached

    status, data, err = _http_get_json(
        "/v1/finance/search",
        params={
            "q": q,
            "quotesCount": limit,
            "newsCount": 0,
            "enableFuzzyQuery": "true",
            "quotesQueryId": "tss_match_phrase_query",
        },
        timeout=8,
    )
    if status != 200 or not isinstance(data, dict):
        logger.warning("Yahoo search falhou para '%s': status=%s err=%s", q, status, err)
        return []

    results = []
    seen = set()
    for item in data.get("quotes") or []:
        sym = (item.get("symbol") or "").strip().upper()
        if not sym or sym in seen:
            continue
        qtype = (item.get("quoteType") or "").upper()
        if qtype and qtype not in ("EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY", "MUTUALFUND", "FUTURE"):
            continue
        seen.add(sym)
        results.append({
            "symbol": sym,
            "name": item.get("longname") or item.get("shortname") or sym,
            "exchange": item.get("exchDisp") or item.get("exchange") or "",
            "type": qtype or "EQUITY",
            "sector": item.get("sectorDisp") or item.get("sector") or None,
            "industry": item.get("industryDisp") or item.get("industry") or None,
        })

    _cache_set(cache_key, results)
    return results


def fetch_yahoo_chart(symbol, period="1y", interval="1d"):
    """Obtém histórico OHLCV e metadados diretamente de v8/finance/chart (sem crumb)."""
    sym = (symbol or "").strip().upper()
    cache_key = ("chart", sym, period, interval)
    ttl = _TTL_PRICE if period in ("5d", "1d") else _TTL_HISTORY
    cached = _cache_get(cache_key, ttl)
    if cached is not None:
        return cached

    encoded = url_quote(sym, safe="")
    status, data, err = _http_get_json(
        f"/v8/finance/chart/{encoded}",
        params={
            "range": period,
            "interval": interval,
            "includePrePost": "false",
            "events": "div,splits",
        },
        timeout=12,
    )

    if status == 404:
        raise SymbolNotFoundError(f"Símbolo '{sym}' não encontrado no Yahoo Finance.")

    if status != 200 or not isinstance(data, dict):
        logger.warning("Yahoo chart falhou para '%s': status=%s err=%s", sym, status, err)
        raise MarketDataUnavailableError(
            "O Yahoo Finance limitou temporariamente os pedidos a partir do servidor. "
            "Tenta novamente dentro de alguns segundos."
        )

    chart = data.get("chart") or {}
    chart_err = chart.get("error")
    if chart_err:
        code = str(chart_err.get("code") or "")
        desc = str(chart_err.get("description") or "")
        if "not found" in code.lower() or "not found" in desc.lower() or "no data found" in desc.lower():
            raise SymbolNotFoundError(f"Símbolo '{sym}' não encontrado no Yahoo Finance.")
        raise MarketDataUnavailableError(f"Erro do Yahoo Finance: {desc or code}")

    res_list = chart.get("result") or []
    if not res_list:
        raise SymbolNotFoundError(f"Símbolo '{sym}' não encontrado ou sem dados no Yahoo Finance.")

    result = res_list[0] or {}
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    quotes = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}

    if not timestamps:
        if meta.get("regularMarketPrice") is None and meta.get("chartPreviousClose") is None:
            raise SymbolNotFoundError(f"Símbolo '{sym}' não encontrado ou sem dados no Yahoo Finance.")
        df = pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
    else:
        opens = quotes.get("open") or [None] * len(timestamps)
        highs = quotes.get("high") or [None] * len(timestamps)
        lows = quotes.get("low") or [None] * len(timestamps)
        closes = quotes.get("close") or [None] * len(timestamps)
        vols = quotes.get("volume") or [0] * len(timestamps)

        idx = pd.to_datetime(
            [datetime.fromtimestamp(ts, tz=timezone.utc) for ts in timestamps]
        )
        df = pd.DataFrame(
            {
                "Open": opens,
                "High": highs,
                "Low": lows,
                "Close": closes,
                "Volume": vols,
            },
            index=idx,
        )
        df = df.dropna(subset=["Close"])

    payload = (df, meta)
    _cache_set(cache_key, payload)
    return payload


def fetch_history_df(symbol, period="1y", interval="1d"):
    """Obtém (DataFrame OHLCV, meta dict) com v8/chart primeiro e fallback yfinance."""
    sym = (symbol or "").strip().upper()
    try:
        return fetch_yahoo_chart(sym, period=period, interval=interval)
    except SymbolNotFoundError:
        raise
    except MarketDataUnavailableError:
        # Tenta fallback via yfinance antes de desistir
        try:
            tk = yf.Ticker(sym)
            hist = tk.history(period=period, interval=interval)
            if hist is not None and not hist.empty:
                return hist, {}
        except Exception as exc:
            logger.warning("Fallback yfinance.history falhou para '%s': %s", sym, exc)
        raise


def fetch_latest_price(symbol):
    """Obtém a cotação mais recente com cache de 60s (via v8/chart sem crumb)."""
    sym = (symbol or "").strip().upper()
    if not sym:
        return None

    cached = _cache_get(("price", sym), _TTL_PRICE)
    if cached is not None:
        return cached

    try:
        df, meta = fetch_history_df(sym, period="5d", interval="1d")
        price = _clean_float(meta.get("regularMarketPrice"))
        if price is None and df is not None and not df.empty and "Close" in df.columns:
            closes = df["Close"].dropna()
            if not closes.empty:
                price = _clean_float(closes.iloc[-1])
        if price is None:
            price = _clean_float(meta.get("previousClose") or meta.get("chartPreviousClose"))
        if price is not None:
            _cache_set(("price", sym), price)
            return price
    except (SymbolNotFoundError, MarketDataUnavailableError):
        return None
    except Exception as exc:
        logger.warning("Erro ao obter preço de '%s': %s", sym, exc)
        return None
    return None


def fetch_ticker_info(symbol):
    """Obtém dicionário de informação do ativo.

    Devolve (info_dict, is_partial):
    - Tenta yfinance.Ticker.info (com 1 retry após reset de sessão/crumb se falhar).
    - Se o Yahoo bloquear quoteSummary no servidor cloud (Render), faz fallback
      para v8/finance/chart + v1/finance/search e devolve is_partial=True,
      evitando dizer falsamente que um ticker válido (ex.: NVDA) não existe.
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        raise SymbolNotFoundError("Símbolo inválido ou em falta.")

    cached = _cache_get(("info", sym), _TTL_INFO)
    if cached is not None:
        return cached

    yf_info = {}
    yf_rate_limited = False

    # Tentativa 1: yfinance padrão
    try:
        tk = yf.Ticker(sym)
        raw = tk.info
        if isinstance(raw, dict):
            yf_info = raw
    except Exception as exc:
        msg = str(exc).lower()
        if "429" in msg or "rate limit" in msg or "too many requests" in msg:
            yf_rate_limited = True
        logger.warning("yfinance.info tentativa 1 falhou para '%s': %s", sym, exc)

    # Tentativa 2: se veio vazio, reinicia sessão/crumb do yfinance e tenta outra vez
    if not _info_has_core_data(yf_info):
        _reset_yf_session(impersonate="safari")
        try:
            tk = yf.Ticker(sym)
            raw = tk.info
            if isinstance(raw, dict):
                yf_info = raw
        except Exception as exc:
            msg = str(exc).lower()
            if "429" in msg or "rate limit" in msg or "too many requests" in msg:
                yf_rate_limited = True
            logger.warning("yfinance.info tentativa 2 falhou para '%s': %s", sym, exc)

    if _info_has_core_data(yf_info):
        result = (yf_info, False)
        _cache_set(("info", sym), result)
        return result

    # Fallback: v8/finance/chart (não usa crumb!) + v1/finance/search
    try:
        df, meta = fetch_yahoo_chart(sym, period="5d", interval="1d")
    except SymbolNotFoundError:
        raise
    except MarketDataUnavailableError:
        if yf_rate_limited:
            raise MarketDataUnavailableError(
                "O Yahoo Finance limitou temporariamente os pedidos a partir do servidor (HTTP 429). "
                "Aguarda alguns segundos e tenta novamente."
            )
        raise

    last_close = None
    if df is not None and not df.empty and "Close" in df.columns:
        closes = df["Close"].dropna()
        if not closes.empty:
            last_close = _clean_float(closes.iloc[-1])

    price = _clean_float(meta.get("regularMarketPrice")) or last_close or _clean_float(meta.get("chartPreviousClose"))
    if price is None and not meta.get("shortName") and not meta.get("longName"):
        raise SymbolNotFoundError(f"Símbolo '{sym}' não encontrado ou sem dados no Yahoo Finance.")

    # Enriquecer nome/setor/indústria via search se disponível
    search_match = {}
    try:
        matches = search_yahoo_symbols(sym, limit=5)
        for m in matches:
            if m["symbol"] == sym:
                search_match = m
                break
    except Exception:
        pass

    fallback_info = {
        "symbol": sym,
        "shortName": meta.get("shortName") or search_match.get("name") or sym,
        "longName": meta.get("longName") or search_match.get("name") or meta.get("shortName") or sym,
        "currency": meta.get("currency") or "USD",
        "currentPrice": price,
        "regularMarketPrice": price,
        "previousClose": _clean_float(meta.get("previousClose") or meta.get("chartPreviousClose")),
        "fiftyTwoWeekHigh": _clean_float(meta.get("fiftyTwoWeekHigh")),
        "fiftyTwoWeekLow": _clean_float(meta.get("fiftyTwoWeekLow")),
        "regularMarketVolume": _clean_float(meta.get("regularMarketVolume")),
        "sector": search_match.get("sector"),
        "industry": search_match.get("industry"),
        "exchange": meta.get("exchangeName") or search_match.get("exchange"),
    }
    # Cache mais curto (60s) para resultados parciais para recuperar rápido quando o Yahoo desbloquear
    logger.warning("A usar dados parciais (v8/chart) para '%s' porque quoteSummary não respondeu.", sym)
    return fallback_info, True


def fetch_financial_statements(symbol):
    """Obtém demonstrações financeiras individualmente sem deixar uma falha derrubar as outras."""
    sym = (symbol or "").strip().upper()
    cached = _cache_get(("stmts", sym), _TTL_STATEMENTS)
    if cached is not None:
        return cached

    tk = yf.Ticker(sym)
    stmts = {}
    for attr in ("financials", "balance_sheet", "cashflow", "quarterly_cashflow", "growth_estimates"):
        try:
            df = getattr(tk, attr)
            stmts[attr] = df if (df is not None and not df.empty) else pd.DataFrame()
        except Exception as exc:
            logger.debug("Falha ao obter %s para '%s': %s", attr, sym, exc)
            stmts[attr] = pd.DataFrame()

    # Só guarda em cache se pelo menos uma demonstração veio preenchida
    if any(not df.empty for df in stmts.values()):
        _cache_set(("stmts", sym), stmts)
    return stmts
