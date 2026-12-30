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

"""Storage of the active ScriptRunContext.

This is a leaf module so that ``script_run_context``,
``parallel_coordinator``, and ``agent.interaction`` can share it without
importing each other.
"""

from __future__ import annotations

import threading
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final

from streamlit import env_util

if TYPE_CHECKING:
    from streamlit.runtime.scriptrunner_utils.script_run_context import (
        ScriptRunContext,
    )

# The thread attribute name under which the context is stored.
SCRIPT_RUN_CONTEXT_ATTR_NAME: Final = "streamlit_script_run_ctx"

# Stores the context on Emscripten. There, all sessions share one thread, so a
# thread attribute would mix up their contexts whenever a script awaits. Tasks
# that a script creates inherit its context.
_script_run_ctx_var: ContextVar[ScriptRunContext | None] = ContextVar(
    "streamlit_script_run_ctx", default=None
)


def get_attached_ctx() -> ScriptRunContext | None:
    """Return the ScriptRunContext of the calling code, if there is one."""
    if env_util.IS_EMSCRIPTEN:
        return _script_run_ctx_var.get()
    return getattr(threading.current_thread(), SCRIPT_RUN_CONTEXT_ATTR_NAME, None)


def attach_ctx(thread: threading.Thread, ctx: ScriptRunContext | None) -> None:
    """Make ``ctx`` the ScriptRunContext of the code that runs in ``thread``.

    On Emscripten, the current thread stands for the current context variables.
    """
    if env_util.IS_EMSCRIPTEN and thread is threading.current_thread():
        _script_run_ctx_var.set(ctx)
    else:
        setattr(thread, SCRIPT_RUN_CONTEXT_ATTR_NAME, ctx)
