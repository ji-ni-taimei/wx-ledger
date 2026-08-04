from __future__ import annotations

from collections.abc import Callable
import csv
from pathlib import Path

import pytest

from ledger_app import parse_bill


@pytest.mark.parametrize("nickname_style", ["labeled", "plain"])
def test_xlsx_parser_reads_labeled_and_plain_nickname_from_a2(
    xlsx_bill: Callable[..., Path], nickname_style: str
) -> None:
    bill = xlsx_bill(
        f"nickname-{nickname_style}.xlsx",
        nickname=" 账单甲 ",
        nickname_style=nickname_style,
    )

    parsed = parse_bill(bill)

    assert parsed.metadata["nickname"] == "账单甲"
    assert parsed.header_row == 9
    assert len(parsed.transactions) == 1


def test_xlsx_parser_omits_nickname_when_a2_is_missing(
    xlsx_bill: Callable[..., Path],
) -> None:
    bill = xlsx_bill("missing-nickname.xlsx", nickname=None)

    parsed = parse_bill(bill)

    assert "nickname" not in parsed.metadata
    assert len(parsed.transactions) == 1


@pytest.mark.parametrize("nickname_style", ["label-only", "empty-brackets"])
def test_xlsx_parser_does_not_infer_nickname_from_following_rows(
    xlsx_bill: Callable[..., Path], nickname_style: str
) -> None:
    bill = xlsx_bill(
        f"empty-{nickname_style}.xlsx",
        nickname="",
        nickname_style=nickname_style,
        preface_text="起始时间：[2026-07-01]",
    )

    parsed = parse_bill(bill)

    assert "nickname" not in parsed.metadata


def test_xlsx_parser_keeps_legacy_preface_fallback_when_a2_is_missing(
    xlsx_bill: Callable[..., Path],
) -> None:
    bill = xlsx_bill(
        "legacy-preface-nickname.xlsx",
        nickname=None,
        preface_text="微信昵称：[旧式昵称]",
    )

    parsed = parse_bill(bill)

    assert parsed.metadata["nickname"] == "旧式昵称"


def test_csv_parser_accepts_iso_datetime_without_pandas(tmp_path: Path) -> None:
    bill = tmp_path / "synthetic.csv"
    with bill.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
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
            ]
        )
        writer.writerow(
            [
                "2026-07-01T10:00:00+08:00",
                "商户消费",
                "合成商户",
                "合成商品",
                "支出",
                "1.00",
                "零钱",
                "支付成功",
                "synthetic-csv-1",
                "synthetic-merchant-1",
                "",
            ]
        )

    parsed = parse_bill(bill)

    assert len(parsed.transactions) == 1
    assert parsed.transactions[0].transaction_time.isoformat() == "2026-07-01T10:00:00"
