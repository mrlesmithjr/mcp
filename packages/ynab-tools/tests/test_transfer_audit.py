"""Tests for the read-only missing-transfer audit (ynab transfers --audit).

A "missing transfer" is money moved between two of the user's own accounts but recorded
as an ordinary outflow in one account and an inflow in the other. Amount matches alone are
weak evidence - reimbursements and coincidental refunds match too - so only pairs whose
payee/memo text points at a transfer are flagged.
"""

from datetime import datetime, timedelta
from unittest.mock import patch

from ynab_tools.db import get_connection as _real_get_connection
from ynab_tools.db import init_db
from ynab_tools.reports.transactions import _conversion_impact, find_missing_transfers, run_transfer_audit

SINCE = "2000-01-01"


def _day(offset: int) -> str:
    return (datetime.now() - timedelta(days=30) + timedelta(days=offset)).strftime("%Y-%m-%d")


def _insert_txn(conn, txn_id, account, date, amount, payee, category, transfer_account_id=None, memo=None):
    account_name = conn.execute("SELECT name FROM accounts WHERE id = ?", (account,)).fetchone()[0]
    conn.execute(
        """
        INSERT INTO transactions
        (id, date, amount, memo, cleared, approved, account_id, account_name,
         payee_id, payee_name, category_id, category_name, transfer_account_id,
         import_payee_name, import_payee_name_original, deleted)
        VALUES (?, ?, ?, ?, 'cleared', 1, ?, ?, NULL, ?, NULL, ?, ?, NULL, NULL, 0)
        """,
        (txn_id, date, amount, memo, account, account_name, payee, category, transfer_account_id),
    )


def _setup_db(tmp_path):
    conn = _real_get_connection(tmp_path / "test.db")
    init_db(conn)
    for acct_id, name, on_budget in (
        ("chk", "Bank Checking – 1111", 1),
        ("sav", "Bank Savings – 2222", 1),
        ("card", "Rewards Card", 1),
        ("ira", "Brokerage IRA", 0),
    ):
        conn.execute(
            "INSERT INTO accounts (id, name, type, on_budget, closed, deleted, balance) VALUES (?, ?, 'x', ?, 0, 0, 0)",
            (acct_id, name, on_budget),
        )
    return conn


class TestFindMissingTransfers:
    def test_to_from_pair_naming_other_account_is_flagged(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "chk", _day(0), -500.00, "To Savings - 2222", "Savings")
        _insert_txn(conn, "i1", "sav", _day(0), 500.00, "From Checking - 1111", "Savings")
        likely, amount_only = find_missing_transfers(conn, SINCE)
        assert [(c["out"]["id"], c["in"]["id"]) for c in likely] == [("o1", "i1")]
        assert "names other account" in likely[0]["reasons"]
        assert amount_only == []

    def test_reimbursement_with_matching_amount_is_not_flagged(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "card", _day(0), -73.17, "Homegoods", "Person A: Reimbursables")
        _insert_txn(conn, "i1", "chk", _day(2), 73.17, "Person A", "Person A: Reimbursables")
        likely, amount_only = find_missing_transfers(conn, SINCE)
        assert likely == []
        assert [(c["out"]["id"], c["in"]["id"]) for c in amount_only] == [("o1", "i1")]

    def test_vendor_name_containing_transfer_is_not_evidence(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "card", _day(0), -46.99, "SP READY2TRANSFERDTF", "Supplies")
        _insert_txn(conn, "i1", "chk", _day(0), 46.99, "Customer", "Inflow: Ready to Assign")
        likely, _ = find_missing_transfers(conn, SINCE)
        assert likely == []

    def test_existing_transfers_and_same_account_rows_are_ignored(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "chk", _day(0), -100.00, "Transfer : Bank Savings – 2222", None, "sav")
        _insert_txn(conn, "i1", "sav", _day(0), 100.00, "Transfer : Bank Checking – 1111", None, "chk")
        _insert_txn(conn, "o2", "chk", _day(1), -40.00, "Transfer fee", "Fees")
        _insert_txn(conn, "i2", "chk", _day(1), 40.00, "Transfer fee refund", "Fees")
        likely, amount_only = find_missing_transfers(conn, SINCE)
        assert likely == [] and amount_only == []

    def test_pairs_more_than_three_days_apart_are_not_matched(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "chk", _day(0), -250.00, "To Savings", "Savings")
        _insert_txn(conn, "i1", "sav", _day(4), 250.00, "From Checking", "Savings")
        likely, amount_only = find_missing_transfers(conn, SINCE)
        assert likely == [] and amount_only == []

    def test_each_row_is_used_once_and_closest_date_wins(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "chk", _day(0), -100.00, "To Savings", "Savings")
        _insert_txn(conn, "o2", "chk", _day(2), -100.00, "To Savings", "Savings")
        _insert_txn(conn, "i1", "sav", _day(2), 100.00, "From Checking", "Savings")
        _insert_txn(conn, "i2", "sav", _day(0), 100.00, "From Checking", "Savings")
        likely, _ = find_missing_transfers(conn, SINCE)
        assert sorted((c["out"]["id"], c["in"]["id"]) for c in likely) == [("o1", "i2"), ("o2", "i1")]


