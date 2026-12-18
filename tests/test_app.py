"""Suite de testes unitários e de integração do PortfolioManager (stdlib unittest).

Usa uma base de dados SQLite temporária e mocks de rede (nunca toca na BD local nem no Yahoo).
"""

import io
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd

_TMP_DIR = tempfile.TemporaryDirectory()
_TMP_DB = os.path.join(_TMP_DIR.name, "test_portfolio.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["SECRET_KEY"] = "test-secret-key"
os.environ["ADMIN_USER"] = "admin"
os.environ["ADMIN_PASS"] = "testpass123"
os.environ.pop("RENDER", None)
os.environ.pop("ALERT_CRON_TOKEN", None)

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import app as pm  # noqa: E402
from t212_importer import parse_t212_csv_texts  # noqa: E402


def _make_hist_df(pairs):
    idx = pd.to_datetime([datetime(d.year, d.month, d.day, tzinfo=timezone.utc) for d, _ in pairs])
    return pd.DataFrame({"Close": [v for _, v in pairs]}, index=idx), {}


CSV_HEADER = (
    "Action,Time (UTC),ISIN,Ticker,Name,Notes,ID,No. of shares,Price / share,"
    "Currency (Price / share),Exchange rate,Result,Currency (Result),Total,"
    "Currency (Total),Withholding tax,Currency (Withholding tax),"
    "Currency conversion from amount,Currency (Currency conversion from amount),"
    "Currency conversion to amount,Currency (Currency conversion to amount),"
    "Currency conversion fee,Currency (Currency conversion fee)\n"
)


def tearDownModule():
    _TMP_DIR.cleanup()


class PortfolioManagerTests(unittest.TestCase):
    def setUp(self):
        pm._PRICE_CACHE.clear()
        self.app_ctx = pm.app.app_context()
        self.app_ctx.push()
        pm.db.drop_all()
        pm.db.create_all()
        u = pm.User(username="admin")
        u.set_password("testpass123")
        pm.db.session.add(u)
        pm.db.session.commit()
        self.client = pm.app.test_client()

    def tearDown(self):
        pm.db.session.remove()
        pm.db.engine.dispose()
        self.app_ctx.pop()

    def _login(self):
        r = self.client.post(
            "/login",
            data={"username": "admin", "password": "testpass123"},
            follow_redirects=False,
        )
        self.assertIn(r.status_code, (302, 303))

    def test_health_exposes_db_backend_without_secrets(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["db_backend"], "sqlite")
        self.assertFalse(body["persistent_db"])
        self.assertNotIn("sqlite://", str(body))

    def test_unauthorized_redirects_html_and_401_api(self):
        r_html = self.client.get("/analytics", follow_redirects=False)
        self.assertEqual(r_html.status_code, 302)
        self.assertIn("/login", r_html.headers.get("Location", ""))
        r_api = self.client.get("/api/analytics/irs")
        self.assertEqual(r_api.status_code, 401)

    def test_calculate_xirr_cases(self):
        # 100€ -> 110€ exatamente 1 ano (365 dias, ano não bissexto) depois -> 10.00%
        flows = [(datetime(2023, 1, 1), -100.0), (datetime(2024, 1, 1), 110.0)]
        x = pm.calculate_xirr(flows)
        self.assertIsNotNone(x)
        self.assertAlmostEqual(x, 10.0, places=2)
        # Fluxo desordenado deve dar igual
        self.assertEqual(x, pm.calculate_xirr(list(reversed(flows))))
        # Perda de 50% em 365 dias
        self.assertAlmostEqual(
            pm.calculate_xirr([(datetime(2023, 1, 1), -100.0), (datetime(2024, 1, 1), 50.0)]),
            -50.0,
            places=2,
        )
        # Inválidos / insuficientes
        self.assertIsNone(pm.calculate_xirr([]))
        self.assertIsNone(pm.calculate_xirr([(datetime(2024, 1, 1), -100.0)]))
        self.assertIsNone(pm.calculate_xirr([(datetime(2024, 1, 1), -100.0), (datetime(2024, 1, 1), 120.0)]))

    def test_t212_parser_and_dedup(self):
        csv_text = CSV_HEADER + (
            "Deposit,2024-01-02 10:00:00,,,,Bank,ID1,,,,,,,1000,EUR,,,,,,,,\n"
            "Deposit,2024-01-02 10:00:00,,,,Bank,ID1,,,,,,,1000,EUR,,,,,,,,\n"
            "Market buy,2024-01-03 14:30:00,US5949181045,MSFT,Microsoft,,ID2,10,50,USD,1.10,,,500,USD,,,,,,,,\n"
            "Market sell,2024-07-01 15:00:00,US5949181045,MSFT,Microsoft,,ID3,4,100,USD,1.08,200,USD,400,USD,,,,,,,,\n"
            "Dividend (Dividend),2024-09-15 12:00:00,US5949181045,MSFT,Microsoft,,ID4,,,,,,,10,EUR,1.50,USD,,,,,,\n"
            "Interest on cash,2024-10-01 08:00:00,,,,,ID5,,,,,,,5.25,EUR,,,,,,,,\n"
            "Lending interest,2024-10-05 08:00:00,,,,,ID6,,,,,,,2.00,USD,,,,,,,,\n"
            "ADR Fee,2024-10-10 08:00:00,US8740391003,TSM,TSMC,,ID7,,,,,,,-0.25,USD,,,,,,,,\n"
            "Withdrawal,2024-11-01 09:00:00,,,,,ID8,,,,,,,-100,EUR,,,,,,,,\n"
        )
        parsed = parse_t212_csv_texts([csv_text], pm.clean_symbol)
        self.assertEqual(parsed["summary"]["cashflows_count"], 2)  # duplicado ID1 ignorado
        self.assertEqual(parsed["summary"]["transactions_count"], 2)
        self.assertEqual(parsed["summary"]["stocks_count"], 1)
        self.assertAlmostEqual(parsed["stocks"][0]["quantity"], 6.0)
        self.assertAlmostEqual(parsed["stocks"][0]["purchase_price"], 50.0)
        self.assertEqual(parsed["summary"]["income_events_count"], 5)
        self.assertAlmostEqual(parsed["summary"]["net_deposited_eur"], 900.0)

        with self.assertRaises(ValueError):
            parse_t212_csv_texts(["ColA,ColB\n1,2\n"], pm.clean_symbol)

    def test_import_t212_replace_and_incremental_merge(self):
        self._login()
        csv_part1 = CSV_HEADER + (
            "Deposit,2024-01-02 10:00:00,,,,,A1,,,,,,,1000,EUR,,,,,,,,\n"
            "Market buy,2024-01-03 14:30:00,US0378331005,AAPL,Apple,,A2,10,100,USD,1.10,,,1000,USD,,,,,,,,\n"
            "Dividend (Dividend),2024-05-01 12:00:00,US0378331005,AAPL,Apple,,A3,,,,,,,5,EUR,0.75,USD,,,,,,\n"
        )
        r1 = self.client.post(
            "/api/import_t212",
            data={"mode": "replace", "files": (io.BytesIO(csv_part1.encode("utf-8")), "2024.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(pm.Stock.query.count(), 1)
        self.assertEqual(pm.Transaction.query.count(), 1)

        # Merge com linhas repetidas + 1 nova compra + 1 novo depósito + 1 dividendo
        csv_part2 = CSV_HEADER + (
            "Deposit,2024-01-02 10:00:00,,,,,A1,,,,,,,1000,EUR,,,,,,,,\n"
            "Market buy,2024-01-03 14:30:00,US0378331005,AAPL,Apple,,A2,10,100,USD,1.10,,,1000,USD,,,,,,,,\n"
            "Market buy,2025-01-10 14:30:00,US0378331005,AAPL,Apple,,B1,5,200,USD,1.05,,,1000,USD,,,,,,,,\n"
            "Deposit,2025-01-09 10:00:00,,,,,B2,,,,,,,500,EUR,,,,,,,,\n"
            "Dividend (Dividend),2025-02-01 12:00:00,US0378331005,AAPL,Apple,,B3,,,,,,,8,EUR,1.20,USD,,,,,,\n"
        )
        # Preview primeiro
        r_prev = self.client.post(
            "/api/import_t212",
            data={"mode": "merge", "preview": "1", "files": (io.BytesIO(csv_part2.encode("utf-8")), "2025.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_prev.status_code, 200)
        prev_s = r_prev.get_json()["summary"]
        self.assertEqual(prev_s["added_transactions"], 1)
        self.assertEqual(prev_s["added_cashflows"], 1)
        self.assertEqual(prev_s["added_income_events"], 1)
        self.assertEqual(prev_s["skipped_duplicates"], 2)
        self.assertEqual(pm.Transaction.query.count(), 1)  # preview não grava

        # Aplicar merge
        r2 = self.client.post(
            "/api/import_t212",
            data={"mode": "merge", "files": (io.BytesIO(csv_part2.encode("utf-8")), "2025.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(pm.Transaction.query.count(), 2)
        self.assertEqual(pm.CashFlow.query.count(), 2)
        self.assertEqual(pm.IncomeEvent.query.count(), 2)
        aapl = pm.Stock.query.filter_by(symbol="AAPL").first()
        self.assertAlmostEqual(aapl.quantity, 15.0)
        self.assertAlmostEqual(aapl.purchase_price, (1000.0 + 1000.0) / 15.0, places=3)

        # Re-subir o mesmo ficheiro em merge deve ignorar 100% dos duplicados
        r3 = self.client.post(
            "/api/import_t212",
            data={"mode": "merge", "files": (io.BytesIO(csv_part2.encode("utf-8")), "2025.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r3.status_code, 200)
        s3 = r3.get_json()["imported"]
        self.assertEqual(s3["added_transactions"], 0)
        self.assertEqual(s3["added_cashflows"], 0)
        self.assertEqual(s3["added_income_events"], 0)
        self.assertEqual(s3["skipped_duplicates"], 5)

    def test_irs_historical_fx_and_csv_export(self):
        self._login()
        pm.db.session.add_all([
            pm.IncomeEvent(event_type="mais_valia", symbol="NVDA", amount=110.0, currency="USD", date=datetime(2024, 6, 1)),
            pm.IncomeEvent(event_type="mais_valia", symbol="META", amount=100.0, currency="USD", date=datetime(2025, 6, 1)),
            pm.IncomeEvent(event_type="taxa_adr", symbol="TSM", amount=0.50, currency="USD", date=datetime(2025, 6, 1)),
        ])
        pm.db.session.commit()

        fx_hist = _make_hist_df([(date(2024, 5, 31), 1.10), (date(2025, 5, 30), 1.00)])
        with patch.object(pm, "fetch_latest_price", return_value=1.25), \
             patch.object(pm, "fetch_history_df", return_value=fx_hist):
            r = self.client.get("/api/analytics/irs")
            self.assertEqual(r.status_code, 200)
            d = r.get_json()
            self.assertEqual(d["fx_mode"], "historical")
            # 110 USD / 1.10 = 100 EUR (2024); 100 USD / 1.00 = 100 EUR (2025); ADR -0.50 USD / 1.00 = -0.50 EUR
            self.assertAlmostEqual(d["totals"]["net_realized_eur"], 200.0, places=2)
            self.assertAlmostEqual(d["totals"]["adr_fees_eur"], -0.50, places=2)
            self.assertAlmostEqual(d["totals"]["total_eur"], 199.50, places=2)

            r_csv = self.client.get("/export/irs?year=2024")
            self.assertEqual(r_csv.status_code, 200)
            lines = r_csv.data.decode("utf-8-sig").strip().splitlines()
            self.assertIn("EURUSD_Historico,Valor_EUR_Est", lines[0])
            self.assertEqual(len(lines), 2)
            self.assertIn(",1.1,100.0,", lines[1])

    def test_benchmark_daily_snapshot_and_backup_roundtrip(self):
        self._login()
        pm.db.session.add(pm.Stock(symbol="NVDA", quantity=10, purchase_price=100.0))
        pm.db.session.add(pm.CashFlow(action="deposito", amount=1000.0, currency="EUR", date=datetime(2024, 1, 2)))
        pm.db.session.add(pm.DailySnapshot(
            date=date(2024, 6, 30),
            portfolio_value_usd=1200.0,
            total_account_value_eur=1120.0,
            net_deposited_eur=1000.0,
            xirr_pct=25.0,
            eurusd_rate=1.07,
        ))
        pm.db.session.commit()

        sp_hist = _make_hist_df([
            (date(2024, 1, 2), 4700.0),
            (date(2024, 6, 28), 5400.0),
            (date(2025, 1, 2), 5900.0),
        ])

        def fake_price(sym):
            return 1.10 if sym == "EURUSD=X" else 150.0

        with patch.object(pm, "fetch_latest_price", side_effect=fake_price), \
             patch.object(pm, "fetch_history_df", return_value=sp_hist):
            r = self.client.get("/api/analytics/benchmark")
            self.assertEqual(r.status_code, 200)
            bm = r.get_json()
            self.assertTrue(bm["has_benchmark"])
            self.assertGreaterEqual(len(bm["snapshots"]), 2)  # 2024-06-30 + hoje
            self.assertEqual(len(bm["your_account_series"]), len(bm["dates"]))
            self.assertIsNotNone(bm["your_account_series"][-1])

        # Backup & restore preserva daily_snapshots
        r_bak = self.client.get("/api/backup")
        self.assertEqual(r_bak.status_code, 200)
        payload = r_bak.get_json()
        self.assertEqual(payload["version"], 2)
        self.assertGreaterEqual(len(payload["daily_snapshots"]), 2)
        payload["mode"] = "replace"
        r_res = self.client.post("/api/restore", json=payload)
        self.assertEqual(r_res.status_code, 200)
        self.assertEqual(r_res.get_json()["imported"]["daily_snapshots"], len(payload["daily_snapshots"]))

    def test_sectors_and_shared_price_cache(self):
        self._login()
        pm.db.session.add(pm.Stock(symbol="NVDA", quantity=2, purchase_price=100.0))
        pm.db.session.commit()

        mock_price = MagicMock(return_value=140.0)
        mock_search = MagicMock(return_value=[{"symbol": "NVDA", "sector": "Technology", "industry": "Semiconductors"}])

        with patch.object(pm, "fetch_latest_price", mock_price), \
             patch.object(pm, "search_yahoo_symbols", mock_search):
            r1 = self.client.get("/api/analytics/sectors")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.get_json()["fetched_count"], 1)
            self.assertEqual(mock_price.call_count, 1)

            # Simular outro worker limpando memória: PriceCache em BD deve servir o preço!
            pm._PRICE_CACHE.clear()
            r2 = self.client.get("/api/analytics/sectors")
            self.assertEqual(r2.status_code, 200)
            d2 = r2.get_json()
            self.assertEqual(d2["fetched_count"], 0)
            self.assertEqual(d2["cached_count"], 1)
            self.assertEqual(mock_price.call_count, 1)  # 0 chamadas extra à rede!

    def test_alerts_channels_cron_and_webhook(self):
        self._login()
        pm.db.session.add(pm.PriceAlert(symbol="NVDA", target_price=120.0, direction="above", active=True))
        pm.db.session.commit()

        # Sem token configurado -> 403
        r_no_tok = self.client.post("/api/alerts/check_cron")
        self.assertEqual(r_no_tok.status_code, 403)

        mock_post = MagicMock(return_value=MagicMock(ok=True, status_code=200))
        with patch.dict(os.environ, {"ALERT_CRON_TOKEN": "secret-cron-99", "ALERT_WEBHOOK_URL": "https://example.test/hook"}), \
             patch.object(pm, "fetch_latest_price", return_value=135.0), \
             patch.object(pm.http_requests, "post", mock_post):
            r_ch = self.client.get("/api/alerts/channels")
            self.assertEqual(r_ch.status_code, 200)
            self.assertTrue(r_ch.get_json()["webhook"])
            self.assertTrue(r_ch.get_json()["cron_enabled"])
            self.assertFalse(r_ch.get_json()["telegram"])

            r_bad = self.client.post("/api/alerts/check_cron", headers={"X-Cron-Token": "wrong"})
            self.assertEqual(r_bad.status_code, 403)

            r_ok = self.client.post("/api/alerts/check_cron", headers={"X-Cron-Token": "secret-cron-99"})
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.get_json()["triggered_count"], 1)
            mock_post.assert_called_once()
            self.assertFalse(pm.PriceAlert.query.first().active)


if __name__ == "__main__":
    unittest.main()
