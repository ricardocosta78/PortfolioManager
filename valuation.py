import math
import time
import pandas as pd

from market_data import (
    MarketDataUnavailableError,
    SymbolNotFoundError,
    fetch_financial_statements,
    fetch_history_df,
    fetch_ticker_info,
)

# Cache em memória para taxas de mercado (^TNX e ^GSPC) com TTL de 1 hora
_MACRO_CACHE = {}
_MACRO_TTL = 3600


def _clean_float(val, default=None):
    if val is None:
        return default
    try:
        if pd.isna(val):
            return default
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return default
        return num
    except (TypeError, ValueError):
        return default


def _first_valid_row(df, names, default=None):
    if df is None or df.empty:
        return default
    for name in names:
        if name in df.index:
            series = df.loc[name].dropna()
            if not series.empty:
                val = _clean_float(series.iloc[0])
                if val is not None:
                    return val
    return default


def get_yahoo_growth(ticker, growth_df=None, info=None):
    """Obtém a taxa de crescimento projetada a 5 anos da tabela de analistas do Yahoo Finance."""
    try:
        if growth_df is not None and not growth_df.empty and '+5y' in growth_df.index:
            val = growth_df.loc['+5y']
            rate = _clean_float(val.iloc[0] if hasattr(val, 'iloc') else val)
            if rate is not None:
                return rate

        info_data = info or {}
        for key in ('_finviz_growth_5y', 'revenueGrowth', 'earningsGrowth', 'earningsQuarterlyGrowth'):
            rate = _clean_float(info_data.get(key))
            if rate is not None:
                return rate
        return None
    except Exception:
        return None


def get_stock_data(ticker):
    info, is_partial = fetch_ticker_info(ticker)
    stmts = fetch_financial_statements(ticker)
    return (
        info,
        is_partial,
        stmts.get('financials', pd.DataFrame()),
        stmts.get('cashflow', pd.DataFrame()),
        stmts.get('balance_sheet', pd.DataFrame()),
        stmts.get('quarterly_cashflow', pd.DataFrame()),
        stmts.get('growth_estimates', pd.DataFrame()),
    )


def get_risk_free_rate():
    """Obtém a taxa isenta de risco (10-year US Treasury Yield ^TNX) com cache de 1h."""
    now = time.time()
    cached = _MACRO_CACHE.get('rf')
    if cached and (now - cached[1]) < _MACRO_TTL:
        return cached[0]

    try:
        hist, meta = fetch_history_df('^TNX', period='5d', interval='1d')
        rate = _clean_float(meta.get('regularMarketPrice'))
        if rate is None and hist is not None and not hist.empty:
            rate = _clean_float(hist['Close'].dropna().iloc[-1])
        if rate is None:
            rate = _clean_float(meta.get('previousClose') or meta.get('chartPreviousClose'))
        if rate is not None and rate > 0:
            val = rate / 100.0
            _MACRO_CACHE['rf'] = (val, now)
            return val
    except Exception:
        pass
    return 0.04


def get_market_return():
    """Calcula o retorno médio anual do S&P 500 nos últimos 10 anos com cache de 1h."""
    now = time.time()
    cached = _MACRO_CACHE.get('rm')
    if cached and (now - cached[1]) < _MACRO_TTL:
        return cached[0]

    try:
        hist, _ = fetch_history_df('^GSPC', period='10y', interval='1d')
        if hist is not None and not hist.empty:
            annual_returns = hist['Close'].resample('YE').last().pct_change().dropna()
            avg_return = _clean_float(annual_returns.mean())
            if avg_return is not None:
                _MACRO_CACHE['rm'] = (avg_return, now)
                return avg_return
    except Exception:
        pass
    return 0.10


