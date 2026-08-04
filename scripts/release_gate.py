"""检查待发布的便携版目录或 ZIP 是否夹带私有数据。"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

try:
    from .privacy_gate import scan_text
except ImportError:  # Direct execution: ``python scripts/release_gate.py``.
    from privacy_gate import scan_text


FORBIDDEN_ROOT_DIR_NAMES = frozenset(
    {"data", "imports", "output", "logs", "backup", "backups"}
)
FORBIDDEN_ANYWHERE_DIR_NAMES = frozenset({"tests", ".pytest_cache"})
FORBIDDEN_FILE_NAMES = frozenset(
    {"direct_url.json", "model_secrets.json", "credentials.json", ".env"}
)
FORBIDDEN_SUFFIXES = (
    ".xlsx",
    ".xls",
    ".xlsm",
    ".csv",
    ".tsv",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".bak",
    ".backup",
    ".log",
    ".wal",
    ".shm",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
)
QA_MARKERS = (b"tests/test_", b"tests\\test_", b"synthetic-", b"qa_ledger", b"qa.db", b"test.db")
ASCII_RUN_RE = re.compile(rb"[\x20-\x7e]{8,}")
UTF16_LE_RUN_RE = re.compile(rb"(?:[\x20-\x7e]\x00){8,}")
RELEASE_PRIVATE_REASONS = frozenset(
    {
        "文本包含本机用户目录路径",
        "文本包含疑似访问令牌",
        "文本包含私钥",
    }
)


@dataclass(frozen=True)
class Finding:
    path: str
    reason: str


def _name_findings(name: str) -> list[str]:
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    lower_parts = tuple(part.lower() for part in path.parts)
    lower_name = path.name.lower()
    reasons: list[str] = []
    if lower_parts and lower_parts[0] in FORBIDDEN_ROOT_DIR_NAMES:
        reasons.append("包含运行数据或测试目录")
    if set(lower_parts) & FORBIDDEN_ANYWHERE_DIR_NAMES:
        reasons.append("包含运行数据或测试目录")
    if lower_name in FORBIDDEN_FILE_NAMES or lower_name.startswith(".env."):
        reasons.append("包含密钥、凭据或环境配置文件")
    if any(lower_name.endswith(suffix) for suffix in FORBIDDEN_SUFFIXES):
        reasons.append("包含账单、数据库、日志、备份或密钥文件")
    if re.search(r"(?i)\.(?:db|sqlite)(?:[-_.].*)?$", lower_name):
        reasons.append("包含数据库文件")
    return reasons


def _content_findings(raw: bytes) -> list[str]:
    reasons: list[str] = []
    lowered = raw.lower()
    if any(marker in lowered for marker in QA_MARKERS):
        reasons.append("内容包含测试或 QA 标记")

    text_runs: list[str] = []
    text_runs.extend(match.group().decode("ascii", errors="ignore") for match in ASCII_RUN_RE.finditer(raw))
    text_runs.extend(
        match.group().decode("utf-16-le", errors="ignore") for match in UTF16_LE_RUN_RE.finditer(raw)
    )
    for text in text_runs:
        if set(scan_text(text)) & RELEASE_PRIVATE_REASONS:
            reasons.append("内容包含本机路径或疑似密钥")
            break
    return reasons


def _unique(findings: Iterable[Finding]) -> list[Finding]:
    return list(dict.fromkeys(findings))


def inspect_directory(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        findings.extend(Finding(relative, reason) for reason in _name_findings(relative))
        try:
            raw = path.read_bytes()
        except OSError:
            findings.append(Finding(relative, "文件无法读取"))
            continue
        findings.extend(Finding(relative, reason) for reason in _content_findings(raw))
    return _unique(findings)


def inspect_archive(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    try:
        with zipfile.ZipFile(path) as archive:
            total_size = 0
            for info in archive.infolist():
                name = info.filename
                normalized = PurePosixPath(name.replace("\\", "/"))
                if normalized.is_absolute() or ".." in normalized.parts:
                    findings.append(Finding(name, "归档成员路径不安全"))
                    continue
                findings.extend(Finding(name, reason) for reason in _name_findings(name))
                if info.is_dir():
                    continue
                total_size += info.file_size
                if info.file_size > 256 * 1024 * 1024 or total_size > 1024 * 1024 * 1024:
                    findings.append(Finding(name, "归档内容体积异常，未完成隐私扫描"))
                    continue
                try:
                    raw = archive.read(info)
                except (OSError, RuntimeError, KeyError, zipfile.BadZipFile):
                    findings.append(Finding(name, "归档成员无法读取"))
                    continue
                findings.extend(Finding(name, reason) for reason in _content_findings(raw))
    except (OSError, zipfile.BadZipFile):
        return [Finding(path.name, "不是可读取的 ZIP 归档")]
    return _unique(findings)


def run_gate(path: Path) -> int:
    selected = path.resolve()
    if selected.is_dir():
        findings = inspect_directory(selected)
        kind = "目录"
    elif selected.is_file() and zipfile.is_zipfile(selected):
        findings = inspect_archive(selected)
        kind = "ZIP"
    else:
        print("Release 门禁错误：目标必须是构建目录或 ZIP 文件。", file=sys.stderr)
        return 2

    if findings:
        print(f"Release 门禁失败：发现 {len(findings)} 项问题。", file=sys.stderr)
        for finding in findings:
            print(f"- {finding.path}: {finding.reason}", file=sys.stderr)
        return 1
    print(f"Release 门禁通过：{kind}中未发现私有数据或测试产物。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="扫描待发布的 Windows 便携版目录或 ZIP")
    parser.add_argument("path", type=Path, help="PyInstaller 输出目录或最终 ZIP")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    return run_gate(build_parser().parse_args(argv).path)


if __name__ == "__main__":
    raise SystemExit(main())
