from __future__ import annotations

import csv
from pathlib import Path

import pytest

from app import create_app
from ledger_app import (
    create_person,
    get_receipt_rules,
    import_file,
    query_receipt_summary,
    query_transactions,
    set_receipt_override,
    update_receipt_rules,
)


HEADERS = (
    "交易时间",
    "交易类型",
    "交易对方",
    "商品",
    "收/支",
    "金额(元)",
    "支付方式",
    "当前状态",
    "交易单号",
    "商户单号",
    "备注",
)


ROWS = (
    ("2026-07-01 10:00:00", "转账", "付款方甲", "订单甲", "收入", "100.00", "/", "已存入零钱", "receipt-1", "/", ""),
    ("2026-07-01 11:00:00", "微信红包", "付款方乙", "订单乙", "收入", "50.00", "/", "已存入零钱", "receipt-2", "/", ""),
    ("2026-07-02 09:00:00", "群收款", "付款方甲", "订单丙", "收入", "30.00", "/", "已存入零钱", "receipt-3", "/", ""),
    ("2026-07-02 14:00:00", "其他/奖励", "付款方丙", "奖励", "收入", "20.00", "/", "已存入零钱", "income-other", "/", ""),
    ("2026-07-03 13:00:00", "未知类型", "付款方丁", "待确认", "收入", "8.00", "/", "已存入零钱", "income-unknown", "/", ""),
    ("2026-07-03 14:00:00", "转账", "/", "未注明付款方", "收入", "20.00", "/", "已存入零钱", "receipt-no-payer", "/", ""),
    ("2026-07-03 15:00:00", "转账", "收款方", "付款", "支出", "10.00", "零钱", "已转账", "expense-transfer", "/", ""),
    ("2026-07-03 16:00:00", "转账-退款", "付款方甲", "退款", "收入", "5.00", "/", "已全额退款", "income-refund", "/", ""),
)


def write_bill(path: Path) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(HEADERS)
        writer.writerows(ROWS)
    return path


def imported_bill(tmp_path: Path, *, person_name: str = "店主甲") -> tuple[Path, Path, int]:
    bill = write_bill(tmp_path / f"{person_name}.csv")
    database = tmp_path / "receipts.db"
    result = import_file(bill, database, person_name=person_name)
    return bill, database, int(result["person_id"])


def transaction_by_number(database: Path, transaction_number: str) -> dict:
    rows = query_transactions(database, {"search": transaction_number}, page_size=20)["items"]
    return next(row for row in rows if row["transaction_id"] == transaction_number)


def test_default_receipt_summary_uses_one_consistent_business_rule(tmp_path: Path) -> None:
    _bill, database, person_id = imported_bill(tmp_path)

    summary = query_receipt_summary(database, ["2026-07"], person_id)
    totals = summary["totals"]
    assert totals == {
        "receipt_cents": 20_000,
        "receipt_yuan": 200.0,
        "receipt_count": 4,
        "average_receipt_cents": 5_000,
        "average_receipt_yuan": 50.0,
        "max_receipt_cents": 10_000,
        "max_receipt_yuan": 100.0,
        "active_days": 3,
        "daily_average_cents": 6_667,
        "daily_average_yuan": 66.67,
    }
    assert [(row["date"], row["amount_cents"], row["transaction_count"]) for row in summary["days"]] == [
        ("2026-07-01", 15_000, 2),
        ("2026-07-02", 3_000, 1),
        ("2026-07-03", 2_000, 1),
    ]
    assert summary["months"] == [
        {"month": "2026-07", "amount_cents": 20_000, "amount_yuan": 200.0, "transaction_count": 4}
    ]
    counterparties = {row["label"]: row for row in summary["breakdowns"]["counterparty"]}
    assert counterparties["付款方甲"]["amount_cents"] == 13_000
    assert counterparties["未注明"]["amount_cents"] == 2_000
    assert len(summary["recent"]) <= 5
    assert summary["largest"][0]["transaction_id"] == "receipt-1"

    recognized = query_transactions(
        database,
        {"person_id": person_id, "month": "2026-07", "is_receipt": True},
        page_size=20,
    )
    assert recognized["total"] == totals["receipt_count"]
    assert all(row["receipt_override"] == "auto" and row["is_receipt"] for row in recognized["items"])


def test_person_rules_and_manual_overrides_have_clear_precedence(tmp_path: Path) -> None:
    _bill, database, person_id = imported_bill(tmp_path)
    rules = get_receipt_rules(database, person_id)
    by_type = {row["transaction_type"]: row for row in rules["items"]}
    assert by_type["转账"]["mode"] == "auto"
    assert by_type["转账"]["included"] is True
    assert by_type["其他/奖励"]["included"] is False

    updated = update_receipt_rules(
        database,
        person_id,
        [
            {"transaction_type": "微信红包", "mode": "exclude"},
            {"transaction_type": "其他/奖励", "mode": "include"},
        ],
    )
    updated_types = {row["transaction_type"]: row for row in updated["items"]}
    assert updated_types["微信红包"]["mode"] == "exclude"
    assert updated_types["其他/奖励"]["mode"] == "include"
    assert query_receipt_summary(database, ["2026-07"], person_id)["totals"]["receipt_cents"] == 17_000

    unknown = transaction_by_number(database, "income-unknown")
    included = set_receipt_override(database, unknown["id"], "include")
    assert included["receipt_override"] == "include"
    assert included["is_receipt"] is True
    assert query_receipt_summary(database, ["2026-07"], person_id)["totals"]["receipt_cents"] == 17_800

    first = transaction_by_number(database, "receipt-1")
    excluded = set_receipt_override(database, first["id"], "exclude")
    assert excluded["is_receipt"] is False
    restored = set_receipt_override(database, first["id"], "auto")
    assert restored["is_receipt"] is True

    expense = transaction_by_number(database, "expense-transfer")
    refund = transaction_by_number(database, "income-refund")
    with pytest.raises(ValueError, match="支出|收入"):
        set_receipt_override(database, expense["id"], "include")
    with pytest.raises(ValueError, match="退款"):
        set_receipt_override(database, refund["id"], "include")


