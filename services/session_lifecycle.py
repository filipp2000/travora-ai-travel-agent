from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock
from typing import Any


class SessionConflictError(Exception):
    """The requested action is invalid for the current session."""


_active_threads: set[str] = set()
_active_threads_lock = Lock()


@contextmanager
def claim_session_action(thread_id: str) -> Iterator[None]:
    """Allow one in-flight action per thread in this server process."""
    with _active_threads_lock:
        if thread_id in _active_threads:
            raise SessionConflictError("Another action is already in progress for this trip.")
        _active_threads.add(thread_id)
    try:
        yield
    finally:
        with _active_threads_lock:
            _active_threads.remove(thread_id)


def _thread_config(thread_id: str) -> dict:
    return {
        "configurable": {
            "thread_id": thread_id,
        }
    }


def _is_pending(snapshot: Any) -> bool:
    """Check whether the checkpoint is waiting for user input."""

    return any(task.interrupts for task in snapshot.tasks)


def require_pending_session(
    graph: Any,
    thread_id: str,
    *,
    expected_interrupt_types: tuple[str, ...] | None = None,
    brief_revision: str | None = None,
) -> dict:
    """
    Validate that a thread can receive a clarification reply.

    No graph execution happens here.
    """

    config = _thread_config(thread_id)
    snapshot = graph.get_state(config)

    # Reject unknown, completed, or cancelled sessions.
    if (
        not snapshot.values
        or snapshot.values.get("session_cancelled", False)
        or not _is_pending(snapshot)
    ):
        raise SessionConflictError(
            "This trip is no longer waiting for a reply. Please start a new trip."
        )

    # Verify that the requested API action matches the
    # actual interrupted node, not just the thread ID.
    # so a user cannot reply to a trip brief when the workflow is waiting for a clarification.
    if expected_interrupt_types is not None:
        matching_interrupts = [
            item
            for task in snapshot.tasks
            for item in task.interrupts
            if isinstance(getattr(item, "value", None), dict)
            and item.value.get("type") in expected_interrupt_types
        ]
        if not matching_interrupts:
            raise SessionConflictError("This trip is waiting for a different action.")
        if brief_revision is not None and not any(
            getattr(item, "id", None) == brief_revision for item in matching_interrupts
        ):
            raise SessionConflictError("This trip brief changed. Review the current brief before building.")

    return config


def cancel_pending_session(
    graph: Any,
    thread_id: str,
) -> None:
    """
    Persistently mark an interrupted session as cancelled.

    This does not execute the graph or delete checkpoints.
    """

    config = _thread_config(thread_id)
    snapshot = graph.get_state(config)

    if not snapshot.values:
        raise SessionConflictError("Trip session was not found.")

    # Repeated cancellation is safe and idempotent.
    if snapshot.values.get("session_cancelled", False):
        return

    if not _is_pending(snapshot):
        raise SessionConflictError(
            "Only a trip waiting for user input can be cancelled."
        )

    # Save a cancellation marker in the persisted graph state.
    # Future reply attempts will be rejected before graph.invoke().
    graph.update_state(
        config,
        {"session_cancelled": True},
    )
