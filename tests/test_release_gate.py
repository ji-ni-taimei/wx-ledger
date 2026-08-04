from __future__ import annotations

import zipfile
from pathlib import Path

from scripts.release_gate import inspect_archive, inspect_directory


def _local_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "private-user" + "\\" + "ledger.db"


def test_clean_release_directory_passes(tmp_path: Path) -> None:
    release = tmp_path / "WxLedger"
    release.mkdir()
    (release / "WxLedger.exe").write_bytes(b"MZ clean portable payload")
    (release / "_internal").mkdir()
    (release / "_internal" / "runtime.txt").write_text("public runtime", encoding="utf-8")

    assert inspect_directory(release) == []


def test_release_directory_blocks_private_files_and_binary_paths(tmp_path: Path) -> None:
    release = tmp_path / "WxLedger"
    release.mkdir()
    (release / "direct_url.json").write_text("{}", encoding="utf-8")
    (release / "WxLedger.exe").write_bytes(("MZ " + _local_path()).encode("utf-8"))

    findings = inspect_directory(release)
    assert any("凭据" in finding.reason for finding in findings)
    assert any("本机路径" in finding.reason for finding in findings)


def test_release_zip_blocks_database_and_test_payload(tmp_path: Path) -> None:
    archive = tmp_path / "WxLedger.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("WxLedger/data/private.db", b"private")
        bundle.writestr("WxLedger/_internal/tests/test_core.pyc", b"synthetic-fixture")

    findings = inspect_archive(archive)
    assert any("数据库" in finding.reason or "运行数据" in finding.reason for finding in findings)
    assert any("测试" in finding.reason for finding in findings)
