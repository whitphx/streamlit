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

"""Helpers for code that awaits on Emscripten but runs synchronously elsewhere."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Coroutine

T = TypeVar("T")


def run_sync(coroutine: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine that never suspends, and return its result.

    No event loop is involved, so the coroutine can call code that starts one,
    such as ``asyncio.run()``.

    Raises
    ------
    RuntimeError
        If the coroutine awaits something that isn't ready.
    """
    try:
        coroutine.send(None)
    except StopIteration as ex:
        return ex.value  # type: ignore[no-any-return]
    coroutine.close()
    raise RuntimeError("The coroutine suspended, but it was run synchronously.")
