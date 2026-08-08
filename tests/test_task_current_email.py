from sqlmodel import Session

from application.tasks import TaskLogger, get_task
from application.tasks_query import TasksQueryService
from core.db import TaskModel, engine


def test_task_logger_tracks_active_emails_per_registration_worker():
    task_id = "task-current-email"
    with Session(engine) as session:
        session.add(TaskModel(id=task_id, type="register", platform="chatgpt", status="running"))
        session.commit()

    logger = TaskLogger(task_id)
    logger.set_subtask("task_1", "Account #1")
    logger.set_current_email("first@icloud.com")
    logger.set_subtask("task_2", "Account #2")
    logger.set_current_email("second@icloud.com")

    active = get_task(task_id)
    assert [item["email"] for item in active["current_emails"]] == [
        "first@icloud.com",
        "second@icloud.com",
    ]
    assert active["current_email"] == "first@icloud.com"
    queried = TasksQueryService().get_task(task_id)
    assert queried["current_emails"] == active["current_emails"]
    assert queried["terminal"] is False
    assert queried["cancellable"] is True

    logger.clear_current_email()
    remaining = get_task(task_id)
    assert [item["email"] for item in remaining["current_emails"]] == [
        "first@icloud.com",
    ]

    logger.set_subtask("task_1", "Account #1")
    logger.clear_current_email()
    finished = get_task(task_id)
    assert finished["current_email"] == ""
    assert finished["current_emails"] == []

    with Session(engine) as session:
        task = session.get(TaskModel, task_id)
        task.status = "succeeded"
        task.set_result({"data": {"done": True}})
        session.add(task)
        session.commit()

    terminal = TasksQueryService().get_task(task_id)
    assert terminal["terminal"] is True
    assert terminal["cancellable"] is False
    assert terminal["data"] == {"done": True}
