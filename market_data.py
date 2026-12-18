"""Camada resiliente de acesso a dados de mercado (Yahoo Finance + Finviz + SEC EDGAR).

Resolve os bloqueios habituais do Yahoo Finance em servidores cloud (Render, AWS, etc.):
- Configura SSL_CERT_FILE/REQUESTS_CA_BUNDLE via certifi antes de carregar curl_cffi/yfinance.
- Usa cache TTL em memória para evitar pedidos repetidos e rate-limits (HTTP 429).
- Usa os endpoints públicos v8/finance/chart e v1/finance/search (sem necessidade de cookie/crumb)
  para cotações, gráficos históricos e pesquisa de símbolos.
- Quando o Yahoo bloqueia getcrumb/quoteSummary (HTTP 429/401) num servidor cloud, ativa um
  circuit-breaker temporário (10 min) e combina automaticamente Finviz + SEC EDGAR XBRL oficial
  para preencher rácios, margens, saúde financeira e cálculo DCF completos.
- Distingue claramente símbolo inexistente (SymbolNotFoundError) de bloqueio/rate-limit
  temporário (MarketDataUnavailableError).
"""

import logging
import math
import os
import re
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

from bs4 import BeautifulSoup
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
    """Lançado quando os fornecedores bloqueiam/limitam temporariamente o pedido."""


_CACHE = {}
_CACHE_LOCK = threading.Lock()
_YF_RESET_LOCK = threading.Lock()
_YF_FUND_COOLDOWN_UNTIL = 0.0
_YF_FUND_COOLDOWN_SECS = 600  # 10 min

_TTL_PRICE = 60          # 1 min
_TTL_HISTORY = 180       # 3 min
_TTL_INFO = 300          # 5 min
_TTL_STATEMENTS = 900    # 15 min
_TTL_SEC = 1800          # 30 min
_TTL_SEARCH = 600        # 10 min
_TTL_CIK = 86400         # 24 h

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

_SEC_HEADERS = {
    "User-Agent": "PortfolioManager/1.0 (contact@portfoliomanager.app)",
    "Accept-Encoding": "gzip, deflate",
    "Accept": "application/json",
}

_IMPERSONATIONS = ("chrome", "safari", "edge")
_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
_ANNUAL_FORMS = ("10-K", "10-K/A", "20-F", "20-F/A", "40-F")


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


def _yf_in_cooldown():
    return time.time() < _YF_FUND_COOLDOWN_UNTIL


def _trigger_yf_cooldown():
    global _YF_FUND_COOLDOWN_UNTIL
    _YF_FUND_COOLDOWN_UNTIL = time.time() + _YF_FUND_COOLDOWN_SECS


def _info_has_core_data(info):
    if not isinstance(info, dict) or not info:
        return False
    return any(
        info.get(k) is not None
        for k in ("regularMarketPrice", "currentPrice", "shortName", "longName", "marketCap")
    )


def _is_us_finviz_candidate(sym):
    if not sym or sym.startswith("^") or "=" in sym:
        return False
    # Finviz não suporta sufixos de bolsas não-EUA (.LS, .DE, .PA, .L, etc.)
    if "." in sym:
        suffix = sym.split(".")[-1]
        if suffix not in ("A", "B", "C"):
            return False
    return True


def _parse_finviz_num(val):
    if not val:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "N/A"):
        return None
    mult = 1.0
    if s[-1] in ("K", "M", "B", "T"):
        mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[s[-1]]
        s = s[:-1]
    try:
        num = float(s) * mult
        return None if (math.isnan(num) or math.isinf(num)) else num
    except ValueError:
        return None


def _parse_finviz_pct(val):
    if not val:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "N/A") or not s.endswith("%"):
        return None
    try:
        num = float(s[:-1]) / 100.0
        return None if (math.isnan(num) or math.isinf(num)) else num
    except ValueError:
        return None


def _parse_finviz_div_yield(val):
    if not val:
        return None
    m = re.search(r"\(([-+]?\d+(?:\.\d+)?)%\)", str(val))
    if not m:
        return None
    try:
        return float(m.group(1)) / 100.0
    except ValueError:
        return None


