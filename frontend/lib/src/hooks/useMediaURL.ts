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

import { useContext, useEffect, useState } from "react"

import { getLogger } from "loglevel"

import { MediaResolverContext } from "~lib/components/core/MediaResolverContext"

const LOG = getLogger("useMediaURL")

interface ResolvedState {
  rawUrl: string
  resolve: unknown
  /** Undefined if loading failed. */
  url: string | undefined
}

/**
 * Return the URL to use as the `src` of a media element.
 *
 * This is `directUrl` unless the host loads the media itself (see
 * `StreamlitEndpoints.resolveMediaURL`). It is then undefined while loading, so
 * that the browser doesn't request a URL that nothing serves. If loading fails,
 * it is `directUrl`, so that the element reports the broken source as usual.
 *
 * @param rawUrl the URL as sent by the app, e.g. "/media/abc.png"
 * @param directUrl the URL to request it from a server
 */
export function useMediaURL(
  rawUrl: string | null | undefined,
  directUrl: string | undefined
): string | undefined {
  const resolve = useContext(MediaResolverContext)
  const [resolved, setResolved] = useState<ResolvedState>()

  useEffect(() => {
    if (!rawUrl || !resolve) {
      return undefined
    }

    let isActive = true
    let release: (() => void) | undefined

    const load = async (): Promise<void> => {
      try {
        const media = await resolve(rawUrl)
        if (!isActive) {
          media.release?.()
          return
        }
        release = media.release
        setResolved({ rawUrl, resolve, url: media.url })
      } catch (error) {
        LOG.error(`Failed to load ${rawUrl}`, error)
        if (isActive) {
          setResolved({ rawUrl, resolve, url: undefined })
        }
      }
    }
    void load()

    return () => {
      isActive = false
      setResolved(undefined)
      release?.()
    }
  }, [rawUrl, resolve])

  if (!rawUrl || !resolve) {
    return directUrl
  }
  // The state still belongs to the previous URL until the effect runs.
  if (resolved?.rawUrl !== rawUrl || resolved.resolve !== resolve) {
    return undefined
  }
  return resolved.url ?? directUrl
}
