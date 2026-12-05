"""Reserve the session from preflight through driver completion and interruption."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from threading import Event

from datapug.engine import DataSource, EngineError, cancel_source

from .session import Session


@dataclass(frozen=True, slots=True)
class QueryCompleted[T]:
    value: T


@dataclass(frozen=True, slots=True)
class QueryFailed:
    message: str


class QueryNotStarted(Enum):
    CANCELLED = auto()
    DISCONNECTED = auto()


type QueryResult[T] = QueryCompleted[T] | QueryFailed | QueryNotStarted


@dataclass(slots=True)
class _Submission:
    source: DataSource
    workspace_source: DataSource
    label: str
    stop: Event = field(default_factory=Event)
    interrupt: asyncio.Task[None] | None = None


class QueryRunner:
    """A single event-loop-owned query lane, independent of Textual workers."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._submission: _Submission | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def running(self) -> bool:
        return self._submission is not None

    @property
    def can_cancel(self) -> bool:
        return self._submission is not None and not self._submission.stop.is_set()

    def start[T](self, source: DataSource, label: str, work: Callable[[DataSource, Event], T],
                 finished: Callable[[QueryResult[T]], None]) -> asyncio.Future[None]:
        if self._closed or self._session.busy:
            raise RuntimeError("Query runner is closed or the connection is already reserved")
        submission = _Submission(source, self._session.source, label)
        self._submission = submission
        self._session.busy = f"{label} running"
        self._task = asyncio.create_task(self._run(submission, work, finished))
        # Cancelling an observer cannot release the driver's connection.
        return asyncio.shield(self._task)

    def cancel(self) -> str | None:
        submission = self._submission
        if submission is None or submission.stop.is_set():
            return None
        submission.stop.set()
        submission.interrupt = asyncio.create_task(asyncio.to_thread(cancel_source, submission.source))
        return submission.label

    def close(self) -> None:
        """Prevent new dispatch; do not imply an already dispatched write was undone."""
        self._closed = True

    async def _run[T](self, submission: _Submission, work: Callable[[DataSource, Event], T],
                      finished: Callable[[QueryResult[T]], None]) -> None:
        session, source, label = self._session, submission.source, submission.label

        def dispatch() -> T:
            if submission.stop.is_set():
                raise EngineError(f"{label} cancelled before execution")
            if session.source is not submission.workspace_source or session.sources.get(source.id) is not source:
                raise EngineError(f"{label} target changed; nothing was executed")
            return work(source, submission.stop)

        result: QueryResult[T]
        try:
            if self._closed or submission.stop.is_set():
                result = QueryNotStarted.CANCELLED
            else:
                ready = await asyncio.to_thread(session.preflight_run, source)
                if self._closed or submission.stop.is_set():
                    result = QueryNotStarted.CANCELLED
                elif ready:
                    result = QueryCompleted(await asyncio.to_thread(dispatch))
                else:
                    result = QueryNotStarted.DISCONNECTED
        except Exception as exc:
            result = QueryFailed(session.execution_error(exc, operation=label))
        finally:
            try:
                if submission.interrupt is not None:
                    await submission.interrupt
            finally:
                session.busy = ""
                self._submission = self._task = None
        finished(result)
