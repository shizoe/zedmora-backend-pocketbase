import { useQuery } from '@tanstack/react-query'
import type { PipelineStats } from '@/types'

async function fetchStats(): Promise<PipelineStats> {
  const res = await fetch('/api/stats')
  if (!res.ok) throw new Error(`Stats fetch failed: ${res.status}`)
  return res.json()
}

/** 24-hour pipeline stats — fetched from the server-side API (no Firestore client reads). */
export function useStats(): { stats: PipelineStats; loading: boolean } {
  const { data, isPending } = useQuery({
    queryKey:  ['stats'],
    queryFn:   fetchStats,
    staleTime: 60_000,      // treat as fresh for 60 s
    refetchInterval: 60_000, // poll every 60 s while tab is visible
  })

  const stats: PipelineStats = data ?? {
    uploads_24h:      0,
    blocked_24h:      0,
    failed_24h:       0,
    success_rate:     0,
    uploads_per_hour: 0,
    total_events:     0,
  }

  return { stats, loading: isPending }
}
