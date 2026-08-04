from __future__ import annotations

from collections.abc import Callable
import json
import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import app as app_module
from app import create_app
from ledger_app import connect_db, import_file
from conftest import build_synthetic_bills


ROOT = Path(__file__).resolve().parents[1]


def make_client(tmp_path: Path):
    database = tmp_path / "ledger.db"
    synthetic = build_synthetic_bills(tmp_path / "synthetic-bills")
    import_file(
        synthetic.combined,
        database,
        category_config=ROOT / "config" / "categories.json",
    )
    app = create_app(
        {
            "TESTING": True,
            "DB_PATH": database,
            "IMPORT_DIR": tmp_path / "imports",
            "OUTPUT_DIR": tmp_path / "output",
            "CATEGORY_CONFIG": ROOT / "config" / "categories.json",
            "MODEL_CONFIG": ROOT / "config" / "model_providers.json",
        }
    )
    return app.test_client()


def test_create_app_uses_data_directory_override_for_runtime_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_dir = tmp_path / "runtime-data"
    monkeypatch.setenv("WX_LEDGER_DATA_DIR", str(runtime_dir))
    for name in ("WX_LEDGER_DB_PATH", "WX_LEDGER_IMPORT_DIR", "WX_LEDGER_OUTPUT_DIR"):
        monkeypatch.delenv(name, raising=False)

    application = create_app({"TESTING": True})

    assert Path(application.config["DB_PATH"]) == (
        runtime_dir / "wechat_ledger.db"
    ).resolve()
    assert Path(application.config["IMPORT_DIR"]) == runtime_dir.resolve() / "imports"
    assert Path(application.config["OUTPUT_DIR"]) == runtime_dir.resolve() / "output"
    assert (runtime_dir / "wechat_ledger.db").is_file()
    assert (runtime_dir / "imports").is_dir()
    assert (runtime_dir / "output").is_dir()


def test_production_errors_hide_exception_details_from_response_and_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = create_app(
        {
            "TESTING": False,
            "DB_PATH": tmp_path / "ledger.db",
            "IMPORT_DIR": tmp_path / "imports",
            "OUTPUT_DIR": tmp_path / "output",
        }
    )
    private_path = tmp_path / "private" / "bill.xlsx"
    secret = "sk-" + "runtimevalue" * 2
    provider_secret = "provider-" + "runtime-secret"
    monkeypatch.setenv("CUSTOM_PROVIDER_TOKEN", provider_secret)
    private_error = f"api_key={secret}; provider={provider_secret}; 无法读取 {private_path}"

    @application.get("/_test/unhandled-private-error")
    def unhandled_private_error():
        raise RuntimeError(private_error)

    @application.get("/_test/handled-private-error")
    def handled_private_error():
        return app_module._json_error(private_error)

    caplog.set_level("ERROR", logger=application.logger.name)
    client = application.test_client()
    response = client.get("/_test/unhandled-private-error")
    handled = client.get("/_test/handled-private-error")

    assert response.status_code == 500
    assert response.get_json() == {"error": "操作失败，请稍后重试"}
    assert handled.status_code == 400
    assert str(private_path.parent) not in handled.get_json()["error"]
    assert secret not in handled.get_json()["error"]
    assert provider_secret not in handled.get_json()["error"]
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert str(private_path.parent) not in log_text
    assert secret not in log_text
    assert provider_secret not in log_text
    assert "[路径已隐藏]" in log_text
    assert "[密钥已隐藏]" in log_text


