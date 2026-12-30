/**
 * Copyright (c) Streamlit Inc. (2018-2022) Snowflake Inc. (2022-2026)
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import type { PropsWithChildren, ReactElement } from "react"

import {
  act,
  renderHook,
  type RenderHookResult,
  waitFor,
} from "@testing-library/react"

import { MediaResolverContext } from "~lib/components/core/MediaResolverContext"
import type {
  ResolvedMediaURL,
  StreamlitEndpoints,
} from "~lib/StreamlitEndpoints"

import { useMediaURL } from "./useMediaURL"

const RAW = "/media/a.png"
const DIRECT = "https://server/media/a.png"

const renderWithResolver = (
  resolve: StreamlitEndpoints["resolveMediaURL"]
): RenderHookResult<string | undefined, { rawUrl: string }> =>
  renderHook(({ rawUrl }) => useMediaURL(rawUrl, DIRECT), {
    initialProps: { rawUrl: RAW },
    wrapper: ({ children }: PropsWithChildren): ReactElement => (
      <MediaResolverContext.Provider value={resolve}>
        {children}
      </MediaResolverContext.Provider>
    ),
  })

describe("useMediaURL", () => {
  it("returns the direct URL on the first render without a resolver", () => {
    const { result } = renderWithResolver(undefined)
    expect(result.current).toBe(DIRECT)
  })

  it("returns undefined while loading, then the resolved URL", async () => {
    const resolve = vi.fn().mockResolvedValue({ url: "blob:a" })
    const { result } = renderWithResolver(resolve)

    expect(result.current).toBeUndefined()
    await waitFor(() => expect(result.current).toBe("blob:a"))
    expect(resolve).toHaveBeenCalledExactlyOnceWith(RAW)
  })

  it("falls back to the direct URL if loading fails", async () => {
    const { result } = renderWithResolver(
      vi.fn().mockRejectedValue(new Error("not found"))
    )

    expect(result.current).toBeUndefined()
    await waitFor(() => expect(result.current).toBe(DIRECT))
  })

  it("releases the URL when it changes and on unmount", async () => {
    const release = vi.fn()
    const resolve = vi.fn((url: string) =>
      Promise.resolve({ url: `blob:${url}`, release: () => release(url) })
    )
    const { result, rerender, unmount } = renderWithResolver(resolve)
    await waitFor(() => expect(result.current).toBe(`blob:${RAW}`))
    expect(release).not.toHaveBeenCalled()

    rerender({ rawUrl: "/media/b.png" })
    expect(result.current).toBeUndefined()
    expect(release).toHaveBeenCalledExactlyOnceWith(RAW)
    await waitFor(() => expect(result.current).toBe("blob:/media/b.png"))

    unmount()
    expect(release).toHaveBeenLastCalledWith("/media/b.png")
  })

  it("releases a URL that loads after unmounting", async () => {
    const { promise, resolve: finish } =
      Promise.withResolvers<ResolvedMediaURL>()
    const release = vi.fn()
    const { unmount } = renderWithResolver(() => promise)

    unmount()
    await act(async () => {
      finish({ url: "blob:late", release })
      await promise
    })

    expect(release).toHaveBeenCalledOnce()
  })
})
