from __future__ import annotations

import argparse
import csv
import io
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import uuid
import webbrowser
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from flask import Flask, jsonify, render_template, request, send_file

from ledger_app import (
    DEFAULT_DB_PATH,
    FinancialAdviceError,
    ImportOwnershipConflict,
    PersonInUseError,
    classify_unclassified,
    create_person,
    delete_person,
    generate_financial_advice,
    get_active_model_profile,
    get_receipt_rules,
    import_paths,
    init_db,
    list_imports,
    list_persons,
    list_model_profiles,
    query_filters,
    query_receipt_summary,
    query_summary,
    query_transactions,
    set_active_model_profile,
    set_manual_category,
    set_receipt_override,
    update_import_person,
    update_person,
    update_receipt_rules,
)
from ledger_app.classifier import category_names, get_model_profile
from ledger_app.paths import get_data_dir, get_db_path, get_import_dir, get_output_dir


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CATEGORY_CONFIG = BASE_DIR / "config" / "categories.json"
DEFAULT_MODEL_CONFIG = BASE_DIR / "config" / "model_providers.json"
DEFAULT_DATA_DIR = get_data_dir()
DEFAULT_IMPORT_DIR = get_import_dir()
DEFAULT_OUTPUT_DIR = get_output_dir()
ALLOWED_EXTENSIONS = {".xlsx", ".csv", ".tsv"}
ALREADY_RUNNING_EXIT_CODE = 10


def _split_values(name: str) -> list[str]:
    values: list[str] = []
    for value in request.args.getlist(name):
        values.extend(part.strip() for part in value.split(",") if part.strip())
    return values


