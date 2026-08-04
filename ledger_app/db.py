"""SQLite storage and incremental import operations."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

from .classifier import (
    ClassificationResult,
    category_names,
    classification_cache_key,
    classify_by_rules,
    classify_with_api,
    get_model_profile,
    load_category_rules,
    load_model_profiles,
    public_model_profile,
)
from .parser import ParsedTransaction, discover_files, parse_bill
from .paths import get_db_path


# Path redaction is an idempotent data cleanup and does not change the SQLite
# schema, so retain the existing schema version for compatibility with older
# migration tooling and embedded callers.
SCHEMA_VERSION = 5
# Version 6 was briefly emitted by the privacy migration during development.
# Treat it as a compatible data-only revision so an existing local database
# remains readable while new databases continue to report the historical
# schema version.
_COMPATIBLE_SCHEMA_VERSION = 6
_PRIVACY_CLEANUP_SETTING = "privacy_cleanup_paths_and_errors_v1"
DEFAULT_PERSON_NAME = "未指定"
DEFAULT_DB_PATH = get_db_path()


class ImportOwnershipConflict(ValueError):
    """The selected import cannot be moved without losing or merging transactions."""


class PersonInUseError(ValueError):
    """The selected person still owns import history or transactions."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _source_basename(value: Any) -> str:
    """Normalize a stored source path to a filename without local path data."""
    text = str(value or "").strip()
    if not text:
        return ""
    # PurePosixPath handles both slash styles after normalizing Windows paths
    # and does not touch the filesystem while migrating old database rows.
    return PurePosixPath(text.replace("\\", "/")).name or text


def _safe_error_message(
    error: Any,
    *,
    secrets: Iterable[str] = (),
    fallback: str = "操作失败",
) -> str:
    """Keep errors useful without persisting paths or credential material."""
    message = str(error or "").strip()
    for secret in secrets:
        value = str(secret or "")
        if len(value) >= 4:
            message = message.replace(value, "[密钥已隐藏]")
    message = re.sub(r"(?i)\bsk[-_][A-Za-z0-9][A-Za-z0-9_-]{9,}\b", "[密钥已隐藏]", message)
    message = re.sub(
        r"(?i)(bearer\s+|api[_-]?key\s*[:=]\s*)[^\s,;]+",
        r"\1[密钥已隐藏]",
        message,
    )
    message = re.sub(r"(?i)(?:[A-Z]:[\\/]|\\\\)[^\r\n\"']+", "[路径已隐藏]", message)
    # Also cover POSIX paths when a database is moved between platforms.
    message = re.sub(
        r"(?<![\w:])/(?:Users|home|tmp|var|private)/[^\s\"']+",
        "[路径已隐藏]",
        message,
    )
    return message[:2000] or fallback


def _privacy_cleanup_is_complete(connection: sqlite3.Connection) -> bool:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(app_settings)").fetchall()
    }
    if not {"key", "value"}.issubset(columns):
        return False
    row = connection.execute(
        "SELECT value FROM app_settings WHERE key = ?",
        (_PRIVACY_CLEANUP_SETTING,),
    ).fetchone()
    return row is not None and str(row[0]) == "1"


