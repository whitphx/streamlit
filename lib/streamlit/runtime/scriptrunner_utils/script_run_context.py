# Copyright (c) Streamlit Inc. (2018-2022) Snowflake Inc. (2022-2026)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    TypeAlias,
    TypedDict,
)

from typing_extensions import Unpack

from streamlit import config
from streamlit.errors import (
    NoSessionContext,
)
from streamlit.logger import get_logger
from streamlit.runtime.forward_msg_cache import (
    create_reference_msg,
    populate_hash_if_needed,
)
from streamlit.runtime.parallel_coordinator import ParallelFragmentCoordinator
from streamlit.runtime.scriptrunner_utils.script_run_context_attr import (
    SCRIPT_RUN_CONTEXT_ATTR_NAME,  # noqa: F401 - re-exported for existing import paths
)
from streamlit.runtime.scriptrunner_utils.shared_run_state import SharedRunState

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from streamlit.cursor import RunningCursor
    from streamlit.proto.ClientState_pb2 import ContextInfo
    from streamlit.proto.ForwardMsg_pb2 import ForwardMsg
    from streamlit.runtime.fragment import FragmentStorage
    from streamlit.runtime.pages_manager import PagesManager
    from streamlit.runtime.scriptrunner_utils.script_requests import ScriptRequests
    from streamlit.runtime.state import SafeSessionState
    from streamlit.runtime.uploaded_file_manager import UploadedFileManager

OnScriptErrorHandler: TypeAlias = Callable[[Exception], bool | None]

_LOGGER: Final = get_logger(__name__)

UserInfoType: TypeAlias = dict[str, str | bool | dict[str, str] | None]


class RunLocation(Enum):
    """Which phase of Streamlit execution is active on this thread.

    - ``MAIN_SCRIPT`` — the top-level app script body.
    - ``FRAGMENT`` — a ``@st.fragment`` body.
    - ``CALLBACK`` — a widget callback (``on_change``, ``on_click``, etc.).
    """

    MAIN_SCRIPT = "main_script"
    FRAGMENT = "fragment"
    CALLBACK = "callback"


# If true, it indicates that we are in a cached function that disallows the usage of
# widgets. Using contextvars to be thread-safe.
in_cached_function: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "in_cached_function", default=False
)

# True while execution_control enqueues its internal st.empty() yield point,
# so the fragment-callback element warning ignores that write.
_fragment_callback_warning_suppressed: contextvars.ContextVar[bool] = (
    contextvars.ContextVar("fragment_callback_warning_suppressed", default=False)
)


@dataclass(frozen=True)
class FragmentThreadState:
    """Per-thread state for a fragment execution.

    Frozen so that all mutations must go through ThreadState.update() or
    ThreadState.scoped(), which rebind the ContextVar and guarantee context
    isolation when using copy_context().
    """

    fragment_id: str | None = None
    delta_path: tuple[int, ...] | None = None
    run_location: RunLocation = RunLocation.MAIN_SCRIPT
    active_script_hash: str = ""
    # Set on parallel-fragment workers so wrapped_fragment() skips creating a
    # second st.container(); the main thread already pre-allocated one before
    # dispatching the worker.  Cleared after first use.
    pre_allocated_container_fragment_id: str | None = None
    # True while executing inside a parallel fragment worker thread; used by
    # _check_not_parallel_worker() to gate APIs that are unsafe during
    # concurrent execution (e.g. st.dialog, st.switch_page).
    is_parallel_worker: bool = False
    # True while a tracked st.* command runs in this context, so nested
    # commands aren't recorded.
    command_tracking_deactivated: bool = False
    # True while a command listed in the page profile runs in this context, so
    # cached calls inside it aren't added to the run's cache totals. A command past
    # the listing limits deactivates tracking but leaves this False.
    in_listed_command: bool = False
    # True inside a `with st.skeleton()` block, so spinners there don't add a
    # second loading indicator.
    in_skeleton_slot: bool = False

    @property
    def in_fragment_callback(self) -> bool:
        """True while a callback for a widget defined inside a fragment is running."""
        return (
            self.run_location is RunLocation.CALLBACK and self.fragment_id is not None
        )