class TestConversionImpact:
    def test_same_category_on_both_sides_cancels_out(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "sav", _day(0), -800.00, "To Checking - 1111", "Inflow: Ready to Assign")
        _insert_txn(conn, "i1", "chk", _day(0), 800.00, "From Savings - 2222", "Inflow: Ready to Assign")
        likely, _ = find_missing_transfers(conn, SINCE)
        assert _conversion_impact(likely) == {}

    def test_different_categories_move_money_between_them(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "sav", _day(0), -282.20, "To Checking - 1111", "Savings")
        _insert_txn(conn, "i1", "chk", _day(0), 282.20, "From Savings - 2222", "Inflow: Ready to Assign")
        likely, _ = find_missing_transfers(conn, SINCE)
        assert _conversion_impact(likely) == {"Savings": 282.20, "Inflow: Ready to Assign": -282.20}

    def test_transfer_to_tracking_account_has_no_category_impact(self, tmp_path):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "chk", _day(0), -8000.00, "Transfer to IRA", "Investments")
        _insert_txn(conn, "i1", "ira", _day(0), 8000.00, "Contribution", None)
        likely, _ = find_missing_transfers(conn, SINCE)
        assert len(likely) == 1
        assert _conversion_impact(likely) == {}


class TestRunTransferAudit:
    def _run(self, tmp_path, capsys, **kwargs):
        with patch(
            "ynab_tools.reports.transactions.get_connection",
            side_effect=lambda: _real_get_connection(tmp_path / "test.db"),
        ):
            run_transfer_audit(**kwargs)
        return capsys.readouterr().out

    def test_report_lists_likely_pairs_and_impact(self, tmp_path, capsys):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "sav", _day(0), -282.20, "To Checking - 1111", "Savings")
        _insert_txn(conn, "i1", "chk", _day(0), 282.20, "From Savings - 2222", "Inflow: Ready to Assign")
        conn.commit()
        conn.close()
        out = self._run(tmp_path, capsys)
        assert "Likely missing transfers: 1 pairs" in out
        assert "Savings" in out and "+$282.20" in out

    def test_amount_only_matches_listed_only_with_show_all(self, tmp_path, capsys):
        conn = _setup_db(tmp_path)
        _insert_txn(conn, "o1", "card", _day(0), -73.17, "Homegoods", "Person A: Reimbursables")
        _insert_txn(conn, "i1", "chk", _day(1), 73.17, "Person A", "Person A: Reimbursables")
        conn.commit()
        conn.close()
        assert "Homegoods" not in self._run(tmp_path, capsys)
        assert "Homegoods" in self._run(tmp_path, capsys, show_all=True)
