import { useQuery } from '@tanstack/react-query'
import type { FailedVideo } from '@/types'

async function fetchErrors(limit: number): Promise<FailedVideo[]> {
  const res = await fetch(`/api/errors?limit=${limit}`)
  if (!res.ok) throw new Error(`Errors fetch failed: ${res.status}`)
  return res.json()
}

/** Dead-letter failed videos — fetched from the server-side API (no Firestore client reads). */
export function useFailedVideos(limitCount = 200) {
  const { data, isPending, isError } = useQuery({
    queryKey:        ['failed-videos', limitCount],
    queryFn:         () => fetchErrors(limitCount),
    staleTime:       30_000,
    refetchInterval: 30_000,
  })

  return {
    videos:  data ?? [],
    loading: isPending,
    error:   isError ? new Error('Failed to load error log') : null,
  }
}
