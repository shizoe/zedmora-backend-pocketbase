import { useMemo } from 'react'
import { useActivityLog } from './useActivityLog'
import type { PipelineStats } from '@/types'

/** Derives 24-hour pipeline stats from the live activity_log onSnapshot feed. */
export function useStats(): { stats: PipelineStats; loading: boolean } {
  const { events, loading } = useActivityLog(2000)

  const stats = useMemo<PipelineStats>(() => {
    const cutoff = new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString()
    const recent = events.filter(e => (e.timestamp ?? '') >= cutoff)

    const uploads = recent.filter(e => e.event_type === 'VIDEO_UPLOADED').length
    const blocked  = recent.filter(e => e.event_type === 'VIDEO_BLOCKED').length
    const failed   = recent.filter(e => e.event_type === 'SCRAPE_FAILED').length
    const total = uploads + blocked + failed

    return {
      uploads_24h:      uploads,
      blocked_24h:      blocked,
      failed_24h:       failed,
      success_rate:     total > 0 ? Math.round((uploads / total) * 1000) / 10 : 0,
      uploads_per_hour: Math.round((uploads / 24) * 100) / 100,
      total_events:     recent.length,
    }
  }, [events])

  return { stats, loading }
}
