/**
 * Video Inspector Page — search and inspect individual video lifecycle status.
 */
import { useState } from 'react'
import { Search, Film } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Select } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { useVideos } from '@/hooks/useVideos'
import { STATUS_LABELS, STATUS_VARIANTS, type VideoEntry, type VideoStatus } from '@/types'
import { formatRelative, truncate } from '@/lib/utils'

const STATUS_FILTERS: VideoStatus[] = ['COMPLETED', 'IN_PROGRESS', 'FAILED', 'BLOCKED', 'UNKNOWN']

export function VideoInspector() {
  const [search, setSearch]       = useState('')
  const [status, setStatus]       = useState('')
  const [submitted, setSubmitted] = useState<{ search: string; status: string } | null>(null)

  function handleSearch(e: React.FormEvent) {
    e.preventDefault()
    setSubmitted({ search: search.trim(), status })
  }

  const { data: videos = [], isFetching, isError } = useVideos({
    videoId: submitted?.search || undefined,
    status:  submitted?.status || undefined,
    limit:   100,
  })

  return (
    <div className="space-y-8">
      <div>
        <h2 className="text-2xl font-bold tracking-tight">Video Inspector</h2>
        <p className="text-sm text-muted-foreground mt-1">
          Look up individual video processing status and lifecycle history
        </p>
      </div>

      {/* Search form */}
      <Card>
        <CardContent className="pt-6">
          <form
            onSubmit={handleSearch}
            className="flex flex-col sm:flex-row gap-3"
            role="search"
            aria-label="Video search"
          >
            <div className="relative flex-1">
              <Search
                className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
                aria-hidden="true"
              />
              <Input
                type="search"
                placeholder="Video ID or keyword…"
                value={search}
                onChange={e => setSearch(e.target.value)}
                className="pl-9"
                aria-label="Search by video ID"
              />
            </div>

            <Select
              label="Filter by status"
              value={status}
              onChange={e => setStatus(e.target.value)}
              className="w-full sm:w-44"
            >
              <option value="">All statuses</option>
              {STATUS_FILTERS.map(s => (
                <option key={s} value={s}>{STATUS_LABELS[s]}</option>
              ))}
            </Select>

            <Button type="submit" disabled={isFetching}>
              {isFetching ? 'Searching…' : 'Search'}
            </Button>
          </form>
        </CardContent>
      </Card>

      {/* Results */}
      {submitted && (
        <section aria-labelledby="results-heading">
          <Card>
            <CardHeader>
              <CardTitle id="results-heading" className="flex items-center gap-2 text-base">
                <Film className="h-4 w-4" aria-hidden="true" />
                Results
                {!isFetching && (
                  <span className="ml-auto text-sm font-normal text-muted-foreground">
                    {videos.length} video{videos.length !== 1 ? 's' : ''}
                  </span>
                )}
              </CardTitle>
            </CardHeader>
            <CardContent className="p-0">
              {isFetching ? (
                <div className="space-y-2 p-4">
                  {Array.from({ length: 5 }).map((_, i) => (
                    <Skeleton key={i} className="h-12 w-full" />
                  ))}
                </div>
              ) : isError ? (
                <p role="alert" className="p-6 text-sm text-destructive">
                  Failed to load videos. Check your connection and try again.
                </p>
              ) : (
                <VideoTable videos={videos} />
              )}
            </CardContent>
          </Card>
        </section>
      )}
    </div>
  )
}

function VideoTable({ videos }: { videos: VideoEntry[] }) {
  if (videos.length === 0) {
    return (
      <p className="p-8 text-center text-sm text-muted-foreground">
        No videos found. Try a different search.
      </p>
    )
  }

  return (
    <Table aria-label="Video processing results">
      <TableHeader>
        <TableRow>
          <TableHead scope="col">Video ID</TableHead>
          <TableHead scope="col">Title</TableHead>
          <TableHead scope="col">Status</TableHead>
          <TableHead scope="col">Channel</TableHead>
          <TableHead scope="col">Updated</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {videos.map((v: VideoEntry) => (
          <TableRow key={v.video_id}>
            <TableCell className="font-mono text-xs">{v.video_id}</TableCell>
            <TableCell className="max-w-xs">
              <span title={v.title}>{truncate(v.title ?? '—', 60)}</span>
            </TableCell>
            <TableCell>
              <Badge variant={STATUS_VARIANTS[v.status] ?? 'muted'}>
                {STATUS_LABELS[v.status] ?? v.status}
              </Badge>
            </TableCell>
            <TableCell className="text-sm text-muted-foreground">{v.channel ?? '—'}</TableCell>
            <TableCell className="text-xs text-muted-foreground">
              {formatRelative(v.updated_at)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}