def _mark_privacy_cleanup_complete(connection: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(app_settings)").fetchall()
    }
    if not {"key", "value", "updated_at"}.issubset(columns):
        return
    connection.execute(
        """
        INSERT INTO app_settings (key, value, updated_at)
        VALUES (?, '1', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (_PRIVACY_CLEANUP_SETTING, _now()),
    )


def _redact_stored_privacy_data(
    connection: sqlite3.Connection,
    *,
    force: bool = False,
) -> None:
    """Remove legacy private data once, recording completion in app_settings."""
    if not force and _privacy_cleanup_is_complete(connection):
        return
    for table in ("imports", "transactions"):
        columns = {
            row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if "source_file" not in columns:
            continue
        rows = connection.execute(f"SELECT id, source_file FROM {table}").fetchall()
        for row in rows:
            source_file = _source_basename(row[1])
            if source_file != row[1]:
                connection.execute(
                    f"UPDATE {table} SET source_file = ? WHERE id = ?",
                    (source_file, row[0]),
                )

    for table, fallback in (
        ("imports", "导入失败"),
        ("classification_cache", "模型分类失败"),
    ):
        columns = {
            row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if "error_message" not in columns:
            continue
        rows = connection.execute(
            f"SELECT rowid, error_message FROM {table} "
            "WHERE error_message IS NOT NULL AND error_message <> ''"
        ).fetchall()
        for row in rows:
            safe_message = _safe_error_message(row[1], fallback=fallback)
            if safe_message != row[1]:
                connection.execute(
                    f"UPDATE {table} SET error_message = ? WHERE rowid = ?",
                    (safe_message, row[0]),
                )
    _mark_privacy_cleanup_complete(connection)


def _resolve_db_path(db_path: str | Path | None) -> Path:
    if str(db_path or "") == ":memory:":
        return Path(":memory:")
    # Resolve the environment-backed default at call time.  This keeps tests
    # and embedded deployments able to set WX_LEDGER_DATA_DIR before startup.
    path = Path(db_path).expanduser().resolve() if db_path else get_db_path()
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def connect_db(db_path: str | Path | None = None, *, initialize: bool = True) -> sqlite3.Connection:
    path = _resolve_db_path(db_path)
    connection = sqlite3.connect(path, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    if initialize:
        _migrate(connection)
    return connection


def init_db(db_path: str | Path | None = None) -> Path:
    """Create/migrate the database and return its absolute path."""
    path = _resolve_db_path(db_path)
    connection = connect_db(path, initialize=False)
    try:
        _migrate(connection)
    finally:
        connection.close()
    return path


def _normalize_wechat_nickname(value: Any) -> str:
    nickname = str(value or "").strip()
    if not nickname:
        raise ValueError("账单 A2 的微信昵称不能为空")
    if len(nickname) > 80:
        raise ValueError("账单 A2 的微信昵称不能超过 80 个字符")
    if any(ord(char) < 32 for char in nickname):
        raise ValueError("账单 A2 的微信昵称包含无效字符")
    return nickname


def _historical_default_import_conflict(
    connection: sqlite3.Connection,
    file_hash: str | None,
    nickname: Any,
) -> sqlite3.Row | None:
    """Find legacy successful imports that would be duplicated by auto-routing."""
    normalized_nickname = ""
    if nickname not in (None, ""):
        try:
            normalized_nickname = _normalize_wechat_nickname(nickname).casefold()
        except ValueError:
            normalized_nickname = ""
    if not normalized_nickname:
        return None
    rows = connection.execute(
        """
        SELECT imports.id, imports.file_hash, imports.metadata_json, imports.total_rows,
               (
                   SELECT COUNT(*) FROM transactions
                   WHERE transactions.source_import_id = imports.id
               ) AS linked_transaction_count
        FROM imports
        JOIN persons ON persons.id = imports.person_id
        WHERE imports.status = 'success' AND persons.name = ?
        ORDER BY imports.id DESC
        """,
        (DEFAULT_PERSON_NAME,),
    ).fetchall()
    matches: list[sqlite3.Row] = []
    for row in rows:
        matches_file = bool(file_hash and row["file_hash"] and row["file_hash"] == file_hash)
        matches_nickname = False
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
            historical_nickname = _normalize_wechat_nickname(
                metadata.get("nickname") if isinstance(metadata, Mapping) else None
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            historical_nickname = ""
        if historical_nickname:
            matches_nickname = historical_nickname.casefold() == normalized_nickname
        if not (matches_file or matches_nickname):
            continue
        matches.append(row)
        if int(row["linked_transaction_count"] or 0) == int(row["total_rows"] or 0):
            return row
    return matches[0] if matches else None


def _backfill_wechat_nicknames(connection: sqlite3.Connection) -> None:
    candidates_by_person: dict[int, dict[str, str]] = {}
    owners_by_nickname: dict[str, set[int]] = {}
    rows = connection.execute(
        """
        SELECT imports.person_id, imports.metadata_json
        FROM imports
        JOIN persons ON persons.id = imports.person_id
        WHERE persons.name <> ?
        ORDER BY imports.id
        """,
        (DEFAULT_PERSON_NAME,),
    ).fetchall()
    for row in rows:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
            if not isinstance(metadata, Mapping):
                continue
            nickname = _normalize_wechat_nickname(metadata.get("nickname"))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        person_id = int(row["person_id"])
        nickname_key = nickname.casefold()
        candidates_by_person.setdefault(person_id, {}).setdefault(nickname_key, nickname)
        owners_by_nickname.setdefault(nickname_key, set()).add(person_id)

    for person_id, candidates in candidates_by_person.items():
        if len(candidates) != 1:
            continue
        nickname_key, nickname = next(iter(candidates.items()))
        if owners_by_nickname.get(nickname_key) != {person_id}:
            continue
        connection.execute(
            """
            UPDATE persons
            SET wechat_nickname = ?
            WHERE id = ? AND (wechat_nickname IS NULL OR wechat_nickname = '')
            """,
            (nickname, person_id),
        )


def _migrate(connection: sqlite3.Connection) -> None:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version > _COMPATIBLE_SCHEMA_VERSION:
        raise RuntimeError(f"数据库版本 {version} 高于程序支持的版本 {SCHEMA_VERSION}")
    if version == 0:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS persons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                wechat_nickname TEXT COLLATE NOCASE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_persons_wechat_nickname_unique
            ON persons(wechat_nickname)
            WHERE wechat_nickname IS NOT NULL AND wechat_nickname <> '';

            INSERT OR IGNORE INTO persons (id, name, created_at, updated_at)
            VALUES (1, '未指定', datetime('now'), datetime('now'));

            CREATE TABLE IF NOT EXISTS imports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_file TEXT NOT NULL,
                person_id INTEGER NOT NULL DEFAULT 1 REFERENCES persons(id) ON DELETE RESTRICT,
                file_hash TEXT,
                imported_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('success', 'failed')),
                total_rows INTEGER NOT NULL DEFAULT 0,
                inserted_count INTEGER NOT NULL DEFAULT 0,
                updated_count INTEGER NOT NULL DEFAULT 0,
                skipped_count INTEGER NOT NULL DEFAULT 0,
                affected_months TEXT NOT NULL DEFAULT '[]',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                error_message TEXT
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT NOT NULL UNIQUE,
                person_id INTEGER NOT NULL DEFAULT 1 REFERENCES persons(id) ON DELETE RESTRICT,
                content_hash TEXT NOT NULL,
                transaction_time TEXT NOT NULL,
                month TEXT NOT NULL,
                transaction_type TEXT NOT NULL DEFAULT '',
                counterparty TEXT NOT NULL DEFAULT '',
                item TEXT NOT NULL DEFAULT '',
                direction TEXT NOT NULL DEFAULT '',
                amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
                payment_method TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                transaction_id TEXT NOT NULL DEFAULT '',
                merchant_id TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '未分类',
                category_source TEXT NOT NULL DEFAULT 'unclassified',
                category_confidence REAL,
                is_refund INTEGER NOT NULL DEFAULT 0 CHECK (is_refund IN (0, 1)),
                net_amount_cents INTEGER NOT NULL DEFAULT 0,
                receipt_override TEXT NOT NULL DEFAULT 'auto'
                    CHECK (receipt_override IN ('auto', 'include', 'exclude')),
                source_file TEXT NOT NULL,
                source_row INTEGER,
                source_import_id INTEGER REFERENCES imports(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_transactions_month ON transactions(month);
            CREATE INDEX IF NOT EXISTS idx_transactions_person ON transactions(person_id);
            CREATE INDEX IF NOT EXISTS idx_transactions_time ON transactions(transaction_time);
            CREATE INDEX IF NOT EXISTS idx_transactions_category ON transactions(category);
            CREATE INDEX IF NOT EXISTS idx_transactions_counterparty ON transactions(counterparty);
            CREATE INDEX IF NOT EXISTS idx_transactions_direction ON transactions(direction);
            CREATE INDEX IF NOT EXISTS idx_transactions_refund ON transactions(is_refund);
            CREATE INDEX IF NOT EXISTS idx_transactions_transaction_id ON transactions(transaction_id);

            CREATE TABLE IF NOT EXISTS receipt_type_rules (
                person_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
                transaction_type TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'auto'
                    CHECK (mode IN ('auto', 'include', 'exclude')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (person_id, transaction_type)
            );

            CREATE TABLE IF NOT EXISTS monthly_summaries (
                month TEXT PRIMARY KEY,
                income_cents INTEGER NOT NULL DEFAULT 0,
                expense_cents INTEGER NOT NULL DEFAULT 0,
                net_cashflow_cents INTEGER NOT NULL DEFAULT 0,
                refund_cents INTEGER NOT NULL DEFAULT 0,
                net_consumption_cents INTEGER NOT NULL DEFAULT 0,
                transaction_count INTEGER NOT NULL DEFAULT 0,
                income_count INTEGER NOT NULL DEFAULT 0,
                expense_count INTEGER NOT NULL DEFAULT 0,
                neutral_count INTEGER NOT NULL DEFAULT 0,
                active_days INTEGER NOT NULL DEFAULT 0,
                max_transaction_cents INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS monthly_breakdowns (
                month TEXT NOT NULL REFERENCES monthly_summaries(month) ON DELETE CASCADE,
                dimension TEXT NOT NULL,
                label TEXT NOT NULL,
                amount_cents INTEGER NOT NULL DEFAULT 0,
                income_cents INTEGER NOT NULL DEFAULT 0,
                expense_cents INTEGER NOT NULL DEFAULT 0,
                refund_cents INTEGER NOT NULL DEFAULT 0,
                transaction_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (month, dimension, label)
            );

            CREATE INDEX IF NOT EXISTS idx_breakdowns_dimension ON monthly_breakdowns(dimension, month);

            CREATE TABLE IF NOT EXISTS classification_cache (
                cache_key TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL DEFAULT 'legacy',
                model TEXT NOT NULL DEFAULT '',
                transaction_type TEXT NOT NULL DEFAULT '',
                counterparty TEXT NOT NULL DEFAULT '',
                item TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '未分类',
                confidence REAL,
                status TEXT NOT NULL CHECK (status IN ('success', 'error')),
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        # A legacy database can have user_version=0 despite already containing
        # tables and rows.  Do not return before applying the privacy cleanup.
        _redact_stored_privacy_data(connection, force=True)
        connection.commit()
        return
    if version < 2:
        with connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(classification_cache)").fetchall()
            }
            if "provider_id" not in columns:
                connection.execute(
                    "ALTER TABLE classification_cache ADD COLUMN provider_id TEXT NOT NULL DEFAULT 'legacy'"
                )
            if "model" not in columns:
                connection.execute(
                    "ALTER TABLE classification_cache ADD COLUMN model TEXT NOT NULL DEFAULT ''"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute("PRAGMA user_version = 2")

    if version < 3:
        with connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS persons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    wechat_nickname TEXT COLLATE NOCASE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            now = _now()
            connection.execute(
                "INSERT OR IGNORE INTO persons (name, created_at, updated_at) VALUES (?, ?, ?)",
                (DEFAULT_PERSON_NAME, now, now),
            )
            default_person_id = int(
                connection.execute("SELECT id FROM persons WHERE name = ?", (DEFAULT_PERSON_NAME,)).fetchone()[0]
            )
            import_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(imports)").fetchall()
            }
            if "person_id" not in import_columns:
                connection.execute(
                    f"ALTER TABLE imports ADD COLUMN person_id INTEGER NOT NULL DEFAULT {default_person_id}"
                )
            transaction_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(transactions)").fetchall()
            }
            if "person_id" not in transaction_columns:
                connection.execute(
                    f"ALTER TABLE transactions ADD COLUMN person_id INTEGER NOT NULL DEFAULT {default_person_id}"
                )

            # Preserve the nickname recorded by WeChat exports when migrating
            # existing imports. Later migrations bind it as a stable WeChat identity.
            old_imports = connection.execute(
                "SELECT id, metadata_json FROM imports ORDER BY id"
            ).fetchall()
            for old_import in old_imports:
                name = ""
                try:
                    metadata = json.loads(old_import[1] or "{}")
                    name = str(metadata.get("nickname", "") or "").strip()
                except (TypeError, ValueError, json.JSONDecodeError):
                    name = ""
                if not name:
                    person_id = default_person_id
                else:
                    connection.execute(
                        "INSERT OR IGNORE INTO persons (name, created_at, updated_at) VALUES (?, ?, ?)",
                        (name, now, now),
                    )
                    person_id = int(
                        connection.execute("SELECT id FROM persons WHERE name = ?", (name,)).fetchone()[0]
                    )
                connection.execute(
                    "UPDATE imports SET person_id = ? WHERE id = ?", (person_id, old_import[0])
                )

            connection.execute(
                """
                UPDATE transactions
                SET person_id = COALESCE(
                    (SELECT imports.person_id FROM imports WHERE imports.id = transactions.source_import_id),
                    ?
                )
                """,
                (default_person_id,),
            )
            rows = connection.execute("SELECT id, dedup_key, person_id FROM transactions").fetchall()
            for row in rows:
                key = str(row[1])
                prefix = f"person:{int(row[2])}:"
                if not key.startswith(prefix):
                    connection.execute(
                        "UPDATE transactions SET dedup_key = ? WHERE id = ?",
                        (prefix + key, row[0]),
                    )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_transactions_person ON transactions(person_id)")
            connection.execute("PRAGMA user_version = 3")

    if version < 4:
        with connection:
            transaction_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(transactions)").fetchall()
            }
            if "receipt_override" not in transaction_columns:
                connection.execute(
                    """
                    ALTER TABLE transactions ADD COLUMN receipt_override TEXT NOT NULL
                        DEFAULT 'auto'
                        CHECK (receipt_override IN ('auto', 'include', 'exclude'))
                    """
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS receipt_type_rules (
                    person_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
                    transaction_type TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'auto'
                        CHECK (mode IN ('auto', 'include', 'exclude')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (person_id, transaction_type)
                )
                """
            )
            connection.execute("PRAGMA user_version = 4")

    if version < 5:
        with connection:
            person_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(persons)").fetchall()
            }
            if "wechat_nickname" not in person_columns:
                connection.execute(
                    "ALTER TABLE persons ADD COLUMN wechat_nickname TEXT COLLATE NOCASE"
                )
            _backfill_wechat_nicknames(connection)
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_persons_wechat_nickname_unique
                ON persons(wechat_nickname)
                WHERE wechat_nickname IS NOT NULL AND wechat_nickname <> ''
                """
            )
            connection.execute("PRAGMA user_version = 5")

    # This cleanup is deliberately idempotent and runs for all existing schema
    # versions (including version 5).  It therefore does not require a schema
    # version bump or invalidate clients that check the historical version.
    if version > 0:
        with connection:
            _redact_stored_privacy_data(connection)


def _person_payload(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    payload = {key: row[key] for key in row.keys()}
    if "transaction_count" in payload:
        payload["transaction_count"] = int(payload["transaction_count"] or 0)
    if "import_count" in payload:
        payload["import_count"] = int(payload["import_count"] or 0)
    if "is_system" in payload:
        payload["is_system"] = bool(payload["is_system"])
    if {"transaction_count", "import_count", "is_system"}.issubset(payload):
        payload["can_delete"] = bool(
            not payload["is_system"]
            and payload["transaction_count"] == 0
            and payload["import_count"] == 0
        )
    return payload


def _clean_person_name(name: str) -> str:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("人员名称不能为空")
    if len(clean_name) > 80:
        raise ValueError("人员名称不能超过 80 个字符")
    if any(ord(char) < 32 for char in clean_name):
        raise ValueError("人员名称包含无效字符")
    return clean_name


def list_persons(
    db_path: str | Path | sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        rows = connection.execute(
            """
            SELECT persons.id, persons.name, persons.wechat_nickname,
                   persons.created_at, persons.updated_at,
                   COUNT(transactions.id) AS transaction_count,
                   (
                       SELECT COUNT(*) FROM imports
                       WHERE imports.person_id = persons.id
                   ) AS import_count,
                   CASE WHEN persons.name = ? THEN 1 ELSE 0 END AS is_system
            FROM persons
            LEFT JOIN transactions ON transactions.person_id = persons.id
            GROUP BY persons.id
            ORDER BY CASE WHEN persons.name = ? THEN 0 ELSE 1 END,
                     persons.name COLLATE NOCASE, persons.id
            """,
            (DEFAULT_PERSON_NAME, DEFAULT_PERSON_NAME),
        ).fetchall()
        return [_person_payload(row) for row in rows]
    finally:
        if owns_connection:
            connection.close()


def create_person(
    db_path: str | Path | sqlite3.Connection | None,
    name: str,
) -> dict[str, Any]:
    clean_name = _clean_person_name(name)
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        now = _now()
        with connection:
            connection.execute(
                "INSERT OR IGNORE INTO persons (name, created_at, updated_at) VALUES (?, ?, ?)",
                (clean_name, now, now),
            )
            row = connection.execute(
                """
                SELECT id, name, wechat_nickname, created_at, updated_at
                FROM persons WHERE name = ?
                """,
                (clean_name,),
            ).fetchone()
        if row is None:
            raise ValueError("无法创建人员")
        return _person_payload(row)
    finally:
        if owns_connection:
            connection.close()


def update_person(
    db_path: str | Path | sqlite3.Connection | None,
    person_id: int | str,
    name: str,
) -> dict[str, Any]:
    clean_name = _clean_person_name(name)
    try:
        normalized_id = int(person_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("人员 ID 无效") from exc
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        now = _now()
        with connection:
            current = connection.execute(
                "SELECT id, name FROM persons WHERE id = ?", (normalized_id,)
            ).fetchone()
            if current is None:
                raise KeyError("人员不存在")
            if current["name"] == DEFAULT_PERSON_NAME:
                raise ValueError("“未指定”是系统人员，不能修改名称")
            duplicate = connection.execute(
                "SELECT id FROM persons WHERE name = ? AND id <> ?",
                (clean_name, normalized_id),
            ).fetchone()
            if duplicate is not None:
                raise ValueError("人员名称已存在")
            connection.execute(
                "UPDATE persons SET name = ?, updated_at = ? WHERE id = ?",
                (clean_name, now, normalized_id),
            )
            row = connection.execute(
                """
                SELECT persons.id, persons.name, persons.wechat_nickname,
                       persons.created_at, persons.updated_at,
                       COUNT(transactions.id) AS transaction_count
                FROM persons
                LEFT JOIN transactions ON transactions.person_id = persons.id
                WHERE persons.id = ?
                GROUP BY persons.id
                """,
                (normalized_id,),
            ).fetchone()
        if row is None:
            raise KeyError("人员不存在")
        return _person_payload(row)
    finally:
        if owns_connection:
            connection.close()


def delete_person(
    db_path: str | Path | sqlite3.Connection | None,
    person_id: int | str,
) -> dict[str, Any]:
    try:
        normalized_id = int(person_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("人员 ID 无效") from exc
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                current = connection.execute(
                    "SELECT id, name FROM persons WHERE id = ?", (normalized_id,)
                ).fetchone()
                if current is None:
                    raise KeyError("人员不存在")
                if current["name"] == DEFAULT_PERSON_NAME:
                    raise ValueError("“未指定”是系统人员，不能删除")
                references = connection.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM imports WHERE person_id = ?) AS import_count,
                        (SELECT COUNT(*) FROM transactions WHERE person_id = ?) AS transaction_count
                    """,
                    (normalized_id, normalized_id),
                ).fetchone()
                import_count = int(references["import_count"] or 0)
                transaction_count = int(references["transaction_count"] or 0)
                if import_count or transaction_count:
                    raise PersonInUseError(
                        f"人员仍关联 {import_count} 条导入记录和 {transaction_count} 笔流水，"
                        "不能删除；请先在导入记录中修改归属"
                    )
                connection.execute("DELETE FROM persons WHERE id = ?", (normalized_id,))
        except sqlite3.IntegrityError as exc:
            raise PersonInUseError(
                "人员仍有关联数据，不能删除；请先在导入记录中修改归属"
            ) from exc
        return {
            "id": normalized_id,
            "name": current["name"],
            "deleted": True,
        }
    finally:
        if owns_connection:
            connection.close()


