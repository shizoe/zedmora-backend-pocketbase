/**
 * Error Log Page — dead-letter queue of failed videos with retry capability.
 */
import { useState } from 'react'
import { AlertTriangle, RotateCcw } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { useFailedVideos } from '@/hooks/useFailedVideos'
import { useRetry } from '@/hooks/useRetry'
import { formatRelative, truncate } from '@/lib/utils'

export function ErrorLog() {
  const { videos, loading } = useFailedVideos(200)
  const retry               = useRetry()
  const [selected, setSelected] = useState<Set<string>>(new Set())

  function toggleSelect(id: string) {
    setSelected(prev => {
      const next = new Set(prev)
      next.has(id) ? next.delete(id) : next.add(id)
      return next
    })
  }

  function toggleAll() {
    setSelected(prev =>
      prev.size === videos.length
        ? new Set()
        : new Set(videos.map(v => v.video_id)),
    )
  }

  function handleRetry() {
    if (selected.size === 0) return
    retry.mutate([...selected], {
      onSuccess: () => setSelected(new Set()),
    })
  }

  const allChecked = !loading && videos.length > 0 && selected.size === videos.length

  return (
    <div className="space-y-8">
      <div>
        <h2 className="text-2xl font-bold tracking-tight">Error Log</h2>
        <p className="text-sm text-muted-foreground mt-1">
          Dead-letter queue — videos that failed all retry attempts
        </p>
      </div>

      {/* Action bar */}
      <div className="flex items-center justify-between">
        <p aria-live="polite" className="text-sm text-muted-foreground">
          {loading ? 'Loading…' : `${videos.length} failed video${videos.length !== 1 ? 's' : ''}`}
          {selected.size > 0 && ` · ${selected.size} selected`}
        </p>
        <Button
          variant="outline"
          size="sm"
          disabled={selected.size === 0 || retry.isPending}
          onClick={handleRetry}
          aria-label={`Retry ${selected.size} selected video${selected.size !== 1 ? 's' : ''}`}
        >
          <RotateCcw className="mr-2 h-4 w-4" aria-hidden="true" />
          {retry.isPending ? 'Retrying…' : 'Retry selected'}
        </Button>
      </div>

      {retry.isError && (
        <p role="alert" className="text-sm text-destructive">
          Retry request failed — please try again.
        </p>
      )}

      {retry.isSuccess && (
        <p role="status" className="text-sm text-green-700">
          Retry queued successfully.
        </p>
      )}

      {/* Failed videos table */}
      <section aria-labelledby="error-table-heading">
        <Card>
          <CardHeader>
            <CardTitle id="error-table-heading" className="flex items-center gap-2 text-base">
              <AlertTriangle className="h-4 w-4 text-destructive" aria-hidden="true" />
              Failed videos
            </CardTitle>
          </CardHeader>
          <CardContent className="p-0">
            {loading ? (
              <div className="space-y-2 p-4">
                {Array.from({ length: 5 }).map((_, i) => (
                  <Skeleton key={i} className="h-12 w-full" />
                ))}
              </div>
            ) : (
              <Table aria-label="Dead-letter video queue">
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col" className="w-10">
                      <input
                        type="checkbox"
                        aria-label="Select all failed videos"
                        checked={allChecked}
                        onChange={toggleAll}
                        className="h-4 w-4 rounded border-gray-300 focus:ring-2 focus:ring-ring"
                      />
                    </TableHead>
                    <TableHead scope="col">Video ID</TableHead>
                    <TableHead scope="col">Reason</TableHead>
                    <TableHead scope="col">Attempts</TableHead>
                    <TableHead scope="col">Channel</TableHead>
                    <TableHead scope="col">Failed</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {videos.length === 0 ? (
                    <TableRow>
                      <TableCell
                        colSpan={6}
                        className="text-center text-muted-foreground py-10"
                      >
                        No failed videos — pipeline is healthy!
                      </TableCell>
                    </TableRow>
                  ) : (
                    videos.map(v => (
                      <TableRow
                        key={v.video_id}
                        data-state={selected.has(v.video_id) ? 'selected' : undefined}
                      >
                        <TableCell>
                          <input
                            type="checkbox"
                            aria-label={`Select video ${v.video_id}`}
                            checked={selected.has(v.video_id)}
                            onChange={() => toggleSelect(v.video_id)}
                            className="h-4 w-4 rounded border-gray-300 focus:ring-2 focus:ring-ring"
                          />
                        </TableCell>
                        <TableCell className="font-mono text-xs">{v.video_id}</TableCell>
                        <TableCell className="max-w-xs text-sm text-muted-foreground">
                          <span title={v.reason}>{truncate(v.reason ?? '—', 80)}</span>
                        </TableCell>
                        <TableCell>
                          <Badge variant={v.attempts >= 3 ? 'error' : 'warning'}>
                            {v.attempts}×
                          </Badge>
                        </TableCell>
                        <TableCell className="text-sm">{v.channel ?? '—'}</TableCell>
                        <TableCell className="text-xs text-muted-foreground">
                          {formatRelative(v.failed_at)}
                        </TableCell>
                      </TableRow>
                    ))
                  )}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>
      </section>
    </div>
  )
}