def calculate_wacc(info, financials, balance_sheet, market_return_override=None):
    details = "WACC Calculation:\n"
    components = {}
    try:
        risk_free_rate = get_risk_free_rate()
        components['risk_free_rate'] = float(risk_free_rate)
        details += f"Risk-free rate: {risk_free_rate:.4f}\n"

        beta = _clean_float(info.get('beta'), default=1.0)
        components['beta'] = float(beta)
        details += f"Beta: {beta:.4f}\n"

        if market_return_override is not None:
            market_return = _clean_float(market_return_override, default=0.10)
            details += f"Market return (manual override): {market_return:.4f}\n"
        else:
            market_return = get_market_return()
            details += f"Market return (auto S&P500): {market_return:.4f}\n"
        components['market_return'] = float(market_return)

        cost_of_equity = risk_free_rate + beta * (market_return - risk_free_rate)
        components['cost_of_equity'] = float(cost_of_equity)
        details += f"Cost of equity: {cost_of_equity:.4f}\n\n"

        total_debt = _first_valid_row(balance_sheet, ['Total Debt', 'Long Term Debt'], default=0.0)
        if total_debt == 0.0:
            total_debt = _clean_float(info.get('totalDebt'), default=0.0)
        total_debt = max(0.0, total_debt)

        interest_expense = _first_valid_row(financials, ['Interest Expense'], default=0.0)
        cost_of_debt = abs(interest_expense) / total_debt if total_debt > 0 else 0.05
        cost_of_debt = min(max(cost_of_debt, 0.0), 0.25)
        components['cost_of_debt'] = float(cost_of_debt)

        details += f"Total debt: {total_debt:,.2f}\n"
        details += f"Interest expense: {interest_expense:,.2f}\n"
        details += f"Cost of debt: {cost_of_debt:.4f}\n\n"

        income_before_tax = _first_valid_row(financials, ['Pretax Income'], default=None)
        income_tax_expense = _first_valid_row(financials, ['Tax Provision'], default=None)

        if income_before_tax is None or income_tax_expense is None or income_before_tax <= 0:
            tax_rate = 0.21
        else:
            raw_tax = income_tax_expense / income_before_tax
            tax_rate = raw_tax if 0.0 <= raw_tax <= 0.6 else 0.21
        components['tax_rate'] = float(tax_rate)

        ibt_str = f"{income_before_tax:,.2f}" if income_before_tax is not None else "N/A"
        ite_str = f"{income_tax_expense:,.2f}" if income_tax_expense is not None else "N/A"
        details += f"Income before tax: {ibt_str}\n"
        details += f"Income tax expense: {ite_str}\n"
        details += f"Tax rate: {tax_rate:.4f}\n\n"

        market_cap = _clean_float(info.get('marketCap'), default=0.0)
        total_capital = market_cap + total_debt

        if total_capital <= 0:
            raise ValueError("Capitalização de mercado indisponível para calcular o WACC.")

        equity_weight = market_cap / total_capital
        debt_weight = total_debt / total_capital
        components['equity_weight'] = float(equity_weight)
        components['debt_weight'] = float(debt_weight)

        details += f"Market cap: {market_cap:,.2f}\n"
        details += f"Total capital: {total_capital:,.2f}\n"
        details += f"Equity weight: {equity_weight:.4f}\n"
        details += f"Debt weight: {debt_weight:.4f}\n\n"

        wacc = (cost_of_equity * equity_weight) + (cost_of_debt * (1 - tax_rate) * debt_weight)
        wacc = _clean_float(wacc)
        if wacc is None or wacc <= 0:
            raise ValueError("WACC calculado inválido (<= 0%). Ajusta o Retorno de Mercado (Rm).")

        details += f"Calculated WACC: {wacc:.4f}\n"
        return wacc, details, components
    except Exception as e:
        raise ValueError(f"Erro ao calcular WACC: {e}")


def calculate_intrinsic_value(dcf_value, shares_outstanding):
    shares = _clean_float(shares_outstanding)
    if not shares or shares <= 0:
        return None
    return _clean_float(dcf_value / shares)


def get_ttm_free_cash_flow(cash_flow_quarterly, cash_flow_annual=None, info=None):
    """Calcula o Free Cash Flow TTM (últimos 4 trimestres) com fallback para FCF anual / info."""
    details = "TTM Free Cash Flow Calculation:\n"

    # 1. Tenta últimos 4 trimestres de 'Free Cash Flow'
    if cash_flow_quarterly is not None and not cash_flow_quarterly.empty:
        fcf_series = None
        if 'Free Cash Flow' in cash_flow_quarterly.index:
            fcf_series = cash_flow_quarterly.loc['Free Cash Flow'].dropna()
        elif (
            'Operating Cash Flow' in cash_flow_quarterly.index
            and 'Capital Expenditure' in cash_flow_quarterly.index
        ):
            fcf_series = (
                cash_flow_quarterly.loc['Operating Cash Flow']
                + cash_flow_quarterly.loc['Capital Expenditure']
            ).dropna()

        if fcf_series is not None and len(fcf_series) >= 4:
            last4 = [float(v) for v in fcf_series.head(4)]
            ttm_fcf = sum(last4)
            details += "Last 4 quarters FCF:\n"
            for i, val in enumerate(last4, 1):
                details += f"Quarter {i}: ${val:,.2f}\n"
            details += f"\nTTM FCF: ${ttm_fcf:,.2f}\n"
            return ttm_fcf, details

    # 2. Fallback: último FCF anual
    annual_fcf = _first_valid_row(cash_flow_annual, ['Free Cash Flow'])
    if annual_fcf is not None:
        details += f"Annual FCF (fallback): ${annual_fcf:,.2f}\n"
        return annual_fcf, details

    # 3. Fallback: info['freeCashflow']
    info_fcf = _clean_float((info or {}).get('freeCashflow'))
    if info_fcf is not None:
        details += f"Yahoo info FCF (fallback): ${info_fcf:,.2f}\n"
        return info_fcf, details

    raise ValueError("Dados de Free Cash Flow indisponíveis para este ativo.")


