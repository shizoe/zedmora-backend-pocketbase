import { useMutation, useQueryClient } from '@tanstack/react-query'

async function retryVideos(videoIds: string[]): Promise<{ retried: number }> {
  const res = await fetch('/api/retry', {
    method:  'POST',
    headers: { 'Content-Type': 'application/json' },
    body:    JSON.stringify({ video_ids: videoIds }),
  })
  if (!res.ok) throw new Error(`Retry request failed: ${res.status}`)
  return res.json()
}

export function useRetry() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: retryVideos,
    onSuccess: () => {
      // Invalidate error list and video ledger so UI refreshes after retry
      queryClient.invalidateQueries({ queryKey: ['failed-videos'] })
      queryClient.invalidateQueries({ queryKey: ['videos'] })
    },
  })
}