def fetch_finviz_fundamentals(symbol):
    """Obtém snapshot de rácios, margens e métricas de analistas do Finviz."""
    sym = (symbol or "").strip().upper()
    if not _is_us_finviz_candidate(sym):
        return {}

    cached = _cache_get(("finviz", sym), _TTL_STATEMENTS)
    if cached is not None:
        return cached

    url = f"https://finviz.com/quote.ashx?t={url_quote(sym.replace('.', '-'), safe='')}"
    html = None

    if cffi_requests is not None:
        try:
            resp = cffi_requests.get(
                url,
                headers={"User-Agent": _BROWSER_HEADERS["User-Agent"], "Accept-Language": "en-US,en;q=0.9"},
                impersonate="chrome",
                timeout=10,
            )
            if resp.status_code == 200 and "snapshot-table2" in resp.text:
                html = resp.text
        except Exception as exc:
            logger.debug("Finviz curl_cffi falhou para '%s': %s", sym, exc)

    if html is None:
        try:
            resp = std_requests.get(
                url,
                headers={"User-Agent": _BROWSER_HEADERS["User-Agent"], "Accept-Language": "en-US,en;q=0.9"},
                timeout=10,
            )
            if resp.status_code == 200 and "snapshot-table2" in resp.text:
                html = resp.text
        except Exception as exc:
            logger.debug("Finviz requests falhou para '%s': %s", sym, exc)

    if not html:
        _cache_set(("finviz", sym), {})
        return {}

    soup = BeautifulSoup(html, "html.parser")
    pairs = {}
    for tbl in soup.find_all("table", class_="snapshot-table2"):
        for tr in tbl.find_all("tr"):
            tds = tr.find_all("td")
            for i in range(0, len(tds) - 1, 2):
                k = tds[i].get_text(" ", strip=True)
                v = tds[i + 1].get_text(" ", strip=True)
                if k:
                    pairs[k] = v

    if not pairs:
        _cache_set(("finviz", sym), {})
        return {}

    sector = industry = country = None
    for a in soup.select(".quote-links a, a.tab-link"):
        href = a.get("href") or ""
        txt = a.get_text(" ", strip=True)
        if not txt:
            continue
        if "f=sec_" in href and not sector:
            sector = txt
        elif "f=ind_" in href and not industry:
            industry = txt
        elif "f=geo_" in href and not country:
            country = txt

    price = _parse_finviz_num(pairs.get("Price"))
    mcap = _parse_finviz_num(pairs.get("Market Cap"))
    fwd_pe = _parse_finviz_num(pairs.get("Forward P/E"))
    fwd_eps = (price / fwd_pe) if (price and fwd_pe and fwd_pe > 0) else None
    p_fcf = _parse_finviz_num(pairs.get("P/FCF"))
    fcf = (mcap / p_fcf) if (mcap and p_fcf and p_fcf > 0) else None
    shs_out = _parse_finviz_num(pairs.get("Shs Outstand"))
    cash_sh = _parse_finviz_num(pairs.get("Cash/sh"))
    total_cash = (cash_sh * shs_out) if (cash_sh is not None and shs_out) else None
    debt_eq = _parse_finviz_num(pairs.get("Debt/Eq"))
    recom = _parse_finviz_num(pairs.get("Recom"))

    rec_key = None
    if recom is not None:
        if recom <= 1.5:
            rec_key = "strong_buy"
        elif recom <= 2.5:
            rec_key = "buy"
        elif recom <= 3.5:
            rec_key = "hold"
        elif recom <= 4.5:
            rec_key = "sell"
        else:
            rec_key = "strong_sell"

    div_yield = _parse_finviz_div_yield(pairs.get("Dividend TTM"))
    if div_yield is None:
        div_yield = _parse_finviz_div_yield(pairs.get("Dividend Est."))

    out = {
        "marketCap": mcap,
        "enterpriseValue": _parse_finviz_num(pairs.get("Enterprise Value")),
        "totalRevenue": _parse_finviz_num(pairs.get("Sales")),
        "netIncomeToCommon": _parse_finviz_num(pairs.get("Income")),
        "trailingPE": _parse_finviz_num(pairs.get("P/E")),
        "forwardPE": fwd_pe,
        "pegRatio": _parse_finviz_num(pairs.get("PEG")),
        "trailingEps": _parse_finviz_num(pairs.get("EPS (ttm)")),
        "forwardEps": fwd_eps,
        "enterpriseToEbitda": _parse_finviz_num(pairs.get("EV/EBITDA")),
        "beta": _parse_finviz_num(pairs.get("Beta")),
        "currentRatio": _parse_finviz_num(pairs.get("Current Ratio")),
        "quickRatio": _parse_finviz_num(pairs.get("Quick Ratio")),
        "debtToEquity": (debt_eq * 100.0) if debt_eq is not None else None,
        "returnOnEquity": _parse_finviz_pct(pairs.get("ROE")),
        "returnOnAssets": _parse_finviz_pct(pairs.get("ROA")),
        "_finviz_roic": _parse_finviz_pct(pairs.get("ROIC")),
        "grossMargins": _parse_finviz_pct(pairs.get("Gross Margin")),
        "operatingMargins": _parse_finviz_pct(pairs.get("Oper. Margin")),
        "profitMargins": _parse_finviz_pct(pairs.get("Profit Margin")),
        "revenueGrowth": _parse_finviz_pct(pairs.get("Sales Y/Y TTM")) or _parse_finviz_pct(pairs.get("Sales Q/Q")),
        "earningsGrowth": _parse_finviz_pct(pairs.get("EPS Y/Y TTM")) or _parse_finviz_pct(pairs.get("EPS Q/Q")),
        "targetMedianPrice": _parse_finviz_num(pairs.get("Target Price")),
        "recommendationMean": recom,
        "recommendationKey": rec_key,
        "trailingAnnualDividendYield": div_yield,
        "bookValue": _parse_finviz_num(pairs.get("Book/sh")),
        "sharesOutstanding": shs_out,
        "totalCash": total_cash,
        "freeCashflow": fcf,
        "priceToBook": _parse_finviz_num(pairs.get("P/B")),
        "priceToSalesTrailing12Months": _parse_finviz_num(pairs.get("P/S")),
        "_finviz_growth_5y": _parse_finviz_pct(pairs.get("EPS next 5Y")),
    }
    if sector:
        out["sector"] = sector
    if industry:
        out["industry"] = industry
    if country:
        out["country"] = country

    cleaned = {k: v for k, v in out.items() if v is not None}
    _cache_set(("finviz", sym), cleaned)
    return cleaned


