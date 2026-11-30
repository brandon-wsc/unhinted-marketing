"""Backend-agnostic job queue abstraction (ADR 0068).

Exports are resolved lazily so importing ``internal.jobs.queue`` (a leaf
module that also serves ``internal.memory.repos`` constants) never pulls in
backend implementations transitively.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from internal.jobs.postgres import PostgresJobQueue as PostgresJobQueue
    from internal.jobs.queue import (
        JobQueue as JobQueue,
    )
    from internal.jobs.queue import (
        JobSpec as JobSpec,
    )
    from internal.jobs.queue import (
        QueuedJob as QueuedJob,
    )
    from internal.jobs.queue import (
        get_job_queue as get_job_queue,
    )
    from internal.jobs.queue import (
        set_job_queue as set_job_queue,
    )

__all__ = [
    "JobQueue",
    "JobSpec",
    "PostgresJobQueue",
    "QueuedJob",
    "get_job_queue",
    "set_job_queue",
]


def __getattr__(name: str) -> object:
    if name == "PostgresJobQueue":
        from internal.jobs.postgres import PostgresJobQueue

        return PostgresJobQueue
    if name in __all__:
        import internal.jobs.queue as queue_mod

        return getattr(queue_mod, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
