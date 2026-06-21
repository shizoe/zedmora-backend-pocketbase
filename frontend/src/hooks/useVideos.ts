import { useQuery } from '@tanstack/react-query'
import type { VideoEntry } from '@/types'

interface UseVideosOptions {
  videoId?: string
  status?: string
  limit?: number
}

async function fetchVideos(opts: UseVideosOptions): Promise<VideoEntry[]> {
  const params = new URLSearchParams()
  if (opts.videoId) params.set('video_id', opts.videoId)
  if (opts.status)  params.set('status',   opts.status)
  if (opts.limit)   params.set('limit',    String(opts.limit))

  const res = await fetch(`/api/videos?${params}`)
  if (!res.ok) throw new Error(`Videos fetch failed: ${res.status}`)
  return res.json()
}

export function useVideos(opts: UseVideosOptions = {}) {
  return useQuery({
    queryKey: ['videos', opts.videoId, opts.status, opts.limit],
    queryFn:  () => fetchVideos(opts),
    staleTime: 10_000,
  })
}
