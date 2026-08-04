from __future__ import annotations

from collections.abc import Callable
import json
import os
import sqlite3
from pathlib import Path

import pytest

import ledger_app.db as db_module
from ledger_app import (
    PersonInUseError,
    connect_db,
    delete_person,
    get_active_model_profile,
    import_file,
    import_paths,
    create_person,
    list_persons,
    list_model_profiles,
    query_summary,
    query_transactions,
    set_active_model_profile,
    set_manual_category,
    update_import_person,
    update_person,
    update_receipt_rules,
)
from ledger_app.classifier import (
    ClassificationResult,
    classify_with_api,
    load_category_rules,
    load_model_profiles,
)
from ledger_app.db import classify_for_storage
from ledger_app.paths import get_data_dir, get_db_path, get_import_dir, get_output_dir

from conftest import SyntheticBillSet, build_synthetic_bills

ROOT = Path(__file__).resolve().parents[1]


def synthetic_sample(tmp_path: Path) -> Path:
    return build_synthetic_bills(tmp_path / "synthetic-bills").combined


def test_data_paths_use_platform_default_and_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WX_LEDGER_DATA_DIR", raising=False)
    if os.name == "nt":
        platform_root = tmp_path / "local-app-data"
        monkeypatch.setenv("LOCALAPPDATA", str(platform_root))
        expected = platform_root / "WxLedger"
    else:
        platform_root = tmp_path / "xdg-data"
        monkeypatch.setenv("XDG_DATA_HOME", str(platform_root))
        expected = platform_root / "WxLedger"

    assert get_data_dir() == expected.resolve()
    assert get_db_path() == expected.resolve() / "wechat_ledger.db"
    assert get_import_dir() == expected.resolve() / "imports"
    assert get_output_dir() == expected.resolve() / "output"

    override = tmp_path / "private-runtime"
    monkeypatch.setenv("WX_LEDGER_DATA_DIR", str(override))
    assert get_data_dir() == override.resolve()
    assert get_db_path().parent == override.resolve()
    assert get_import_dir().parent == override.resolve()
    assert get_output_dir().parent == override.resolve()


def test_synthetic_bill_incremental_import_and_monthly_totals(
    tmp_path: Path, synthetic_bills: SyntheticBillSet
) -> None:
    database = tmp_path / "ledger.db"
    sample = synthetic_bills.combined
    first = import_file(sample, database, category_config=ROOT / "config" / "categories.json")
    second = import_file(sample, database, category_config=ROOT / "config" / "categories.json")

    assert first["inserted"] == 10
    assert second["inserted"] == 0
    assert second["updated"] == 0
    assert second["skipped"] == 10
    assert first["person_id"] == second["person_id"]
    assert first["person_name"] == first["metadata"]["nickname"]

    summary = query_summary(database)
    assert summary["totals"]["transaction_count"] == 10
    assert summary["totals"]["income_cents"] == 95_500
    assert summary["totals"]["expense_cents"] == 58_500
    assert summary["totals"]["refund_cents"] == 3_500

    months = {row["month"]: row for row in summary["months"]}
    assert months["2026-06"]["transaction_count"] == 3
    assert months["2026-06"]["income_cents"] == 14_000
    assert months["2026-06"]["expense_cents"] == 15_000
    assert months["2026-06"]["refund_cents"] == 2_000
    assert months["2026-07"]["transaction_count"] == 4
    assert months["2026-07"]["income_cents"] == 31_500
    assert months["2026-07"]["expense_cents"] == 21_000
    assert months["2026-07"]["refund_cents"] == 1_500
    assert months["2026-07"]["net_cashflow_cents"] == 10_500
    assert months["2026-08"]["transaction_count"] == 3


