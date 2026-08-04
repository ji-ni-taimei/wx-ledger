"""Parsers for WeChat Pay exported transaction files."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from openpyxl import load_workbook


CANONICAL_HEADERS = (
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

_REQUIRED_HEADERS = {"交易时间", "交易类型", "交易对方", "收/支", "金额(元)"}
_HEADER_ALIASES = {
    "交易时间": "交易时间",
    "交易类型": "交易类型",
    "交易对方": "交易对方",
    "商品": "商品",
    "商品说明": "商品",
    "收/支": "收/支",
    "收支": "收/支",
    "金额(元)": "金额(元)",
    "金额（元）": "金额(元)",
    "金额": "金额(元)",
    "支付方式": "支付方式",
    "当前状态": "当前状态",
    "交易状态": "当前状态",
    "交易单号": "交易单号",
    "商户单号": "商户单号",
    "备注": "备注",
}
SUPPORTED_SUFFIXES = {".xlsx", ".csv", ".tsv"}


class BillParseError(ValueError):
    """Raised when a source file is not a recognizable WeChat bill."""


@dataclass(frozen=True)
class ParsedTransaction:
    transaction_time: datetime
    transaction_type: str
    counterparty: str
    item: str
    direction: str
    amount_cents: int
    payment_method: str
    status: str
    transaction_id: str
    merchant_id: str
    note: str
    source_row: int

    @property
    def month(self) -> str:
        return self.transaction_time.strftime("%Y-%m")


@dataclass(frozen=True)
class ParsedBill:
    path: Path
    transactions: tuple[ParsedTransaction, ...]
    metadata: dict[str, Any]
    header_row: int
    sheet_name: str | None = None


def _clean_header(value: Any) -> str:
    text = _to_text(value).replace("\ufeff", "").strip()
    text = re.sub(r"\s+", "", text)
    return _HEADER_ALIASES.get(text, text)


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return format(value, ".0f")
        return format(value, ".15g")
    return str(value).strip()


def amount_to_cents(value: Any) -> int:
    """Convert an exported yuan value to integer cents without float math."""
    if value is None or _to_text(value) in {"", "/", "-"}:
        raise BillParseError("交易金额为空")
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, float):
        amount = Decimal(str(value))
    else:
        cleaned = _to_text(value)
        cleaned = cleaned.replace(",", "").replace("￥", "").replace("¥", "")
        cleaned = re.sub(r"\s*元\s*$", "", cleaned).strip()
        try:
            amount = Decimal(cleaned)
        except InvalidOperation as exc:
            raise BillParseError(f"无法解析交易金额: {value!r}") from exc
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = _to_text(value)
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        return datetime.fromisoformat(normalized).replace(tzinfo=None)
    except ValueError as exc:
        raise BillParseError(f"无法解析交易时间: {value!r}") from exc


def _find_header(rows: Sequence[Sequence[Any]]) -> tuple[int, dict[str, int]]:
    for index, row in enumerate(rows):
        mapping: dict[str, int] = {}
        for column, value in enumerate(row):
            header = _clean_header(value)
            if header in CANONICAL_HEADERS and header not in mapping:
                mapping[header] = column
        if _REQUIRED_HEADERS.issubset(mapping):
            return index, mapping
    raise BillParseError("未找到微信账单明细表头")


def _extract_metadata(rows: Sequence[Sequence[Any]], header_index: int) -> dict[str, Any]:
    text_lines = [" ".join(_to_text(value) for value in row if _to_text(value)) for row in rows[:header_index]]
    joined = "\n".join(text_lines)
    metadata: dict[str, Any] = {"timezone": "UTC+08:00"}
    patterns = {
        "nickname": r"微信昵称[：:][ \t]*[\[【]?([^\]】\n]+)",
        "export_type": r"导出类型[：:]\s*[\[【]?([^\]】\n]+)",
        "exported_at": r"导出时间[：:]\s*[\[【]?([^\]】\n]+)",
        "record_count": r"共\s*(\d+)\s*笔记录",
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, joined)
        if match:
            value: Any = match.group(1).strip()
            metadata[key] = int(value) if key == "record_count" else value
    period = re.search(
        r"起始时间[：:]\s*[\[【]?([^\]】\n]+)[\]】]?\s*终止时间[：:]\s*[\[【]?([^\]】\n]+)",
        joined,
    )
    if period:
        metadata["period_start"] = period.group(1).strip()
        metadata["period_end"] = period.group(2).strip()
    return metadata


def _nickname_from_a2(rows: Sequence[Sequence[Any]]) -> tuple[bool, str]:
    if len(rows) < 2 or not rows[1]:
        return False, ""
    text = _to_text(rows[1][0]).strip()
    if not text:
        return False, ""
    match = re.match(r"^微信昵称[：:][ \t]*(.*)$", text)
    if match:
        text = match.group(1).strip()
    elif text in {"微信昵称", "微信昵称：", "微信昵称:"}:
        return True, ""
    return True, text.strip("[]【】").strip()


def _record_from_row(row: Sequence[Any], mapping: dict[str, int], row_number: int) -> ParsedTransaction | None:
    def value(header: str) -> Any:
        column = mapping.get(header)
        return row[column] if column is not None and column < len(row) else None

    time_value = value("交易时间")
    if _to_text(time_value) in {"", "/"}:
        return None
    try:
        return ParsedTransaction(
            transaction_time=_parse_datetime(time_value),
            transaction_type=_to_text(value("交易类型")),
            counterparty=_to_text(value("交易对方")),
            item=_to_text(value("商品")),
            direction=_to_text(value("收/支")),
            amount_cents=amount_to_cents(value("金额(元)")),
            payment_method=_to_text(value("支付方式")),
            status=_to_text(value("当前状态")),
            transaction_id=_to_text(value("交易单号")),
            merchant_id=_to_text(value("商户单号")),
            note=_to_text(value("备注")),
            source_row=row_number,
        )
    except BillParseError as exc:
        raise BillParseError(f"第 {row_number} 行: {exc}") from exc


def _parse_rows(
    path: Path,
    rows: Sequence[Sequence[Any]],
    *,
    sheet_name: str | None = None,
) -> ParsedBill:
    header_index, mapping = _find_header(rows)
    records: list[ParsedTransaction] = []
    for offset, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        record = _record_from_row(row, mapping, offset)
        if record is not None:
            records.append(record)
    metadata = _extract_metadata(rows, header_index)
    if path.suffix.lower() == ".xlsx":
        has_a2_nickname, nickname = _nickname_from_a2(rows)
        if has_a2_nickname:
            metadata.pop("nickname", None)
        if nickname:
            metadata["nickname"] = nickname
    metadata["parsed_count"] = len(records)
    return ParsedBill(
        path=path,
        transactions=tuple(records),
        metadata=metadata,
        header_row=header_index + 1,
        sheet_name=sheet_name,
    )


def _read_xlsx(path: Path) -> ParsedBill:
    workbook = load_workbook(path, read_only=True, data_only=True)
    errors: list[str] = []
    try:
        for sheet in workbook.worksheets:
            rows = [tuple(cell.value for cell in row) for row in sheet.iter_rows()]
            try:
                return _parse_rows(path, rows, sheet_name=sheet.title)
            except BillParseError as exc:
                errors.append(f"{sheet.title}: {exc}")
    finally:
        workbook.close()
    raise BillParseError("；".join(errors) or "工作簿中没有可读取的工作表")


def _decode_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise BillParseError("无法识别文本账单编码")


def _read_delimited(path: Path) -> ParsedBill:
    text = _decode_text_file(path)
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    if path.suffix.lower() == ".csv":
        try:
            delimiter = csv.Sniffer().sniff(text[:8192], delimiters=",\t;").delimiter
        except csv.Error:
            pass
    rows = [tuple(row) for row in csv.reader(text.splitlines(), delimiter=delimiter)]
    return _parse_rows(path, rows)


def parse_bill(path: str | Path) -> ParsedBill:
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    suffix = source.suffix.lower()
    if suffix == ".xlsx":
        return _read_xlsx(source)
    if suffix in {".csv", ".tsv"}:
        return _read_delimited(source)
    raise BillParseError(f"不支持的文件类型: {source.suffix}")


def discover_files(paths: str | Path | Iterable[str | Path]) -> list[Path]:
    """Resolve files and shallow directory inputs to supported bill files."""
    if isinstance(paths, (str, Path)):
        candidates: Iterable[str | Path] = (paths,)
    else:
        candidates = paths
    found: dict[str, Path] = {}
    for candidate in candidates:
        path = Path(candidate).expanduser().resolve()
        if path.is_dir():
            items: Iterator[Path] = iter(path.rglob("*"))
        elif path.is_file():
            items = iter((path,))
        else:
            raise FileNotFoundError(path)
        for item in items:
            if item.is_file() and item.suffix.lower() in SUPPORTED_SUFFIXES:
                found[str(item).casefold()] = item
    return sorted(found.values(), key=lambda value: str(value).casefold())


__all__ = [
    "BillParseError",
    "CANONICAL_HEADERS",
    "ParsedBill",
    "ParsedTransaction",
    "SUPPORTED_SUFFIXES",
    "amount_to_cents",
    "discover_files",
    "parse_bill",
]