def _request_filters() -> dict[str, Any]:
    filters: dict[str, Any] = {}
    multi_fields = {
        "months": ("months", "month"),
        "direction": ("direction",),
        "category": ("category",),
        "payment_method": ("payment_method",),
        "status": ("status",),
        "source_file": ("source_file",),
        "transaction_type": ("transaction_type",),
    }
    for target, aliases in multi_fields.items():
        values: list[str] = []
        for alias in aliases:
            values.extend(_split_values(alias))
        if values:
            filters[target] = list(dict.fromkeys(values))
    for name in (
        "start_date",
        "end_date",
        "counterparty",
        "item",
        "search",
        "min_amount",
        "max_amount",
        "is_refund",
        "is_receipt",
    ):
        value = request.args.get(name)
        if value not in (None, ""):
            filters[name] = value
    person_value = request.args.get("person_id", request.args.get("person"))
    if person_value not in (None, ""):
        try:
            filters["person_id"] = int(person_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("人员 ID 无效") from exc
    return filters


def _selected_months() -> list[str] | None:
    months = _split_values("months") + _split_values("month")
    return list(dict.fromkeys(months)) or None


def _selected_person_id() -> int | None:
    value = request.args.get("person_id", request.args.get("person"))
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("人员 ID 无效") from exc


def _payload_person_id(payload: dict[str, Any]) -> int | None:
    value = payload.get("person_id", payload.get("person"))
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("人员 ID 无效") from exc


def _require_existing_person(db_path: Path, person_id: int | None) -> int | None:
    if person_id is None:
        return None
    if not any(int(person["id"]) == person_id for person in list_persons(db_path)):
        raise ValueError("人员不存在")
    return person_id


def _require_selected_person(db_path: Path) -> int:
    person_id = _selected_person_id()
    if person_id is None:
        raise ValueError("person_id 为必填项")
    validated = _require_existing_person(db_path, person_id)
    assert validated is not None
    return validated


def _validated_request_filters(db_path: Path) -> dict[str, Any]:
    filters = _request_filters()
    if filters.get("person_id") is not None:
        filters["person_id"] = _require_existing_person(
            db_path, int(filters["person_id"])
        )
    return filters


def _advice_months(payload: dict[str, Any]) -> list[str] | None:
    raw = payload.get("months", payload.get("month"))
    if raw in (None, "", []):
        return None
    if isinstance(raw, str):
        values = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, list):
        values = [str(item).strip() for item in raw if str(item).strip()]
    else:
        raise ValueError("月份参数必须是 YYYY-MM 或月份列表")
    months = list(dict.fromkeys(values))
    if len(months) > 60 or any(not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", item) for item in months):
        raise ValueError("月份参数格式无效，请使用 YYYY-MM")
    return months or None


def _all_transactions(db_path: Path, filters: dict[str, Any]) -> list[dict[str, Any]]:
    first = query_transactions(db_path, filters, page=1, page_size=1000)
    items = list(first["items"])
    for page in range(2, int(first["pages"]) + 1):
        result = query_transactions(db_path, filters, page=page, page_size=1000)
        items.extend(result["items"])
    return items


def _export_transactions(db_path: Path, filters: dict[str, Any]) -> list[dict[str, Any]]:
    """Return report rows without exposing the local absolute source path."""
    rows = _all_transactions(db_path, filters)
    for row in rows:
        row["source_file"] = Path(str(row.get("source_file", ""))).name
    return rows


def _receipt_export_filters(db_path: Path) -> dict[str, Any]:
    filters = _validated_request_filters(db_path)
    if filters.get("person_id") is None:
        raise ValueError("person_id 为必填项")
    filters["is_receipt"] = True
    return filters


def _amount_cents(row: dict[str, Any]) -> int:
    value = row.get("amount_cents")
    if value not in (None, ""):
        return int(value)
    return int(round(float(row.get("amount_yuan") or 0) * 100))


def _round_dividend(dividend: int, divisor: int) -> int:
    if divisor <= 0:
        return 0
    return (dividend * 2 + divisor) // (divisor * 2)


def _counterparty_label(value: Any) -> str:
    label = str(value or "").strip()
    return "未注明" if label in {"", "/", "-", "无"} else label


def _receipt_mode_label(value: Any) -> str:
    return {
        "auto": "自动认定",
        "include": "手工计入",
        "exclude": "手工排除",
    }.get(str(value or "auto"), "自动认定")


def _export_period_label(months: list[str] | None) -> str:
    if not months:
        return "全部月份"
    if all(re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", month) for month in months):
        return "_".join(months)
    return "筛选账期"


def _receipt_export_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total_cents = sum(_amount_cents(row) for row in rows)
    receipt_count = len(rows)
    active_dates = {
        str(row.get("transaction_time") or "")[:10]
        for row in rows
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(row.get("transaction_time") or "")[:10])
    }
    active_days = len(active_dates)
    average_cents = _round_dividend(total_cents, receipt_count)
    daily_average_cents = _round_dividend(total_cents, active_days)
    max_receipt_cents = max((_amount_cents(row) for row in rows), default=0)

    grouped: dict[str, dict[str, dict[str, int]]] = {
        "days": {},
        "months": {},
        "counterparty": {},
        "transaction_type": {},
        "hour": {},
    }

    def add_group(group: str, label: str, amount_cents: int) -> None:
        current = grouped[group].setdefault(
            label, {"amount_cents": 0, "transaction_count": 0}
        )
        current["amount_cents"] += amount_cents
        current["transaction_count"] += 1

    for row in rows:
        amount_cents = _amount_cents(row)
        transaction_time = str(row.get("transaction_time") or "")
        date = transaction_time[:10]
        month = str(row.get("month") or transaction_time[:7])
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            add_group("days", date, amount_cents)
        if re.fullmatch(r"\d{4}-\d{2}", month):
            add_group("months", month, amount_cents)
        add_group("counterparty", _counterparty_label(row.get("counterparty")), amount_cents)
        transaction_type = str(row.get("transaction_type") or "").strip() or "未注明"
        add_group("transaction_type", transaction_type, amount_cents)
        hour_match = re.search(r"(?:^|\s)(\d{2}):\d{2}", transaction_time)
        if hour_match and 0 <= int(hour_match.group(1)) <= 23:
            add_group("hour", f"{int(hour_match.group(1)):02d}:00", amount_cents)
        else:
            add_group("hour", "未注明", amount_cents)

    def decorate_group(
        values: dict[str, dict[str, int]], key: str, *, chronological: bool = False
    ) -> list[dict[str, Any]]:
        result = [
            {
                key: label,
                "amount_cents": value["amount_cents"],
                "amount_yuan": round(value["amount_cents"] / 100, 2),
                "transaction_count": value["transaction_count"],
            }
            for label, value in values.items()
        ]
        if chronological:
            result.sort(key=lambda item: str(item[key]))
        else:
            result.sort(
                key=lambda item: (
                    -int(item["amount_cents"]),
                    str(item[key]),
                )
            )
        return result

    recent = sorted(
        rows,
        key=lambda row: (str(row.get("transaction_time") or ""), int(row.get("id") or 0)),
        reverse=True,
    )[:5]
    largest = sorted(
        rows,
        key=lambda row: (
            _amount_cents(row),
            str(row.get("transaction_time") or ""),
            int(row.get("id") or 0),
        ),
        reverse=True,
    )[:5]
    return {
        "totals": {
            "receipt_cents": total_cents,
            "receipt_yuan": round(total_cents / 100, 2),
            "receipt_count": receipt_count,
            "average_receipt_cents": average_cents,
            "average_receipt_yuan": round(average_cents / 100, 2),
            "max_receipt_cents": max_receipt_cents,
            "max_receipt_yuan": round(max_receipt_cents / 100, 2),
            "active_days": active_days,
            "daily_average_cents": daily_average_cents,
            "daily_average_yuan": round(daily_average_cents / 100, 2),
        },
        "days": decorate_group(grouped["days"], "date", chronological=True),
        "months": decorate_group(grouped["months"], "month", chronological=True),
        "breakdowns": {
            "counterparty": decorate_group(grouped["counterparty"], "label"),
            "transaction_type": decorate_group(grouped["transaction_type"], "label"),
            "hour": decorate_group(grouped["hour"], "label", chronological=True),
        },
        "recent": recent,
        "largest": largest,
    }


def _csv_safe(value: Any) -> Any:
    """Prevent spreadsheet applications from evaluating imported text."""
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip()
    if value[0] in "=+-@\t\r\n" or (stripped and stripped[0] in "=+-@"):
        return "'" + value
    return value


def _json_error(message: str, status: int = 400):
    return jsonify({"error": _sanitize_log_text(message)}), status


def _sanitize_log_text(value: Any) -> str:
    """Redact local paths and credential-like values before writing logs."""
    text = str(value or "")
    known_paths = {
        str(BASE_DIR),
        str(BASE_DIR).replace("\\", "/"),
        str(Path.home()),
        str(Path.home()).replace("\\", "/"),
        str(get_data_dir()),
        str(get_data_dir()).replace("\\", "/"),
    }
    for path in sorted((item for item in known_paths if item), key=len, reverse=True):
        text = text.replace(path, "[路径已隐藏]")
    for env_name, secret in os.environ.items():
        if not re.search(
            r"(?i)(?:api[_-]?key|access[_-]?key|token|secret|password)$",
            env_name,
        ):
            continue
        if len(secret) >= 8:
            text = text.replace(secret, "[密钥已隐藏]")
    text = re.sub(r"(?i)\bsk-[A-Za-z0-9_-]{10,}\b", "[密钥已隐藏]", text)
    text = re.sub(
        r"(?i)(bearer\s+|api[_-]?key\s*[:=]\s*)[^\s,;]+",
        r"\1[密钥已隐藏]",
        text,
    )
    # Catch paths not rooted under the current user's home (for example a
    # temporary import directory) without retaining the path components.
    text = re.sub(r"(?i)(?:[A-Z]:[\\/]|\\\\)[^\r\n\"']+", "[路径已隐藏]", text)
    text = re.sub(
        r"(?<![\w:])/(?:Users|home|tmp|var|private|mnt|opt)/[^\s\"']+",
        "[路径已隐藏]",
        text,
    )
    return text[:2000]


def _is_loopback_host(host: str) -> bool:
    candidate = str(host or "").strip().lower().strip("[]")
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _server_url(host: str, port: int) -> str:
    """Build a browser URL with valid brackets for an IPv6 loopback host."""
    normalized = str(host or "").strip().strip("[]")
    display_host = f"[{normalized}]" if ":" in normalized else normalized
    return f"http://{display_host}:{int(port)}"


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        DB_PATH=Path(os.environ["WX_LEDGER_DB_PATH"]).expanduser()
        if os.environ.get("WX_LEDGER_DB_PATH")
        else get_db_path(),
        CATEGORY_CONFIG=Path(os.environ.get("WX_LEDGER_CATEGORY_CONFIG", DEFAULT_CATEGORY_CONFIG)),
        MODEL_CONFIG=Path(os.environ.get("WX_LEDGER_MODEL_CONFIG", DEFAULT_MODEL_CONFIG)),
        IMPORT_DIR=Path(os.environ["WX_LEDGER_IMPORT_DIR"]).expanduser()
        if os.environ.get("WX_LEDGER_IMPORT_DIR")
        else get_import_dir(),
        OUTPUT_DIR=Path(os.environ["WX_LEDGER_OUTPUT_DIR"]).expanduser()
        if os.environ.get("WX_LEDGER_OUTPUT_DIR")
        else get_output_dir(),
        MAX_CONTENT_LENGTH=64 * 1024 * 1024,
        JSON_AS_ASCII=False,
    )
    if test_config:
        app.config.update(test_config)

    for key in ("IMPORT_DIR", "OUTPUT_DIR"):
        Path(app.config[key]).mkdir(parents=True, exist_ok=True)
    app.config["DB_PATH"] = init_db(app.config["DB_PATH"])

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/settings")
    def settings_page():
        return render_template("settings.html")

    @app.get("/imports")
    def imports_page():
        return render_template("imports.html")

    @app.get("/health")
    def health():
        return jsonify({"status": "ok"})

    @app.get("/api/meta")
    def api_meta():
        try:
            person_id = _require_existing_person(
                app.config["DB_PATH"], _selected_person_id()
            )
        except ValueError as exc:
            return _json_error(str(exc))
        filters = query_filters(app.config["DB_PATH"], person_id=person_id)
        filters["categories"] = list(
            dict.fromkeys([*category_names(), *filters.get("categories", [])])
        )
        return jsonify(
            {
                "filters": filters,
                "persons": list_persons(app.config["DB_PATH"]),
                "imports": list_imports(app.config["DB_PATH"], limit=50),
                "model_profiles": list_model_profiles(
                    app.config["MODEL_CONFIG"], app.config["DB_PATH"]
                ),
                "active_model_profile": get_active_model_profile(
                    app.config["DB_PATH"], app.config["MODEL_CONFIG"]
                ),
            }
        )

    @app.get("/api/persons")
    def api_persons():
        return jsonify({"items": list_persons(app.config["DB_PATH"])})

    @app.post("/api/persons")
    def api_create_person():
        payload = request.get_json(silent=True)
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            return _json_error("请求内容必须是 JSON 对象")
        name = payload.get("name", "")
        if not isinstance(name, str):
            return _json_error("人员名称必须是文本")
        try:
            return jsonify(create_person(app.config["DB_PATH"], name))
        except ValueError as exc:
            return _json_error(str(exc))

    @app.patch("/api/persons/<int:person_id>")
    def api_update_person(person_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("请求内容必须是 JSON 对象")
        name = payload.get("name", "")
        if not isinstance(name, str):
            return _json_error("人员名称必须是文本")
        try:
            return jsonify(
                update_person(app.config["DB_PATH"], person_id, name)
            )
        except KeyError as exc:
            return _json_error(str(exc.args[0]), 404)
        except ValueError as exc:
            return _json_error(str(exc))

    @app.delete("/api/persons/<int:person_id>")
    def api_delete_person(person_id: int):
        try:
            return jsonify(delete_person(app.config["DB_PATH"], person_id))
        except KeyError as exc:
            return _json_error(str(exc.args[0]), 404)
        except PersonInUseError as exc:
            return _json_error(str(exc), 409)
        except ValueError as exc:
            return _json_error(str(exc))

    @app.get("/api/persons/<int:person_id>/receipt-rules")
    def api_receipt_rules(person_id: int):
        try:
            _require_existing_person(app.config["DB_PATH"], person_id)
            return jsonify(get_receipt_rules(app.config["DB_PATH"], person_id))
        except KeyError as exc:
            return _json_error(str(exc.args[0]), 404)
        except ValueError as exc:
            return _json_error(str(exc), 404)

    @app.patch("/api/persons/<int:person_id>/receipt-rules")
    def api_update_receipt_rules(person_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("请求内容必须是 JSON 对象")
        rules = payload.get("rules")
        if isinstance(rules, dict):
            rules = [
                {"transaction_type": transaction_type, "mode": mode}
                for transaction_type, mode in rules.items()
            ]
        if not isinstance(rules, list):
            return _json_error("rules 必须是规则列表")
        try:
            _require_existing_person(app.config["DB_PATH"], person_id)
        except ValueError as exc:
            return _json_error(str(exc), 404)
        try:
            return jsonify(
                update_receipt_rules(app.config["DB_PATH"], person_id, rules)
            )
        except KeyError as exc:
            return _json_error(str(exc.args[0]), 404)
        except ValueError as exc:
            return _json_error(str(exc))

    @app.get("/api/imports")
    def api_imports():
        limit = max(1, min(request.args.get("limit", 200, type=int), 500))
        return jsonify({"items": list_imports(app.config["DB_PATH"], limit=limit)})

    @app.patch("/api/imports/<int:import_id>")
    def api_update_import(import_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("请求内容必须是 JSON 对象")
        try:
            return jsonify(
                update_import_person(
                    app.config["DB_PATH"], import_id, payload.get("person_id")
                )
            )
        except KeyError as exc:
            return _json_error(str(exc.args[0]), 404)
        except ImportOwnershipConflict as exc:
            return _json_error(str(exc), 409)
        except ValueError as exc:
            return _json_error(str(exc))

    @app.get("/api/summary")
    def api_summary():
        try:
            person_id = _require_existing_person(
                app.config["DB_PATH"], _selected_person_id()
            )
            return jsonify(
                query_summary(
                    app.config["DB_PATH"], _selected_months(), person_id
                )
            )
        except ValueError as exc:
            return _json_error(str(exc))

    @app.get("/api/receipts/summary")
    def api_receipt_summary():
        try:
            person_id = _require_selected_person(app.config["DB_PATH"])
            return jsonify(
                query_receipt_summary(
                    app.config["DB_PATH"], _selected_months(), person_id
                )
            )
        except ValueError as exc:
            return _json_error(str(exc))

    @app.post("/api/ai/financial-advice")
    def api_financial_advice():
        payload = request.get_json(silent=True)
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            return _json_error("请求内容必须是 JSON 对象")
        try:
            months = _advice_months(payload)
            person_id = _require_existing_person(
                app.config["DB_PATH"], _payload_person_id(payload)
            )
            summary = query_summary(app.config["DB_PATH"], months, person_id)
            public_profile = get_active_model_profile(
                app.config["DB_PATH"], app.config["MODEL_CONFIG"]
            )
            profile = get_model_profile(public_profile["id"], app.config["MODEL_CONFIG"])
            if profile is None:
                raise FinancialAdviceError("当前活动模型配置不存在，请在设置中重新选择")
            return jsonify(generate_financial_advice(summary, profile=profile))
        except ValueError as exc:
            return _json_error(str(exc))
        except FinancialAdviceError as exc:
            return _json_error(str(exc), 503)

    @app.get("/api/transactions")
    def api_transactions():
        try:
            result = query_transactions(
                app.config["DB_PATH"],
                _validated_request_filters(app.config["DB_PATH"]),
                page=request.args.get("page", 1, type=int),
                page_size=request.args.get("page_size", 50, type=int),
                sort_by=request.args.get("sort_by", "transaction_time"),
                sort_order=request.args.get("sort_order", request.args.get("sort_dir", "desc")),
            )
            return jsonify(result)
        except ValueError as exc:
            return _json_error(str(exc))

    @app.post("/api/import")
    def api_import():
        files = request.files.getlist("files") or request.files.getlist("file")
        if not files:
            return _json_error("请选择要导入的微信账单文件")
        raw_person_id = request.form.get("person_id", "").strip()
        person_name = request.form.get("person_name", "").strip() or None
        try:
            person_id = int(raw_person_id) if raw_person_id else None
        except ValueError:
            return _json_error("人员 ID 无效")
        try:
            person_id = _require_existing_person(app.config["DB_PATH"], person_id)
        except ValueError as exc:
            return _json_error(str(exc))
        validated: list[tuple[Any, str]] = []
        for uploaded in files:
            original = Path(uploaded.filename or "").name
            suffix = Path(original).suffix.lower()
            if suffix not in ALLOWED_EXTENSIONS:
                return _json_error(f"不支持的文件类型: {suffix or '未知'}")
            validated.append((uploaded, original))
        saved: list[Path] = []
        for uploaded, original in validated:
            safe_name = f"{uuid.uuid4().hex[:10]}_{original}"
            target = Path(app.config["IMPORT_DIR"]) / safe_name
            uploaded.save(target)
            saved.append(target)
        enable_ai = request.form.get("classify", "").lower() in {"1", "true", "yes", "on"}
        result = import_paths(
            saved,
            app.config["DB_PATH"],
            category_config=app.config["CATEGORY_CONFIG"],
            model_config=app.config["MODEL_CONFIG"],
            enable_ai=enable_ai,
            person_id=person_id,
            person_name=person_name,
        )
        return jsonify(result), (200 if result["failed_count"] == 0 else 207)

    @app.post("/api/transactions/<int:transaction_id>/category")
    def api_set_category(transaction_id: int):
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify(
                set_manual_category(
                    app.config["DB_PATH"], transaction_id, str(payload.get("category", ""))
                )
            )
        except (ValueError, KeyError) as exc:
            return _json_error(str(exc), 404 if isinstance(exc, KeyError) else 400)

    @app.patch("/api/transactions/<int:transaction_id>/receipt")
    def api_set_receipt(transaction_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("请求内容必须是 JSON 对象")
        mode = payload.get("receipt_override", payload.get("mode"))
        try:
            return jsonify(
                set_receipt_override(app.config["DB_PATH"], transaction_id, mode)
            )
        except KeyError as exc:
            return _json_error(str(exc.args[0]), 404)
        except ValueError as exc:
            return _json_error(str(exc))

    @app.post("/api/classify")
    def api_classify():
        payload = request.get_json(silent=True) or {}
        result = classify_unclassified(
            app.config["DB_PATH"],
            category_config=app.config["CATEGORY_CONFIG"],
            model_config=app.config["MODEL_CONFIG"],
            use_api=True,
            force_api=bool(payload.get("force", False)),
            month=payload.get("month") or None,
            limit=payload.get("limit") or None,
        )
        return jsonify(result)

    @app.get("/api/models")
    def api_models():
        return jsonify(
            {
                "profiles": list_model_profiles(
                    app.config["MODEL_CONFIG"], app.config["DB_PATH"]
                ),
                "active": get_active_model_profile(
                    app.config["DB_PATH"], app.config["MODEL_CONFIG"]
                ),
            }
        )

    @app.post("/api/models/active")
    def api_set_model():
        payload = request.get_json(silent=True) or {}
        try:
            selected = set_active_model_profile(
                app.config["DB_PATH"],
                str(payload.get("profile_id", "")),
                app.config["MODEL_CONFIG"],
            )
            return jsonify(selected)
        except ValueError as exc:
            return _json_error(str(exc))

    @app.get("/api/export/csv")
    def api_export_csv():
        try:
            filters = _validated_request_filters(app.config["DB_PATH"])
        except ValueError as exc:
            return _json_error(str(exc))
        rows = _export_transactions(app.config["DB_PATH"], filters)
        output = io.StringIO(newline="")
        headers = [
            ("person_name", "人员"),
            ("transaction_time", "交易时间"),
            ("month", "月份"),
            ("transaction_type", "交易类型"),
            ("counterparty", "交易对方"),
            ("item", "商品"),
            ("direction", "收/支"),
            ("amount_yuan", "金额(元)"),
            ("payment_method", "支付方式"),
            ("status", "当前状态"),
            ("transaction_id", "交易单号"),
            ("merchant_id", "商户单号"),
            ("note", "备注"),
            ("category", "分类"),
            ("category_source", "分类来源"),
            ("is_refund", "是否退款"),
            ("net_amount_yuan", "净额(元)"),
            ("source_file", "来源文件"),
        ]
        writer = csv.DictWriter(output, fieldnames=[label for _, label in headers])
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    label: ("是" if key == "is_refund" and row.get(key) else "否")
                    if key == "is_refund"
                    else _csv_safe(row.get(key, ""))
                    for key, label in headers
                }
            )
        payload = io.BytesIO(("\ufeff" + output.getvalue()).encode("utf-8"))
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(
            payload,
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name=f"微信账单明细_{stamp}.csv",
        )

    @app.get("/api/export/html")
    def api_export_html():
        try:
            filters = _validated_request_filters(app.config["DB_PATH"])
        except ValueError as exc:
            return _json_error(str(exc))
        months = filters.get("months")
        person_name = None
        if filters.get("person_id") is not None:
            person_name = next(
                (
                    person["name"]
                    for person in list_persons(app.config["DB_PATH"])
                    if int(person["id"]) == int(filters["person_id"])
                ),
                None,
            )
        report_data = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "selected_months": months or [],
            "person_name": person_name,
            "summary": query_summary(app.config["DB_PATH"], months, filters.get("person_id")),
            "transactions": _export_transactions(app.config["DB_PATH"], filters),
            "filters": filters,
        }
        html = render_template(
            "report.html",
            report_data=report_data,
        )
        label = "_".join(months) if months else "全部月份"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = Path(app.config["OUTPUT_DIR"]) / f"微信账单报告_{label}_{stamp}.html"
        target.write_text(html, encoding="utf-8")
        return send_file(target, mimetype="text/html", as_attachment=True, download_name=target.name)

    @app.get("/api/export/receipts/csv")
    def api_export_receipts_csv():
        try:
            filters = _receipt_export_filters(app.config["DB_PATH"])
        except ValueError as exc:
            return _json_error(str(exc))
        rows = _export_transactions(app.config["DB_PATH"], filters)
        output = io.StringIO(newline="")
        headers = [
            ("person_name", "人员"),
            ("transaction_time", "收款时间"),
            ("month", "月份"),
            ("transaction_type", "收款类型"),
            ("counterparty", "付款方"),
            ("item", "商品"),
            ("amount_yuan", "收款金额(元)"),
            ("payment_method", "支付方式"),
            ("status", "当前状态"),
            ("transaction_id", "交易单号"),
            ("merchant_id", "商户单号"),
            ("note", "备注"),
            ("receipt_override", "收款认定"),
            ("source_file", "来源文件"),
        ]
        writer = csv.DictWriter(output, fieldnames=[label for _, label in headers])
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    label: _csv_safe(
                        _counterparty_label(row.get(key))
                        if key == "counterparty"
                        else _receipt_mode_label(row.get(key))
                        if key == "receipt_override"
                        else row.get(key, "")
                    )
                    for key, label in headers
                }
            )
        payload = io.BytesIO(("\ufeff" + output.getvalue()).encode("utf-8"))
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(
            payload,
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name=f"商户收款明细_{stamp}.csv",
        )

    @app.get("/api/export/receipts/html")
    def api_export_receipts_html():
        try:
            filters = _receipt_export_filters(app.config["DB_PATH"])
        except ValueError as exc:
            return _json_error(str(exc))
        rows = _export_transactions(app.config["DB_PATH"], filters)
        months = filters.get("months")
        person_name = next(
            (
                person["name"]
                for person in list_persons(app.config["DB_PATH"])
                if int(person["id"]) == int(filters["person_id"])
            ),
            None,
        )
        report_data = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "selected_months": months or [],
            "person_name": person_name,
            "summary": _receipt_export_summary(rows),
            "transactions": rows,
            "filters": filters,
        }
        html = render_template("receipt_report.html", report_data=report_data)
        label = _export_period_label(months)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = Path(app.config["OUTPUT_DIR"]) / f"商户收款报告_{label}_{stamp}.html"
        target.write_text(html, encoding="utf-8")
        return send_file(
            target,
            mimetype="text/html",
            as_attachment=True,
            download_name=target.name,
        )

    @app.errorhandler(413)
    def too_large(_error):
        return _json_error("文件超过 64 MB 限制", 413)

    @app.errorhandler(Exception)
    def unexpected_error(error: Exception):
        if app.testing:
            raise error
        app.logger.error(
            "Unhandled error (%s): %s",
            type(error).__name__,
            _sanitize_log_text(error),
        )
        return _json_error("操作失败，请稍后重试", 500)

    return app


