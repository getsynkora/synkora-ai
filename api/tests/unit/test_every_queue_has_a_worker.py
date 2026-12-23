"""Every queue a task is sent to is read by a worker that production actually runs.

A task routed to a queue no worker reads is never run, and its messages stay in the broker
for good. The scheduler sends some tasks every few seconds, so such a queue grows until the
broker is out of memory.
"""

import re
from pathlib import Path

import pytest

from src.celery_app import celery_app

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]
_MANIFESTS = _REPO / "k8s" / "application"
_DEPLOY = _REPO / ".github" / "workflows" / "deploy-production.yml"


def _queues_read_in_production() -> set[str]:
    """The queues named by `-Q` in the worker files that the production deploy applies."""
    applied = set(re.findall(r"\$MANIFESTS_TMP/([\w.-]+\.ya?ml)", _DEPLOY.read_text()))
    queues: set[str] = set()
    for name in applied:
        manifest = _MANIFESTS / name
        if not manifest.exists():
            continue
        for listed in re.findall(r'"-Q",\s*"([\w,]+)"', manifest.read_text()):
            queues.update(listed.split(","))
    return queues


def _queues_tasks_are_sent_to() -> set[str]:
    celery_app.loader.import_default_modules()
    routed = {route["queue"] for route in (celery_app.conf.task_routes or {}).values() if "queue" in route}
    declared = {task.queue for task in celery_app.tasks.values() if getattr(task, "queue", None)}
    scheduled = {
        entry["options"]["queue"]
        for entry in (celery_app.conf.beat_schedule or {}).values()
        if entry.get("options", {}).get("queue")
    }
    return routed | declared | scheduled | {celery_app.conf.task_default_queue}


@pytest.mark.skipif(not _DEPLOY.exists() or not _MANIFESTS.exists(), reason="deploy files are not in this checkout")
def test_every_queue_has_a_worker_in_production():
    read = _queues_read_in_production()
    assert read, "no worker queues found: the deploy file or the worker files changed shape"
    unread = _queues_tasks_are_sent_to() - read
    assert not unread, f"tasks are sent to queues no production worker reads: {sorted(unread)}"


def test_a_task_sent_every_few_seconds_expires():
    """A frequent periodic task must not wait in the broker for longer than its own interval."""
    for name, entry in (celery_app.conf.beat_schedule or {}).items():
        schedule = entry["schedule"]
        if isinstance(schedule, (int, float)) and schedule <= 60:
            expires = entry.get("options", {}).get("expires")
            assert expires is not None and expires <= schedule, f"{name} runs every {schedule}s and never expires"
