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

import pytest

from streamlit.coroutine_util import run_sync


def test_run_sync_returns_the_result() -> None:
    """Awaiting other coroutines and calling asyncio.run() both work."""

    async def inner() -> int:
        return 1

    async def outer() -> int:
        return await inner() + asyncio.run(inner())

    assert run_sync(outer()) == 2


def test_run_sync_propagates_exceptions() -> None:
    async def fail() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        run_sync(fail())


def test_run_sync_rejects_a_coroutine_that_suspends() -> None:
    """The coroutine is closed, so that its cleanup code still runs."""
    closed = False

    async def suspend() -> None:
        nonlocal closed
        try:
            await asyncio.sleep(0)
        finally:
            closed = True

    with pytest.raises(RuntimeError, match="suspended"):
        run_sync(suspend())
    assert closed