app: Flask | None = None
if __name__ != "__main__":
    app = create_app()


def _auto_import(paths: list[str], db_path: Path, *, classify: bool) -> None:
    candidates: str | list[str]
    if paths:
        candidates = paths
    else:
        candidates = [str(path) for path in BASE_DIR.iterdir() if path.suffix.lower() in ALLOWED_EXTENSIONS]
    if not candidates:
        return
    result = import_paths(
        candidates,
        db_path,
        category_config=DEFAULT_CATEGORY_CONFIG,
        model_config=DEFAULT_MODEL_CONFIG,
        enable_ai=classify,
    )
    print(
        f"账单导入完成: 新增 {result['inserted']}，更新 {result['updated']}，"
        f"跳过 {result['skipped']}，失败 {result['failed_count']}"
    )


def _port_is_in_use(host: str, port: int) -> bool:
    normalized_host = str(host or "").strip().strip("[]")
    probe_host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(
        normalized_host, normalized_host
    )
    try:
        with socket.create_connection((probe_host, port), timeout=0.5):
            return True
    except OSError:
        return False


@contextmanager
def _single_instance(port: int) -> Iterator[bool]:
    if os.name != "nt":
        yield True
        return

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    ctypes.set_last_error(0)
    handle = create_mutex(None, False, f"Local\\WxLedger-{port}")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        close_handle(handle)
        yield False
        return

    try:
        yield True
    finally:
        close_handle(handle)


