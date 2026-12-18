"""Parser de ficheiros CSV exportados pela Trading 212.

Reconstrói posições abertas (com suporte a splits/reverse-splits e mudanças de ISIN/ticker),
histórico de compras/vendas, depósitos/levantamentos em numerário, saldo de caixa livre e
eventos de rendimento/mais-valias (dividendos, juros de caixa, lending, ADR fees e vendas).
"""

import csv
import io
from collections import defaultdict

UNRECORDED_SPLITS = [
    ("2024-01-04 00:00:00", ("ALTM", "JE00BM9HZ112", "USD"), 2.406),
    ("2024-06-10 00:00:00", ("NVDA", "US67066G1040", "USD"), 10.0),
    ("2024-10-01 00:00:00", ("SMCI", "US86800U3023", "USD"), 10.0),
]


def _pos_key(row):
    isin = (row.get("ISIN") or "").strip()
    ticker = (row.get("Ticker") or "").strip()
    ccy = (row.get("Currency (Price / share)") or "").strip().upper()
    if ticker in ("ARAY", "GPUS", "MST3"):
        return (ticker, ccy)
    if isin == "US68236V4014":
        return ("FRMM", ccy)
    if isin == "XS2944889109":
        return ("SMCI_2X_ETP", ccy)
    return (ticker, isin, ccy)


def _normalize_time(raw_t):
    return (raw_t or "").strip().replace("+00:00", "")


def _to_iso(t_str):
    return t_str.replace(" ", "T")