def test_receipt_overrides_survive_reimport_and_stay_scoped_by_person(tmp_path: Path) -> None:
    bill, database, first_person_id = imported_bill(tmp_path, person_name="店主甲")
    first = transaction_by_number(database, "receipt-1")
    set_receipt_override(database, first["id"], "exclude")
    import_file(bill, database, person_id=first_person_id)
    assert transaction_by_number(database, "receipt-1")["receipt_override"] == "exclude"

    second = import_file(bill, database, person_name="店主乙")
    second_person_id = int(second["person_id"])
    assert query_receipt_summary(database, ["2026-07"], first_person_id)["totals"]["receipt_cents"] == 10_000
    assert query_receipt_summary(database, ["2026-07"], second_person_id)["totals"]["receipt_cents"] == 20_000


def test_receipt_apis_validate_scope_and_exports_match_recognized_rows(tmp_path: Path) -> None:
    _bill, database, person_id = imported_bill(tmp_path)
    app = create_app(
        {
            "TESTING": True,
            "DB_PATH": database,
            "IMPORT_DIR": tmp_path / "imports",
            "OUTPUT_DIR": tmp_path / "output",
        }
    )
    client = app.test_client()

    assert client.get("/api/receipts/summary?month=2026-07").status_code == 400
    summary_response = client.get(f"/api/receipts/summary?person_id={person_id}&month=2026-07")
    assert summary_response.status_code == 200
    assert summary_response.get_json()["totals"]["receipt_count"] == 4

    rules_response = client.patch(
        f"/api/persons/{person_id}/receipt-rules",
        json={"rules": [{"transaction_type": "其他/奖励", "mode": "include"}]},
    )
    assert rules_response.status_code == 200
    assert next(
        row for row in rules_response.get_json()["items"] if row["transaction_type"] == "其他/奖励"
    )["included"] is True

    unknown = transaction_by_number(database, "income-unknown")
    override_response = client.patch(
        f"/api/transactions/{unknown['id']}/receipt",
        json={"receipt_override": "include"},
    )
    assert override_response.status_code == 200
    assert override_response.get_json()["is_receipt"] is True

    expected = client.get(
        f"/api/transactions?person_id={person_id}&month=2026-07&is_receipt=true&page_size=100"
    ).get_json()
    csv_response = client.get(
        f"/api/export/receipts/csv?person_id={person_id}&month=2026-07"
    )
    assert csv_response.status_code == 200
    csv_rows = list(csv.DictReader(csv_response.data.decode("utf-8-sig").splitlines()))
    assert len(csv_rows) == expected["total"]
    assert {row["交易单号"] for row in csv_rows} == {
        row["transaction_id"] for row in expected["items"]
    }

    html_response = client.get(
        f"/api/export/receipts/html?person_id={person_id}&month=2026-07"
    )
    assert html_response.status_code == 200
    html = html_response.data.decode("utf-8")
    assert "已认定收款总额" in html
    assert "付款方排行" in html
    assert "AI 资金规划" not in html


def test_receipt_rule_and_override_apis_reject_invalid_values(tmp_path: Path) -> None:
    _bill, database, person_id = imported_bill(tmp_path)
    app = create_app(
        {
            "TESTING": True,
            "DB_PATH": database,
            "IMPORT_DIR": tmp_path / "imports",
            "OUTPUT_DIR": tmp_path / "output",
        }
    )
    client = app.test_client()

    assert client.get("/api/receipts/summary?person_id=999999").status_code == 400
    assert client.patch(
        f"/api/persons/{person_id}/receipt-rules",
        json={"rules": [{"transaction_type": "转账", "mode": "maybe"}]},
    ).status_code == 400
    transaction = transaction_by_number(database, "receipt-1")
    assert client.patch(
        f"/api/transactions/{transaction['id']}/receipt",
        json={"receipt_override": "maybe"},
    ).status_code == 400
    assert client.patch(
        "/api/transactions/999999/receipt",
        json={"receipt_override": "auto"},
    ).status_code == 404


def test_empty_receipt_summary_is_zeroed(tmp_path: Path) -> None:
    database = tmp_path / "empty.db"
    person = create_person(database, "空账户")

    summary = query_receipt_summary(database, None, person["id"])

    assert summary["totals"]["receipt_cents"] == 0
    assert summary["totals"]["receipt_count"] == 0
    assert summary["totals"]["average_receipt_cents"] == 0
    assert summary["totals"]["daily_average_cents"] == 0
    assert summary["days"] == []
    assert summary["months"] == []
