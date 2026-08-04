from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

from scripts.privacy_gate import inspect_path, run_gate, scan_text


def _local_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "private-user" + "\\" + "report.html"


def test_scan_text_detects_common_private_values() -> None:
    email = "person" + "@" + "example.com"
    phone = "138" + "00138000"
    identity = "110105" + "1949123" + "1002X"
    token = "sk-" + "a" * 24
    reasons = scan_text(f"{_local_path()} {email} {phone} {identity} {token}")
    assert "文本包含本机用户目录路径" in reasons
    assert "文本包含邮箱地址" in reasons
    assert "文本包含手机号" in reasons
    assert "文本包含身份证号" in reasons
    assert "文本包含疑似访问令牌" in reasons


def test_inspect_path_rejects_sensitive_extension_and_zip_metadata(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    database.write_text("safe", encoding="utf-8")
    findings = inspect_path(database, root=tmp_path)
    assert any("数据库" in finding.reason for finding in findings)

    archive = tmp_path / "public.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("docProps/core.xml", f"<creator>{_local_path()}</creator>")
    findings = inspect_path(archive, root=tmp_path)
    assert any("Office 元数据" in finding.reason or "内容" in finding.reason for finding in findings)


def test_example_secret_configuration_is_allowed(tmp_path: Path) -> None:
    example = tmp_path / "model_secrets.example.json"
    example.write_text('{"keys": {"provider-model": "${MODEL_API_KEY}"}}', encoding="utf-8")
    assert inspect_path(example, root=tmp_path) == []


def test_staged_mode_without_git_has_clear_error(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "privacy_gate.py"
    result = subprocess.run(
        [sys.executable, str(script), "--staged", "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 2
    assert "Git" in result.stderr
    assert ".git" in result.stderr


def test_staged_mode_reads_sensitive_content_from_index(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    candidate = tmp_path / "settings.txt"
    staged_secret = "api_key=\"" + "a" * 32 + "\""
    candidate.write_text(staged_secret, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "settings.txt"], check=True, capture_output=True)
    candidate.write_text("clean working tree", encoding="utf-8")

    assert run_gate(tmp_path, "staged") == 1


def test_rendered_wechat_report_is_blocked_but_jinja_template_is_allowed(tmp_path: Path) -> None:
    report_shell = """
    <html><head><title>微信账单分析报告</title></head><body>
    <table><th>交易对方</th><th>金额(元)</th><th>交易单号</th><th>来源文件</th></table>
    <script id="report-data" type="application/json">CONTENT</script>
    </body></html>
    """
    rendered = tmp_path / "report.html"
    rendered.write_text(
        report_shell.replace("CONTENT", '{"transactions": [{"counterparty": "测试商户"}]}'),
        encoding="utf-8",
    )
    assert any("已渲染" in finding.reason for finding in inspect_path(rendered, root=tmp_path))

    template = tmp_path / "report-template.html"
    template.write_text(report_shell.replace("CONTENT", "{{ report_data | tojson }}"), encoding="utf-8")
    assert not any("已渲染" in finding.reason for finding in inspect_path(template, root=tmp_path))


def test_pdf_extension_and_magic_are_blocked(tmp_path: Path) -> None:
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.7\n")
    assert any("PDF" in finding.reason or "构建产物" in finding.reason for finding in inspect_path(pdf, root=tmp_path))

    disguised = tmp_path / "report.bin"
    disguised.write_bytes(b"%PDF-1.7\n")
    assert any("PDF" in finding.reason for finding in inspect_path(disguised, root=tmp_path))