class _FragmentThreadStateFields(TypedDict, total=False):
    """Keyword-arg shape for ``ThreadState.{initialize, update, scoped}``.

    Mirrors ``FragmentThreadState``'s fields. Using ``TypedDict + Unpack``
    catches typos (e.g., ``fragmentid=`` vs ``fragment_id=``) and wrong
    value types at type-check time rather than as a runtime ``TypeError``.
    """

    fragment_id: str | None
    delta_path: tuple[int, ...] | None
    run_location: RunLocation
    active_script_hash: str
    pre_allocated_container_fragment_id: str | None
    is_parallel_worker: bool
    command_tracking_deactivated: bool
    in_listed_command: bool
    in_skeleton_slot: bool


_thread_state: contextvars.ContextVar[FragmentThreadState] = contextvars.ContextVar(
    "fragment_thread_state",
)

# Stlite: the active ScriptRunContext lives in a ContextVar instead of on a
# thread attribute. Pyodide runs Python on one thread, and an asyncio.Task
# copies the current contextvars Context when it is created, so a child task
# inherits the script's ctx without an explicit attach. A ``create_proxy``
# callback that JS fires later runs outside any task; stlite_lib wraps
# ``create_proxy`` so the callback runs inside the Context captured at proxy
# creation, which carries this var and ``_thread_state`` along with it.
_script_run_ctx: contextvars.ContextVar[ScriptRunContext | None] = (
    contextvars.ContextVar("script_run_ctx", default=None)
)


class ThreadState:
    """Encapsulates all access to the per-thread FragmentThreadState ContextVar.

    The ContextVar ``_thread_state`` is module-private. External code interacts
    exclusively through this class. The frozen dataclass ensures callers cannot
    bypass the API — in-place mutation raises ``FrozenInstanceError``.
    """

    @staticmethod
    def initialize(**kwargs: Unpack[_FragmentThreadStateFields]) -> None:
        """Create a fresh FragmentThreadState and bind it in the current context.

        Called from ``reset()`` at the start of every script run, and from
        parallel fragment worker setup to seed the worker's copied context
        with the parent's snapshot.
        """
        _thread_state.set(FragmentThreadState(**kwargs))

    @staticmethod
    def get() -> FragmentThreadState:
        """Read the current context's FragmentThreadState.

        Returns a frozen object — callers can read fields but cannot mutate
        them. Raises ``RuntimeError`` if called before ``initialize()``.
        """
        try:
            return _thread_state.get()
        except LookupError:
            raise RuntimeError(
                "FragmentThreadState not initialized — "
                "ScriptRunContext.reset() or add_script_run_ctx() must be "
                "called on this thread first."
            ) from None

    @staticmethod
    def update(**kwargs: Unpack[_FragmentThreadStateFields]) -> None:
        """Update one or more fields on the current context's state.

        Creates a new frozen dataclass via ``dataclasses.replace()`` and
        rebinds the ContextVar, ensuring context isolation.
        """
        _thread_state.set(dataclasses.replace(ThreadState.get(), **kwargs))

    @staticmethod
    @contextlib.contextmanager
    def scoped(
        **overrides: Unpack[_FragmentThreadStateFields],
    ) -> Generator[None, None, None]:
        """Temporarily override fields, automatically restore on exit.

        Uses ``ContextVar.reset(token)`` to atomically restore the entire
        previous state. Used for nesting within a single thread (e.g. nested
        fragments) where ``copy_context()`` is not involved.
        """
        token = _thread_state.set(dataclasses.replace(ThreadState.get(), **overrides))
        try:
            yield
        finally:
            _thread_state.reset(token)


def is_in_skeleton_slot() -> bool:
    """Whether the current code runs inside a `with st.skeleton()` block."""
    try:
        return ThreadState.get().in_skeleton_slot
    except RuntimeError:  # A thread that isn't attached to a script run.
        return False