def _get_sec_cik_map():
    cached = _cache_get(("sec_cik_map",), _TTL_CIK)
    if cached is not None:
        return cached
    try:
        resp = std_requests.get(
            "https://www.sec.gov/files/company_tickers.json",
            headers=_SEC_HEADERS,
            timeout=12,
        )
        if resp.status_code == 200:
            raw = resp.json()
            mapping = {}
            if isinstance(raw, dict):
                for item in raw.values():
                    tk = (item.get("ticker") or "").strip().upper()
                    cik = item.get("cik_str")
                    if tk and cik is not None:
                        mapping[tk] = str(cik).zfill(10)
            if mapping:
                _cache_set(("sec_cik_map",), mapping)
                return mapping
    except Exception as exc:
        logger.debug("Falha ao obter company_tickers.json da SEC: %s", exc)
    return {}


def _duration_days(entry):
    start = entry.get("start")
    end = entry.get("end")
    if not start or not end:
        return None
    try:
        d1 = datetime.strptime(start[:10], "%Y-%m-%d")
        d2 = datetime.strptime(end[:10], "%Y-%m-%d")
        return (d2 - d1).days
    except ValueError:
        return None


def _collect_tag_annual(facts, tag, is_instant=False, unit="USD"):
    """Extrai {end_date: val} anuais de uma tag XBRL across us-gaap/ifrs-full/dei."""
    for tax in ("us-gaap", "ifrs-full", "dei"):
        tax_obj = facts.get(tax) or {}
        if tag not in tax_obj:
            continue
        units_map = tax_obj[tag].get("units") or {}
        items = units_map.get(unit)
        if not items and unit == "USD" and units_map:
            # Fallback para outras moedas em 20-F (ex.: EUR, TWD, DKK)
            first_unit = next(iter(units_map.keys()))
            items = units_map.get(first_unit)
        if not items:
            continue

        by_year = {}
        for x in items:
            form = x.get("form") or ""
            if form not in _ANNUAL_FORMS:
                continue
            val = _clean_float(x.get("val"))
            end = (x.get("end") or "")[:10]
            if val is None or not end:
                continue
            days = _duration_days(x)
            if is_instant:
                if days is not None:
                    continue
            else:
                if days is None or days < 300 or days > 385:
                    continue
            yr = end[:4]
            filed = x.get("filed") or ""
            prev = by_year.get(yr)
            if prev is None or (end, filed) > (prev[0], prev[1]):
                by_year[yr] = (end, filed, val)

        if by_year:
            return {v[0]: v[2] for v in by_year.values()}
    return {}


