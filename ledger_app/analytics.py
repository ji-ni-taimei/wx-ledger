"""Aggregation, filtering, and post-import analysis APIs."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .classifier import load_category_rules
from .db import classify_for_storage, connect_db, get_active_model_profile


_AMOUNT_COLUMNS = {
    "income_cents",
    "expense_cents",
    "net_cashflow_cents",
    "refund_cents",
    "net_consumption_cents",
    "max_transaction_cents",
    "amount_cents",
    "net_amount_cents",
    "receipt_cents",
    "average_receipt_cents",
    "max_receipt_cents",
    "daily_average_cents",
}

DEFAULT_RECEIPT_KEYWORDS = ("收款", "转账", "红包")
RECEIPT_MODES = frozenset({"auto", "include", "exclude"})

# Every receipt-facing query uses this expression so totals, charts, lists,
# filters, and exports cannot drift to different recognition rules.
_RECEIPT_PREDICATE = """
(
    transactions.direction = '收入'
    AND transactions.is_refund = 0
    AND CASE COALESCE(transactions.receipt_override, 'auto')
        WHEN 'include' THEN 1
        WHEN 'exclude' THEN 0
        ELSE CASE COALESCE(
            (
                SELECT receipt_rule.mode
                FROM receipt_type_rules AS receipt_rule
                WHERE receipt_rule.person_id = transactions.person_id
                  AND receipt_rule.transaction_type = transactions.transaction_type
            ),
            'auto'
        )
            WHEN 'include' THEN 1
            WHEN 'exclude' THEN 0
            ELSE CASE WHEN
                instr(transactions.transaction_type, '收款') > 0
                OR instr(transactions.transaction_type, '转账') > 0
                OR instr(transactions.transaction_type, '红包') > 0
            THEN 1 ELSE 0 END
        END
    END = 1
)
""".strip()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connection(source: str | Path | sqlite3.Connection | None) -> tuple[sqlite3.Connection, bool]:
    if isinstance(source, sqlite3.Connection):
        source.row_factory = sqlite3.Row
        source.execute("PRAGMA foreign_keys = ON")
        return source, False
    return connect_db(source), True


def _as_months(months: str | Iterable[str] | None) -> list[str] | None:
    if months is None:
        return None
    if isinstance(months, str):
        values = [months]
    else:
        values = [str(value) for value in months]
    return sorted({value for value in values if value})


def recompute_months(
    connection: str | Path | sqlite3.Connection | None,
    months: str | Iterable[str],
) -> None:
    """Rebuild summary and chart rows for the supplied natural months.

    The caller owns the transaction. This lets imports, edits, and aggregate
    changes commit or roll back as one unit.
    """
    if not isinstance(connection, sqlite3.Connection):
        owned_connection = connect_db(connection)
        try:
            with owned_connection:
                recompute_months(owned_connection, months)
        finally:
            owned_connection.close()
        return
    selected = _as_months(months) or []
    for month in selected:
        summary = connection.execute(
            """
            SELECT
                COUNT(*) AS transaction_count,
                COALESCE(SUM(CASE WHEN direction = '收入' THEN amount_cents ELSE 0 END), 0) AS income_cents,
                COALESCE(SUM(CASE WHEN direction = '支出' THEN amount_cents ELSE 0 END), 0) AS expense_cents,
                COALESCE(SUM(CASE WHEN direction = '收入' AND is_refund = 1 THEN amount_cents ELSE 0 END), 0) AS refund_cents,
                SUM(CASE WHEN direction = '收入' THEN 1 ELSE 0 END) AS income_count,
                SUM(CASE WHEN direction = '支出' THEN 1 ELSE 0 END) AS expense_count,
                SUM(CASE WHEN direction NOT IN ('收入', '支出') THEN 1 ELSE 0 END) AS neutral_count,
                COUNT(DISTINCT substr(transaction_time, 1, 10)) AS active_days,
                COALESCE(MAX(amount_cents), 0) AS max_transaction_cents
            FROM transactions WHERE month = ?
            """,
            (month,),
        ).fetchone()
        if summary is None or int(summary["transaction_count"]) == 0:
            connection.execute("DELETE FROM monthly_summaries WHERE month = ?", (month,))
            continue
        income = int(summary["income_cents"])
        expense = int(summary["expense_cents"])
        refund = int(summary["refund_cents"])
        connection.execute(
            """
            INSERT INTO monthly_summaries (
                month, income_cents, expense_cents, net_cashflow_cents,
                refund_cents, net_consumption_cents, transaction_count,
                income_count, expense_count, neutral_count, active_days,
                max_transaction_cents, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(month) DO UPDATE SET
                income_cents = excluded.income_cents,
                expense_cents = excluded.expense_cents,
                net_cashflow_cents = excluded.net_cashflow_cents,
                refund_cents = excluded.refund_cents,
                net_consumption_cents = excluded.net_consumption_cents,
                transaction_count = excluded.transaction_count,
                income_count = excluded.income_count,
                expense_count = excluded.expense_count,
                neutral_count = excluded.neutral_count,
                active_days = excluded.active_days,
                max_transaction_cents = excluded.max_transaction_cents,
                updated_at = excluded.updated_at
            """,
            (
                month,
                income,
                expense,
                income - expense,
                refund,
                expense - refund,
                int(summary["transaction_count"]),
                int(summary["income_count"] or 0),
                int(summary["expense_count"] or 0),
                int(summary["neutral_count"] or 0),
                int(summary["active_days"] or 0),
                int(summary["max_transaction_cents"] or 0),
                _now(),
            ),
        )
        connection.execute("DELETE FROM monthly_breakdowns WHERE month = ?", (month,))
        dimensions = {
            "category": "category",
            "counterparty": "counterparty",
            "transaction_type": "transaction_type",
            "payment_method": "payment_method",
            "status": "status",
            "direction": "direction",
            "hour": "substr(transaction_time, 12, 2) || ':00'",
            "weekday": (
                "CASE strftime('%w', transaction_time) "
                "WHEN '0' THEN '周日' WHEN '1' THEN '周一' WHEN '2' THEN '周二' "
                "WHEN '3' THEN '周三' WHEN '4' THEN '周四' WHEN '5' THEN '周五' "
                "WHEN '6' THEN '周六' END"
            ),
        }
        for dimension, expression in dimensions.items():
            rows = connection.execute(
                f"""
                SELECT COALESCE(NULLIF({expression}, ''), '未注明') AS label,
                       COALESCE(SUM(amount_cents), 0) AS amount_cents,
                       COALESCE(SUM(CASE WHEN direction = '收入' THEN amount_cents ELSE 0 END), 0) AS income_cents,
                       COALESCE(SUM(CASE WHEN direction = '支出' THEN amount_cents ELSE 0 END), 0) AS expense_cents,
                       COALESCE(SUM(CASE WHEN direction = '收入' AND is_refund = 1 THEN amount_cents ELSE 0 END), 0) AS refund_cents,
                       COUNT(*) AS transaction_count
                FROM transactions WHERE month = ?
                GROUP BY COALESCE(NULLIF({expression}, ''), '未注明')
                """,
                (month,),
            ).fetchall()
            connection.executemany(
                """
                INSERT INTO monthly_breakdowns (
                    month, dimension, label, amount_cents, income_cents,
                    expense_cents, refund_cents, transaction_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        month,
                        dimension,
                        row["label"],
                        int(row["amount_cents"]),
                        int(row["income_cents"]),
                        int(row["expense_cents"]),
                        int(row["refund_cents"]),
                        int(row["transaction_count"]),
                    )
                    for row in rows
                ],
            )


