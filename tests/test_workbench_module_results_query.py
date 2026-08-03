from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import event, inspect
from sqlmodel import Session, select

from core import db as db_module
from core.db import WorkbenchRunItemModel, WorkbenchRunModel, engine
from infrastructure.workbenches_repository import WorkbenchesRepository


def _run(
    run_id: str,
    created_at: datetime,
    *,
    module_key: str = "kakao",
) -> WorkbenchRunModel:
    return WorkbenchRunModel(
        id=run_id,
        task_id=f"task-{run_id}",
        module_key=module_key,
        entry_mode="existing_accounts",
        status="succeeded",
        stage="completed",
        created_at=created_at,
    )


def _item(run_id: str, sequence: int, email: str) -> WorkbenchRunItemModel:
    item = WorkbenchRunItemModel(
        run_id=run_id,
        sequence=sequence,
        email=email,
        status="succeeded",
        stage="completed",
    )
    item.set_credential({"payload": "x" * 20_000})
    item.set_result({"payload": "y" * 20_000})
    return item


def test_list_module_results_sorts_narrow_rows_before_loading_json_details():
    now = datetime(2026, 8, 3, tzinfo=timezone.utc)
    with Session(engine) as session:
        older = _run("kakao-older", now - timedelta(minutes=1))
        tied_a = _run("kakao-tied-a", now)
        tied_b = _run("kakao-tied-b", now)
        unrelated = _run("upi-newer", now + timedelta(minutes=1), module_key="upi")
        session.add_all([older, tied_a, tied_b, unrelated])
        session.commit()

        items = [
            _item(tied_a.id, 2, "tied-a-2@example.com"),
            _item(tied_b.id, 1, "tied-b-1@example.com"),
            _item(tied_a.id, 1, "tied-a-1@example.com"),
            _item(older.id, 1, "older-1@example.com"),
            _item(unrelated.id, 1, "upi@example.com"),
        ]
        session.add_all(items)
        session.commit()

        expected_ids = session.exec(
            select(WorkbenchRunItemModel.id)
            .join(
                WorkbenchRunModel,
                WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
            )
            .where(WorkbenchRunModel.module_key == "kakao")
            .order_by(
                WorkbenchRunModel.created_at.desc(),
                WorkbenchRunItemModel.sequence.asc(),
                WorkbenchRunItemModel.attempt_no.asc(),
                WorkbenchRunItemModel.id.asc(),
            )
        ).all()

    statements: list[str] = []

    def capture_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture_sql)
    try:
        repository = WorkbenchesRepository()
        total, first_page = repository.list_module_results("kakao", page=1, page_size=2)
        _total, second_page = repository.list_module_results("kakao", page=2, page_size=2)
    finally:
        event.remove(engine, "before_cursor_execute", capture_sql)

    assert total == 4
    assert [item["run_item_id"] for item in first_page + second_page] == expected_ids
    assert all(len(item["credential"]["payload"]) == 20_000 for item in first_page)
    assert all(len(item["result"]["payload"]) == 20_000 for item in first_page)

    page_queries = [
        statement
        for statement in statements
        if "ORDER BY workbench_runs.created_at DESC" in statement
    ]
    assert len(page_queries) == 2
    assert all("credential_json" not in statement for statement in page_queries)
    assert all("result_json" not in statement for statement in page_queries)
    assert all("workbench_run_items.id" in statement for statement in page_queries)
    assert all("workbench_run_items.run_id" in statement for statement in page_queries)


def test_module_created_at_index_is_created_for_new_and_existing_databases():
    index_name = "ix_workbench_runs_module_created_at"
    indexes = {
        item["name"]: item for item in inspect(engine).get_indexes("workbench_runs")
    }
    assert indexes[index_name]["column_names"] == ["module_key", "created_at"]

    with engine.begin() as connection:
        connection.exec_driver_sql(f'DROP INDEX "{index_name}"')
    db_module._ensure_composite_index(
        "workbench_runs",
        index_name,
        ("module_key", "created_at"),
    )

    indexes = {
        item["name"]: item for item in inspect(engine).get_indexes("workbench_runs")
    }
    assert indexes[index_name]["column_names"] == ["module_key", "created_at"]