def is_fragment_callback_warning_suppressed() -> bool:
    """Whether the fragment-callback element warning is suppressed for this write."""
    return _fragment_callback_warning_suppressed.get()


@contextlib.contextmanager
def suppress_fragment_callback_warning() -> Generator[None, None, None]:
    """Suppress the fragment-callback element warning within this block."""
    token = _fragment_callback_warning_suppressed.set(True)
    try:
        yield
    finally:
        _fragment_callback_warning_suppressed.reset(token)


@dataclass
class ScriptRunContext:
    """A context object that contains data for a "script run" - that is,
    data that's scoped to a single ScriptRunner execution (and therefore also
    scoped to a single connected "session").

    ScriptRunContext is used internally by virtually every `st.foo()` function.
    It is accessed only from the script thread that's created by ScriptRunner,
    or from app-created helper threads that have been "attached" to the
    ScriptRunContext via `add_script_run_ctx`.

    Streamlit code typically retrieves the active ScriptRunContext via the
    `get_script_run_ctx` function.

    Note: ``__post_init__`` adds a non-field ``_main_thread_ident`` used
    by ``reset()``'s thread guard.
    """

    session_id: str
    _enqueue: Callable[[ForwardMsg], None]
    query_string: str
    session_state: SafeSessionState
    uploaded_file_mgr: UploadedFileManager
    main_script_path: str
    user_info: UserInfoType
    fragment_storage: FragmentStorage
    pages_manager: PagesManager
    on_script_error: OnScriptErrorHandler | None = None

    # Hashes of messages that are cached in the client browser:
    cached_message_hashes: frozenset[str] = field(default_factory=frozenset)
    context_info: ContextInfo | None = None
    gather_usage_stats: bool = False
    _has_script_started: bool = False
    shared: SharedRunState = field(default_factory=SharedRunState)
    cursors: dict[int, RunningCursor] = field(default_factory=dict)
    script_requests: ScriptRequests | None = None
    fragment_ids_this_run: list[str] | None = None
    # True when this rerun was triggered by browser back/forward (popstate).
    is_history_navigation: bool = False
    # we allow only one dialog to be open at the same time
    has_dialog_opened: bool = False
    parallel_coordinator: ParallelFragmentCoordinator | None = None
    # Raises StopException or RerunException when this run should end. Read by
    # contended cache waits via get_run_yield_check().
    yield_check: Callable[[], None] = lambda: None

    def __post_init__(self) -> None:
        # Capture the main script thread's identity so reset() can refuse to
        # run from worker threads.
        self._main_thread_ident = threading.get_ident()

    @property
    def page_script_hash(self) -> str:
        return self.pages_manager.current_page_script_hash

    @property
    def main_script_parent(self) -> Path:
        return self.pages_manager.main_script_parent

    @contextlib.contextmanager
    def run_with_active_hash(self, page_hash: str) -> Generator[None, None, None]:
        with ThreadState.scoped(active_script_hash=page_hash):
            yield

    def set_mpa_v2_page(self, page_script_hash: str) -> None:
        ThreadState.update(active_script_hash=self.pages_manager.main_script_hash)
        self.pages_manager.set_current_page_script_hash(page_script_hash)

    def reset(
        self,
        query_string: str = "",
        page_script_hash: str = "",
        fragment_ids_this_run: list[str] | None = None,
        cached_message_hashes: frozenset[str] | None = None,
        context_info: ContextInfo | None = None,
        is_history_navigation: bool = False,
        # Called by fragment workers and contended cache waits to cease execution.
        yield_check: Callable[[], None] = lambda: None,
    ) -> None:
        if threading.get_ident() != self._main_thread_ident:
            raise RuntimeError(
                "ScriptRunContext.reset() must only be called from the main "
                "script thread"
            )
        # Check if this is a same-page rerun BEFORE updating page_script_hash
        is_same_page = self.page_script_hash == page_script_hash

        self.cursors = {}
        self.shared.reset()
        self.query_string = query_string
        self.context_info = context_info
        self.pages_manager.set_current_page_script_hash(page_script_hash)
        ThreadState.initialize(
            active_script_hash=self.pages_manager.main_script_hash,
        )
        self.yield_check = yield_check
        self.parallel_coordinator = ParallelFragmentCoordinator(
            yield_check=yield_check,
            max_workers=config.get_option("runner.parallelMaxWorkers"),
        )
        self._has_script_started = False
        self.fragment_ids_this_run = fragment_ids_this_run
        self.is_history_navigation = is_history_navigation
        self.has_dialog_opened = False
        self.cached_message_hashes = frozenset(cached_message_hashes or ())

        in_cached_function.set(False)

        with self.session_state.query_params() as qp:
            # For same-page reruns (widget interactions), populate _query_params from URL
            # and set initial params for widget seeding.
            # For page transitions, both populate_from_query_string() AND
            # set_initial_query_params_from_current() are called in script_runner.py
            # BEFORE reset() to ensure filtering is applied to both _query_params
            # AND _initial_query_params, preventing stale params from previous pages
            # from seeding widgets on the new page.
            if is_same_page:
                qp.set_initial_query_params(query_string)
                qp.populate_from_query_string(query_string)

    @property
    def has_script_started(self) -> bool:
        """Whether this run reached its script body.

        False when a widget callback queued an ``st.rerun()`` that preempted the run
        before its body. ``SessionState.on_script_finished`` then skips stale-widget
        cleanup, which assumes the body re-registered its widgets.
        """
        return self._has_script_started

    def on_script_start(self) -> None:
        self._has_script_started = True

    def enqueue(self, msg: ForwardMsg) -> None:
        """Enqueue a ForwardMsg for this context's session."""
        msg.metadata.active_script_hash = ThreadState.get().active_script_hash

        # We populate the hash and cacheable field for all messages.
        # Besides the forward message cache, the hash might also be used
        # for other aspects within the frontend.
        populate_hash_if_needed(msg)
        msg_to_send = msg
        if (
            msg.metadata.cacheable
            and msg.hash
            and msg.hash in self.cached_message_hashes
        ):
            _LOGGER.debug("Sending cached message ref (hash=%s)", msg.hash)
            msg_to_send = create_reference_msg(msg)

        # Pass the message up to our associated ScriptRunner.
        self._enqueue(msg_to_send)