def _decorate_amounts(item: dict[str, Any]) -> dict[str, Any]:
    for name in tuple(item):
        if name in _AMOUNT_COLUMNS and item[name] is not None:
            item[name.removesuffix("_cents") + "_yuan"] = round(int(item[name]) / 100, 2)
    return item


def _transaction_payload(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    item = _decorate_amounts({key: row[key] for key in row.keys()})
    item["is_refund"] = bool(item["is_refund"])
    if "is_receipt" in item:
        item["is_receipt"] = bool(item["is_receipt"])
    return item


_BREAKDOWN_DIMENSIONS = {
    "category": "category",
    "counterparty": "counterparty",
    "transaction_type": "transaction_type",
    "payment_method": "payment_method",
    "status": "status",
    "direction": "direction",
    "hour": "substr(transaction_time, 12, 2) || ':00'",
    "weekday": (
        "CASE strftime('%w', transaction_time) "
        "WHEN '0' THEN '周日' WHEN '1' THEN '周一' WHEN '2' THEN '周二' "
        "WHEN '3' THEN '周三' WHEN '4' THEN '周四' WHEN '5' THEN '周五' "
        "WHEN '6' THEN '周六' END"
    ),
}


def _normalize_person_id(person_id: int | str | None) -> int | None:
    if person_id in (None, ""):
        return None
    try:
        return int(person_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("人员 ID 无效") from exc


def _required_person_id(
    connection: sqlite3.Connection,
    person_id: int | str | None,
) -> int:
    normalized = _normalize_person_id(person_id)
    if normalized is None:
        raise ValueError("人员 ID 必填")
    if connection.execute("SELECT 1 FROM persons WHERE id = ?", (normalized,)).fetchone() is None:
        raise ValueError("人员不存在")
    return normalized


def _default_receipt_type(transaction_type: str) -> bool:
    return any(keyword in transaction_type for keyword in DEFAULT_RECEIPT_KEYWORDS)


def _live_month_aggregate(
    connection: sqlite3.Connection,
    month: str,
    person_id: int,
) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT
            COUNT(*) AS transaction_count,
            COALESCE(SUM(CASE WHEN direction = '收入' THEN amount_cents ELSE 0 END), 0) AS income_cents,
            COALESCE(SUM(CASE WHEN direction = '支出' THEN amount_cents ELSE 0 END), 0) AS expense_cents,
            COALESCE(SUM(CASE WHEN direction = '收入' AND is_refund = 1 THEN amount_cents ELSE 0 END), 0) AS refund_cents,
            COALESCE(SUM(CASE WHEN direction = '收入' THEN 1 ELSE 0 END), 0) AS income_count,
            COALESCE(SUM(CASE WHEN direction = '支出' THEN 1 ELSE 0 END), 0) AS expense_count,
            COALESCE(SUM(CASE WHEN direction NOT IN ('收入', '支出') THEN 1 ELSE 0 END), 0) AS neutral_count,
            COUNT(DISTINCT substr(transaction_time, 1, 10)) AS active_days,
            COALESCE(MAX(amount_cents), 0) AS max_transaction_cents
        FROM transactions
        WHERE month = ? AND person_id = ?
        """,
        (month, person_id),
    ).fetchone()


def _query_person_summary(
    connection: sqlite3.Connection,
    selected: list[str] | None,
    person_id: int,
) -> dict[str, Any]:
    clauses = ["person_id = ?"]
    params: list[Any] = [person_id]
    if selected:
        clauses.append("month IN (" + ",".join("?" for _ in selected) + ")")
        params.extend(selected)
    where = " WHERE " + " AND ".join(clauses)
    rows = connection.execute(
        """
        SELECT month,
               COUNT(*) AS transaction_count,
               COALESCE(SUM(CASE WHEN direction = '收入' THEN amount_cents ELSE 0 END), 0) AS income_cents,
               COALESCE(SUM(CASE WHEN direction = '支出' THEN amount_cents ELSE 0 END), 0) AS expense_cents,
               COALESCE(SUM(CASE WHEN direction = '收入' AND is_refund = 1 THEN amount_cents ELSE 0 END), 0) AS refund_cents,
               COALESCE(SUM(CASE WHEN direction = '收入' THEN 1 ELSE 0 END), 0) AS income_count,
               COALESCE(SUM(CASE WHEN direction = '支出' THEN 1 ELSE 0 END), 0) AS expense_count,
               COALESCE(SUM(CASE WHEN direction NOT IN ('收入', '支出') THEN 1 ELSE 0 END), 0) AS neutral_count,
               COUNT(DISTINCT substr(transaction_time, 1, 10)) AS active_days,
               COALESCE(MAX(amount_cents), 0) AS max_transaction_cents
        FROM transactions
        """
        + where
        + " GROUP BY month ORDER BY month",
        params,
    ).fetchall()
    summaries: list[dict[str, Any]] = []
    for row in rows:
        income = int(row["income_cents"] or 0)
        expense = int(row["expense_cents"] or 0)
        refund = int(row["refund_cents"] or 0)
        item = {
            "month": row["month"],
            "income_cents": income,
            "expense_cents": expense,
            "net_cashflow_cents": income - expense,
            "refund_cents": refund,
            "net_consumption_cents": expense - refund,
            "transaction_count": int(row["transaction_count"] or 0),
            "income_count": int(row["income_count"] or 0),
            "expense_count": int(row["expense_count"] or 0),
            "neutral_count": int(row["neutral_count"] or 0),
            "active_days": int(row["active_days"] or 0),
            "max_transaction_cents": int(row["max_transaction_cents"] or 0),
            "updated_at": _now(),
        }
        previous = connection.execute(
            """
            SELECT month,
                   COALESCE(SUM(CASE WHEN direction = '收入' THEN amount_cents ELSE 0 END), 0) AS income_cents,
                   COALESCE(SUM(CASE WHEN direction = '支出' THEN amount_cents ELSE 0 END), 0) AS expense_cents,
                   COALESCE(SUM(CASE WHEN direction = '收入' AND is_refund = 1 THEN amount_cents ELSE 0 END), 0) AS refund_cents
            FROM transactions
            WHERE person_id = ? AND month < ?
            GROUP BY month ORDER BY month DESC LIMIT 1
            """,
            (person_id, row["month"]),
        ).fetchone()
        for field, current in (
            ("income_cents", income),
            ("expense_cents", expense),
            ("net_consumption_cents", expense - refund),
        ):
            key = field.removesuffix("_cents") + "_change_percent"
            if previous is None:
                item[key] = None
                continue
            previous_value = (
                int(previous["income_cents"] or 0)
                if field == "income_cents"
                else int(previous["expense_cents"] or 0)
                if field == "expense_cents"
                else int(previous["expense_cents"] or 0) - int(previous["refund_cents"] or 0)
            )
            item[key] = None if not previous_value else round((current - previous_value) * 100 / previous_value, 2)
        summaries.append(_decorate_amounts(item))

    breakdowns: dict[str, list[dict[str, Any]]] = {}
    for dimension, expression in _BREAKDOWN_DIMENSIONS.items():
        rows = connection.execute(
            f"""
            SELECT COALESCE(NULLIF({expression}, ''), '未注明') AS label,
                   COALESCE(SUM(amount_cents), 0) AS amount_cents,
                   COALESCE(SUM(CASE WHEN direction = '收入' THEN amount_cents ELSE 0 END), 0) AS income_cents,
                   COALESCE(SUM(CASE WHEN direction = '支出' THEN amount_cents ELSE 0 END), 0) AS expense_cents,
                   COALESCE(SUM(CASE WHEN direction = '收入' AND is_refund = 1 THEN amount_cents ELSE 0 END), 0) AS refund_cents,
                   COUNT(*) AS transaction_count
            FROM transactions {where}
            GROUP BY COALESCE(NULLIF({expression}, ''), '未注明')
            ORDER BY expense_cents DESC, amount_cents DESC, label
            """,
            params,
        ).fetchall()
        breakdowns[dimension] = [
            _decorate_amounts(
                {
                    "label": row["label"],
                    "amount_cents": int(row["amount_cents"] or 0),
                    "income_cents": int(row["income_cents"] or 0),
                    "expense_cents": int(row["expense_cents"] or 0),
                    "refund_cents": int(row["refund_cents"] or 0),
                    "transaction_count": int(row["transaction_count"] or 0),
                }
            )
            for row in rows
        ]

    total_fields = (
        "income_cents",
        "expense_cents",
        "net_cashflow_cents",
        "refund_cents",
        "net_consumption_cents",
        "transaction_count",
        "income_count",
        "expense_count",
        "neutral_count",
        "active_days",
    )
    totals = {field: sum(int(row[field]) for row in summaries) for field in total_fields}
    totals["max_transaction_cents"] = max(
        (int(row["max_transaction_cents"]) for row in summaries), default=0
    )
    totals["month_count"] = len(summaries)
    _decorate_amounts(totals)
    return {"months": summaries, "totals": totals, "breakdowns": breakdowns}


def query_summary(
    db_path: str | Path | sqlite3.Connection | None = None,
    months: str | Iterable[str] | None = None,
    person_id: int | str | None = None,
) -> dict[str, Any]:
    connection, owned = _connection(db_path)
    try:
        selected = _as_months(months)
        normalized_person_id = _normalize_person_id(person_id)
        if normalized_person_id is not None:
            return _query_person_summary(connection, selected, normalized_person_id)
        params: list[Any] = []
        where = ""
        if selected:
            where = " WHERE month IN (" + ",".join("?" for _ in selected) + ")"
            params.extend(selected)
        rows = connection.execute(
            "SELECT * FROM monthly_summaries" + where + " ORDER BY month", params
        ).fetchall()
        summaries = [_decorate_amounts(dict(row)) for row in rows]
        for item in summaries:
            previous_row = connection.execute(
                "SELECT * FROM monthly_summaries WHERE month < ? ORDER BY month DESC LIMIT 1",
                (item["month"],),
            ).fetchone()
            previous = dict(previous_row) if previous_row is not None else None
            for field in ("income_cents", "expense_cents", "net_consumption_cents"):
                key = field.removesuffix("_cents") + "_change_percent"
                if previous is None or not previous[field]:
                    item[key] = None
                else:
                    item[key] = round((item[field] - previous[field]) * 100 / previous[field], 2)

        total_fields = (
            "income_cents",
            "expense_cents",
            "net_cashflow_cents",
            "refund_cents",
            "net_consumption_cents",
            "transaction_count",
            "income_count",
            "expense_count",
            "neutral_count",
            "active_days",
        )
        totals = {field: sum(int(row[field]) for row in summaries) for field in total_fields}
        totals["max_transaction_cents"] = max(
            (int(row["max_transaction_cents"]) for row in summaries), default=0
        )
        totals["month_count"] = len(summaries)
        _decorate_amounts(totals)

        breakdown_where = ""
        breakdown_params: list[Any] = []
        if selected:
            breakdown_where = " WHERE month IN (" + ",".join("?" for _ in selected) + ")"
            breakdown_params.extend(selected)
        breakdown_rows = connection.execute(
            """
            SELECT dimension, label,
                   SUM(amount_cents) AS amount_cents,
                   SUM(income_cents) AS income_cents,
                   SUM(expense_cents) AS expense_cents,
                   SUM(refund_cents) AS refund_cents,
                   SUM(transaction_count) AS transaction_count
            FROM monthly_breakdowns
            """
            + breakdown_where
            + " GROUP BY dimension, label ORDER BY dimension, expense_cents DESC, amount_cents DESC, label",
            breakdown_params,
        ).fetchall()
        breakdowns: dict[str, list[dict[str, Any]]] = {}
        for row in breakdown_rows:
            item = _decorate_amounts(dict(row))
            breakdowns.setdefault(item.pop("dimension"), []).append(item)
        return {"months": summaries, "totals": totals, "breakdowns": breakdowns}
    finally:
        if owned:
            connection.close()


def _yuan_to_cents(value: Any) -> int:
    try:
        return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"无效金额: {value!r}") from exc


def _append_multi_filter(
    clauses: list[str],
    params: list[Any],
    column: str,
    value: Any,
) -> None:
    if value is None or value == "" or value == []:
        return
    values = list(value) if isinstance(value, (list, tuple, set)) else [value]
    clauses.append(f"{column} IN (" + ",".join("?" for _ in values) + ")")
    params.extend(values)


def _transaction_where(filters: Mapping[str, Any] | None) -> tuple[str, list[Any]]:
    filters = filters or {}
    clauses: list[str] = []
    params: list[Any] = []
    months = filters.get("months", filters.get("month"))
    _append_multi_filter(clauses, params, "month", months)
    person_id = _normalize_person_id(filters.get("person_id", filters.get("person")))
    if person_id is not None:
        clauses.append("person_id = ?")
        params.append(person_id)
    for key, column in (
        ("direction", "direction"),
        ("category", "category"),
        ("payment_method", "payment_method"),
        ("status", "status"),
        ("source_file", "source_file"),
        ("transaction_type", "transaction_type"),
    ):
        _append_multi_filter(clauses, params, column, filters.get(key))
    if filters.get("start_date"):
        clauses.append("transaction_time >= ?")
        params.append(str(filters["start_date"])[:10] + " 00:00:00")
    if filters.get("end_date"):
        clauses.append("transaction_time <= ?")
        params.append(str(filters["end_date"])[:10] + " 23:59:59")
    for key, column in (("counterparty", "counterparty"), ("item", "item")):
        if filters.get(key):
            clauses.append(f"{column} LIKE ? ESCAPE '\\'")
            value = str(filters[key]).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{value}%")
    if filters.get("min_amount") not in (None, ""):
        clauses.append("amount_cents >= ?")
        params.append(_yuan_to_cents(filters["min_amount"]))
    elif filters.get("min_amount_cents") not in (None, ""):
        clauses.append("amount_cents >= ?")
        params.append(int(filters["min_amount_cents"]))
    if filters.get("max_amount") not in (None, ""):
        clauses.append("amount_cents <= ?")
        params.append(_yuan_to_cents(filters["max_amount"]))
    elif filters.get("max_amount_cents") not in (None, ""):
        clauses.append("amount_cents <= ?")
        params.append(int(filters["max_amount_cents"]))
    refund_value = filters.get("is_refund", filters.get("refund"))
    if refund_value not in (None, ""):
        if isinstance(refund_value, str):
            refund_value = refund_value.strip().lower() in {"1", "true", "yes", "是"}
        clauses.append("is_refund = ?")
        params.append(int(bool(refund_value)))
    receipt_value = filters.get("is_receipt")
    if receipt_value not in (None, ""):
        if isinstance(receipt_value, str):
            normalized_receipt = receipt_value.strip().lower()
            if normalized_receipt in {"1", "true", "yes", "是"}:
                receipt_value = True
            elif normalized_receipt in {"0", "false", "no", "否"}:
                receipt_value = False
            else:
                raise ValueError("is_receipt 必须是布尔值")
        elif isinstance(receipt_value, bool):
            pass
        elif isinstance(receipt_value, int) and receipt_value in {0, 1}:
            receipt_value = bool(receipt_value)
        else:
            raise ValueError("is_receipt 必须是布尔值")
        clauses.append(_RECEIPT_PREDICATE if bool(receipt_value) else f"NOT {_RECEIPT_PREDICATE}")
    if filters.get("search"):
        value = str(filters["search"]).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{value}%"
        clauses.append(
            "(counterparty LIKE ? ESCAPE '\\' OR item LIKE ? ESCAPE '\\' "
            "OR note LIKE ? ESCAPE '\\' OR transaction_id LIKE ? ESCAPE '\\' "
            "OR merchant_id LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern] * 5)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


def query_transactions(
    db_path: str | Path | sqlite3.Connection | None = None,
    filters: Mapping[str, Any] | None = None,
    *,
    page: int = 1,
    page_size: int = 50,
    sort_by: str = "transaction_time",
    sort_order: str = "desc",
    sort_dir: str | None = None,
) -> dict[str, Any]:
    connection, owned = _connection(db_path)
    try:
        where, params = _transaction_where(filters)
        total = int(connection.execute("SELECT COUNT(*) FROM transactions" + where, params).fetchone()[0])
        allowed_sort = {
            "id",
            "transaction_time",
            "month",
            "transaction_type",
            "counterparty",
            "direction",
            "amount_cents",
            "payment_method",
            "status",
            "category",
            "is_refund",
            "receipt_override",
            "is_receipt",
            "source_file",
        }
        sort_column = sort_by if sort_by in allowed_sort else "transaction_time"
        direction = "ASC" if str(sort_dir or sort_order).lower() == "asc" else "DESC"
        sort_expression = (
            f"CASE WHEN {_RECEIPT_PREDICATE} THEN 1 ELSE 0 END"
            if sort_column == "is_receipt"
            else f"transactions.{sort_column}"
        )
        page_size = max(1, min(int(page_size), 1000))
        page = max(1, int(page))
        rows = connection.execute(
            "SELECT transactions.*, persons.name AS person_name, "
            + f"CASE WHEN {_RECEIPT_PREDICATE} THEN 1 ELSE 0 END AS is_receipt "
            "FROM transactions LEFT JOIN persons ON persons.id = transactions.person_id"
            + where
            + f" ORDER BY {sort_expression} {direction}, transactions.id DESC LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            items.append(_transaction_payload(row))
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": (total + page_size - 1) // page_size,
        }
    finally:
        if owned:
            connection.close()


def _rounded_cents(total_cents: int, divisor: int) -> int:
    if divisor <= 0:
        return 0
    return int(
        (Decimal(total_cents) / Decimal(divisor)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


def _receipt_aggregate_payload(
    row: sqlite3.Row | Mapping[str, Any],
    label_key: str,
) -> dict[str, Any]:
    item = {
        label_key: row[label_key],
        "amount_cents": int(row["amount_cents"] or 0),
        "transaction_count": int(row["transaction_count"] or 0),
    }
    return _decorate_amounts(item)


def query_receipt_summary(
    db_path: str | Path | sqlite3.Connection | None = None,
    months: str | Iterable[str] | None = None,
    person_id: int | str | None = None,
) -> dict[str, Any]:
    connection, owned = _connection(db_path)
    try:
        normalized_person_id = _required_person_id(connection, person_id)
        clauses = ["transactions.person_id = ?", _RECEIPT_PREDICATE]
        params: list[Any] = [normalized_person_id]
        selected_months = _as_months(months)
        if selected_months:
            clauses.append(
                "transactions.month IN (" + ",".join("?" for _ in selected_months) + ")"
            )
            params.extend(selected_months)
        where = " WHERE " + " AND ".join(clauses)

        total_row = connection.execute(
            """
            SELECT COALESCE(SUM(transactions.amount_cents), 0) AS receipt_cents,
                   COUNT(*) AS receipt_count,
                   COALESCE(MAX(transactions.amount_cents), 0) AS max_receipt_cents,
                   COUNT(DISTINCT substr(transactions.transaction_time, 1, 10)) AS active_days
            FROM transactions
            """
            + where,
            params,
        ).fetchone()
        receipt_cents = int(total_row["receipt_cents"] or 0)
        receipt_count = int(total_row["receipt_count"] or 0)
        active_days = int(total_row["active_days"] or 0)
        totals = _decorate_amounts(
            {
                "receipt_cents": receipt_cents,
                "receipt_count": receipt_count,
                "average_receipt_cents": _rounded_cents(receipt_cents, receipt_count),
                "max_receipt_cents": int(total_row["max_receipt_cents"] or 0),
                "active_days": active_days,
                "daily_average_cents": _rounded_cents(receipt_cents, active_days),
            }
        )

        days = [
            _receipt_aggregate_payload(row, "date")
            for row in connection.execute(
                """
                SELECT substr(transactions.transaction_time, 1, 10) AS date,
                       COALESCE(SUM(transactions.amount_cents), 0) AS amount_cents,
                       COUNT(*) AS transaction_count
                FROM transactions
                """
                + where
                + " GROUP BY date ORDER BY date",
                params,
            ).fetchall()
        ]
        month_rows = [
            _receipt_aggregate_payload(row, "month")
            for row in connection.execute(
                """
                SELECT transactions.month AS month,
                       COALESCE(SUM(transactions.amount_cents), 0) AS amount_cents,
                       COUNT(*) AS transaction_count
                FROM transactions
                """
                + where
                + " GROUP BY transactions.month ORDER BY transactions.month",
                params,
            ).fetchall()
        ]

        breakdown_expressions = {
            "counterparty": (
                "CASE WHEN TRIM(COALESCE(transactions.counterparty, '')) "
                "IN ('', '/', '-', '无') THEN '未注明' "
                "ELSE TRIM(transactions.counterparty) END"
            ),
            "transaction_type": (
                "COALESCE(NULLIF(TRIM(transactions.transaction_type), ''), '未注明')"
            ),
            "hour": (
                "CASE WHEN length(transactions.transaction_time) >= 13 "
                "THEN substr(transactions.transaction_time, 12, 2) || ':00' "
                "ELSE '未注明' END"
            ),
        }
        breakdowns: dict[str, list[dict[str, Any]]] = {}
        for dimension, label_expression in breakdown_expressions.items():
            order_by = "label" if dimension == "hour" else "amount_cents DESC, label"
            rows = connection.execute(
                f"""
                SELECT {label_expression} AS label,
                       COALESCE(SUM(transactions.amount_cents), 0) AS amount_cents,
                       COUNT(*) AS transaction_count
                FROM transactions
                """
                + where
                + f" GROUP BY {label_expression} ORDER BY {order_by}",
                params,
            ).fetchall()
            breakdowns[dimension] = [
                _receipt_aggregate_payload(row, "label") for row in rows
            ]

        def receipt_transactions(order_by: str) -> list[dict[str, Any]]:
            rows = connection.execute(
                "SELECT transactions.*, persons.name AS person_name, "
                + f"CASE WHEN {_RECEIPT_PREDICATE} THEN 1 ELSE 0 END AS is_receipt "
                "FROM transactions LEFT JOIN persons ON persons.id = transactions.person_id"
                + where
                + f" ORDER BY {order_by} LIMIT 5",
                params,
            ).fetchall()
            return [_transaction_payload(row) for row in rows]

        return {
            "totals": totals,
            "days": days,
            "months": month_rows,
            "breakdowns": breakdowns,
            "recent": receipt_transactions(
                "transactions.transaction_time DESC, transactions.id DESC"
            ),
            "largest": receipt_transactions(
                "transactions.amount_cents DESC, transactions.transaction_time DESC, "
                "transactions.id DESC"
            ),
        }
    finally:
        if owned:
            connection.close()


def get_receipt_rules(
    db_path: str | Path | sqlite3.Connection | None,
    person_id: int | str,
) -> dict[str, Any]:
    connection, owned = _connection(db_path)
    try:
        normalized_person_id = _required_person_id(connection, person_id)
        rows = connection.execute(
            """
            SELECT transactions.transaction_type,
                   COALESCE(receipt_rule.mode, 'auto') AS mode,
                   COUNT(*) AS transaction_count,
                   COALESCE(SUM(transactions.amount_cents), 0) AS amount_cents
            FROM transactions
            LEFT JOIN receipt_type_rules AS receipt_rule
              ON receipt_rule.person_id = transactions.person_id
             AND receipt_rule.transaction_type = transactions.transaction_type
            WHERE transactions.person_id = ?
              AND transactions.direction = '收入'
              AND transactions.is_refund = 0
            GROUP BY transactions.transaction_type, receipt_rule.mode
            ORDER BY amount_cents DESC, transactions.transaction_type COLLATE NOCASE
            """,
            (normalized_person_id,),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            mode = str(row["mode"])
            transaction_type = str(row["transaction_type"] or "")
            item = _decorate_amounts(
                {
                    "transaction_type": transaction_type,
                    "mode": mode,
                    "included": mode == "include"
                    or (mode == "auto" and _default_receipt_type(transaction_type)),
                    "transaction_count": int(row["transaction_count"] or 0),
                    "amount_cents": int(row["amount_cents"] or 0),
                }
            )
            items.append(item)
        return {
            "person_id": normalized_person_id,
            "default_keywords": list(DEFAULT_RECEIPT_KEYWORDS),
            "items": items,
        }
    finally:
        if owned:
            connection.close()


def update_receipt_rules(
    db_path: str | Path | sqlite3.Connection | None,
    person_id: int | str,
    rules: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes, bytearray)):
        raise ValueError("rules 必须是规则数组")
    normalized_rules: list[tuple[str, str]] = []
    for rule in rules:
        if not isinstance(rule, Mapping):
            raise ValueError("每条收款规则必须是对象")
        if "transaction_type" not in rule or rule["transaction_type"] is None:
            raise ValueError("交易类型不能为空")
        transaction_type = str(rule["transaction_type"])
        mode = str(rule.get("mode", "")).strip().lower()
        if mode not in RECEIPT_MODES:
            raise ValueError("收款规则模式必须是 auto、include 或 exclude")
        normalized_rules.append((transaction_type, mode))

    connection, owned = _connection(db_path)
    try:
        normalized_person_id = _required_person_id(connection, person_id)
        now = _now()
        with connection:
            for transaction_type, mode in normalized_rules:
                connection.execute(
                    """
                    INSERT INTO receipt_type_rules (
                        person_id, transaction_type, mode, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(person_id, transaction_type) DO UPDATE SET
                        mode = excluded.mode,
                        updated_at = excluded.updated_at
                    """,
                    (normalized_person_id, transaction_type, mode, now, now),
                )
        return get_receipt_rules(connection, normalized_person_id)
    finally:
        if owned:
            connection.close()


def set_receipt_override(
    db_path: str | Path | sqlite3.Connection | None,
    transaction_id: int | str,
    mode: str,
) -> dict[str, Any]:
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in RECEIPT_MODES:
        raise ValueError("收款认定模式必须是 auto、include 或 exclude")
    try:
        normalized_transaction_id = int(transaction_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("流水 ID 无效") from exc

    connection, owned = _connection(db_path)
    try:
        with connection:
            current = connection.execute(
                "SELECT direction, is_refund FROM transactions WHERE id = ?",
                (normalized_transaction_id,),
            ).fetchone()
            if current is None:
                raise KeyError(f"未找到流水: {transaction_id}")
            if normalized_mode == "include" and current["direction"] != "收入":
                raise ValueError("只有收入流水可以手工计入收款")
            if normalized_mode == "include" and bool(current["is_refund"]):
                raise ValueError("退款流水不能手工计入收款")
            connection.execute(
                "UPDATE transactions SET receipt_override = ?, updated_at = ? WHERE id = ?",
                (normalized_mode, _now(), normalized_transaction_id),
            )
            updated = connection.execute(
                "SELECT transactions.*, persons.name AS person_name, "
                + f"CASE WHEN {_RECEIPT_PREDICATE} THEN 1 ELSE 0 END AS is_receipt "
                "FROM transactions LEFT JOIN persons ON persons.id = transactions.person_id "
                "WHERE transactions.id = ?",
                (normalized_transaction_id,),
            ).fetchone()
        return _transaction_payload(updated)
    finally:
        if owned:
            connection.close()


def query_filters(
    db_path: str | Path | sqlite3.Connection | None = None,
    person_id: int | str | None = None,
) -> dict[str, Any]:
    connection, owned = _connection(db_path)
    try:
        normalized_person_id = _normalize_person_id(person_id)
        scope_clause = "person_id = ?" if normalized_person_id is not None else ""
        scope_params: list[Any] = [normalized_person_id] if normalized_person_id is not None else []
        result: dict[str, Any] = {}
        columns = {
            "months": "month",
            "directions": "direction",
            "categories": "category",
            "counterparties": "counterparty",
            "transaction_types": "transaction_type",
            "payment_methods": "payment_method",
            "statuses": "status",
            "source_files": "source_file",
        }
        for key, column in columns.items():
            order = "DESC" if column == "month" else "COLLATE NOCASE"
            clauses = [f"{column} <> ''"]
            if scope_clause:
                clauses.append(scope_clause)
            rows = connection.execute(
                f"SELECT DISTINCT {column} FROM transactions WHERE "
                + " AND ".join(clauses)
                + f" ORDER BY {column} {order}",
                scope_params,
            ).fetchall()
            result[key] = [row[0] for row in rows]
        result["persons"] = [
            {
                "id": int(row["id"]),
                "name": row["name"],
                "transaction_count": int(row["transaction_count"] or 0),
            }
            for row in connection.execute(
                """
                SELECT persons.id, persons.name, COUNT(transactions.id) AS transaction_count
                FROM persons
                LEFT JOIN transactions ON transactions.person_id = persons.id
                GROUP BY persons.id
                ORDER BY CASE WHEN persons.name = '未指定' THEN 0 ELSE 1 END,
                         persons.name COLLATE NOCASE, persons.id
                """
            ).fetchall()
        ]
        limits_query = (
            "SELECT MIN(transaction_time), MAX(transaction_time), "
            "MIN(amount_cents), MAX(amount_cents) FROM transactions"
        )
        if scope_clause:
            limits_query += " WHERE " + scope_clause
        limits = connection.execute(limits_query, scope_params).fetchone()
        result.update(
            {
                "date_min": limits[0][:10] if limits[0] else None,
                "date_max": limits[1][:10] if limits[1] else None,
                "amount_min_yuan": round(limits[2] / 100, 2) if limits[2] is not None else None,
                "amount_max_yuan": round(limits[3] / 100, 2) if limits[3] is not None else None,
            }
        )
        return result
    finally:
        if owned:
            connection.close()


def set_manual_category(
    db_path: str | Path | sqlite3.Connection | None,
    transaction_ref: int | str,
    category: str,
) -> dict[str, Any]:
    name = str(category).strip()
    if not name:
        raise ValueError("分类不能为空")
    connection, owned = _connection(db_path)
    try:
        with connection:
            if isinstance(transaction_ref, int) or str(transaction_ref).isdigit():
                row = connection.execute(
                    "SELECT id, month FROM transactions WHERE id = ?", (int(transaction_ref),)
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT id, month FROM transactions WHERE transaction_id = ? OR dedup_key = ? LIMIT 1",
                    (str(transaction_ref), str(transaction_ref)),
                ).fetchone()
            if row is None:
                raise KeyError(f"未找到流水: {transaction_ref}")
            connection.execute(
                """
                UPDATE transactions SET category = ?, category_source = 'manual',
                    category_confidence = 1.0, updated_at = ? WHERE id = ?
                """,
                (name, _now(), row["id"]),
            )
            recompute_months(connection, [row["month"]])
            updated = connection.execute("SELECT * FROM transactions WHERE id = ?", (row["id"],)).fetchone()
        item = _decorate_amounts(dict(updated))
        item["is_refund"] = bool(item["is_refund"])
        return item
    finally:
        if owned:
            connection.close()


def classify_unclassified(
    db_path: str | Path | sqlite3.Connection | None = None,
    *,
    category_config: str | Path | None = None,
    model_config: str | Path | None = None,
    use_api: bool = True,
    force_api: bool = False,
    month: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Apply rules and optionally the configured external API to unclassified rows."""
    connection, owned = _connection(db_path)
    rules = load_category_rules(category_config)
    changed = rule_count = api_count = error_count = unchanged = 0
    affected: set[str] = set()
    try:
        sql = "SELECT * FROM transactions WHERE category = '未分类' AND category_source <> 'manual'"
        params: list[Any] = []
        if month:
            sql += " AND month = ?"
            params.append(month)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(1, int(limit)))
        with connection:
            rows = connection.execute(sql, params).fetchall()
            model_profile = get_active_model_profile(connection, model_config) if use_api else None
            for row in rows:
                result = classify_for_storage(
                    connection,
                    dict(row),
                    rules=rules,
                    enable_api=use_api,
                    force_api=force_api,
                    model_profile=model_profile,
                )
                if result.category == "未分类":
                    unchanged += 1
                    if result.error:
                        error_count += 1
                    continue
                connection.execute(
                    """
                    UPDATE transactions SET category = ?, category_source = ?,
                        category_confidence = ?, updated_at = ? WHERE id = ?
                    """,
                    (result.category, result.source, result.confidence, _now(), row["id"]),
                )
                changed += 1
                rule_count += result.source == "rule"
                api_count += result.source == "api"
                affected.add(row["month"])
            recompute_months(connection, sorted(affected))
        return {
            "processed": len(rows),
            "changed": changed,
            "rule": rule_count,
            "api": api_count,
            "unchanged": unchanged,
            "errors": error_count,
            "affected_months": sorted(affected),
        }
    finally:
        if owned:
            connection.close()


__all__ = [
    "classify_unclassified",
    "get_receipt_rules",
    "query_filters",
    "query_receipt_summary",
    "query_summary",
    "query_transactions",
    "recompute_months",
    "set_manual_category",
    "set_receipt_override",
    "update_receipt_rules",
]
