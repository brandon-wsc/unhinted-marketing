from typing import Any

from sqlalchemy.engine import Result


def affected_rows(result: Result[Any]) -> int:
    """`rowcount` lives on ``CursorResult`` (DML), not the ``execute`` return type.

    Duck-typed read: unit tests substitute mock results for ``db.execute``."""
    return int(getattr(result, "rowcount", 0) or 0)