def main() -> None:
    parser = argparse.ArgumentParser(description="本地微信账单分析器")
    parser.add_argument("--input", action="append", default=[], help="账单文件或目录，可重复指定")
    parser.add_argument("--db", default=str(get_db_path()), help="SQLite 数据库路径")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机访问")
    parser.add_argument("--port", type=int, default=8765, help="监听端口")
    parser.add_argument("--classify", action="store_true", help="导入时调用当前外部模型分类")
    parser.add_argument(
        "--auto-import",
        action="store_true",
        help="Scan current directory bills at startup (opt-in)",
    )
    parser.add_argument("--no-auto-import", action="store_true", help="启动时不扫描当前目录账单")
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args()

    if not _is_loopback_host(args.host):
        parser.error("--host 仅允许回环地址（如 127.0.0.1 或 ::1）")

    args.host = str(args.host).strip().strip("[]")
    url = _server_url(args.host, args.port)
    with _single_instance(args.port) as acquired:
        if not acquired:
            print(f"微信账单分析器已在运行: {url}", file=sys.stderr)
            raise SystemExit(ALREADY_RUNNING_EXIT_CODE)
        if _port_is_in_use(args.host, args.port):
            raise SystemExit(
                f"无法启动：端口 {args.port} 已被占用。请关闭占用程序，或使用 --port 指定其他端口。"
            )

        runtime_app = create_app({"DB_PATH": Path(args.db)})
        db_path = Path(runtime_app.config["DB_PATH"])
        if args.input or (args.auto_import and not args.no_auto_import):
            _auto_import(args.input, db_path, classify=args.classify)
        if not args.no_open:
            browser_timer = threading.Timer(1.0, lambda: webbrowser.open(url))
            browser_timer.daemon = True
            browser_timer.start()
        print(f"微信账单分析器正在启动: {url}")
        runtime_app.run(host=args.host, port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