def test_first_and_repeated_import_use_a2_nickname_automatically(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "automatic.db"
    bill = xlsx_bill("automatic.xlsx", nickname="账单甲", transaction_id="auto-1")

    first = import_file(bill, database)
    repeated = import_file(bill, database)

    assert first["status"] == "success"
    assert first["person_name"] == "账单甲"
    assert first["inserted"] == 1
    assert repeated["person_id"] == first["person_id"]
    assert repeated["person_name"] == "账单甲"
    assert repeated["inserted"] == 0
    assert repeated["skipped"] == 1
    assert [person["name"] for person in list_persons(database)].count("账单甲") == 1
    with connect_db(database) as connection:
        person = connection.execute(
            "SELECT name, wechat_nickname FROM persons WHERE id = ?",
            (first["person_id"],),
        ).fetchone()
        assert dict(person) == {"name": "账单甲", "wechat_nickname": "账单甲"}
        assert connection.execute(
            "SELECT COUNT(*) FROM imports WHERE person_id = ?", (first["person_id"],)
        ).fetchone()[0] == 2


def test_renamed_person_keeps_nickname_identity_for_later_bills(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "renamed.db"
    first_bill = xlsx_bill(
        "june.xlsx",
        nickname="原始昵称",
        transaction_id="rename-june",
        transaction_time="2026-06-30 10:00:00",
    )
    later_bill = xlsx_bill(
        "july.xlsx",
        nickname="原始昵称",
        nickname_style="plain",
        transaction_id="rename-july",
        transaction_time="2026-07-01 10:00:00",
    )
    first = import_file(first_bill, database)
    update_person(database, first["person_id"], "家庭账本")

    later = import_file(later_bill, database)

    assert later["person_id"] == first["person_id"]
    assert later["person_name"] == "家庭账本"
    assert later["inserted"] == 1
    assert query_summary(database, person_id=first["person_id"])["totals"][
        "transaction_count"
    ] == 2
    assert "原始昵称" not in {person["name"] for person in list_persons(database)}
    with connect_db(database) as connection:
        assert connection.execute(
            "SELECT wechat_nickname FROM persons WHERE id = ?", (first["person_id"],)
        ).fetchone()[0] == "原始昵称"


def test_different_a2_nicknames_keep_identical_transactions_separate(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "different-nicknames.db"
    first_bill = xlsx_bill("first-person.xlsx", nickname="账单甲", transaction_id="shared")
    second_bill = xlsx_bill("second-person.xlsx", nickname="账单乙", transaction_id="shared")

    first = import_file(first_bill, database)
    second = import_file(second_bill, database)

    assert first["person_id"] != second["person_id"]
    assert first["inserted"] == second["inserted"] == 1
    assert query_summary(database)["totals"]["transaction_count"] == 2
    assert query_summary(database, person_id=first["person_id"])["totals"][
        "transaction_count"
    ] == 1
    assert query_summary(database, person_id=second["person_id"])["totals"][
        "transaction_count"
    ] == 1


def test_legacy_default_assignment_blocks_auto_reimport_until_corrected(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "legacy-default.db"
    first_bill = xlsx_bill(
        "legacy-first.xlsx",
        nickname="旧昵称",
        transaction_id="legacy-first",
    )
    later_bill = xlsx_bill(
        "legacy-later.xlsx",
        nickname="旧昵称",
        transaction_id="legacy-later",
        transaction_time="2026-07-02 10:00:00",
    )
    default_person = next(person for person in list_persons(database) if person["name"] == "未指定")

    first = import_file(first_bill, database, person_id=default_person["id"])
    blocked = import_file(later_bill, database)

    assert first["status"] == "success"
    assert blocked["status"] == "failed"
    assert "更正归属" in blocked["error"]
    assert query_summary(database)["totals"]["transaction_count"] == 1

    target = create_person(database, "旧昵称归属")
    moved = update_import_person(database, first["id"], target["id"])
    retried = import_file(later_bill, database)

    assert moved["person_id"] == target["id"]
    assert retried["person_id"] == target["id"]
    assert retried["inserted"] == 1
    assert query_summary(database)["totals"]["transaction_count"] == 2


def test_corrected_import_transfers_nickname_identity(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "corrected-identity.db"
    first_bill = xlsx_bill("correct-first.xlsx", nickname="待更正", transaction_id="correct-first")
    later_bill = xlsx_bill(
        "correct-later.xlsx",
        nickname="待更正",
        transaction_id="correct-later",
        transaction_time="2026-07-02 10:00:00",
    )

    source = import_file(first_bill, database)
    target = create_person(database, "正确人员")
    moved = update_import_person(database, source["id"], target["id"])
    delete_person(database, source["person_id"])
    later = import_file(later_bill, database)

    assert moved["person_id"] == target["id"]
    assert later["person_id"] == target["id"]
    assert later["person_name"] == "正确人员"
    with connect_db(database) as connection:
        person = connection.execute(
            "SELECT wechat_nickname FROM persons WHERE id = ?", (target["id"],)
        ).fetchone()
    assert person["wechat_nickname"] == "待更正"


def test_multi_file_import_resolves_each_a2_nickname_independently(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "multi-file.db"
    first = xlsx_bill("a-first.xlsx", nickname="账单甲", transaction_id="multi-a1")
    second = xlsx_bill("a-second.xlsx", nickname="账单甲", transaction_id="multi-a2")
    third = xlsx_bill("b-first.xlsx", nickname="账单乙", transaction_id="multi-b1")

    imported = import_paths([third, first, second], database)

    by_file = {Path(item["source_file"]).name: item for item in imported["files"]}
    first_person_id = by_file[first.name]["person_id"]
    assert imported["file_count"] == 3
    assert imported["success_count"] == 3
    assert imported["inserted"] == 3
    assert by_file[second.name]["person_id"] == first_person_id
    assert by_file[third.name]["person_id"] != first_person_id
    assert {item["person_name"] for item in imported["files"]} == {"账单甲", "账单乙"}


def test_missing_a2_nickname_falls_back_to_default_person(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "missing-nickname.db"
    bill = xlsx_bill("missing-a2.xlsx", nickname=None, transaction_id="missing-a2")

    first = import_file(bill, database)
    repeated = import_file(bill, database)

    default_person = next(person for person in list_persons(database) if person["name"] == "未指定")
    assert first["person_id"] == default_person["id"]
    assert first["person_name"] == "未指定"
    assert repeated["person_id"] == default_person["id"]
    assert repeated["skipped"] == 1


def test_explicit_person_id_takes_priority_over_a2_nickname(
    tmp_path: Path, xlsx_bill: Callable[..., Path]
) -> None:
    database = tmp_path / "explicit-person.db"
    target = create_person(database, "手动归属")
    bill = xlsx_bill("explicit.xlsx", nickname="自动人员", transaction_id="explicit-1")

    imported = import_file(bill, database, person_id=target["id"])

    assert imported["person_id"] == target["id"]
    assert imported["person_name"] == "手动归属"
    assert "自动人员" not in {person["name"] for person in list_persons(database)}
    with connect_db(database) as connection:
        metadata = json.loads(
            connection.execute(
                "SELECT metadata_json FROM imports WHERE id = ?", (imported["id"],)
            ).fetchone()[0]
        )
        assert metadata["nickname"] == "自动人员"


def test_import_rechecks_selected_person_before_writing(
    tmp_path: Path, xlsx_bill: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "deleted-during-import.db"
    target = create_person(database, "即将删除")
    bill = xlsx_bill("deleted-during-import.xlsx", nickname="自动人员", transaction_id="deleted-1")
    original_parse_bill = db_module.parse_bill

    def parse_then_delete(path: Path):
        parsed = original_parse_bill(path)
        delete_person(database, target["id"])
        return parsed

    monkeypatch.setattr(db_module, "parse_bill", parse_then_delete)
    result = import_file(bill, database, person_id=target["id"])

    assert result["status"] == "failed"
    assert "已被删除" in result["error"]
    with connect_db(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE person_id = ?", (target["id"],)
        ).fetchone()[0] == 0


def test_filters_and_manual_category_survive_reimport(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    import_file(synthetic_sample(tmp_path), database)
    filtered = query_transactions(
        database,
        {"month": "2026-07", "direction": "支出", "min_amount": "100"},
        page_size=100,
    )
    assert filtered["total"] >= 1
    transaction_id = filtered["items"][0]["id"]
    set_manual_category(database, transaction_id, "自定义")
    import_file(synthetic_sample(tmp_path), database)
    updated = query_transactions(database, {"category": "自定义"}, page_size=10)
    assert updated["total"] == 1
    assert updated["items"][0]["category_source"] == "manual"


def test_imports_and_summaries_are_scoped_by_person(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    first = import_file(synthetic_sample(tmp_path), database, person_name="甲")
    second = import_file(synthetic_sample(tmp_path), database, person_name="乙")
    repeated = import_file(synthetic_sample(tmp_path), database, person_id=first["person_id"])

    assert first["inserted"] == 10
    assert second["inserted"] == 10
    assert repeated["skipped"] == 10
    assert query_summary(database)["totals"]["transaction_count"] == 20

    first_summary = query_summary(database, person_id=first["person_id"])
    second_summary = query_summary(database, person_id=second["person_id"])
    assert first_summary["totals"]["transaction_count"] == 10
    assert second_summary["totals"]["transaction_count"] == 10
    assert first_summary["totals"]["expense_cents"] == 58_500
    assert query_transactions(
        database, {"person_id": second["person_id"]}, page_size=100
    )["total"] == 10


def test_failed_import_keeps_selected_person(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    invalid_bill = tmp_path / "invalid.xlsx"
    invalid_bill.write_text("not a workbook", encoding="utf-8")

    result = import_file(invalid_bill, database, person_name="甲")

    assert result["status"] == "failed"
    assert result["person_name"] == "甲"
    assert result["person_id"] is not None
    with connect_db(database) as connection:
        row = connection.execute(
            """
            SELECT persons.name
            FROM imports JOIN persons ON persons.id = imports.person_id
            WHERE imports.id = ?
            """,
            (result["id"],),
        ).fetchone()
    assert row["name"] == "甲"


def test_failed_import_redacts_error_path_and_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "failed-private.db"
    invalid_bill = tmp_path / "invalid.xlsx"
    invalid_bill.write_bytes(b"not a workbook")
    private_path = tmp_path / "private" / "raw-response.txt"
    secret = "sk-" + "runtimevalue" * 2

    def fail_with_private_details(_path: Path):
        raise ValueError(f"api_key={secret}; 无法读取 {private_path}")

    monkeypatch.setattr(db_module, "parse_bill", fail_with_private_details)
    result = import_file(invalid_bill, database)

    with connect_db(database) as connection:
        stored = connection.execute(
            "SELECT source_file, error_message FROM imports WHERE id = ?",
            (result["id"],),
        ).fetchone()

    assert result["status"] == "failed"
    assert stored["source_file"] == invalid_bill.name
    for message in (result["error"], stored["error_message"]):
        assert str(private_path.parent) not in message
        assert secret not in message
        assert "[路径已隐藏]" in message
        assert "[密钥已隐藏]" in message


def test_person_can_be_renamed(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    imported = import_file(synthetic_sample(tmp_path), database, person_name="甲")

    renamed = update_person(database, imported["person_id"], "家庭账本")

    assert renamed["name"] == "家庭账本"
    assert renamed["transaction_count"] == 10
    assert {row["person_name"] for row in query_transactions(database, page_size=100)["items"]} == {
        "家庭账本"
    }
    default_person = next(person for person in list_persons(database) if person["name"] == "未指定")
    with pytest.raises(ValueError, match="系统人员"):
        update_person(database, default_person["id"], "默认")


def test_empty_person_with_receipt_rules_can_be_deleted(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    person = create_person(database, "临时人员")
    update_receipt_rules(
        database,
        person["id"],
        [{"transaction_type": "转账", "mode": "exclude"}],
    )
    with connect_db(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM receipt_type_rules WHERE person_id = ?",
            (person["id"],),
        ).fetchone()[0] == 1

    deleted = delete_person(database, person["id"])

    assert deleted == {"id": person["id"], "name": "临时人员", "deleted": True}
    assert all(item["id"] != person["id"] for item in list_persons(database))
    with connect_db(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM receipt_type_rules WHERE person_id = ?",
            (person["id"],),
        ).fetchone()[0] == 0


def test_person_with_transactions_cannot_be_deleted_atomically(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    imported = import_file(synthetic_sample(tmp_path), database, person_name="甲")

    with pytest.raises(PersonInUseError, match="先在导入记录中修改归属"):
        delete_person(database, imported["person_id"])

    with connect_db(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM persons WHERE id = ?", (imported["person_id"],)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM imports WHERE person_id = ?", (imported["person_id"],)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE person_id = ?",
            (imported["person_id"],),
        ).fetchone()[0] == 10


def test_person_with_failed_import_history_cannot_be_deleted(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    invalid_bill = tmp_path / "invalid.xlsx"
    invalid_bill.write_text("not a workbook", encoding="utf-8")
    failed = import_file(invalid_bill, database, person_name="甲")

    assert failed["status"] == "failed"
    with connect_db(database) as connection:
        person_id = connection.execute(
            "SELECT person_id FROM imports WHERE id = ?", (failed["id"],)
        ).fetchone()[0]
    with pytest.raises(PersonInUseError, match="先在导入记录中修改归属"):
        delete_person(database, person_id)

    with connect_db(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM persons WHERE id = ?", (person_id,)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM imports WHERE person_id = ?", (person_id,)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE person_id = ?",
            (person_id,),
        ).fetchone()[0] == 0


def test_system_and_unknown_person_cannot_be_deleted(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    create_person(database, "临时人员")
    default_person = next(
        person for person in list_persons(database) if person["name"] == "未指定"
    )

    with pytest.raises(ValueError, match="系统人员"):
        delete_person(database, default_person["id"])
    with pytest.raises(KeyError, match="人员不存在"):
        delete_person(database, 999999)


def test_import_person_can_move_atomically_and_reject_dedup_conflicts(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    first = import_file(synthetic_sample(tmp_path), database, person_name="甲")
    second_person = create_person(database, "乙")

    moved = update_import_person(database, first["id"], second_person["id"])

    assert moved["moved_transactions"] == 10
    assert query_summary(database, person_id=first["person_id"])["totals"]["transaction_count"] == 0
    assert query_summary(database, person_id=second_person["id"])["totals"]["transaction_count"] == 10
    with connect_db(database) as connection:
        keys = connection.execute(
            "SELECT dedup_key FROM transactions WHERE person_id = ?",
            (second_person["id"],),
        ).fetchall()
    assert keys and all(
        row["dedup_key"].startswith(f"person:{second_person['id']}:") for row in keys
    )

    import_file(synthetic_sample(tmp_path), database, person_id=first["person_id"])
    with pytest.raises(ValueError, match="已有相同流水"):
        update_import_person(database, first["id"], first["person_id"])
    assert query_summary(database, person_id=second_person["id"])["totals"]["transaction_count"] == 10


def test_repeated_import_without_complete_links_cannot_move(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    first = import_file(synthetic_sample(tmp_path), database, person_name="甲")
    repeated = import_file(synthetic_sample(tmp_path), database, person_id=first["person_id"])
    target = create_person(database, "乙")

    assert repeated["skipped"] == 10
    with pytest.raises(ValueError, match="无法安全修改归属"):
        update_import_person(database, repeated["id"], target["id"])

    with connect_db(database) as connection:
        import_person_id = connection.execute(
            "SELECT person_id FROM imports WHERE id = ?", (repeated["id"],)
        ).fetchone()[0]
    assert import_person_id == first["person_id"]
    assert query_summary(database, person_id=first["person_id"])["totals"]["transaction_count"] == 10
    assert query_summary(database, person_id=target["id"])["totals"]["transaction_count"] == 0


def test_failed_import_history_can_change_person_without_transactions(tmp_path: Path) -> None:
    database = tmp_path / "ledger.db"
    invalid_bill = tmp_path / "invalid.xlsx"
    invalid_bill.write_text("not a workbook", encoding="utf-8")
    failed = import_file(invalid_bill, database, person_name="甲")
    target = create_person(database, "乙")

    moved = update_import_person(database, failed["id"], target["id"])

    assert moved["moved_transactions"] == 0
    with connect_db(database) as connection:
        assert connection.execute(
            "SELECT person_id FROM imports WHERE id = ?", (failed["id"],)
        ).fetchone()[0] == target["id"]


def test_v2_migration_backfills_person_and_namespaces_dedup_key(tmp_path: Path) -> None:
    database = tmp_path / "legacy.db"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            CREATE TABLE imports (
                id INTEGER PRIMARY KEY,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY,
                dedup_key TEXT NOT NULL UNIQUE,
                source_import_id INTEGER
            );
            INSERT INTO imports (id, metadata_json)
            VALUES (7, '{"nickname":"旧账本"}');
            INSERT INTO transactions (id, dedup_key, source_import_id)
            VALUES (11, 'tx:legacy-1', 7);
            PRAGMA user_version = 2;
            """
        )
        connection.commit()
    finally:
        connection.close()

    migrated = connect_db(database)
    try:
        person = next(item for item in list_persons(migrated) if item["name"] == "旧账本")
        row = migrated.execute(
            "SELECT person_id, dedup_key FROM transactions WHERE id = 11"
        ).fetchone()
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == 5
        assert row["person_id"] == person["id"]
        assert row["dedup_key"] == f"person:{person['id']}:tx:legacy-1"
    finally:
        migrated.close()

    remigrated = connect_db(database)
    try:
        assert remigrated.execute(
            "SELECT dedup_key FROM transactions WHERE id = 11"
        ).fetchone()[0].count("person:") == 1
    finally:
        remigrated.close()


def test_v4_migration_backfills_only_unambiguous_historical_nickname(tmp_path: Path) -> None:
    database = tmp_path / "v4-unambiguous.db"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            CREATE TABLE persons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE imports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE RESTRICT,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            INSERT INTO persons (id, name, created_at, updated_at) VALUES
                (1, '未指定', 'now', 'now'),
                (2, '家庭账本', 'now', 'now'),
                (3, '没有历史昵称', 'now', 'now');
            INSERT INTO imports (person_id, metadata_json) VALUES
                (1, '{"nickname":"默认昵称"}'),
                (2, '{"nickname":" 原始昵称 "}'),
                (2, '{"nickname":"原始昵称"}');
            PRAGMA user_version = 4;
            """
        )
        connection.commit()
    finally:
        connection.close()

    with connect_db(database) as migrated:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == 5
        rows = {
            row["id"]: row["wechat_nickname"]
            for row in migrated.execute(
                "SELECT id, wechat_nickname FROM persons ORDER BY id"
            ).fetchall()
        }
        assert rows == {1: None, 2: "原始昵称", 3: None}
        indexes = {
            row["name"] for row in migrated.execute("PRAGMA index_list(persons)").fetchall()
        }
        assert "idx_persons_wechat_nickname_unique" in indexes


def test_v4_migration_skips_ambiguous_or_invalid_historical_nicknames(
    tmp_path: Path,
) -> None:
    database = tmp_path / "v4-ambiguous.db"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            CREATE TABLE persons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE imports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_id INTEGER NOT NULL REFERENCES persons(id) ON DELETE RESTRICT,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            INSERT INTO persons (id, name, created_at, updated_at) VALUES
                (1, '未指定', 'now', 'now'),
                (2, '共享甲', 'now', 'now'),
                (3, '共享乙', 'now', 'now'),
                (4, '多个昵称', 'now', 'now'),
                (5, '损坏记录', 'now', 'now');
            INSERT INTO imports (person_id, metadata_json) VALUES
                (2, '{"nickname":"Shared Nick"}'),
                (3, '{"nickname":"shared nick"}'),
                (4, '{"nickname":"昵称甲"}'),
                (4, '{"nickname":"昵称乙"}'),
                (5, '{broken json');
            PRAGMA user_version = 4;
            """
        )
        connection.commit()
    finally:
        connection.close()

    with connect_db(database) as migrated:
        rows = migrated.execute(
            "SELECT id, wechat_nickname FROM persons WHERE id > 1 ORDER BY id"
        ).fetchall()
        assert [row["wechat_nickname"] for row in rows] == [None, None, None, None]


def test_unversioned_existing_database_redacts_paths_and_errors(
    tmp_path: Path,
    synthetic_bills: SyntheticBillSet,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "unversioned.db"
    imported = import_file(synthetic_bills.combined, database)
    private_source = tmp_path / "private" / "historical-bill.xlsx"
    secret = "sk-" + "privatevalue" * 2
    raw_error = f"无法读取 {private_source}; api_key={secret}"

    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE imports SET source_file = ?, error_message = ? WHERE id = ?",
            (str(private_source), raw_error, imported["id"]),
        )
        connection.execute(
            "UPDATE transactions SET source_file = ?",
            (str(private_source),),
        )
        connection.execute(
            """
            INSERT INTO classification_cache (
                cache_key, provider_id, model, transaction_type, counterparty,
                item, category, confidence, status, error_message, created_at, updated_at
            ) VALUES ('legacy-error', 'legacy', 'legacy-model', '', '', '',
                      '未分类', NULL, 'error', ?, 'now', 'now')
            """,
            (raw_error,),
        )
        connection.execute("PRAGMA user_version = 0")
        connection.commit()
    finally:
        connection.close()

    with connect_db(database) as migrated:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == 5
        import_row = migrated.execute(
            "SELECT source_file, error_message FROM imports WHERE id = ?",
            (imported["id"],),
        ).fetchone()
        transaction_sources = {
            row[0]
            for row in migrated.execute("SELECT DISTINCT source_file FROM transactions")
        }
        cache_error = migrated.execute(
            "SELECT error_message FROM classification_cache WHERE cache_key = 'legacy-error'"
        ).fetchone()[0]
        cleanup_marker = migrated.execute(
            "SELECT value FROM app_settings WHERE key = 'privacy_cleanup_paths_and_errors_v1'"
        ).fetchone()[0]

    assert import_row["source_file"] == private_source.name
    assert transaction_sources == {private_source.name}
    for message in (import_row["error_message"], cache_error):
        assert str(private_source.parent) not in message
        assert secret not in message
        assert "[路径已隐藏]" in message
    assert cleanup_marker == "1"

    def unexpected_rescan(_value) -> None:
        raise AssertionError("隐私清理标记存在时不应再次遍历历史账单")

    monkeypatch.setattr(db_module, "_source_basename", unexpected_rescan)
    with connect_db(database):
        pass


def test_switchable_model_profiles_are_persistent_and_secret_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "ledger.db"
    config = tmp_path / "models.json"
    config.write_text(
        json.dumps(
            {
                "profiles": [
                    {
                        "id": "alpha",
                        "name": "Alpha",
                        "base_url": "https://alpha.invalid/v1",
                        "model": "alpha-model",
                        "api_key_env": "ALPHA_TEST_KEY",
                    },
                    {
                        "id": "beta",
                        "name": "Beta",
                        "base_url": "https://beta.invalid/v1",
                        "model": "beta-model",
                        "api_key_env": "BETA_TEST_KEY",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "model_secrets.json").write_text(
        json.dumps({"keys": {"alpha": "secret-alpha"}}), encoding="utf-8"
    )
    profiles = list_model_profiles(config, database)
    assert {profile["id"] for profile in profiles} >= {"alpha", "beta"}
    assert all("secret-alpha" not in json.dumps(profile) for profile in profiles)
    assert next(profile for profile in profiles if profile["id"] == "alpha")["configured"] is True

    selected = set_active_model_profile(database, "beta", config)
    assert selected["id"] == "beta"
    assert get_active_model_profile(database, config)["id"] == "beta"


def test_public_active_profile_resolves_local_secret_for_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "ledger.db"
    config = tmp_path / "models.json"
    config.write_text(
        json.dumps(
            {
                "secrets_file": "model_secrets.json",
                "profiles": [
                    {
                        "id": "local-test",
                        "name": "Local Test",
                        "base_url": "https://example.invalid/v1",
                        "model": "test-model",
                        "api_key_env": "LOCAL_TEST_KEY",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "model_secrets.json").write_text(
        json.dumps({"keys": {"local-test": "dummy-local-secret"}}),
        encoding="utf-8",
    )
    captured: dict[str, str] = {}

    def fake_classify(record, *, categories, profile):
        captured["key"] = profile.get("_api_key", "")
        return ClassificationResult("其他", "api", 0.9)

    monkeypatch.setattr("ledger_app.db.classify_with_api", fake_classify)
    public_profile = get_active_model_profile(database, config)
    assert "_api_key" not in public_profile

    connection = connect_db(database)
    try:
        with connection:
            result = classify_for_storage(
                connection,
                {
                    "transaction_type": "商户消费",
                    "counterparty": "示例商户",
                    "item": "示例商品",
                },
                rules=load_category_rules(),
                enable_api=True,
                force_api=True,
                model_profile=public_profile,
                model_config_path=config,
            )
    finally:
        connection.close()

    assert captured["key"] == "dummy-local-secret"
    assert result.category == "其他"
    assert result.source == "api"


def test_non_https_model_profiles_and_requests_fail_before_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "unsafe-models.json"
    config.write_text(
        json.dumps(
            {
                "profiles": [
                    {
                        "id": "plain-http",
                        "name": "Plain HTTP",
                        "base_url": "http://127.0.0.1:8080/v1",
                        "model": "test-model",
                        "api_key_env": "PLAIN_HTTP_TEST_KEY",
                    },
                    {
                        "id": "url-credentials",
                        "name": "URL Credentials",
                        "base_url": "https://username:placeholder@127.0.0.1/v1",
                        "model": "test-model",
                        "api_key_env": "URL_CREDENTIALS_TEST_KEY",
                    },
                    {
                        "id": "url-query",
                        "name": "URL Query",
                        "base_url": "https://127.0.0.1/v1?credential=placeholder",
                        "model": "test-model",
                        "api_key_env": "URL_QUERY_TEST_KEY",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    profile_ids = {profile["id"] for profile in load_model_profiles(config)}
    assert profile_ids.isdisjoint({"plain-http", "url-credentials", "url-query"})

    def unexpected_network(*_args, **_kwargs):
        raise AssertionError("非 HTTPS 配置不得发起网络请求")

    monkeypatch.setattr("ledger_app.classifier.urllib.request.urlopen", unexpected_network)
    result = classify_with_api(
        {"transaction_type": "未知类型", "counterparty": "示例对象", "item": "示例项目"},
        profile={
            "id": "unsafe",
            "base_url": "http://127.0.0.1:8080/v1",
            "model": "test-model",
            "api_key_env": "UNSAFE_TEST_KEY",
            "_api_key": "runtime-" + "test-key",
        },
    )
    assert result.source == "unclassified"
    assert result.error == "模型地址必须使用 HTTPS"


def test_classification_cache_redacts_error_path_and_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "cache-errors.db"
    record = {
        "transaction_type": "未知类型",
        "counterparty": "示例对象",
        "item": "示例项目",
    }
    private_path = tmp_path / "private" / "provider-response.json"
    api_key = "runtime-" + "private-key"
    unsafe_error = f"api_key={api_key}; 读取 {private_path} 失败"
    profile = {
        "id": "cache-test",
        "base_url": "https://127.0.0.1/v1",
        "model": "cache-model",
        "api_key_env": "CACHE_TEST_KEY",
        "_api_key": api_key,
    }

    monkeypatch.setattr(
        "ledger_app.db.classify_with_api",
        lambda *_args, **_kwargs: ClassificationResult(
            "未分类", "unclassified", error=unsafe_error
        ),
    )
    with connect_db(database) as connection:
        first = classify_for_storage(
            connection,
            record,
            rules=load_category_rules(),
            enable_api=True,
            force_api=True,
            model_profile=profile,
        )
        stored_error = connection.execute(
            "SELECT error_message FROM classification_cache WHERE provider_id = 'cache-test'"
        ).fetchone()[0]
        cached = classify_for_storage(
            connection,
            record,
            rules=load_category_rules(),
            enable_api=True,
            model_profile=profile,
        )

    for message in (first.error, stored_error, cached.error):
        assert message is not None
        assert str(private_path.parent) not in message
        assert api_key not in message
        assert "[路径已隐藏]" in message
        assert "[密钥已隐藏]" in message