def _resolve_person(
    connection: sqlite3.Connection,
    person_id: int | str | None = None,
    person_name: str | None = None,
    wechat_nickname: Any = None,
) -> dict[str, Any]:
    raw_id = person_id
    if raw_id not in (None, ""):
        try:
            normalized_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("人员 ID 无效") from exc
        row = connection.execute(
            """
            SELECT id, name, wechat_nickname, created_at, updated_at
            FROM persons WHERE id = ?
            """,
            (normalized_id,),
        ).fetchone()
        if row is None:
            raise ValueError("人员不存在")
        return _person_payload(row)
    clean_name = str(person_name or "").strip()
    if clean_name:
        clean_name = _clean_person_name(clean_name)
        now = _now()
        connection.execute(
            "INSERT OR IGNORE INTO persons (name, created_at, updated_at) VALUES (?, ?, ?)",
            (clean_name, now, now),
        )
        row = connection.execute(
            """
            SELECT id, name, wechat_nickname, created_at, updated_at
            FROM persons WHERE name = ?
            """,
            (clean_name,),
        ).fetchone()
        if row is None:
            raise ValueError("无法创建人员")
        return _person_payload(row)

    if wechat_nickname not in (None, ""):
        nickname = _normalize_wechat_nickname(wechat_nickname)
        row = connection.execute(
            """
            SELECT id, name, wechat_nickname, created_at, updated_at
            FROM persons WHERE wechat_nickname = ?
            """,
            (nickname,),
        ).fetchone()
        if row is not None:
            return _person_payload(row)

        same_name = connection.execute(
            """
            SELECT id, name, wechat_nickname, created_at, updated_at
            FROM persons WHERE name = ?
            """,
            (nickname,),
        ).fetchone()
        if (
            same_name is not None
            and same_name["name"] != DEFAULT_PERSON_NAME
            and not str(same_name["wechat_nickname"] or "").strip()
        ):
            connection.execute(
                "UPDATE persons SET wechat_nickname = ?, updated_at = ? WHERE id = ?",
                (nickname, _now(), same_name["id"]),
            )
            row = connection.execute(
                """
                SELECT id, name, wechat_nickname, created_at, updated_at
                FROM persons WHERE id = ?
                """,
                (same_name["id"],),
            ).fetchone()
            return _person_payload(row)
        if same_name is not None:
            raise ValueError(
                f"微信昵称“{nickname}”与现有人员名称冲突，无法自动归属；请手动选择人员"
            )

        now = _now()
        connection.execute(
            """
            INSERT OR IGNORE INTO persons (
                name, wechat_nickname, created_at, updated_at
            ) VALUES (?, ?, ?, ?)
            """,
            (nickname, nickname, now, now),
        )
        row = connection.execute(
            """
            SELECT id, name, wechat_nickname, created_at, updated_at
            FROM persons WHERE wechat_nickname = ?
            """,
            (nickname,),
        ).fetchone()
        if row is None:
            raise ValueError(f"无法为微信昵称“{nickname}”创建人员")
        return _person_payload(row)

    row = connection.execute(
        """
        SELECT id, name, wechat_nickname, created_at, updated_at
        FROM persons WHERE name = ?
        """,
        (DEFAULT_PERSON_NAME,),
    ).fetchone()
    if row is None:
        raise ValueError("默认人员不存在")
    return _person_payload(row)


