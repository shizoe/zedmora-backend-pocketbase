import { useQuery } from '@tanstack/react-query'
import type { ChannelMetric } from '@/types'

async function fetchChannels(): Promise<ChannelMetric[]> {
  const res = await fetch('/api/channels')
  if (!res.ok) throw new Error(`Channels fetch failed: ${res.status}`)
  return res.json()
}

/** Per-channel 24-hour metrics — fetched from the server-side API (no Firestore client reads). */
export function useChannelMetrics(): { channels: ChannelMetric[]; loading: boolean } {
  const { data, isPending } = useQuery({
    queryKey:        ['channels'],
    queryFn:         fetchChannels,
    staleTime:       60_000,
    refetchInterval: 60_000,
  })

  return { channels: data ?? [], loading: isPending }
}