def calculate_dcf(info, cash_flow_quarterly, cash_flow_annual, wacc, growth_rate, terminal_growth_rate=0.02):
    if wacc <= terminal_growth_rate:
        raise ValueError(
            f"O WACC ({wacc * 100:.2f}%) tem de ser superior à taxa terminal ({terminal_growth_rate * 100:.2f}%). "
            "Aumenta o Retorno de Mercado (Rm) ou reduz a Taxa Terminal."
        )

    details = "DCF Calculation:\n"
    current_fcf, ttm_details = get_ttm_free_cash_flow(cash_flow_quarterly, cash_flow_annual, info)
    details += ttm_details + "\n"
    details += f"Using FCF base: ${current_fcf:,.2f}\n"
    details += f"FCF growth rate: {growth_rate:.4f}\n"

    projected_fcf = []
    for i in range(1, 6):
        fcf = current_fcf * ((1 + growth_rate) ** i)
        projected_fcf.append(float(fcf))
        details += f"Year {i} projected FCF: ${fcf:,.2f}\n"

    terminal_value = projected_fcf[-1] * (1 + terminal_growth_rate) / (wacc - terminal_growth_rate)
    pv_projected = sum(cf / ((1 + wacc) ** (i + 1)) for i, cf in enumerate(projected_fcf))
    pv_terminal = terminal_value / ((1 + wacc) ** 5)
    dcf_value = pv_projected + pv_terminal

    details += f"\nTerminal growth rate: {terminal_growth_rate:.4f}\n"
    details += f"Terminal Value (undiscounted): ${terminal_value:,.2f}\n"
    details += f"Present Value of Terminal Value: ${pv_terminal:,.2f}\n"
    details += f"DCF Value: ${dcf_value:,.2f}\n"

    return float(dcf_value), float(terminal_value), projected_fcf, details


def calculate_stock_valuation(ticker, market_return=None, growth_rate=None, terminal_growth_rate=None):
    ticker = (ticker or '').strip().upper()
    if not ticker:
        raise SymbolNotFoundError("Ticker em falta.")

    info, is_partial, financials, cash_flow, balance_sheet, cash_flow_quarterly, growth_df = get_stock_data(ticker)
    if is_partial and info.get('marketCap') is None and (cash_flow_quarterly is None or cash_flow_quarterly.empty) and (cash_flow is None or cash_flow.empty):
        raise MarketDataUnavailableError(
            f"O ativo '{ticker}' existe, mas o Yahoo Finance limitou temporariamente as demonstrações financeiras "
            "necessárias para o cálculo DCF neste servidor. Tenta novamente dentro de alguns instantes."
        )

    if growth_rate is None:
        auto_growth = get_yahoo_growth(ticker, growth_df=growth_df, info=info)
        growth_rate = auto_growth if auto_growth is not None else 0.03
    else:
        growth_rate = _clean_float(growth_rate, default=0.03)

    if terminal_growth_rate is None:
        terminal_growth_rate = 0.02
    else:
        terminal_growth_rate = _clean_float(terminal_growth_rate, default=0.02)

    current_price = _clean_float(info.get('currentPrice') or info.get('regularMarketPrice'))
    company_name = info.get('longName') or info.get('shortName') or ticker
    shares_outstanding = _clean_float(info.get('sharesOutstanding'))

    wacc, wacc_details, wacc_components = calculate_wacc(
        info, financials, balance_sheet,
        market_return_override=market_return,
    )
    dcf_value, terminal_value, projected_fcf, dcf_details = calculate_dcf(
        info, cash_flow_quarterly, cash_flow, wacc, growth_rate,
        terminal_growth_rate=terminal_growth_rate,
    )
    dcf_value_per_share = calculate_intrinsic_value(dcf_value, shares_outstanding)

    cash_flow_projections = "\n".join(
        [f"Year {i + 1}: ${fcf:,.2f}" for i, fcf in enumerate(projected_fcf)]
    )

    return {
        "company_name": company_name,
        "ticker": ticker,
        "current_price": current_price,
        "dcf_value_per_share": dcf_value_per_share,
        "wacc": float(wacc),
        "growth_rate": float(growth_rate),
        "terminal_growth_rate": float(terminal_growth_rate),
        "terminal_value": float(terminal_value),
        "projected_fcf": [float(v) for v in projected_fcf],
        "wacc_components": wacc_components,
        "cash_flow_projections": cash_flow_projections,
        "dcf_details": dcf_details,
        "wacc_details": wacc_details,
    }
