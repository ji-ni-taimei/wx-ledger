from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import os
from pathlib import Path
import tempfile

import pytest
from openpyxl import Workbook


# Tests that exercise the default application configuration must never open or
# migrate a user's real ledger.  Set this before test modules import ``app`` or
# ``ledger_app.db``, whose defaults are resolved at import time.
_TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="wx-ledger-tests-"))
os.environ["WX_LEDGER_DATA_DIR"] = str(_TEST_DATA_DIR)
for _unsafe_test_env in (
    "WX_LEDGER_DB_PATH",
    "WX_LEDGER_IMPORT_DIR",
    "WX_LEDGER_OUTPUT_DIR",
    "WX_LEDGER_MODEL_CONFIG",
    "WX_LEDGER_CATEGORY_CONFIG",
    "WX_LEDGER_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
    "SILICONFLOW_API_KEY",
):
    os.environ.pop(_unsafe_test_env, None)


BillFactory = Callable[..., Path]


@dataclass(frozen=True)
class SyntheticBillSet:
    """固定的公开测试账单，不含任何真实用户数据。"""

    combined: Path
    june: Path
    july: Path
    august: Path
    split: tuple[Path, ...]


SYNTHETIC_HEADERS = (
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


def _write_synthetic_workbook(
    path: Path,
    *,
    nickname: str,
    rows: Iterable[tuple[str, ...]],
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sheet1"
    sheet["A1"] = "微信支付账单明细（公开测试数据）"
    sheet["A2"] = f"微信昵称：[{nickname}]"
    for column, value in enumerate(SYNTHETIC_HEADERS, start=1):
        sheet.cell(row=9, column=column, value=value)
    for row_number, values in enumerate(rows, start=10):
        for column, value in enumerate(values, start=1):
            sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)
    workbook.close()
    return path


def build_synthetic_bills(root: Path) -> SyntheticBillSet:
    """Write deterministic multi-month bills into a caller-owned temporary directory."""
    root.mkdir(parents=True, exist_ok=True)

    def row(
        timestamp: str,
        transaction_type: str,
        counterparty: str,
        item: str,
        direction: str,
        amount: str,
        status: str,
        transaction_id: str,
        *,
        payment_method: str = "零钱",
        note: str = "",
    ) -> tuple[str, ...]:
        return (
            timestamp,
            transaction_type,
            counterparty,
            item,
            direction,
            amount,
            payment_method,
            status,
            transaction_id,
            f"merchant-{transaction_id}",
            note,
        )

    june_rows = (
        row(
            "2026-06-05 09:00:00",
            "转账",
            "合成付款方甲",
            "测试收入",
            "收入",
            "120.00",
            "已存入零钱",
            "synthetic-june-income",
        ),
        row(
            "2026-06-12 12:00:00",
            "商户消费",
            "合成商户甲",
            "测试大额支出",
            "支出",
            "150.00",
            "支付成功",
            "synthetic-june-expense",
        ),
        row(
            "2026-06-20 18:00:00",
            "商户消费",
            "合成商户甲",
            "测试退款",
            "收入",
            "20.00",
            "已全额退款",
            "synthetic-june-refund",
        ),
    )
    july_rows = (
        row(
            "2026-07-03 10:00:00",
            "转账",
            "合成付款方乙",
            "测试工资",
            "收入",
            "300.00",
            "已存入零钱",
            "synthetic-july-income",
        ),
        row(
            "2026-07-10 13:00:00",
            "商户消费",
            "合成商户乙",
            "测试日常支出",
            "支出",
            "80.00",
            "支付成功",
            "synthetic-july-expense-small",
        ),
        row(
            "2026-07-18 20:00:00",
            "商户消费",
            "合成商户乙",
            "测试大额支出",
            "支出",
            "130.00",
            "支付成功",
            "synthetic-july-expense-large",
        ),
        row(
            "2026-07-25 08:00:00",
            "转账",
            "合成付款方乙",
            "测试退款",
            "收入",
            "15.00",
            "已全额退款",
            "synthetic-july-refund",
        ),
    )
    august_rows = (
        row(
            "2026-08-02 11:00:00",
            "转账",
            "合成付款方丙",
            "测试奖金",
            "收入",
            "500.00",
            "已存入零钱",
            "synthetic-august-income",
        ),
        row(
            "2026-08-12 14:00:00",
            "商户消费",
            "合成商户丙",
            "测试大额支出",
            "支出",
            "200.00",
            "支付成功",
            "synthetic-august-expense",
        ),
        row(
            "2026-08-20 19:00:00",
            "商户消费",
            "合成商户丙",
            "测试小额支出",
            "支出",
            "25.00",
            "支付成功",
            "synthetic-august-expense-small",
        ),
    )
    combined_rows = june_rows + july_rows + august_rows
    combined = _write_synthetic_workbook(
        root / "synthetic-multi-month.xlsx", nickname="合成账本", rows=combined_rows
    )
    june = _write_synthetic_workbook(
        root / "synthetic-2026-06.xlsx", nickname="合成六月", rows=june_rows
    )
    july = _write_synthetic_workbook(
        root / "synthetic-2026-07.xlsx", nickname="合成七月", rows=july_rows
    )
    august = _write_synthetic_workbook(
        root / "synthetic-2026-08.xlsx", nickname="合成八月", rows=august_rows
    )
    split = tuple((june, july, august))
    return SyntheticBillSet(
        combined=combined,
        june=june,
        july=july,
        august=august,
        split=split,
    )


@pytest.fixture
def synthetic_bills(tmp_path: Path) -> SyntheticBillSet:
    return build_synthetic_bills(tmp_path / "synthetic-bills")


@pytest.fixture
def xlsx_bill(tmp_path: Path) -> BillFactory:
    def write_bill(
        filename: str,
        *,
        nickname: str | None = "账单甲",
        nickname_style: str = "labeled",
        preface_text: str | None = None,
        transaction_id: str | None = None,
        transaction_time: str = "2026-07-01 10:00:00",
    ) -> Path:
        path = tmp_path / filename
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Sheet1"
        sheet["A1"] = "微信支付账单明细"
        if nickname is not None:
            if nickname_style == "labeled":
                sheet["A2"] = f"微信昵称：[{nickname}]"
            elif nickname_style == "plain":
                sheet["A2"] = nickname
            elif nickname_style == "label-only":
                sheet["A2"] = "微信昵称："
            elif nickname_style == "empty-brackets":
                sheet["A2"] = "微信昵称：[]"
            else:
                raise ValueError(f"未知昵称样式: {nickname_style}")
        if preface_text is not None:
            sheet["A3"] = preface_text

        headers = (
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
        values = (
            transaction_time,
            "商户消费",
            "测试商户",
            "测试商品",
            "支出",
            "1.00",
            "零钱",
            "支付成功",
            transaction_id or f"tx-{path.stem}",
            "merchant-test",
            "",
        )
        for column, value in enumerate(headers, start=1):
            sheet.cell(row=9, column=column, value=value)
        for column, value in enumerate(values, start=1):
            sheet.cell(row=10, column=column, value=value)
        workbook.save(path)
        workbook.close()
        return path

    return write_bill