def _active_model_profile(
    connection: sqlite3.Connection,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    profiles = load_model_profiles(config_path)
    stored = connection.execute(
        "SELECT value FROM app_settings WHERE key = 'active_model_profile'"
    ).fetchone()
    active_id = stored[0] if stored else None
    for profile in profiles:
        if profile["id"] == active_id:
            return profile
    # Config order is the default order; the legacy environment profile is
    # appended when the file does not explicitly define "default".
    return profiles[0]


def list_model_profiles(
    config_path: str | Path | None = None,
    db_path: str | Path | sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """List switchable profiles without resolving or returning API keys."""
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        active = _active_model_profile(connection, config_path)
        output: list[dict[str, Any]] = []
        for profile in load_model_profiles(config_path):
            item = public_model_profile(profile)
            item["active"] = profile["id"] == active["id"]
            output.append(item)
        return output
    finally:
        if owns_connection:
            connection.close()


def get_active_model_profile(
    db_path: str | Path | sqlite3.Connection | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        return public_model_profile(_active_model_profile(connection, config_path))
    finally:
        if owns_connection:
            connection.close()


def set_active_model_profile(
    db_path: str | Path | sqlite3.Connection | None,
    profile_id: str,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    profiles = load_model_profiles(config_path)
    selected = next((profile for profile in profiles if profile["id"] == profile_id), None)
    if selected is None:
        raise ValueError(f"未知模型配置: {profile_id}")
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        with connection:
            connection.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ('active_model_profile', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (profile_id, _now()),
            )
        result = public_model_profile(selected)
        result["active"] = True
        return result
    finally:
        if owns_connection:
            connection.close()


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _usable_identifier(value: str) -> bool:
    return bool(value.strip()) and value.strip() not in {"/", "-", "无"}


def transaction_dedup_key(record: ParsedTransaction, person_id: int | None = None) -> str:
    if _usable_identifier(record.transaction_id):
        base_key = "tx:" + record.transaction_id.strip()
    else:
        # Status and note are intentionally excluded so a later status change
        # updates the same no-ID record instead of creating a duplicate.
        identity = {
            "transaction_time": record.transaction_time.strftime("%Y-%m-%d %H:%M:%S"),
            "transaction_type": record.transaction_type,
            "counterparty": record.counterparty,
            "item": record.item,
            "direction": record.direction,
            "amount_cents": record.amount_cents,
            "payment_method": record.payment_method,
            "merchant_id": record.merchant_id if _usable_identifier(record.merchant_id) else "",
        }
        encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        base_key = "hash:" + hashlib.sha256(encoded).hexdigest()
    if person_id is None:
        return base_key
    return f"person:{int(person_id)}:{base_key}"


def _content_hash(record: ParsedTransaction) -> str:
    values = {
        "transaction_time": record.transaction_time.strftime("%Y-%m-%d %H:%M:%S"),
        "transaction_type": record.transaction_type,
        "counterparty": record.counterparty,
        "item": record.item,
        "direction": record.direction,
        "amount_cents": record.amount_cents,
        "payment_method": record.payment_method,
        "status": record.status,
        "transaction_id": record.transaction_id,
        "merchant_id": record.merchant_id,
        "note": record.note,
    }
    encoded = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def is_refund(record: ParsedTransaction | Mapping[str, Any]) -> bool:
    if isinstance(record, Mapping):
        transaction_type = str(record.get("transaction_type", ""))
        status = str(record.get("status", ""))
    else:
        transaction_type = record.transaction_type
        status = record.status
    return "退款" in transaction_type or "退款" in status


def _net_amount(direction: str, amount_cents: int) -> int:
    if direction == "收入":
        return amount_cents
    if direction == "支出":
        return -amount_cents
    return 0


def _save_cache_result(
    connection: sqlite3.Connection,
    record: ParsedTransaction | Mapping[str, Any],
    result: ClassificationResult,
    profile: Mapping[str, Any],
) -> None:
    def field(name: str) -> str:
        if isinstance(record, Mapping):
            return str(record.get(name, "") or "")
        return str(getattr(record, name, "") or "")

    now = _now()
    provider_id = str(profile.get("id", "default"))
    model = str(profile.get("model", ""))
    error_message = (
        _safe_error_message(
            result.error,
            secrets=(str(profile.get("_api_key", "") or ""),),
            fallback="模型分类失败",
        )
        if result.error
        else None
    )
    connection.execute(
        """
        INSERT INTO classification_cache (
            cache_key, provider_id, model, transaction_type, counterparty, item, category,
            confidence, status, error_message, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(cache_key) DO UPDATE SET
            provider_id = excluded.provider_id,
            model = excluded.model,
            category = excluded.category,
            confidence = excluded.confidence,
            status = excluded.status,
            error_message = excluded.error_message,
            updated_at = excluded.updated_at
        """,
        (
            classification_cache_key(record, provider_id, model),
            provider_id,
            model,
            field("transaction_type"),
            field("counterparty"),
            field("item"),
            result.category,
            result.confidence,
            "success" if result.source == "api" and not result.error else "error",
            error_message,
            now,
            now,
        ),
    )


def classify_for_storage(
    connection: sqlite3.Connection,
    record: ParsedTransaction | Mapping[str, Any],
    *,
    rules: Mapping[str, Any],
    enable_api: bool,
    force_api: bool = False,
    model_profile: Mapping[str, Any] | None = None,
    model_config_path: str | Path | None = None,
) -> ClassificationResult:
    local = classify_by_rules(record, rules)
    if local:
        return local
    if not enable_api:
        return ClassificationResult("未分类", "unclassified")
    if model_profile:
        profile_id = str(model_profile.get("id", ""))
        # Public profile objects intentionally omit credentials. Resolve the
        # selected profile again before an API call so manual reclassification
        # can still use a key stored in the local secrets file.
        profile = get_model_profile(profile_id, model_config_path) or dict(model_profile)
    else:
        profile = _active_model_profile(connection, model_config_path)
    provider_id = str(profile.get("id", "default"))
    model = str(profile.get("model", ""))
    key = classification_cache_key(record, provider_id, model)
    cached = connection.execute(
        """
        SELECT category, confidence, status, error_message
        FROM classification_cache
        WHERE cache_key = ? AND provider_id = ? AND model = ?
        """,
        (key, provider_id, model),
    ).fetchone()
    if cached is not None and not force_api:
        if cached["status"] == "success":
            return ClassificationResult(cached["category"], "api", cached["confidence"])
        return ClassificationResult(
            "未分类",
            "unclassified",
            error=_safe_error_message(
                cached["error_message"],
                secrets=(str(profile.get("_api_key", "") or ""),),
                fallback="模型分类失败",
            ),
        )
    result = classify_with_api(record, categories=category_names(rules), profile=profile)
    _save_cache_result(connection, record, result, profile)
    if result.error:
        return ClassificationResult(
            result.category,
            result.source,
            result.confidence,
            error=_safe_error_message(
                result.error,
                secrets=(str(profile.get("_api_key", "") or ""),),
                fallback="模型分类失败",
            ),
        )
    return result


def _failed_import(
    db_path: str | Path | None,
    source_file: str,
    file_hash: str | None,
    error: Exception,
    person_id: int | None = None,
) -> dict[str, Any]:
    message = _safe_error_message(error, fallback="导入失败")
    connection = connect_db(db_path)
    try:
        with connection:
            cursor = connection.execute(
                """
                INSERT INTO imports (
                    source_file, person_id, file_hash, imported_at, status, error_message
                ) VALUES (?, COALESCE((SELECT id FROM persons WHERE id = ?), 1), ?, ?, 'failed', ?)
                """,
                (source_file, person_id, file_hash, _now(), message),
            )
            import_id = cursor.lastrowid
            owner = connection.execute(
                """
                SELECT imports.person_id, persons.name AS person_name
                FROM imports
                LEFT JOIN persons ON persons.id = imports.person_id
                WHERE imports.id = ?
                """,
                (import_id,),
            ).fetchone()
    finally:
        connection.close()
    return {
        "id": import_id,
        "source_file": source_file,
        "person_id": int(owner["person_id"]) if owner and owner["person_id"] is not None else None,
        "person_name": owner["person_name"] if owner else None,
        "status": "failed",
        "inserted": 0,
        "updated": 0,
        "skipped": 0,
        "total": 0,
        "affected_months": [],
        "error": message,
    }


def import_file(
    path: str | Path,
    db_path: str | Path | None = None,
    *,
    category_config: str | Path | None = None,
    model_config: str | Path | None = None,
    enable_ai: bool = False,
    use_api: bool | None = None,
    person_id: int | str | None = None,
    person_name: str | None = None,
) -> dict[str, Any]:
    """Import one bill and atomically recompute affected month aggregates."""
    if use_api is not None:
        enable_ai = bool(use_api)
    init_db(db_path)
    source = Path(path).expanduser().resolve()
    source_name = _source_basename(source.name)
    digest: str | None = None
    selected_person: dict[str, Any] | None = None
    selected_person_id: int | None = None
    has_explicit_person = person_id not in (None, "") or bool(str(person_name or "").strip())
    if has_explicit_person:
        person_connection = connect_db(db_path)
        try:
            with person_connection:
                selected_person = _resolve_person(person_connection, person_id, person_name)
                selected_person_id = int(selected_person["id"])
        except Exception as exc:
            return _failed_import(db_path, source_name, digest, exc)
        finally:
            person_connection.close()
    try:
        digest = _file_hash(source)
        bill = parse_bill(source)
    except Exception as exc:
        return _failed_import(db_path, source_name, digest, exc, selected_person_id)

    if selected_person is None:
        person_connection = connect_db(db_path)
        try:
            with person_connection:
                historical_conflict = _historical_default_import_conflict(
                    person_connection,
                    digest,
                    bill.metadata.get("nickname"),
                )
                if historical_conflict is not None:
                    raise ImportOwnershipConflict(
                        "这份账单已有历史记录归在“未指定”（导入记录 "
                        f"#{historical_conflict['id']}）；请先在导入记录中更正归属，"
                        "再重新导入，避免重复记账"
                    )
                selected_person = _resolve_person(
                    person_connection,
                    wechat_nickname=bill.metadata.get("nickname"),
                )
                selected_person_id = int(selected_person["id"])
        except Exception as exc:
            return _failed_import(db_path, source_name, digest, exc)
        finally:
            person_connection.close()

    rules = load_category_rules(category_config)
    connection = connect_db(db_path)
    inserted = updated = skipped = 0
    affected: set[str] = set()
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            current_person = connection.execute(
                """
                SELECT id, name, wechat_nickname, created_at, updated_at
                FROM persons WHERE id = ?
                """,
                (selected_person_id,),
            ).fetchone()
            if current_person is None:
                raise ValueError("人员已被删除，请重新导入")
            selected_person = _person_payload(current_person)
            cursor = connection.execute(
                """
                INSERT INTO imports (
                    source_file, person_id, file_hash, imported_at, status,
                    total_rows, metadata_json
                ) VALUES (?, ?, ?, ?, 'success', ?, ?)
                """,
                (
                    source_name,
                    selected_person_id,
                    digest,
                    _now(),
                    len(bill.transactions),
                    json.dumps(bill.metadata, ensure_ascii=False, sort_keys=True),
                ),
            )
            import_id = int(cursor.lastrowid)
            model_profile = _active_model_profile(connection, model_config) if enable_ai else None
            for record in bill.transactions:
                dedup_key = transaction_dedup_key(record, selected_person_id)
                content_hash = _content_hash(record)
                existing = connection.execute(
                    """
                    SELECT id, content_hash, month, category, category_source,
                           category_confidence
                    FROM transactions WHERE dedup_key = ?
                    """,
                    (dedup_key,),
                ).fetchone()
                classification = classify_for_storage(
                    connection,
                    record,
                    rules=rules,
                    enable_api=enable_ai,
                    model_profile=model_profile,
                )
                if existing is not None and existing["category_source"] == "manual":
                    classification = ClassificationResult(
                        existing["category"], "manual", existing["category_confidence"]
                    )
                elif (
                    existing is not None
                    and classification.category == "未分类"
                    and existing["category"] != "未分类"
                ):
                    classification = ClassificationResult(
                        existing["category"],
                        existing["category_source"],
                        existing["category_confidence"],
                    )
                refund = int(is_refund(record))
                timestamp = record.transaction_time.strftime("%Y-%m-%d %H:%M:%S")
                now = _now()
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO transactions (
                            dedup_key, person_id, content_hash, transaction_time, month,
                            transaction_type, counterparty, item, direction,
                            amount_cents, payment_method, status, transaction_id,
                            merchant_id, note, category, category_source,
                            category_confidence, is_refund, net_amount_cents,
                            source_file, source_row, source_import_id,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            dedup_key,
                            selected_person_id,
                            content_hash,
                            timestamp,
                            record.month,
                            record.transaction_type,
                            record.counterparty,
                            record.item,
                            record.direction,
                            abs(record.amount_cents),
                            record.payment_method,
                            record.status,
                            record.transaction_id,
                            record.merchant_id,
                            record.note,
                            classification.category,
                            classification.source,
                            classification.confidence,
                            refund,
                            _net_amount(record.direction, abs(record.amount_cents)),
                            source_name,
                            record.source_row,
                            import_id,
                            now,
                            now,
                        ),
                    )
                    inserted += 1
                    affected.add(record.month)
                    continue
                classification_changed = (
                    existing["category"] != classification.category
                    or existing["category_source"] != classification.source
                    or existing["category_confidence"] != classification.confidence
                )
                if existing["content_hash"] == content_hash and not classification_changed:
                    skipped += 1
                    continue
                connection.execute(
                    """
                    UPDATE transactions SET
                        content_hash = ?, transaction_time = ?, month = ?,
                        transaction_type = ?, counterparty = ?, item = ?,
                        direction = ?, amount_cents = ?, payment_method = ?,
                        status = ?, transaction_id = ?, merchant_id = ?, note = ?,
                        category = ?, category_source = ?, category_confidence = ?,
                        is_refund = ?, net_amount_cents = ?, source_file = ?,
                        source_row = ?, source_import_id = ?, person_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        content_hash,
                        timestamp,
                        record.month,
                        record.transaction_type,
                        record.counterparty,
                        record.item,
                        record.direction,
                        abs(record.amount_cents),
                        record.payment_method,
                        record.status,
                        record.transaction_id,
                        record.merchant_id,
                        record.note,
                        classification.category,
                        classification.source,
                        classification.confidence,
                        refund,
                        _net_amount(record.direction, abs(record.amount_cents)),
                        source_name,
                        record.source_row,
                        import_id,
                        selected_person_id,
                        now,
                        existing["id"],
                    ),
                )
                updated += 1
                affected.add(existing["month"])
                affected.add(record.month)

            from .analytics import recompute_months

            recompute_months(connection, sorted(affected))
            connection.execute(
                """
                UPDATE imports SET inserted_count = ?, updated_count = ?,
                    skipped_count = ?, affected_months = ? WHERE id = ?
                """,
                (inserted, updated, skipped, json.dumps(sorted(affected)), import_id),
            )
        return {
            "id": import_id,
            "source_file": source_name,
            "person_id": selected_person_id,
            "person_name": selected_person["name"] if selected_person else None,
            "status": "success",
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "total": len(bill.transactions),
            "affected_months": sorted(affected),
            "metadata": bill.metadata,
            "error": None,
        }
    except Exception as exc:
        return _failed_import(db_path, source_name, digest, exc, selected_person_id)
    finally:
        connection.close()


def import_paths(
    paths: str | Path | Iterable[str | Path],
    db_path: str | Path | None = None,
    *,
    category_config: str | Path | None = None,
    model_config: str | Path | None = None,
    enable_ai: bool = False,
    use_api: bool | None = None,
    person_id: int | str | None = None,
    person_name: str | None = None,
) -> dict[str, Any]:
    if use_api is not None:
        enable_ai = bool(use_api)
    files = discover_files(paths)
    results = [
        import_file(
            file,
            db_path,
            category_config=category_config,
            model_config=model_config,
            enable_ai=enable_ai,
            person_id=person_id,
            person_name=person_name,
        )
        for file in files
    ]
    totals = {
        key: sum(int(result.get(key, 0)) for result in results)
        for key in ("inserted", "updated", "skipped", "total")
    }
    return {
        "files": results,
        "file_count": len(results),
        "success_count": sum(result["status"] == "success" for result in results),
        "failed_count": sum(result["status"] == "failed" for result in results),
        **totals,
    }


def list_imports(
    db_path: str | Path | sqlite3.Connection | None = None,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        rows = connection.execute(
            """
            SELECT imports.*, persons.name AS person_name,
                   (
                       SELECT COUNT(*) FROM transactions
                       WHERE transactions.source_import_id = imports.id
                   ) AS linked_transaction_count
            FROM imports
            LEFT JOIN persons ON persons.id = imports.person_id
            ORDER BY imports.id DESC LIMIT ?
            """,
            (max(1, min(int(limit), 1000)),),
        ).fetchall()
        output: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["linked_transaction_count"] = int(item["linked_transaction_count"] or 0)
            item["can_change_person"] = bool(
                item["status"] == "failed"
                or item["linked_transaction_count"] == int(item["total_rows"] or 0)
            )
            for name in ("affected_months", "metadata_json"):
                try:
                    item[name] = json.loads(item[name] or ("[]" if name == "affected_months" else "{}"))
                except (TypeError, ValueError):
                    pass
            output.append(item)
        return output
    finally:
        if owns_connection:
            connection.close()


def update_import_person(
    db_path: str | Path | sqlite3.Connection | None,
    import_id: int | str,
    person_id: int | str,
) -> dict[str, Any]:
    try:
        normalized_import_id = int(import_id)
        normalized_person_id = int(person_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("导入记录或人员 ID 无效") from exc
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    connection = connect_db(db_path) if owns_connection else db_path
    try:
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                import_row = connection.execute(
                    """
                    SELECT id, person_id, source_file, status, total_rows, metadata_json
                    FROM imports WHERE id = ?
                    """,
                    (normalized_import_id,),
                ).fetchone()
                if import_row is None:
                    raise KeyError("导入记录不存在")
                target_person = connection.execute(
                    """
                    SELECT id, name, wechat_nickname
                    FROM persons WHERE id = ?
                    """,
                    (normalized_person_id,),
                ).fetchone()
                if target_person is None:
                    raise ValueError("人员不存在")

                source_person_id = int(import_row["person_id"])
                source_person = connection.execute(
                    """
                    SELECT id, name, wechat_nickname
                    FROM persons WHERE id = ?
                    """,
                    (source_person_id,),
                ).fetchone()
                if source_person is None:
                    raise ImportOwnershipConflict("原归属人员不存在，无法修改")
                linked_rows = connection.execute(
                    """
                    SELECT id, dedup_key, person_id, month
                    FROM transactions
                    WHERE source_import_id = ?
                    ORDER BY id
                    """,
                    (normalized_import_id,),
                ).fetchall()
                if source_person_id == normalized_person_id:
                    return {
                        "id": normalized_import_id,
                        "person_id": normalized_person_id,
                        "person_name": target_person["name"],
                        "moved_transactions": 0,
                        "affected_months": sorted({row["month"] for row in linked_rows}),
                    }

                if import_row["status"] == "success" and len(linked_rows) != int(
                    import_row["total_rows"] or 0
                ):
                    raise ImportOwnershipConflict(
                        "这次导入的流水已被重复导入或后续导入接管，无法安全修改归属"
                    )

                source_prefix = f"person:{source_person_id}:"
                pending_updates: list[tuple[str, int]] = []
                for row in linked_rows:
                    if int(row["person_id"]) != source_person_id or not str(
                        row["dedup_key"]
                    ).startswith(source_prefix):
                        raise ImportOwnershipConflict("导入记录关联的流水归属不一致，无法修改")
                    base_key = str(row["dedup_key"])[len(source_prefix) :]
                    new_key = f"person:{normalized_person_id}:{base_key}"
                    conflict = connection.execute(
                        "SELECT id FROM transactions WHERE dedup_key = ? AND id <> ?",
                        (new_key, row["id"]),
                    ).fetchone()
                    if conflict is not None:
                        raise ImportOwnershipConflict(
                            "目标人员已有相同流水，无法修改这次导入的归属"
                        )
                    pending_updates.append((new_key, int(row["id"])))

                nickname = ""
                try:
                    metadata = json.loads(import_row["metadata_json"] or "{}")
                    nickname = _normalize_wechat_nickname(
                        metadata.get("nickname") if isinstance(metadata, Mapping) else None
                    )
                except (TypeError, ValueError, json.JSONDecodeError):
                    nickname = ""
                if nickname:
                    nickname_owner = connection.execute(
                        "SELECT id FROM persons WHERE wechat_nickname = ?",
                        (nickname,),
                    ).fetchone()
                    target_nickname = str(target_person["wechat_nickname"] or "").strip()
                    if target_nickname and target_nickname.casefold() != nickname.casefold():
                        raise ImportOwnershipConflict(
                            "目标人员已绑定其他微信昵称，无法同时接收此昵称；请改用未绑定人员"
                        )
                    if nickname_owner is not None and int(nickname_owner["id"]) not in {
                        source_person_id,
                        normalized_person_id,
                    }:
                        raise ImportOwnershipConflict(
                            "该微信昵称已绑定其他人员，无法自动转移；请先处理原归属"
                        )
                    if not target_nickname:
                        if (
                            nickname_owner is not None
                            and int(nickname_owner["id"]) == source_person_id
                            and source_person_id != normalized_person_id
                        ):
                            connection.execute(
                                "UPDATE persons SET wechat_nickname = NULL, updated_at = ? WHERE id = ?",
                                (_now(), source_person_id),
                            )
                        connection.execute(
                            "UPDATE persons SET wechat_nickname = ?, updated_at = ? WHERE id = ?",
                            (nickname, _now(), normalized_person_id),
                        )

                now = _now()
                connection.execute(
                    "UPDATE imports SET person_id = ? WHERE id = ?",
                    (normalized_person_id, normalized_import_id),
                )
                for new_key, transaction_id in pending_updates:
                    connection.execute(
                        """
                        UPDATE transactions
                        SET person_id = ?, dedup_key = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (normalized_person_id, new_key, now, transaction_id),
                    )
        except sqlite3.IntegrityError as exc:
            raise ImportOwnershipConflict(
                "目标人员已有相同流水，无法修改这次导入的归属"
            ) from exc
        return {
            "id": normalized_import_id,
            "person_id": normalized_person_id,
            "person_name": target_person["name"],
            "moved_transactions": len(pending_updates),
            "affected_months": sorted({row["month"] for row in linked_rows}),
        }
    finally:
        if owns_connection:
            connection.close()


__all__ = [
    "DEFAULT_DB_PATH",
    "ImportOwnershipConflict",
    "PersonInUseError",
    "SCHEMA_VERSION",
    "classify_for_storage",
    "connect_db",
    "create_person",
    "delete_person",
    "get_active_model_profile",
    "import_file",
    "import_paths",
    "init_db",
    "list_model_profiles",
    "is_refund",
    "list_imports",
    "list_persons",
    "set_active_model_profile",
    "transaction_dedup_key",
    "update_import_person",
    "update_person",
]