def _current_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:  # no running event loop
        return None


def _ensure_thread_state(ctx: ScriptRunContext) -> None:
    # Stlite: a ctx bound from outside the script Task (a self-attach in a
    # JS-invoked callback, or an attach to a task created elsewhere) lands in a
    # Context that ``ctx.reset()`` never ran in, so no ThreadState is bound
    # there. Seed it from ``ctx``; only the script hash is recoverable, see
    # the self-attach contract on add_script_run_ctx.
    if _thread_state.get(None) is None:
        ThreadState.initialize(active_script_hash=ctx.pages_manager.main_script_hash)
    else:
        # As upstream does on attach: the attached code runs its own command
        # stack, so it must not inherit a "tracking off" copied from a parent.
        ThreadState.update(command_tracking_deactivated=False, in_listed_command=False)


def add_script_run_ctx(
    # Stlite: threading is not supported on Pyodide. The ctx is bound in a
    # contextvars Context: the caller's own, or a not-yet-started Task's.
    # ``threading.current_thread()`` is accepted so upstream's worker-thread
    # recipe keeps working; on Pyodide it means the caller's Context.
    thread: asyncio.Task[Any] | threading.Thread | None = None,
    ctx: ScriptRunContext | None = None,
) -> asyncio.Task[Any] | threading.Thread | None:
    """Bind a ScriptRunContext in a contextvars Context.

    Normal usage under stlite needs no call at all: a task created from the
    script inherits the script's ctx, and a ``create_proxy`` callback runs in
    the Context captured when the proxy was created. Call this to bind a ctx
    where neither applies:

    - ``add_script_run_ctx(ctx=ctx)`` (or with the current task or
      ``threading.current_thread()``) binds ``ctx`` in the caller's Context.
      If no ``ThreadState`` is bound there yet, one is seeded from ``ctx``.
      Only the script hash carries over, so ``fragment_id`` and
      ``delta_path`` stay at their defaults and ``active_script_hash`` is
      ``ctx.pages_manager.main_script_hash`` (MPA v1 page bodies see the main
      hash, not the page hash). Locked in by
      ``test_add_script_run_ctx_self_attach_uses_main_script_hash_not_page_hash``.
    - ``add_script_run_ctx(task, ctx)`` with a not-yet-started task binds
      ``ctx`` in that task's own Context, the same way, before it runs.

    Repeat binds are last-wins for ``ctx``. Every bind resets
    ``command_tracking_deactivated`` and ``in_listed_command`` to ``False``,
    because the attached code runs its own command stack and would otherwise
    record no telemetry.

    Parameters
    ----------
    thread : asyncio.Task, threading.Thread or None
        Task to bind into, or the current thread for the caller's Context.
        Defaults to the caller's Context.
    ctx : ScriptRunContext or None
        Context to bind. Defaults to the caller's current ScriptRunContext.

    Returns
    -------
    asyncio.Task, threading.Thread or None
        ``thread`` as passed in, for chaining.

    """
    if ctx is None:
        ctx = get_script_run_ctx()
    if ctx is None:
        return thread

    if (
        thread is None
        or thread is _current_task()
        or thread is threading.current_thread()
    ):
        _script_run_ctx.set(ctx)
        _ensure_thread_state(ctx)
    elif isinstance(thread, asyncio.Task):
        target = thread.get_context()
        target.run(_script_run_ctx.set, ctx)
        target.run(_ensure_thread_state, ctx)
    else:
        raise TypeError(
            "stlite runs Python on a single thread: pass an asyncio.Task, or omit "
            "`thread` to bind the ScriptRunContext in the current context"
        )

    return thread


