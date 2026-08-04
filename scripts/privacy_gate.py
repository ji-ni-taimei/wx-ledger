"""发布前隐私门禁。

该脚本只检查将要进入 Git 的路径和文件内容，不会修改文件。工作树模式在
Git 仓库中使用 Git 的候选列表；在尚未 ``git init`` 的目录中扫描实际工作树，
以便第一次开源前也能发现遗留的私有数据。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Iterable, Sequence


# 只用相对路径输出问题，避免门禁本身把用户名或完整本机路径写入日志。
FORBIDDEN_DIRS = frozenset(
    {
        "data",
        "output",
        "成果物",
        "artifacts",
        "artifact",
        "release",
        "dist",
        "build",
        "backup",
        "backups",
        "log",
        "logs",
        "secrets",
        "credentials",
    }
)
FORBIDDEN_SUFFIXES = (
    ".xlsx",
    ".xls",
    ".xlsm",
    ".csv",
    ".tsv",
    ".ods",
    ".sqlite",
    ".sqlite3",
    ".bak",
    ".backup",
    ".log",
    ".wal",
    ".shm",
    ".zip",
    ".7z",
    ".rar",
    ".exe",
    ".msi",
    ".pdf",
)
ZIP_SUFFIXES = frozenset({".zip", ".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm", ".jar"})
ALLOWED_EXAMPLE_NAMES = frozenset({"model_secrets.example.json"})


@dataclass(frozen=True)
class Finding:
    """A privacy issue without sensitive excerpts from the matched content."""

    path: Path
    reason: str


# These expressions intentionally identify data, rather than merely looking for
# words such as ``Users`` in source code.  No real example value is present here.
WINDOWS_USER_PATH_RE = re.compile(r"(?i)(?:\b[A-Z]:[\\/]+Users[\\/]+|\\\\[^\\/\s]+[\\/]+Users[\\/]+)")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9._%+\-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
CN_ID_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:18|19|20|21)\d{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx](?!\d)"
)
TOKEN_RES = (
    re.compile(r"\bsk[-_][A-Za-z0-9][A-Za-z0-9_-]{15,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b"),
)
ASSIGNED_SECRET_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|password|access[_-]?token|private[_-]?key|account[_-]?key)"
    # 代码中的 ``api_key = get_key()`` 不是泄露；无引号值只允许看起来
    # 像令牌的长字面量，避免把函数名或变量名当作密钥。
    r"\s*[\"']?\s*[:=]\s*(?:\"([^\"]{16,})\"|'([^']{16,})'|([A-Za-z0-9][A-Za-z0-9./+=-]{23,}))"
)
PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")
JINJA_REPORT_DATA_RE = re.compile(r"\{\{\s*report_data\s*\|\s*tojson(?:\([^)]*\))?\s*\}\}")
PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:\$\{[^}]+\}|<[^>]+>|your[_-].*|replace[_-].*|change[_-].*|"
    r"example(?:[_-].*)?|placeholder(?:[_-].*)?|test(?:[_-].*)?|none|null)$"
)


def _relative(path: Path, root: Path | None) -> Path:
    """Return a stable path for display and tests."""

    try:
        return path.resolve().relative_to((root or path.parent).resolve())
    except ValueError:
        return Path(path.name)


def _is_example_secret(path: Path) -> bool:
    return path.name.lower() in ALLOWED_EXAMPLE_NAMES


def check_path(path: Path) -> list[str]:
    """Return path-policy violations for one candidate path."""

    name = path.name.lower()
    parts = {part.lower() for part in path.parts}
    findings: list[str] = []

    if parts & {part.lower() for part in FORBIDDEN_DIRS}:
        # The example configuration is intentionally allowed even if a caller
        # stores it below a directory named ``config`` (which is not forbidden).
        findings.append("私有数据或构建产物目录")

    if name != ".gitignore" and any(name.endswith(suffix) for suffix in FORBIDDEN_SUFFIXES):
        findings.append("私有数据、备份或构建产物文件扩展名")
    if re.search(r"(?i)\.db(?:[-_.].*)?$", name):
        findings.append("数据库文件扩展名")
    if name == ".env" or name.startswith(".env.") or ".env." in name or name.endswith((".env", ".envrc")):
        findings.append("环境变量文件")

    certificate_suffixes = (
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".crt",
        ".cer",
        ".der",
        ".jks",
        ".keystore",
        ".ovpn",
    )
    private_key_names = {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}
    if name.endswith(certificate_suffixes) or any(
        name == key_name or name.startswith(f"{key_name}.") for key_name in private_key_names
    ):
        findings.append("证书或私钥文件")

    if not _is_example_secret(path) and (
        "secret" in name
        or "credential" in name
        or "password" in name
        or "service-account" in name
        or "service_account" in name
        or name in {"direct_url.json", "credentials.json", ".npmrc", ".pypirc", ".netrc"}
    ):
        findings.append("密钥或凭据文件名")

    # Portable/installer files are not source and often embed local metadata.
    if re.search(r"(?i)(?:portable|installer|setup|release)", name) and path.suffix.lower() in {
        ".exe",
        ".msi",
        ".zip",
        ".7z",
    }:
        findings.append("便携版或发布归档")
    return findings


def _looks_placeholder(value: str) -> bool:
    value = value.strip().strip("\"'")
    return not value or bool(PLACEHOLDER_RE.fullmatch(value))


def _decode_text(raw: bytes) -> str:
    """Decode common text encodings while preserving ASCII PII markers."""

    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    # XML properties are occasionally written as UTF-16 without a BOM.  A NUL
    # in the first chunk is a reliable enough signal for this bounded scan.
    if b"\x00" in raw[:256]:
        for encoding in ("utf-16-le", "utf-16-be"):
            decoded = raw.decode(encoding, errors="ignore")
            if "Users" in decoded or "@" in decoded or "sk-" in decoded:
                return decoded
    return raw.decode("utf-8", errors="ignore")


def scan_text(text: str) -> list[str]:
    """Find PII and credential patterns without returning matched values."""

    reasons: list[str] = []
    if WINDOWS_USER_PATH_RE.search(text):
        reasons.append("文本包含本机用户目录路径")
    if EMAIL_RE.search(text):
        reasons.append("文本包含邮箱地址")
    if PHONE_RE.search(text):
        reasons.append("文本包含手机号")
    if CN_ID_RE.search(text):
        reasons.append("文本包含身份证号")
    if any(pattern.search(text) for pattern in TOKEN_RES):
        reasons.append("文本包含疑似访问令牌")
    if PRIVATE_KEY_RE.search(text):
        reasons.append("文本包含私钥")
    for match in ASSIGNED_SECRET_RE.finditer(text):
        value = next((group for group in match.groups() if group is not None), "")
        if not _looks_placeholder(value):
            reasons.append("文本包含疑似密钥赋值")
            break
    return reasons


def _is_rendered_wechat_report(path: Path, text: str) -> bool:
    """Conservatively identify generated ledger reports, not source templates."""

    if path.suffix.lower() not in {".html", ".htm"} or JINJA_REPORT_DATA_RE.search(text):
        return False
    if "<html" not in text.lower() or "金额" not in text:
        return False
    required_fields = ("交易对方", "交易单号", "来源文件")
    if not all(field in text for field in required_fields):
        return False
    report_branding = ("微信账单分析报告", "微信支付账单", "商户收款统计报告")
    has_embedded_report = "report-data" in text and "transactions" in text
    return any(title in text for title in report_branding) and has_embedded_report


def _scan_zip(source: Path | BytesIO) -> list[str]:
    """Inspect archive names, comments and Office XML metadata for local paths."""

    reasons: list[str] = []
    try:
        with zipfile.ZipFile(source) as archive:
            if scan_text(_decode_text(archive.comment)):
                reasons.append("压缩包元数据包含敏感信息")
            for info in archive.infolist():
                metadata = " ".join(
                    [
                        info.filename,
                        _decode_text(info.comment),
                        _decode_text(info.extra),
                    ]
                )
                if scan_text(metadata):
                    reasons.append("压缩包文件名或元数据包含敏感信息")
                # Office core/custom properties are XML.  Reading small textual
                # members also catches a local path accidentally embedded in a
                # generated report while bounding resource use.
                lower_name = info.filename.lower()
                if info.file_size <= 2 * 1024 * 1024 and (
                    lower_name.startswith("docprops/")
                    or lower_name.endswith((".xml", ".json", ".txt", ".html", ".htm"))
                ):
                    try:
                        content = archive.read(info)
                    except (OSError, RuntimeError, KeyError, zipfile.BadZipFile):
                        continue
                    if scan_text(_decode_text(content)):
                        reasons.append("压缩包内容或 Office 元数据包含敏感信息")
    except (OSError, zipfile.BadZipFile):
        # A malformed archive is handled by the extension policy; do not crash
        # the gate while trying to inspect it.
        return reasons
    return list(dict.fromkeys(reasons))


def _inspect_blob(
    path: Path,
    raw: bytes,
    *,
    root: Path | None = None,
    max_text_bytes: int = 5 * 1024 * 1024,
) -> list[Finding]:
    """Inspect bytes from a file or directly from the Git index."""

    relative = _relative(path, root)
    findings = [Finding(relative, reason) for reason in check_path(path)]
    if raw.lstrip().startswith(b"%PDF-"):
        findings.append(Finding(relative, "PDF 发布文件"))

    lower_suffix = path.suffix.lower()
    archive_bytes = BytesIO(raw)
    try:
        is_archive = lower_suffix in ZIP_SUFFIXES or zipfile.is_zipfile(archive_bytes)
    except (OSError, ValueError):
        is_archive = lower_suffix in ZIP_SUFFIXES
    if is_archive:
        findings.extend(Finding(relative, reason) for reason in _scan_zip(BytesIO(raw)))
        return _unique_findings(findings)

    if len(raw) > max_text_bytes or b"\x00" in raw[:4096]:
        return _unique_findings(findings)
    text = _decode_text(raw)
    findings.extend(Finding(relative, reason) for reason in scan_text(text))
    if _is_rendered_wechat_report(path, text):
        findings.append(Finding(relative, "已渲染的微信账单 HTML 报告"))
    return _unique_findings(findings)


def inspect_path(path: Path, *, root: Path | None = None, max_text_bytes: int = 5 * 1024 * 1024) -> list[Finding]:
    """Inspect one candidate and return policy findings."""

    path = Path(path)
    relative = _relative(path, root)
    findings = [Finding(relative, reason) for reason in check_path(path)]
    if not path.is_file():
        return findings

    lower_suffix = path.suffix.lower()
    try:
        is_archive = lower_suffix in ZIP_SUFFIXES or zipfile.is_zipfile(path)
    except OSError:
        is_archive = lower_suffix in ZIP_SUFFIXES
    if is_archive:
        findings.extend(Finding(relative, reason) for reason in _scan_zip(path))
        # Office files are binary ZIPs and should not be decoded as plain text.
        return _unique_findings(findings)

    try:
        size = path.stat().st_size
        if size > max_text_bytes:
            return _unique_findings(findings)
        raw = path.read_bytes()
    except OSError:
        return _unique_findings(findings)
    return _unique_findings([*findings, *_inspect_blob(path, raw, root=root, max_text_bytes=max_text_bytes)])


def _unique_findings(findings: Iterable[Finding]) -> list[Finding]:
    seen: set[tuple[Path, str]] = set()
    unique: list[Finding] = []
    for finding in findings:
        key = (finding.path, finding.reason)
        if key not in seen:
            seen.add(key)
            unique.append(finding)
    return unique


def inspect_paths(paths: Iterable[Path], *, root: Path | None = None) -> list[Finding]:
    findings: list[Finding] = []
    for path in paths:
        findings.extend(inspect_path(path, root=root))
    return _unique_findings(findings)


def _git_command(root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None


def _git_command_bytes(root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            check=False,
            capture_output=True,
        )
    except OSError:
        return None


def _git_repository(root: Path) -> bool:
    result = _git_command(root, ["rev-parse", "--git-dir"])
    return bool(result and result.returncode == 0)


def _decode_git_paths(output: str) -> list[Path]:
    return [Path(item) for item in output.split("\x00") if item]


def collect_staged_paths(root: Path) -> tuple[list[Path], str | None]:
    """Return staged paths, or a user-facing error when Git is unavailable."""

    if not _git_repository(root):
        return [], "--staged 需要在 Git 仓库中运行；当前目录未找到 .git。"
    result = _git_command(root, ["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"])
    if result is None or result.returncode != 0:
        detail = (result.stderr.strip() if result else "git 命令不可用")
        return [], f"读取 Git 暂存区失败：{detail}"
    return _decode_git_paths(result.stdout), None


def inspect_staged_paths(root: Path, paths: Iterable[Path]) -> tuple[list[Finding], str | None]:
    """Inspect blob bytes from the Git index, never the mutable working tree."""

    findings: list[Finding] = []
    for relative in paths:
        index_name = relative.as_posix()
        result = _git_command_bytes(root, ["cat-file", "blob", f":{index_name}"])
        if result is None or result.returncode != 0:
            detail = _decode_text(result.stderr).strip() if result else "git 命令不可用"
            return [], f"读取暂存对象 {relative} 失败：{detail}"
        findings.extend(_inspect_blob(root / relative, result.stdout, root=root))
    return _unique_findings(findings), None


def _fallback_working_tree(root: Path) -> list[Path]:
    ignored_dirs = {".git", ".venv", ".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache"}
    paths: list[Path] = []
    for directory, dir_names, file_names in __import__("os").walk(root):
        dir_names[:] = [name for name in dir_names if name not in ignored_dirs]
        for name in file_names:
            paths.append(Path(directory) / name)
    return paths


def collect_working_tree_paths(root: Path) -> list[Path]:
    """Return files that could be committed (or all files before Git init)."""

    if not _git_repository(root):
        return _fallback_working_tree(root)
    result = _git_command(root, ["ls-files", "--cached", "--others", "--exclude-standard", "-z"])
    if result is None or result.returncode != 0:
        return _fallback_working_tree(root)
    return [root / relative for relative in _decode_git_paths(result.stdout)]


def run_gate(root: Path, mode: str) -> int:
    root = root.resolve()
    if mode == "staged":
        relative_paths, error = collect_staged_paths(root)
        if error:
            print(f"隐私门禁错误：{error}", file=sys.stderr)
            return 2
        findings, error = inspect_staged_paths(root, relative_paths)
        if error:
            print(f"隐私门禁错误：{error}", file=sys.stderr)
            return 2
        checked_count = len(relative_paths)
    else:
        paths = collect_working_tree_paths(root)
        findings = inspect_paths(paths, root=root)
        checked_count = len(paths)
    if findings:
        print(f"隐私门禁失败：发现 {len(findings)} 项问题。", file=sys.stderr)
        for finding in findings:
            print(f"- {finding.path}: {finding.reason}", file=sys.stderr)
        return 1
    print(f"隐私门禁通过：已检查 {checked_count} 个候选文件。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="检查准备发布到 GitHub 的文件是否包含隐私数据")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--working-tree", action="store_true", help="检查工作树候选文件")
    mode.add_argument("--staged", action="store_true", help="只检查 Git 暂存区")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="项目根目录")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_gate(args.root, "staged" if args.staged else "working-tree")


if __name__ == "__main__":
    raise SystemExit(main())