def _safe_float(val):
    if val is None:
        return 0.0
    s = str(val).strip()
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def parse_t212_csv_texts(texts, symbol_cleaner):
    """Faz parse de uma lista de textos CSV da Trading 212.

    Retorna um dicionário com `stocks`, `transactions`, `cashflows`, `cash_balance`,
    `income_events` e `summary`. Lança ValueError se não existirem CSVs válidos.
    """
    if not texts:
        raise ValueError("Nenhum ficheiro CSV recebido.")

    rows = []
    seen_ids = set()
    seen_fallback = set()
    valid_csv_count = 0

    for text in texts:
        if not isinstance(text, str) or not text.strip():
            continue
        cleaned = text.lstrip("\ufeff")
        reader = csv.DictReader(io.StringIO(cleaned))
        if not reader.fieldnames or "Action" not in reader.fieldnames:
            continue
        valid_csv_count += 1
        for r in reader:
            act = (r.get("Action") or "").strip()
            if not act:
                continue
            t = _normalize_time(r.get("Time (UTC)") or r.get("Time"))
            rid = (r.get("ID") or "").strip()
            if rid:
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
            else:
                fb_key = (
                    act,
                    t,
                    (r.get("ISIN") or "").strip(),
                    (r.get("Ticker") or "").strip(),
                    (r.get("No. of shares") or "").strip(),
                    (r.get("Total") or "").strip(),
                )
                if fb_key in seen_fallback:
                    continue
                seen_fallback.add(fb_key)

            pri = 0 if act == "Stock split close" else (1 if act == "Stock split open" else 2)
            r["_time"] = t
            r["_pri"] = pri
            rows.append(r)

    if valid_csv_count == 0 or not rows:
        raise ValueError("Nenhum ficheiro CSV válido da Trading 212 encontrado (coluna 'Action' em falta ou vazio).")

    rows.sort(key=lambda x: (x["_time"], x["_pri"]))

    split_applied = [False] * len(UNRECORDED_SPLITS)
    pos = defaultdict(lambda: {"qty": 0.0, "cost": 0.0, "ticker": "", "name": "", "ccy": "", "isin": ""})
    transactions = []
    cashflows = []
    income_events = []
    cash_by_ccy = defaultdict(float)

    net_deposited_eur = 0.0
    dividends_eur = 0.0
    interest_eur = 0.0
    interest_usd = 0.0
    realized_pnl_usd = 0.0
    realized_pnl_eur = 0.0

    for r in rows:
        t = r["_time"]
        for i, (st, skey, mult) in enumerate(UNRECORDED_SPLITS):
            if not split_applied[i] and t >= st:
                split_applied[i] = True
                if skey in pos and pos[skey]["qty"] > 1e-6:
                    pos[skey]["qty"] *= mult

        act = (r.get("Action") or "").strip()
        act_l = act.lower()
        tot_val = _safe_float(r.get("Total"))
        tot_ccy = (r.get("Currency (Total)") or "").strip().upper()
        iso_date = _to_iso(t)
        raw_ticker = (r.get("Ticker") or "").strip()
        isin = (r.get("ISIN") or "").strip()
        sym_for_event = symbol_cleaner("FRMM" if isin == "US68236V4014" else raw_ticker) or ""

        if act == "Deposit":
            if tot_ccy:
                cash_by_ccy[tot_ccy] += tot_val
            if tot_val != 0 and tot_ccy in ("EUR", "USD"):
                amt = round(abs(tot_val), 2)
                if tot_ccy == "EUR":
                    net_deposited_eur += amt
                cashflows.append({
                    "action": "deposito",
                    "amount": amt,
                    "currency": tot_ccy,
                    "note": (r.get("Notes") or "").strip()[:160],
                    "date": iso_date,
                })
            continue

        if act == "Withdrawal":
            if tot_ccy:
                cash_by_ccy[tot_ccy] += tot_val
            if tot_val != 0 and tot_ccy in ("EUR", "USD"):
                amt = round(abs(tot_val), 2)
                if tot_ccy == "EUR":
                    net_deposited_eur -= amt
                cashflows.append({
                    "action": "levantamento",
                    "amount": amt,
                    "currency": tot_ccy,
                    "note": (r.get("Notes") or "").strip()[:160],
                    "date": iso_date,
                })
            continue

        if act_l.startswith("dividend"):
            if tot_ccy:
                cash_by_ccy[tot_ccy] += tot_val
            wht = _safe_float(r.get("Withholding tax"))
            if tot_ccy == "EUR":
                dividends_eur += tot_val
            income_events.append({
                "event_type": "dividendo",
                "symbol": sym_for_event,
                "amount": round(tot_val, 4),
                "currency": tot_ccy or "EUR",
                "withholding_tax": round(abs(wht), 4),
                "note": act[:160],
                "date": iso_date,
            })
            continue

        if act == "Interest on cash":
            if tot_ccy:
                cash_by_ccy[tot_ccy] += tot_val
            if tot_ccy == "EUR":
                interest_eur += tot_val
            elif tot_ccy == "USD":
                interest_usd += tot_val
            income_events.append({
                "event_type": "juro_caixa",
                "symbol": "",
                "amount": round(tot_val, 4),
                "currency": tot_ccy or "EUR",
                "withholding_tax": 0.0,
                "note": (r.get("Notes") or act).strip()[:160],
                "date": iso_date,
            })
            continue

        if act == "Lending interest":
            if tot_ccy:
                cash_by_ccy[tot_ccy] += tot_val
            if tot_ccy == "EUR":
                interest_eur += tot_val
            elif tot_ccy == "USD":
                interest_usd += tot_val
            income_events.append({
                "event_type": "lending",
                "symbol": "",
                "amount": round(tot_val, 4),
                "currency": tot_ccy or "EUR",
                "withholding_tax": 0.0,
                "note": (r.get("Notes") or act).strip()[:160],
                "date": iso_date,
            })
            continue

        if act == "ADR Fee":
            if tot_ccy:
                cash_by_ccy[tot_ccy] += tot_val
            income_events.append({
                "event_type": "taxa_adr",
                "symbol": sym_for_event,
                "amount": round(tot_val, 4),
                "currency": tot_ccy or "USD",
                "withholding_tax": 0.0,
                "note": act[:160],
                "date": iso_date,
            })
            continue

        if act == "Currency conversion":
            fr = _safe_float(r.get("Currency conversion from amount"))
            fr_c = (r.get("Currency (Currency conversion from amount)") or "").strip().upper()
            to = _safe_float(r.get("Currency conversion to amount"))
            to_c = (r.get("Currency (Currency conversion to amount)") or "").strip().upper()
            fee = _safe_float(r.get("Currency conversion fee"))
            fee_c = (r.get("Currency (Currency conversion fee)") or "").strip().upper()
            if fr_c:
                cash_by_ccy[fr_c] -= fr
            if to_c:
                cash_by_ccy[to_c] += to
            if fee and fee_c:
                cash_by_ccy[fee_c] += fee
            continue

        if "buy" in act_l and tot_ccy:
            cash_by_ccy[tot_ccy] -= tot_val
        elif "sell" in act_l and tot_ccy:
            cash_by_ccy[tot_ccy] += tot_val

        if not raw_ticker:
            continue

        qty = _safe_float(r.get("No. of shares"))
        px = _safe_float(r.get("Price / share"))

        k = _pos_key(r)
        p = pos[k]
        logical_ticker = "FRMM" if k[0] == "FRMM" else raw_ticker
        p["ticker"] = logical_ticker
        p["isin"] = isin
        p["ccy"] = (r.get("Currency (Price / share)") or "").strip().upper()
        if r.get("Name"):
            p["name"] = r["Name"]

        if "buy" in act_l or act_l in ("stock split open", "custom stock distribution", "stock acquisition", "stock dividends"):
            p["qty"] += qty
            p["cost"] += qty * px
        elif "sell" in act_l or act_l == "stock split close":
            avg = (p["cost"] / p["qty"]) if p["qty"] > 1e-9 else 0.0
            p["qty"] -= qty
            if abs(p["qty"]) < 1e-5:
                p["qty"] = 0.0
                p["cost"] = 0.0
            else:
                p["cost"] = max(0.0, p["qty"] * avg)

        if "sell" in act_l:
            res_raw = (r.get("Result") or "").strip()
            res_ccy = (r.get("Currency (Result)") or "").strip().upper()
            if res_raw:
                res_val = _safe_float(res_raw)
                if res_ccy == "USD":
                    realized_pnl_usd += res_val
                elif res_ccy == "EUR":
                    realized_pnl_eur += res_val
                income_events.append({
                    "event_type": "mais_valia",
                    "symbol": symbol_cleaner(logical_ticker) or "",
                    "amount": round(res_val, 4),
                    "currency": res_ccy or "USD",
                    "withholding_tax": 0.0,
                    "note": f"{qty:.6g} @ {px:.4g}"[:160],
                    "date": iso_date,
                })

        if ("buy" in act_l or "sell" in act_l) and qty > 0 and px > 0:
            sym_clean = symbol_cleaner(logical_ticker)
            if sym_clean:
                tx_action = "compra" if "buy" in act_l else "venda"
                transactions.append({
                    "symbol": sym_clean,
                    "action": tx_action,
                    "quantity": round(qty, 8),
                    "price": round(px, 6),
                    "total": round(qty * px, 4),
                    "date": iso_date,
                })

    stocks = []
    total_invested_usd = 0.0
    for _, v in sorted(pos.items(), key=lambda kv: kv[1]["ticker"]):
        if v["qty"] > 1e-5:
            avg_price = v["cost"] / v["qty"]
            if avg_price > 0:
                sym_clean = symbol_cleaner(v["ticker"])
                if not sym_clean:
                    continue
                q_round = round(v["qty"], 6)
                p_round = round(avg_price, 4)
                stocks.append({
                    "symbol": sym_clean,
                    "quantity": q_round,
                    "purchase_price": p_round,
                })
                total_invested_usd += q_round * p_round

    cash_balance = {
        "eur": round(max(0.0, cash_by_ccy.get("EUR", 0.0)), 2),
        "usd": round(max(0.0, cash_by_ccy.get("USD", 0.0)), 2),
    }

    summary = {
        "stocks_count": len(stocks),
        "transactions_count": len(transactions),
        "cashflows_count": len(cashflows),
        "income_events_count": len(income_events),
        "total_invested_usd": round(total_invested_usd, 2),
        "net_deposited_eur": round(net_deposited_eur, 2),
        "dividends_eur": round(dividends_eur, 2),
        "interest_eur": round(interest_eur, 2),
        "interest_usd": round(interest_usd, 2),
        "realized_pnl_usd": round(realized_pnl_usd, 2),
        "realized_pnl_eur": round(realized_pnl_eur, 2),
        "cash_balance": cash_balance,
    }

    return {
        "stocks": stocks,
        "transactions": transactions,
        "cashflows": cashflows,
        "cash_balance": cash_balance,
        "income_events": income_events,
        "summary": summary,
    }
