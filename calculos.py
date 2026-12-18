import math
import pandas as pd

from market_data import (
    fetch_financial_statements,
    fetch_history_df,
    fetch_ticker_info,
)


def clean_num(value):
    """Converte escalares numpy/pandas em float Python limpo, ou None se NaN/Inf/inválido."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
        num = float(value)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except (TypeError, ValueError):
        return None


def safe_div(numerator, denominator):
    num = clean_num(numerator)
    den = clean_num(denominator)
    if num is None or den is None or den == 0:
        return None
    return clean_num(num / den)


def get_df_val(df, names, idx=0, default=None):
    """Lê com segurança um campo de um DataFrame transposto do yfinance."""
    if df is None or df.empty or len(df) <= idx:
        return default
    if isinstance(names, str):
        names = [names]
    for name in names:
        if name in df.columns:
            val = clean_num(df[name].iloc[idx])
            if val is not None:
                return val
    return default


def calculate_springate_score(working_capital, total_assets, ebit, profit_before_tax, current_liabilities, revenue):
    a = safe_div(working_capital, total_assets)
    b = safe_div(ebit, total_assets)
    c = safe_div(profit_before_tax, current_liabilities)
    d = safe_div(revenue, total_assets)
    if None in (a, b, c, d):
        return None
    return clean_num(1.03 * a + 3.07 * b + 0.66 * c + 0.4 * d)


def format_number(value):
    num = clean_num(value)
    if num is None:
        return 'N/A'
    abs_val = abs(num)
    if abs_val >= 1_000_000_000_000:
        return f"{num / 1_000_000_000_000:.2f}T"
    if abs_val >= 1_000_000_000:
        return f"{num / 1_000_000_000:.2f}B"
    if abs_val >= 1_000_000:
        return f"{num / 1_000_000:.2f}M"
    if abs_val >= 1_000:
        return f"{num / 1_000:.2f}K"
    return f"{num:.2f}"


def format_percentage(value):
    num = clean_num(value)
    if num is None:
        return 'N/A'
    return f"{num * 100:.2f}%"


def _extract_dividend_yield(info):
    """Devolve dividend yield como decimal (ex.: 0.025 para 2.5%), normalizando inconsistências do yfinance."""
    trailing = clean_num(info.get('trailingAnnualDividendYield'))
    if trailing is not None and trailing >= 0:
        return trailing

    div_rate = clean_num(info.get('dividendRate'))
    price = clean_num(info.get('currentPrice') or info.get('regularMarketPrice'))
    if div_rate is not None and price is not None and price > 0:
        return clean_num(div_rate / price)

    raw_yield = clean_num(info.get('dividendYield'))
    if raw_yield is None or raw_yield < 0:
        return 0.0
    # yfinance >= 0.2.50 devolve dividendYield em pontos percentuais (ex: 0.45 = 0.45%)
    return clean_num(raw_yield / 100.0)


def calculate_stock_metrics(symbol):
    info, is_partial = fetch_ticker_info(symbol)

    stmts = fetch_financial_statements(symbol)
    fs = stmts.get('financials', pd.DataFrame()).T if not stmts.get('financials', pd.DataFrame()).empty else pd.DataFrame()
    fb = stmts.get('balance_sheet', pd.DataFrame()).T if not stmts.get('balance_sheet', pd.DataFrame()).empty else pd.DataFrame()
    fc = stmts.get('cashflow', pd.DataFrame()).T if not stmts.get('cashflow', pd.DataFrame()).empty else pd.DataFrame()

    # Métricas financeiras base (com fallbacks seguros)
    ebit = get_df_val(fs, ['EBIT', 'Operating Income'])
    operating_income = get_df_val(fs, ['Operating Income', 'EBIT'])
    net_income = get_df_val(fs, ['Net Income', 'Net Income Common Stockholders'])
    profit_before_tax = get_df_val(fs, ['Pretax Income'])
    total_revenue = get_df_val(fs, ['Total Revenue', 'Operating Revenue'])

    total_assets = get_df_val(fb, ['Total Assets'])
    current_liab = get_df_val(fb, ['Current Liabilities', 'Total Current Liabilities'])
    total_liab_int = get_df_val(fb, ['Total Liabilities Net Minority Interest', 'Total Liabilities'])
    current_assets = get_df_val(fb, ['Current Assets', 'Total Current Assets'])

    invested_capital = (total_assets - current_liab) if (total_assets is not None and current_liab is not None) else None
    working_capital = (current_assets - current_liab) if (current_assets is not None and current_liab is not None) else None

    fcfoa = get_df_val(fc, ['Cash Flow From Continuing Operating Activities', 'Operating Cash Flow'])
    fcfia = get_df_val(fc, ['Cash Flow From Continuing Investing Activities', 'Investing Cash Flow'])

    # Springate Score
    springate = calculate_springate_score(
        working_capital,
        total_assets,
        ebit,
        profit_before_tax,
        current_liab,
        total_revenue,
    )

    # ROCE & ROIC
    roce = safe_div(ebit, invested_capital)
    tax_eff = safe_div((ebit - net_income), ebit) if (ebit is not None and net_income is not None) else None
    roic = safe_div(operating_income * (1 - tax_eff), invested_capital) if (operating_income is not None and tax_eff is not None) else None
    if roic is None:
        roic = clean_num(info.get('_finviz_roic'))

    # Zmijewski
    zm_a = safe_div(net_income, total_assets)
    zm_b = safe_div(total_liab_int, total_assets)
    zm_c = safe_div(current_assets, current_liab)
    zmijewski = clean_num(-4.336 - 4.513 * zm_a + 5.679 * zm_b + 0.004 * zm_c) if None not in (zm_a, zm_b, zm_c) else None

    # Sloan & Tobin Q
    sloan = safe_div(net_income - fcfoa - fcfia, total_assets) if None not in (net_income, fcfoa, fcfia) else None
    tobin_q = safe_div(info.get('marketCap'), total_assets)

    # Beneish M-Score (requer 2 períodos completos; falha silenciosamente para None se faltar dados)
    mscore = None
    sales_t = get_df_val(fs, ['Total Revenue', 'Operating Revenue'], 0)
    sales_t_1 = get_df_val(fs, ['Total Revenue', 'Operating Revenue'], 1)
    cogs_t = get_df_val(fs, ['Cost Of Revenue'], 0)
    cogs_t_1 = get_df_val(fs, ['Cost Of Revenue'], 1)
    receivables_t = get_df_val(fb, ['Accounts Receivable', 'Receivables'], 0, default=0.0)
    receivables_t_1 = get_df_val(fb, ['Accounts Receivable', 'Receivables'], 1, default=0.0)
    current_assets_t = get_df_val(fb, ['Current Assets', 'Total Current Assets'], 0)
    current_assets_t_1 = get_df_val(fb, ['Current Assets', 'Total Current Assets'], 1)
    ppe_t = get_df_val(fb, ['Gross PPE', 'Net PPE'], 0)
    ppe_t_1 = get_df_val(fb, ['Gross PPE', 'Net PPE'], 1)
    securities_t = get_df_val(fs, ['Gain Loss On Investment Securities'], 0, default=0.0)
    securities_t_1 = get_df_val(fs, ['Gain Loss On Investment Securities'], 1, default=0.0)
    total_assets_t = get_df_val(fb, ['Total Assets'], 0)
    total_assets_t_1 = get_df_val(fb, ['Total Assets'], 1)
    depreciation_t = get_df_val(fc, ['Depreciation And Amortization', 'Depreciation'], 0)
    depreciation_t_1 = get_df_val(fc, ['Depreciation And Amortization', 'Depreciation'], 1)
    sg_and_a_t = get_df_val(fs, ['Selling General And Administration'], 0)
    sg_and_a_t_1 = get_df_val(fs, ['Selling General And Administration'], 1)
    current_liab_t = get_df_val(fb, ['Current Liabilities', 'Total Current Liabilities'], 0)
    current_liab_t_1 = get_df_val(fb, ['Current Liabilities', 'Total Current Liabilities'], 1)
    total_debt_t = get_df_val(fb, ['Long Term Debt', 'Total Debt'], 0, default=0.0)
    total_debt_t_1 = get_df_val(fb, ['Long Term Debt', 'Total Debt'], 1, default=0.0)

    dsri = safe_div(safe_div(receivables_t, sales_t), safe_div(receivables_t_1, sales_t_1))
    gmi = safe_div(
        safe_div(sales_t_1 - cogs_t_1, sales_t_1) if None not in (sales_t_1, cogs_t_1) else None,
        safe_div(sales_t - cogs_t, sales_t) if None not in (sales_t, cogs_t) else None,
    )
    aqi_num = (1 - safe_div(current_assets_t + ppe_t + securities_t, total_assets_t)) if None not in (current_assets_t, ppe_t, total_assets_t) and safe_div(current_assets_t + ppe_t + securities_t, total_assets_t) is not None else None
    aqi_den = (1 - safe_div(current_assets_t_1 + ppe_t_1 + securities_t_1, total_assets_t_1)) if None not in (current_assets_t_1, ppe_t_1, total_assets_t_1) and safe_div(current_assets_t_1 + ppe_t_1 + securities_t_1, total_assets_t_1) is not None else None
    aqi = safe_div(aqi_num, aqi_den)
    sgi = safe_div(sales_t, sales_t_1)
    depi = safe_div(
        safe_div(depreciation_t_1, ppe_t_1 + depreciation_t_1) if None not in (depreciation_t_1, ppe_t_1) else None,
        safe_div(depreciation_t, ppe_t + depreciation_t) if None not in (depreciation_t, ppe_t) else None,
    )
    sgai = safe_div(safe_div(sg_and_a_t, sales_t), safe_div(sg_and_a_t_1, sales_t_1))
    lvgi = safe_div(
        safe_div(current_liab_t + total_debt_t, total_assets_t) if None not in (current_liab_t, total_assets_t) else None,
        safe_div(current_liab_t_1 + total_debt_t_1, total_assets_t_1) if None not in (current_liab_t_1, total_assets_t_1) else None,
    )
    tata = safe_div(operating_income - fcfoa, total_assets_t) if None not in (operating_income, fcfoa) else None

    if None not in (dsri, gmi, aqi, sgi, depi, sgai, lvgi, tata):
        mscore = clean_num(
            -4.840 + 0.920 * dsri + 0.528 * gmi + 0.404 * aqi + 0.892 * sgi
            + 0.115 * depi - 0.172 * sgai - 0.327 * lvgi + 4.697 * tata
        )

    # Book value per share
    total_stockholder_equity = get_df_val(
        fb,
        ['Stockholders Equity', 'Total Stockholder Equity', 'Common Stock Equity'],
        0,
    )
    shares = clean_num(info.get('sharesOutstanding'))
    book_value_share = safe_div(total_stockholder_equity, shares)
    if book_value_share is None:
        book_value_share = clean_num(info.get('bookValue'))

    # Indicadores técnicos (1 ano)
    rsi = sma50 = sma200 = macd = signal = kairi = None
    try:
        data, _ = fetch_history_df(symbol, period='1y', interval='1d')
        if data is not None and not data.empty and 'Close' in data.columns:
            close = data['Close'].dropna()
            if len(close) >= 2:
                deltas = close.diff()
                gain = deltas.clip(lower=0)
                loss = -deltas.clip(upper=0)
                avg_gain = gain.rolling(window=14).mean()
                avg_loss = loss.rolling(window=14).mean()
                last_gain = clean_num(avg_gain.iloc[-1])
                last_loss = clean_num(avg_loss.iloc[-1])
                if last_gain is not None and last_loss is not None:
                    if last_loss == 0:
                        rsi = 100.0 if last_gain > 0 else 50.0
                    else:
                        rs = last_gain / last_loss
                        rsi = clean_num(100 - (100 / (1 + rs)))

                sma50 = clean_num(close.rolling(window=50).mean().iloc[-1])
                sma200 = clean_num(close.rolling(window=200).mean().iloc[-1])

                ema12 = close.ewm(span=12, adjust=False).mean()
                ema26 = close.ewm(span=26, adjust=False).mean()
                macd_line = ema12 - ema26
                signal_line = macd_line.ewm(span=9, adjust=False).mean()
                macd = clean_num(macd_line.iloc[-1])
                signal = clean_num(signal_line.iloc[-1])

                sma25 = close.rolling(window=25).mean()
                last_sma25 = clean_num(sma25.iloc[-1])
                last_close = clean_num(close.iloc[-1])
                if last_sma25 and last_close is not None:
                    kairi = clean_num(((last_close - last_sma25) / last_sma25) * 100)
    except Exception:
        pass

    current_price = clean_num(info.get('currentPrice') or info.get('regularMarketPrice'))
    dividend_yield = _extract_dividend_yield(info)

    def opt_num(key):
        val = clean_num(info.get(key))
        return val if val is not None else 'N/A'

    peg_val = clean_num(info.get('trailingPegRatio'))
    if peg_val is None:
        peg_val = clean_num(info.get('pegRatio'))

    return {
        'sector': info.get('sector') or 'N/A',
        'industry': info.get('industry') or 'N/A',
        'shortName': info.get('shortName') or info.get('longName') or symbol,
        'country': info.get('country') or 'N/A',
        'price': format_number(current_price),
        'marketCap': format_number(info.get('marketCap')),
        'enterpriseValue': format_number(info.get('enterpriseValue')),
        'targetMedianPrice': format_number(info.get('targetMedianPrice')),
        'currentPrice': current_price if current_price is not None else 'N/A',
        'recommendationKey': info.get('recommendationKey') or 'N/A',
        'recommendationMean': opt_num('recommendationMean'),
        'totalRevenue': format_number(info.get('totalRevenue')),
        'netIncomeToCommon': format_number(info.get('netIncomeToCommon')),
        'revenueGrowth': format_percentage(info.get('revenueGrowth')),
        'trailingEps': opt_num('trailingEps'),
        'fcfGrowth': format_percentage(info.get('freeCashflowGrowth')),
        'forwardEps': opt_num('forwardEps'),
        'trailingPE': opt_num('trailingPE'),
        'forwardPE': opt_num('forwardPE'),
        'enterpriseToEbitda': opt_num('enterpriseToEbitda'),
        'pegRatio': peg_val if peg_val is not None else 'N/A',
        'dividendRate': format_percentage(dividend_yield),
        'beta': opt_num('beta'),
        'totalCash': format_number(info.get('totalCash')),
        'totalDebt': format_number(info.get('totalDebt')),
        'sharesOutstanding': format_number(info.get('sharesOutstanding')),
        'freeCashflow': format_number(info.get('freeCashflow')),
        'earningsGrowth': format_percentage(info.get('earningsGrowth')),
        'roe': format_percentage(info.get('returnOnEquity')),
        'roa': format_percentage(info.get('returnOnAssets')),
        'roic': format_percentage(roic),
        'roce': format_percentage(roce),
        'grossMargin': format_percentage(info.get('grossMargins')),
        'operatingMargins': format_percentage(info.get('operatingMargins')),
        'profitMargins': format_percentage(info.get('profitMargins')),
        'effectiveTaxRate': opt_num('effectiveTaxRate'),
        'currentRatio': opt_num('currentRatio'),
        'debtToEquity': opt_num('debtToEquity'),
        'interestCoverage': opt_num('interestCoverage'),
        'quickRatio': opt_num('quickRatio'),
        'ebitdaMargins': format_percentage(info.get('ebitdaMargins')),
        'bookValue': book_value_share,
        'zmij': zmijewski,
        'sloan': sloan,
        'tobinQ': tobin_q,
        'mscore': mscore,
        'springate': springate,
        'rsi': rsi,
        'macd': macd,
        'sma50': sma50,
        'sma200': sma200,
        'kairi': kairi,
        'signal': signal,
        'partial_data': is_partial,
        'notice': (
            'O Yahoo Finance limitou temporariamente os dados fundamentais neste servidor; '
            'a mostrar cotação e indicadores técnicos.'
        ) if is_partial else None,
    }