def _extract_sec_series(facts, tag_list, is_instant=False, unit="USD", max_periods=4):
    """Combina tags candidatas escolhendo a mais recente e preenchendo anos anteriores em falta."""
    candidates = []
    for tag in tag_list:
        series = _collect_tag_annual(facts, tag, is_instant=is_instant, unit=unit)
        if series:
            newest = max(series.keys())
            candidates.append((newest, series))
    if not candidates:
        return {}

    # Ordena pela data mais recente primeiro para preferir a tag atualmente usada pela empresa
    candidates.sort(key=lambda item: item[0], reverse=True)
    merged = {}
    seen_years = set()
    for _, series in candidates:
        for end_date in sorted(series.keys(), reverse=True):
            yr = end_date[:4]
            if yr not in seen_years:
                merged[end_date] = series[end_date]
                seen_years.add(yr)

    ordered = sorted(merged.items(), key=lambda kv: kv[0], reverse=True)[:max_periods]
    return dict(ordered)


def _extract_sec_quarterly_cf(facts, tag_list):
    """Extrai séries trimestrais (~80-105d) + Q4 derivado de YTD/FY para Cash Flow TTM."""
    for tax in ("us-gaap", "ifrs-full"):
        tax_obj = facts.get(tax) or {}
        for tag in tag_list:
            if tag not in tax_obj:
                continue
            units_map = tax_obj[tag].get("units") or {}
            items = units_map.get("USD") or (next(iter(units_map.values()), None) if units_map else None)
            if not items:
                continue

            # 1. Períodos trimestrais diretos (~75-105 dias)
            q_by_end = {}
            ytd_by_fy = {}
            fy_by_fy = {}

            for x in items:
                val = _clean_float(x.get("val"))
                end = (x.get("end") or "")[:10]
                start = (x.get("start") or "")[:10]
                filed = x.get("filed") or ""
                form = x.get("form") or ""
                fy = x.get("fy")
                fp = (x.get("fp") or "").upper()
                if val is None or not end or not start:
                    continue
                days = _duration_days(x)
                if days is None:
                    continue

                if 75 <= days <= 105:
                    prev = q_by_end.get(end)
                    if prev is None or filed > prev[0]:
                        q_by_end[end] = (filed, val, fy, fp)
                elif form in _ANNUAL_FORMS and 300 <= days <= 385 and fy is not None:
                    prev = fy_by_fy.get(fy)
                    if prev is None or filed > prev[0]:
                        fy_by_fy[fy] = (filed, end, val)
                elif form.startswith("10-Q") and fp == "Q3" and 240 <= days <= 290 and fy is not None:
                    prev = ytd_by_fy.get(fy)
                    if prev is None or filed > prev[0]:
                        ytd_by_fy[fy] = (filed, end, val)

            # Derivar Q4 = FY - 9M YTD quando disponível
            for fy, (_, fy_end, fy_val) in fy_by_fy.items():
                if fy_end not in q_by_end and fy in ytd_by_fy:
                    q4_val = fy_val - ytd_by_fy[fy][2]
                    q_by_end[fy_end] = ("9999-99-99", q4_val, fy, "Q4")

            if q_by_end:
                ordered = sorted(q_by_end.items(), key=lambda kv: kv[0], reverse=True)[:8]
                return {k: v[1] for k, v in ordered}
    return {}


def _build_df_from_rows(row_series_map):
    all_dates = sorted(
        {d for s in row_series_map.values() for d in s.keys()},
        reverse=True,
    )[:4]
    if not all_dates:
        return pd.DataFrame()
    data = {}
    for row_name, series in row_series_map.items():
        if not series:
            continue
        vals = [series.get(d) for d in all_dates]
        if any(v is not None for v in vals):
            data[row_name] = vals
    if not data:
        return pd.DataFrame()
    return pd.DataFrame.from_dict(data, orient="index", columns=all_dates)


