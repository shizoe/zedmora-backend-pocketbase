import { useMemo } from 'react'
import { useActivityLog } from './useActivityLog'
import type { ChannelMetric } from '@/types'

/** Aggregates per-channel metrics from the last 24 hours of activity_log events. */
export function useChannelMetrics(): { channels: ChannelMetric[]; loading: boolean } {
  const { events, loading } = useActivityLog(5000)

  const channels = useMemo<ChannelMetric[]>(() => {
    const cutoff = new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString()
    const map = new Map<string, ChannelMetric>()

    for (const e of events) {
      if ((e.timestamp ?? '') < cutoff) continue
      const ch = e.channel ?? 'unknown'
      if (!map.has(ch)) {
        map.set(ch, { channel: ch, scrapes: 0, uploads: 0, blocked: 0, last_event: '' })
      }
      const m = map.get(ch)!
      if (e.event_type === 'SCRAPE_COMPLETED') m.scrapes++
      if (e.event_type === 'VIDEO_UPLOADED')   m.uploads++
      if (e.event_type === 'VIDEO_BLOCKED')    m.blocked++
      if ((e.timestamp ?? '') > m.last_event)  m.last_event = e.timestamp ?? ''
    }

    return [...map.values()].sort((a, b) => b.last_event.localeCompare(a.last_event))
  }, [events])

  return { channels, loading }
}
