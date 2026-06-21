/**
 * Overview Page — live pipeline throughput, success rate, and recent events.
 *
 * Accessibility: all metrics have accessible labels; activity table uses
 * semantic <table> with scope="col" headers; status is announced via role="status".
 */
import { useMemo } from 'react'
import { Upload, CheckCircle2, XCircle, Activity } from 'lucide-react'
import { StatCard } from '@/components/StatCard'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { useStats } from '@/hooks/useStats'
import { useActivityLog } from '@/hooks/useActivityLog'
import { formatRelative } from '@/lib/utils'

const EVENT_BADGE: Record<string, 'success' | 'error' | 'info' | 'warning' | 'muted'> = {
  VIDEO_UPLOADED:        'success',
  SCRAPE_COMPLETED:      'info',
  VIDEO_DISCOVERED:      'info',
  VIDEO_PROCESSING:      'info',
  CATALOG_CARD_WRITTEN:  'success',
  VIDEO_BLOCKED:         'warning',
  VIDEO_SKIPPED:         'muted',
  SCRAPE_FAILED:         'error',
  UPLOAD_RETRY:          'warning',
}

export function Overview() {
  const { stats, loading: statsLoading } = useStats()
  const { events, loading: eventsLoading } = useActivityLog(30)

  const recentFeed = useMemo(
    () => events.slice(0, 25),
    [events],
  )

  return (
    <div className="space-y-8">
      <div>
        <h2 className="text-2xl font-bold tracking-tight">Overview</h2>
        <p className="text-sm text-muted-foreground mt-1">
          Live 24-hour pipeline statistics — updates in real time
        </p>
      </div>

      {/* Stat cards */}
      <section aria-labelledby="stats-heading">
        <h3 id="stats-heading" className="sr-only">Pipeline statistics</h3>
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <StatCard
            title="Uploads / hour"
            value={statsLoading ? '…' : stats.uploads_per_hour.toFixed(1)}
            subtitle="24-hour rolling average"
            loading={statsLoading}
            valueClass="text-blue-600"
            icon={<Upload className="h-4 w-4" />}
          />
          <StatCard
            title="Success rate"
            value={statsLoading ? '…' : `${stats.success_rate}%`}
            subtitle={`${stats.uploads_24h} successful uploads today`}
            loading={statsLoading}
            valueClass={stats.success_rate >= 90 ? 'text-green-600' : 'text-amber-600'}
            icon={<CheckCircle2 className="h-4 w-4" />}
          />
          <StatCard
            title="Blocked / Failed"
            value={statsLoading ? '…' : stats.blocked_24h + stats.failed_24h}
            subtitle={`${stats.blocked_24h} blocked · ${stats.failed_24h} scrape failures`}
            loading={statsLoading}
            valueClass={(stats.blocked_24h + stats.failed_24h) > 0 ? 'text-red-600' : 'text-foreground'}
            icon={<XCircle className="h-4 w-4" />}
          />
          <StatCard
            title="Total events today"
            value={statsLoading ? '…' : stats.total_events.toLocaleString()}
            subtitle="Activity log entries in 24 h"
            loading={statsLoading}
            icon={<Activity className="h-4 w-4" />}
          />
        </div>
      </section>

      {/* Recent activity feed */}
      <section aria-labelledby="feed-heading">
        <Card>
          <CardHeader>
            <CardTitle id="feed-heading" className="text-base">
              Recent activity
              {!eventsLoading && (
                <span role="status" aria-live="polite" className="sr-only">
                  {recentFeed.length} events loaded
                </span>
              )}
            </CardTitle>
          </CardHeader>
          <CardContent className="p-0">
            {eventsLoading ? (
              <div className="space-y-2 p-4">
                {Array.from({ length: 6 }).map((_, i) => (
                  <Skeleton key={i} className="h-10 w-full" />
                ))}
              </div>
            ) : (
              <Table aria-label="Recent pipeline events">
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">Event</TableHead>
                    <TableHead scope="col">Video / Channel</TableHead>
                    <TableHead scope="col" className="text-right">When</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {recentFeed.length === 0 ? (
                    <TableRow>
                      <TableCell colSpan={3} className="text-center text-muted-foreground py-8">
                        No activity yet
                      </TableCell>
                    </TableRow>
                  ) : (
                    recentFeed.map(e => (
                      <TableRow key={e.id}>
                        <TableCell>
                          <Badge variant={EVENT_BADGE[e.event_type] ?? 'muted'}>
                            {e.event_type.replace(/_/g, ' ')}
                          </Badge>
                        </TableCell>
                        <TableCell className="font-mono text-xs text-muted-foreground">
                          {e.video_id ?? e.channel ?? '—'}
                        </TableCell>
                        <TableCell className="text-right text-xs text-muted-foreground">
                          {formatRelative(e.timestamp)}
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