def fetch_sec_edgar_bundle(symbol):
    """Obtém demonstrações financeiras oficiais e métricas derivadas via SEC EDGAR XBRL."""
    sym = (symbol or "").strip().upper()
    if not _is_us_finviz_candidate(sym):
        return {"info": {}, "statements": {}}

    cached = _cache_get(("sec_bundle", sym), _TTL_SEC)
    if cached is not None:
        return cached

    cik_map = _get_sec_cik_map()
    cik = cik_map.get(sym) or cik_map.get(sym.replace(".", "-"))
    if not cik:
        empty = {"info": {}, "statements": {}}
        _cache_set(("sec_bundle", sym), empty)
        return empty

    try:
        resp = std_requests.get(
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
            headers=_SEC_HEADERS,
            timeout=15,
        )
        if resp.status_code != 200:
            return {"info": {}, "statements": {}}
        facts = (resp.json() or {}).get("facts") or {}
    except Exception as exc:
        logger.debug("SEC companyfacts falhou para '%s' (CIK %s): %s", sym, cik, exc)
        return {"info": {}, "statements": {}}

    if not facts:
        return {"info": {}, "statements": {}}

    # Income Statement
    rev = _extract_sec_series(facts, [
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
        "Revenue",
        "RevenueFromContractsWithCustomers",
    ])
    cogs = _extract_sec_series(facts, [
        "CostOfRevenue",
        "CostOfGoodsAndServicesSold",
        "CostOfGoodsSold",
        "CostOfSales",
    ])
    op_inc = _extract_sec_series(facts, [
        "OperatingIncomeLoss",
        "ProfitLossFromOperatingActivities",
    ])
    pretax = _extract_sec_series(facts, [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "ProfitLossBeforeTax",
    ])
    tax = _extract_sec_series(facts, [
        "IncomeTaxExpenseBenefit",
        "IncomeTaxExpenseContinuingOperations",
    ])
    net_inc = _extract_sec_series(facts, [
        "NetIncomeLoss",
        "ProfitLossAttributableToOwnersOfParent",
        "ProfitLoss",
    ])
    interest_exp = _extract_sec_series(facts, [
        "InterestExpense",
        "InterestExpenseNonoperating",
        "FinanceCosts",
    ])
    sga = _extract_sec_series(facts, [
        "SellingGeneralAndAdministrationExpense",
        "SellingGeneralAndAdministrativeExpense",
        "AdministrativeExpense",
    ])
    sec_gain = _extract_sec_series(facts, ["GainLossOnInvestments", "MarketableSecuritiesGainLoss"])

    ebit_series = op_inc or {}
    if not ebit_series and pretax:
        ebit_series = {
            d: pretax[d] + abs(interest_exp.get(d, 0.0))
            for d in pretax
        }

    # Balance Sheet
    assets = _extract_sec_series(facts, ["Assets"], is_instant=True)
    curr_assets = _extract_sec_series(facts, ["AssetsCurrent", "CurrentAssets"], is_instant=True)
    curr_liab = _extract_sec_series(facts, ["LiabilitiesCurrent", "CurrentLiabilities"], is_instant=True)
    liab = _extract_sec_series(facts, ["Liabilities"], is_instant=True)
    equity = _extract_sec_series(facts, [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        "EquityAttributableToOwnersOfParent",
        "Equity",
    ], is_instant=True)
    if not liab and assets and equity:
        liab = {d: assets[d] - equity[d] for d in assets if d in equity}

    lt_debt = _extract_sec_series(facts, ["LongTermDebtNoncurrent", "LongTermDebt", "NoncurrentFinancialLiabilities"], is_instant=True)
    st_debt = _extract_sec_series(facts, ["LongTermDebtCurrent", "ShortTermBorrowings", "DebtCurrent", "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings"], is_instant=True)
    total_debt = _extract_sec_series(facts, ["LongTermDebt", "DebtAndCapitalLeaseObligations"], is_instant=True)
    if not total_debt and (lt_debt or st_debt):
        dates = set(lt_debt.keys()) | set(st_debt.keys())
        total_debt = {d: lt_debt.get(d, 0.0) + st_debt.get(d, 0.0) for d in dates}

    receivables = _extract_sec_series(facts, [
        "AccountsReceivableNetCurrent",
        "ReceivablesNetCurrent",
        "TradeAndOtherCurrentReceivables",
    ], is_instant=True)
    ppe_gross = _extract_sec_series(facts, ["PropertyPlantAndEquipmentGross"], is_instant=True)
    ppe_net = _extract_sec_series(facts, ["PropertyPlantAndEquipmentNet", "PropertyPlantAndEquipment"], is_instant=True)
    inventory = _extract_sec_series(facts, ["InventoryNet", "Inventories"], is_instant=True)
    cash_eq = _extract_sec_series(facts, [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        "CashAndCashEquivalents",
    ], is_instant=True)
    mkt_sec = _extract_sec_series(facts, [
        "MarketableSecuritiesCurrent",
        "ShortTermInvestments",
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    ], is_instant=True)

    # Cash Flow
    ocf = _extract_sec_series(facts, [
        "NetCashProvidedByUsedInOperatingActivities",
        "CashFlowsFromUsedInOperatingActivities",
    ])
    icf = _extract_sec_series(facts, [
        "NetCashProvidedByUsedInInvestingActivities",
        "CashFlowsFromUsedInInvestingActivities",
    ])
    capex_raw = _extract_sec_series(facts, [
        "PaymentsToAcquireProductiveAssets",
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
    ])
    capex_neg = {d: -abs(v) for d, v in capex_raw.items()}
    fcf_annual = {
        d: ocf[d] - abs(capex_raw.get(d, 0.0))
        for d in ocf
    }
    da = _extract_sec_series(facts, [
        "DepreciationDepletionAndAmortization",
        "DepreciationAndAmortization",
        "Depreciation",
        "DepreciationAndAmortisationExpense",
    ])

    # Quarterly Cash Flow
    q_ocf = _extract_sec_quarterly_cf(facts, [
        "NetCashProvidedByUsedInOperatingActivities",
        "CashFlowsFromUsedInOperatingActivities",
    ])
    q_capex_raw = _extract_sec_quarterly_cf(facts, [
        "PaymentsToAcquireProductiveAssets",
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
    ])
    q_capex_neg = {d: -abs(v) for d, v in q_capex_raw.items()}
    q_fcf = {d: q_ocf[d] - abs(q_capex_raw.get(d, 0.0)) for d in q_ocf}

    # Shares
    shares_map = _extract_sec_series(facts, [
        "EntityCommonStockSharesOutstanding",
        "CommonStockSharesOutstanding",
        "WeightedAverageNumberOfDilutedSharesOutstanding",
    ], is_instant=True, unit="shares")
    if not shares_map:
        shares_map = _extract_sec_series(facts, [
            "WeightedAverageNumberOfDilutedSharesOutstanding",
            "WeightedAverageNumberOfSharesOutstandingBasic",
        ], is_instant=False, unit="shares")

    fs_df = _build_df_from_rows({
        "Total Revenue": rev,
        "Cost Of Revenue": cogs,
        "Operating Income": op_inc,
        "EBIT": ebit_series,
        "Pretax Income": pretax,
        "Tax Provision": tax,
        "Net Income": net_inc,
        "Interest Expense": interest_exp,
        "Selling General And Administration": sga,
        "Gain Loss On Investment Securities": sec_gain,
    })

    fb_df = _build_df_from_rows({
        "Total Assets": assets,
        "Current Assets": curr_assets,
        "Current Liabilities": curr_liab,
        "Total Liabilities Net Minority Interest": liab,
        "Stockholders Equity": equity,
        "Long Term Debt": lt_debt or total_debt,
        "Total Debt": total_debt or lt_debt,
        "Accounts Receivable": receivables,
        "Gross PPE": ppe_gross,
        "Net PPE": ppe_net,
        "Inventory": inventory,
        "Cash And Cash Equivalents": cash_eq,
    })

    fc_df = _build_df_from_rows({
        "Operating Cash Flow": ocf,
        "Investing Cash Flow": icf,
        "Capital Expenditure": capex_neg,
        "Free Cash Flow": fcf_annual,
        "Depreciation And Amortization": da,
    })

    q_fc_df = _build_df_from_rows({
        "Operating Cash Flow": q_ocf,
        "Capital Expenditure": q_capex_neg,
        "Free Cash Flow": q_fcf,
    })

    def _latest(series):
        if not series:
            return None
        return series[max(series.keys())]

    def _latest_two(series):
        keys = sorted(series.keys(), reverse=True)
        if len(keys) < 2:
            return None, None
        return series[keys[0]], series[keys[1]]

    latest_rev = _latest(rev)
    latest_cogs = _latest(cogs)
    latest_op = _latest(op_inc)
    latest_ni = _latest(net_inc)
    latest_pretax = _latest(pretax)
    latest_tax = _latest(tax)
    latest_int = _latest(interest_exp)
    latest_assets = _latest(assets)
    latest_ca = _latest(curr_assets)
    latest_cl = _latest(curr_liab)
    latest_inv = _latest(inventory) or 0.0
    latest_eq = _latest(equity)
    latest_debt = _latest(total_debt) or _latest(lt_debt)
    latest_cash = (_latest(cash_eq) or 0.0) + (_latest(mkt_sec) or 0.0)
    latest_da = _latest(da)
    latest_shares = _latest(shares_map)
    latest_fcf = sum(list(q_fcf.values())[:4]) if len(q_fcf) >= 4 else _latest(fcf_annual)

    rev_t, rev_t1 = _latest_two(rev)
    ni_t, ni_t1 = _latest_two(net_inc)
    fcf_t, fcf_t1 = _latest_two(fcf_annual)

    derived_info = {}
    if latest_shares:
        derived_info["sharesOutstanding"] = latest_shares
    if latest_rev is not None:
        derived_info["totalRevenue"] = latest_rev
    if latest_ni is not None:
        derived_info["netIncomeToCommon"] = latest_ni
    if cash_eq or mkt_sec:
        derived_info["totalCash"] = latest_cash
    if latest_debt is not None:
        derived_info["totalDebt"] = latest_debt
    if latest_fcf is not None:
        derived_info["freeCashflow"] = latest_fcf
    if latest_pretax and latest_tax is not None and latest_pretax > 0:
        derived_info["effectiveTaxRate"] = round(latest_tax / latest_pretax, 4)
    if latest_op is not None and latest_int and abs(latest_int) > 0:
        derived_info["interestCoverage"] = round(latest_op / abs(latest_int), 2)
    if latest_rev and latest_op is not None and latest_da is not None:
        derived_info["ebitdaMargins"] = (latest_op + latest_da) / latest_rev
    if fcf_t is not None and fcf_t1 and abs(fcf_t1) > 0:
        derived_info["freeCashflowGrowth"] = (fcf_t - fcf_t1) / abs(fcf_t1)
    if latest_rev and latest_cogs is not None:
        derived_info["grossMargins"] = (latest_rev - latest_cogs) / latest_rev
    if latest_rev and latest_op is not None:
        derived_info["operatingMargins"] = latest_op / latest_rev
    if latest_rev and latest_ni is not None:
        derived_info["profitMargins"] = latest_ni / latest_rev
    if latest_eq and latest_ni is not None and latest_eq > 0:
        derived_info["returnOnEquity"] = latest_ni / latest_eq
    if latest_assets and latest_ni is not None and latest_assets > 0:
        derived_info["returnOnAssets"] = latest_ni / latest_assets
    if latest_ca is not None and latest_cl and latest_cl > 0:
        derived_info["currentRatio"] = round(latest_ca / latest_cl, 2)
        derived_info["quickRatio"] = round((latest_ca - latest_inv) / latest_cl, 2)
    if latest_eq and latest_debt is not None and latest_eq > 0:
        derived_info["debtToEquity"] = round((latest_debt / latest_eq) * 100.0, 2)
    if latest_eq is not None and latest_shares and latest_shares > 0:
        derived_info["bookValue"] = latest_eq / latest_shares
    if rev_t is not None and rev_t1 and rev_t1 > 0:
        derived_info["revenueGrowth"] = (rev_t - rev_t1) / rev_t1
    if ni_t is not None and ni_t1 and abs(ni_t1) > 0:
        derived_info["earningsGrowth"] = (ni_t - ni_t1) / abs(ni_t1)
    if latest_ni is not None and latest_shares and latest_shares > 0:
        derived_info["trailingEps"] = round(latest_ni / latest_shares, 2)

    bundle = {
        "info": derived_info,
        "statements": {
            "financials": fs_df,
            "balance_sheet": fb_df,
            "cashflow": fc_df,
            "quarterly_cashflow": q_fc_df,
            "growth_estimates": pd.DataFrame(),
        },
    }
    _cache_set(("sec_bundle", sym), bundle)
    return bundle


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
    """Obtém dicionário completo de informação do ativo.

    Devolve (info_dict, is_partial):
    - Tenta yfinance.Ticker.info quando não está em cooldown.
    - Se o Yahoo bloquear quoteSummary (401/429 no Render), ativa cooldown de 10 min e
      combina Yahoo v8/chart + v1/search + SEC EDGAR + Finviz para devolver dados completos.
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        raise SymbolNotFoundError("Símbolo inválido ou em falta.")

    cached = _cache_get(("info", sym), _TTL_INFO)
    if cached is not None:
        return cached

    yf_info = {}
    yf_rate_limited = False

    if not _yf_in_cooldown():
        try:
            tk = yf.Ticker(sym)
            raw = tk.info
            if isinstance(raw, dict):
                yf_info = raw
        except Exception as exc:
            msg = str(exc).lower()
            if "429" in msg or "401" in msg or "rate limit" in msg or "crumb" in msg:
                yf_rate_limited = True
            logger.warning("yfinance.info tentativa 1 falhou para '%s': %s", sym, exc)

        if not _info_has_core_data(yf_info):
            _reset_yf_session(impersonate="safari")
            try:
                tk = yf.Ticker(sym)
                raw = tk.info
                if isinstance(raw, dict):
                    yf_info = raw
            except Exception as exc:
                msg = str(exc).lower()
                if "429" in msg or "401" in msg or "rate limit" in msg or "crumb" in msg:
                    yf_rate_limited = True
                logger.warning("yfinance.info tentativa 2 falhou para '%s': %s", sym, exc)

        if _info_has_core_data(yf_info):
            result = (yf_info, False)
            _cache_set(("info", sym), result)
            return result

        _trigger_yf_cooldown()

    # Fallback cloud-resilient: v8/chart + v1/search + SEC EDGAR + Finviz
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

    search_match = {}
    try:
        matches = search_yahoo_symbols(sym, limit=5)
        for m in matches:
            if m["symbol"] == sym:
                search_match = m
                break
    except Exception:
        pass

    merged = {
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

    sec_info = fetch_sec_edgar_bundle(sym).get("info", {})
    finviz_info = fetch_finviz_fundamentals(sym)

    # SEC EDGAR preenche primeiro totais de demonstrações financeiras, Finviz sobrepõe rácios/TTM
    for src in (sec_info, finviz_info):
        for k, v in src.items():
            if v is not None and (k not in merged or merged[k] is None):
                merged[k] = v
            elif src is finviz_info and v is not None and k not in (
                "totalDebt", "effectiveTaxRate", "interestCoverage",
                "ebitdaMargins", "freeCashflowGrowth", "totalCash",
            ):
                merged[k] = v

    # Derivações finais caso algum campo continue em falta
    if merged.get("marketCap") is None and price is not None and merged.get("sharesOutstanding"):
        merged["marketCap"] = price * merged["sharesOutstanding"]
    if merged.get("enterpriseValue") is None and merged.get("marketCap") is not None:
        merged["enterpriseValue"] = (
            merged["marketCap"]
            + (merged.get("totalDebt") or 0.0)
            - (merged.get("totalCash") or 0.0)
        )
    if merged.get("trailingPE") is None and price is not None and merged.get("trailingEps"):
        if merged["trailingEps"] > 0:
            merged["trailingPE"] = round(price / merged["trailingEps"], 2)

    has_fundamentals = any(
        merged.get(k) is not None
        for k in ("marketCap", "trailingPE", "totalRevenue")
    )
    if has_fundamentals:
        result = (merged, False)
        _cache_set(("info", sym), result)
        return result

    logger.warning("A usar dados parciais (v8/chart) para '%s' porque não houve fundamentais.", sym)
    return merged, True


def fetch_financial_statements(symbol):
    """Obtém demonstrações financeiras via yfinance ou fallback oficial SEC EDGAR XBRL."""
    sym = (symbol or "").strip().upper()
    cached = _cache_get(("stmts", sym), _TTL_STATEMENTS)
    if cached is not None:
        return cached

    stmts = {}
    if not _yf_in_cooldown():
        tk = yf.Ticker(sym)
        for attr in ("financials", "balance_sheet", "cashflow", "quarterly_cashflow", "growth_estimates"):
            try:
                df = getattr(tk, attr)
                stmts[attr] = df if (df is not None and not df.empty) else pd.DataFrame()
            except Exception as exc:
                logger.debug("Falha ao obter %s para '%s': %s", attr, sym, exc)
                stmts[attr] = pd.DataFrame()

    has_core_yf = all(
        not stmts.get(k, pd.DataFrame()).empty
        for k in ("financials", "balance_sheet", "cashflow")
    )
    if not has_core_yf:
        sec_stmts = fetch_sec_edgar_bundle(sym).get("statements", {})
        if sec_stmts:
            for k in ("financials", "balance_sheet", "cashflow", "quarterly_cashflow", "growth_estimates"):
                if stmts.get(k, pd.DataFrame()).empty and not sec_stmts.get(k, pd.DataFrame()).empty:
                    stmts[k] = sec_stmts[k]

    if any(not df.empty for df in stmts.values()):
        _cache_set(("stmts", sym), stmts)
    return stmts