def get_script_run_ctx(suppress_warning: bool = False) -> ScriptRunContext | None:
    """
    Parameters
    ----------
    suppress_warning : bool
        If True, don't log a warning if there's no ScriptRunContext.

    Returns
    -------
    ScriptRunContext | None
        The current context's ScriptRunContext, or None if it doesn't have one.

    """
    ctx = _script_run_ctx.get()
    if ctx is None and not suppress_warning:
        # Only warn about a missing ScriptRunContext if suppress_warning is False, and
        # we were started via `streamlit run`. Otherwise, the user is likely running a
        # script "bare", and doesn't need to be warned about streamlit
        # bits that are irrelevant when not connected to a session.
        task = _current_task()
        _LOGGER.warning(
            "%s: missing ScriptRunContext! This warning can be ignored when "
            "running in bare mode.",
            f"Task '{task.get_name()}'"
            if task is not None
            else f"Thread '{threading.current_thread().name}'",
        )

    return ctx


def get_run_yield_check() -> Callable[[], None] | None:
    """Return this thread's stop/rerun callback, or None if it has no script run."""
    ctx = get_script_run_ctx(suppress_warning=True)
    return ctx.yield_check if ctx is not None else None


def record_arrow_bytes(num_bytes: int) -> None:
    """Add a serialized Arrow payload's size to the current run's page profile.

    Payloads serialized without a ``ScriptRunContext``, such as lazily loaded
    dataframe chunks after the first, aren't counted.
    """
    try:
        ctx = get_script_run_ctx(suppress_warning=True)
        if ctx is None or not ctx.gather_usage_stats:
            return
        ctx.shared.stats.current_thread_stats().arrow_bytes += num_bytes
    except Exception:
        # Telemetry must never break serializing the payload.
        _LOGGER.debug("Failed to record Arrow payload size", exc_info=True)


def enqueue_message(msg: ForwardMsg) -> None:
    """Enqueues a ForwardMsg proto to send to the app."""
    ctx = get_script_run_ctx()

    if ctx is None:
        raise NoSessionContext()

    ts = ThreadState.get()
    if ts.fragment_id and msg.WhichOneof("type") == "delta":
        msg.delta.fragment_id = ts.fragment_id

    ctx.enqueue(msg)