def test_dashboard_apis_and_model_switch(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    assert client.get("/health").get_json() == {"status": "ok"}

    meta = client.get("/api/meta").get_json()
    assert meta["filters"]["months"] == ["2026-08", "2026-07", "2026-06"]
    assert len(meta["model_profiles"]) >= 3

    summary = client.get("/api/summary?month=2026-07").get_json()
    assert summary["totals"]["transaction_count"] == 4
    assert summary["totals"]["expense_cents"] == 21_000
    assert summary["months"][0]["net_consumption_change_percent"] == 50.0

    transactions = client.get(
        "/api/transactions?month=2026-07&direction=支出&min_amount=100&page_size=10"
    ).get_json()
    assert transactions["total"] >= 1

    switched = client.post("/api/models/active", json={"profile_id": "deepseek"})
    assert switched.status_code == 200
    assert switched.get_json()["id"] == "deepseek"


def test_settings_and_import_pages_are_separate_routes(tmp_path: Path) -> None:
    client = make_client(tmp_path)

    settings = client.get("/settings")
    assert settings.status_code == 200
    settings_html = settings.data.decode("utf-8")
    assert 'id="model-profile"' in settings_html
    assert "history-dialog" not in settings_html
    assert "用户数据目录/wechat_ledger.db" in settings_html
    assert "data/wechat_ledger.db" not in settings_html

    imports = client.get("/imports")
    assert imports.status_code == 200
    imports_html = imports.data.decode("utf-8")
    assert 'id="history-list"' in imports_html
    assert "<dialog" not in imports_html

    history = client.get("/api/imports?limit=10")
    assert history.status_code == 200
    assert len(history.get_json()["items"]) == 1


def test_dashboard_trend_chart_uses_scrollable_fixed_width_bars(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    dashboard_html = client.get("/").data.decode("utf-8")
    assert 'id="trend-chart" class="svg-chart"' in dashboard_html
    assert "仅发送月度与分类汇总，不发送单笔流水" in dashboard_html

    styles = client.get("/static/styles.css").data.decode("utf-8")
    script = client.get("/static/app.js").data.decode("utf-8")
    assert "height: 250px" in styles
    assert "overflow-x: scroll" in styles
    assert "scrollbar-gutter: stable" in styles
    assert ".chart-label { fill: #80868b; font-size: 11px; }" in styles
    assert ".trend-value { font-size: 12px;" in styles
    assert "const minimumGroupStep = 88;" in script
    assert "const seriesWidth = 38;" in script
    assert "const barWidth = 28;" in script
    assert "const barGap = 8;" in script
    assert "rows.length * minimumGroupStep" in script
    assert "const barHeight = value > 0 ? Math.max(1.5" in script
    assert "const scrollLeft = el.trendChart.scrollLeft;" in script


def test_person_delete_control_is_wired(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    html = client.get("/").data.decode("utf-8")
    script = client.get("/static/app.js").data.decode("utf-8")

    assert 'id="delete-person"' in html
    assert "deleteSelectedPerson" in script
    assert 'method: "DELETE"' in script
    assert "window.confirm(" in script
    assert "请先在“导入记录”中修改归属。" in script


def test_frontend_reports_completed_mutations_and_refreshes_people(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    dashboard_script = client.get("/static/app.js").data.decode("utf-8")
    imports_script = client.get("/static/imports.js").data.decode("utf-8")

    assert "账单已导入，但页面刷新失败" in dashboard_script
    assert "人员已删除，但页面刷新失败" in dashboard_script
    assert 'el.refreshImports.addEventListener("click", refreshPersonsAndImports);' in imports_script
    assert 'form.append("person_id"' not in dashboard_script
    assert 'form.append("person_id"' not in imports_script


def test_mixed_invalid_upload_does_not_save_prior_files(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    response = client.post(
        "/api/import",
        data={
            "files": [
                (
                    io.BytesIO(
                        build_synthetic_bills(tmp_path / "upload-bills").combined.read_bytes()
                    ),
                    "valid.xlsx",
                ),
                (io.BytesIO(b"not a bill"), "invalid.txt"),
            ]
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    import_dir = Path(client.application.config["IMPORT_DIR"])
    assert not list(import_dir.iterdir())


def test_multi_upload_keeps_success_when_an_xlsx_is_broken(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    client = make_client(tmp_path)
    valid = xlsx_bill("partial-valid.xlsx", nickname="部分成功", transaction_id="partial-ok")

    response = client.post(
        "/api/import",
        data={
            "files": [
                (io.BytesIO(valid.read_bytes()), valid.name),
                (io.BytesIO(b"not a workbook"), "partial-broken.xlsx"),
            ]
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 207
    payload = response.get_json()
    assert payload["success_count"] == 1
    assert payload["failed_count"] == 1
    succeeded = next(item for item in payload["files"] if item["status"] == "success")
    failed = next(item for item in payload["files"] if item["status"] == "failed")
    assert succeeded["person_name"] == "部分成功"
    assert failed["person_name"] == "未指定"
    assert client.get(
        f"/api/transactions?person_id={succeeded['person_id']}&page_size=10"
    ).get_json()["total"] == 1


def test_csv_and_self_contained_html_exports(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    csv_response = client.get("/api/export/csv?month=2026-06")
    assert csv_response.status_code == 200
    assert "交易时间" in csv_response.data.decode("utf-8-sig")

    html_response = client.get("/api/export/html?month=2026-07")
    assert html_response.status_code == 200
    html = html_response.data.decode("utf-8")
    assert "微信账单" in html
    assert "2026-07" in html
    assert '<div id="daily-chart" class="daily-chart"></div>' in html
    assert 'id="daily-detail"' in html
    assert 'col.setAttribute("aria-pressed"' in html
    assert 'className = "daily-value"' in html
    assert 'label.textContent = `¥${dailyAmountLabel(value)}`' in html
    assert '.daily-series.income i { background:var(--blue); }' in html
    assert '.daily-series.expense i { background:var(--red); }' in html
    assert '.day-column .income { background:var(--blue); }' not in html
    assert 'overflow-x:scroll' in html
    assert "月度收支" not in html
    assert "https://" not in html
    report_match = re.search(
        r'<script id="report-data" type="application/json">(.*?)</script>',
        html,
        flags=re.DOTALL,
    )
    assert report_match is not None
    report = json.loads(report_match.group(1))
    assert report["transactions"]


def test_exported_html_script_is_valid_javascript(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for exported report JavaScript validation")
    html = make_client(tmp_path).get("/api/export/html?month=2026-07").data.decode("utf-8")
    script_match = re.search(r"<script>\s*(.*?)</script>", html, flags=re.DOTALL)
    assert script_match is not None
    result = subprocess.run(
        [node, "--check", "-"],
        input=script_match.group(1),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_exports_escape_untrusted_text_and_hide_absolute_source_path(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    database = client.application.config["DB_PATH"]
    source_path = tmp_path / "private" / "账单.xlsx"
    injected = "</ScRiPt><script>globalThis.injected=true</script>"
    connection = connect_db(database)
    try:
        with connection:
            connection.execute(
                """
                UPDATE transactions
                SET counterparty = ?, item = ?, source_file = ?
                WHERE id = (SELECT id FROM transactions ORDER BY id LIMIT 1)
                """,
                ("=1+1", injected, str(source_path)),
            )
    finally:
        connection.close()

    csv_text = client.get("/api/export/csv").data.decode("utf-8-sig")
    assert "'=1+1" in csv_text
    assert str(source_path.parent) not in csv_text
    assert source_path.name in csv_text

    html = client.get("/api/export/html").data.decode("utf-8")
    assert injected not in html
    assert "\\u003c/ScRiPt" in html
    assert str(source_path.parent) not in html
    report_match = re.search(
        r'<script id="report-data" type="application/json">(.*?)</script>',
        html,
        flags=re.DOTALL,
    )
    assert report_match is not None
    report = json.loads(report_match.group(1))
    assert source_path.name in {row["source_file"] for row in report["transactions"]}


def test_manual_category_api(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    item = client.get("/api/transactions?page_size=1").get_json()["items"][0]
    response = client.post(
        f"/api/transactions/{item['id']}/category", json={"category": "人工复核"}
    )
    assert response.status_code == 200
    assert response.get_json()["category"] == "人工复核"


def test_person_creation_import_and_filtered_apis(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    created = client.post("/api/persons", json={"name": "家人"})
    assert created.status_code == 200
    person_id = created.get_json()["id"]

    imported = client.post(
        "/api/import",
        data={
            "person_id": str(person_id),
            "files": (
                io.BytesIO(
                    build_synthetic_bills(tmp_path / "upload-bills").combined.read_bytes()
                ),
                "synthetic-multi-month.xlsx",
            ),
        },
        content_type="multipart/form-data",
    )
    assert imported.status_code == 200
    assert imported.get_json()["inserted"] == 10

    summary = client.get(f"/api/summary?person_id={person_id}").get_json()
    assert summary["totals"]["transaction_count"] == 10
    transactions = client.get(
        f"/api/transactions?person_id={person_id}&page_size=100"
    ).get_json()
    assert transactions["total"] == 10
    assert {row["person_name"] for row in transactions["items"]} == {"家人"}

    meta = client.get("/api/meta").get_json()
    assert any(person["name"] == "家人" for person in meta["persons"])
    history = client.get("/api/imports").get_json()["items"]
    assert history[0]["person_name"] == "家人"
    csv_text = client.get(f"/api/export/csv?person_id={person_id}").data.decode("utf-8-sig")
    assert csv_text.splitlines()[0].startswith("人员,")
    assert "家人" in csv_text


def test_upload_without_person_id_uses_xlsx_a2_nickname(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    client = make_client(tmp_path)
    bill = xlsx_bill("api-automatic.xlsx", nickname="接口昵称", transaction_id="api-auto")

    response = client.post(
        "/api/import",
        data={"files": (io.BytesIO(bill.read_bytes()), bill.name)},
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["inserted"] == 1
    assert payload["files"][0]["person_name"] == "接口昵称"
    person_id = payload["files"][0]["person_id"]
    assert any(
        person["id"] == person_id and person["name"] == "接口昵称"
        for person in client.get("/api/persons").get_json()["items"]
    )
    transactions = client.get(
        f"/api/transactions?person_id={person_id}&page_size=10"
    ).get_json()
    assert transactions["total"] == 1
    assert transactions["items"][0]["transaction_id"] == "api-auto"


def test_meta_filters_available_months_by_person(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    person_id = client.post("/api/persons", json={"name": "八月账单"}).get_json()["id"]
    imported = client.post(
        "/api/import",
        data={
            "person_id": str(person_id),
            "files": (
                io.BytesIO(
                    build_synthetic_bills(tmp_path / "upload-bills").august.read_bytes()
                ),
                "synthetic-2026-08.xlsx",
            ),
        },
        content_type="multipart/form-data",
    )
    assert imported.status_code == 200

    scoped = client.get(f"/api/meta?person_id={person_id}").get_json()
    assert scoped["filters"]["months"] == ["2026-08"]
    assert client.get("/api/meta?person_id=not-a-number").status_code == 400


def test_person_endpoints_reject_invalid_payloads_and_unknown_ids(tmp_path: Path) -> None:
    client = make_client(tmp_path)

    for payload in (["不是对象"], "不是对象", 42, True):
        response = client.post("/api/persons", json=payload)
        assert response.status_code == 400
        assert response.get_json()["error"] == "请求内容必须是 JSON 对象"

    for path in (
        "/api/meta?person_id=999999",
        "/api/summary?person_id=999999",
        "/api/transactions?person_id=999999",
        "/api/export/csv?person_id=999999",
        "/api/export/html?person_id=999999",
    ):
        response = client.get(path)
        assert response.status_code == 400
        assert response.get_json()["error"] == "人员不存在"

    advice = client.post(
        "/api/ai/financial-advice",
        json={"person_id": 999999, "months": ["2026-07"]},
    )
    assert advice.status_code == 400
    assert advice.get_json()["error"] == "人员不存在"


def test_person_and_import_ownership_can_be_edited(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    persons = client.get("/api/persons").get_json()["items"]
    source_person = next(person for person in persons if person["transaction_count"] == 10)
    target_person = client.post("/api/persons", json={"name": "家人"}).get_json()

    renamed = client.patch(
        f"/api/persons/{target_person['id']}", json={"name": "家庭账本"}
    )
    assert renamed.status_code == 200
    assert renamed.get_json()["name"] == "家庭账本"

    import_id = client.get("/api/imports").get_json()["items"][0]["id"]
    moved = client.patch(
        f"/api/imports/{import_id}", json={"person_id": target_person["id"]}
    )
    assert moved.status_code == 200
    assert moved.get_json()["person_name"] == "家庭账本"
    assert moved.get_json()["moved_transactions"] == 10
    assert client.get(f"/api/summary?person_id={source_person['id']}").get_json()["totals"][
        "transaction_count"
    ] == 0
    assert client.get(f"/api/summary?person_id={target_person['id']}").get_json()["totals"][
        "transaction_count"
    ] == 10

    assert client.patch(
        f"/api/persons/{target_person['id']}", json={"name": None}
    ).status_code == 400


def test_empty_person_can_be_deleted_through_api(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    person = client.post("/api/persons", json={"name": "临时人员"}).get_json()
    rules_response = client.patch(
        f"/api/persons/{person['id']}/receipt-rules",
        json={"rules": [{"transaction_type": "转账", "mode": "exclude"}]},
    )
    assert rules_response.status_code == 200

    response = client.delete(f"/api/persons/{person['id']}")

    assert response.status_code == 200
    assert response.get_json() == {
        "deleted": True,
        "id": person["id"],
        "name": "临时人员",
    }
    assert all(
        item["id"] != person["id"]
        for item in client.get("/api/persons").get_json()["items"]
    )
    assert all(
        item["id"] != person["id"]
        for item in client.get("/api/meta").get_json()["persons"]
    )
    with connect_db(client.application.config["DB_PATH"]) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM receipt_type_rules WHERE person_id = ?",
            (person["id"],),
        ).fetchone()[0] == 0

    repeated = client.delete(f"/api/persons/{person['id']}")
    assert repeated.status_code == 404
    assert repeated.get_json()["error"] == "人员不存在"


def test_person_delete_api_reports_system_and_ownership_conflicts(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    persons = client.get("/api/persons").get_json()["items"]
    default_person = next(person for person in persons if person["name"] == "未指定")
    target_person = client.post("/api/persons", json={"name": "家人"}).get_json()
    import_id = client.get("/api/imports").get_json()["items"][0]["id"]
    moved = client.patch(
        f"/api/imports/{import_id}", json={"person_id": target_person["id"]}
    )
    assert moved.status_code == 200

    system_response = client.delete(f"/api/persons/{default_person['id']}")
    assert system_response.status_code == 400
    assert "系统人员" in system_response.get_json()["error"]

    occupied_response = client.delete(f"/api/persons/{target_person['id']}")
    assert occupied_response.status_code == 409
    assert "先在导入记录中修改归属" in occupied_response.get_json()["error"]
    assert client.get(f"/api/summary?person_id={target_person['id']}").get_json()["totals"][
        "transaction_count"
    ] == 10
    assert client.get("/api/imports").get_json()["items"][0]["person_id"] == target_person["id"]

    unknown_response = client.delete("/api/persons/999999")
    assert unknown_response.status_code == 404
    assert unknown_response.get_json()["error"] == "人员不存在"
