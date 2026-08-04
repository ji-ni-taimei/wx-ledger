from __future__ import annotations

import json
import urllib.error
from io import BytesIO
from pathlib import Path

import pytest

from app import create_app
from ledger_app import FinancialAdviceError, generate_financial_advice, import_file
from conftest import build_synthetic_bills


ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    def __init__(self, payload: dict):
        self.payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self) -> bytes:
        return self.payload


def make_client(tmp_path: Path, *, configured: bool = True):
    database = tmp_path / "ledger.db"
    synthetic = build_synthetic_bills(tmp_path / "synthetic-bills")
    import_file(
        synthetic.combined,
        database,
        category_config=ROOT / "config" / "categories.json",
    )
    config = tmp_path / "models.json"
    config.write_text(
        json.dumps(
            {
                "secrets_file": "model_secrets.json",
                "profiles": [
                    {
                        "id": "test-provider",
                        "name": "Test Provider",
                        "base_url": "https://example.invalid/v1",
                        "model": "test-model",
                        "api_key_env": "TEST_PROVIDER_API_KEY",
                        "timeout": 5,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    if configured:
        (tmp_path / "model_secrets.json").write_text(
            json.dumps({"keys": {"test-provider": "local-test-secret"}}),
            encoding="utf-8",
        )
    app = create_app(
        {
            "TESTING": True,
            "DB_PATH": database,
            "IMPORT_DIR": tmp_path / "imports",
            "OUTPUT_DIR": tmp_path / "output",
            "CATEGORY_CONFIG": ROOT / "config" / "categories.json",
            "MODEL_CONFIG": config,
        }
    )
    return app.test_client()


def test_financial_advice_sends_only_allowlisted_aggregates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": (
                                "<think>aggregate data only</think>\n"
                                '{"overview":"现金流为正，但支出结构仍可优化。",'
                                '"allocation":[{"name":"必要支出","percent":60,"reason":"控制固定开销"},'
                                '{"name":"储蓄","percent":40,"reason":"建立缓冲"}],'
                                '"risks":["部分分类支出占比较高"],'
                                '"actions":["设置分类预算","每周复盘一次"]}'
                            )
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr("ledger_app.advice.urllib.request.urlopen", fake_urlopen)
    response = client.post("/api/ai/financial-advice", json={"months": "2026-06,2026-07"})

    assert response.status_code == 200
    result = response.get_json()
    assert result["period_label"] == "2026-06 至 2026-07"
    assert result["model_name"] == "Test Provider"
    assert [row["percent"] for row in result["allocation"]] == [60.0, 40.0]
    assert sum(row["amount_yuan"] for row in result["allocation"]) == pytest.approx(227.5)

    body = captured["body"]
    user_context = json.loads(body["messages"][1]["content"])
    assert set(user_context) == {"months", "totals", "category_breakdown"}
    assert set(user_context["months"][0]) == {
        "month",
        "income_yuan",
        "expense_yuan",
        "net_cashflow_yuan",
        "refund_yuan",
        "net_consumption_yuan",
        "transaction_count",
        "active_days",
    }
    serialized = json.dumps(user_context, ensure_ascii=False)
    for forbidden in (
        "transaction_id",
        "merchant_id",
        "counterparty",
        "item",
        "note",
        "transaction_time",
        "source_file",
        "payment_method",
        "status",
        "hour",
    ):
        assert forbidden not in serialized
    assert "local-test-secret" not in json.dumps(result, ensure_ascii=False)


def test_financial_advice_without_api_key_fails_without_calling_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path, configured=False)

    def unexpected_call(*_args, **_kwargs):
        raise AssertionError("external model must not be called without a key")

    monkeypatch.setattr("ledger_app.advice.urllib.request.urlopen", unexpected_call)
    response = client.post("/api/ai/financial-advice", json={"months": "2026-07"})

    assert response.status_code == 503
    assert "API Key" in response.get_json()["error"]


def test_financial_advice_reports_upstream_billing_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)

    def billing_error(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            402,
            "Payment Required",
            {},
            BytesIO(json.dumps({"error": {"message": "余额不足"}}).encode("utf-8")),
        )

    monkeypatch.setattr("ledger_app.advice.urllib.request.urlopen", billing_error)
    response = client.post("/api/ai/financial-advice", json={"months": "2026-07"})

    assert response.status_code == 503
    assert response.get_json()["error"] == "外部模型请求失败（HTTP 402）：余额不足"


def test_financial_advice_rejects_non_https_before_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_network(*_args, **_kwargs):
        raise AssertionError("非 HTTPS 配置不得发起网络请求")

    monkeypatch.setattr("ledger_app.advice.urllib.request.urlopen", unexpected_network)
    summary = {
        "months": [
            {
                "month": "2026-07",
                "income_yuan": 100,
                "expense_yuan": 50,
                "net_cashflow_yuan": 50,
                "refund_yuan": 0,
                "net_consumption_yuan": 50,
                "transaction_count": 2,
                "active_days": 1,
            }
        ],
        "totals": {"income_yuan": 100, "expense_yuan": 50, "month_count": 1},
        "breakdowns": {"category": []},
    }

    with pytest.raises(FinancialAdviceError, match="HTTPS"):
        generate_financial_advice(
            summary,
            profile={
                "id": "unsafe",
                "name": "Unsafe",
                "base_url": "http://127.0.0.1:8080/v1",
                "model": "test-model",
                "api_key_env": "UNSAFE_ADVICE_TEST_KEY",
                "_api_key": "runtime-" + "test-key",
            },
        )


@pytest.mark.parametrize("months", ["2026-13", {"month": "2026-07"}, 202607])
def test_financial_advice_rejects_invalid_months(tmp_path: Path, months) -> None:
    client = make_client(tmp_path)
    response = client.post("/api/ai/financial-advice", json={"months": months})
    assert response.status_code == 400
