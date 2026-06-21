/**
 * Channel Monitor Page — per-source-channel scrape / upload / block metrics.
 */
import { Radio, TrendingUp, AlertTriangle } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { useChannelMetrics } from '@/hooks/useChannelMetrics'
import { formatRelative } from '@/lib/utils'

export function ChannelMonitor() {
  const { channels, loading } = useChannelMetrics()

  return (
    <div className="space-y-8">
      <div>
        <h2 className="text-2xl font-bold tracking-tight">Channel Monitor</h2>
        <p className="text-sm text-muted-foreground mt-1">
          Per-source-channel scrape and upload counts for the last 24 hours
        </p>
      </div>

      {/* Summary cards */}
      <section aria-labelledby="ch-summary-heading">
        <h3 id="ch-summary-heading" className="sr-only">Channel summary</h3>
        <div className="grid gap-4 sm:grid-cols-3">
          <Card>
            <CardHeader className="flex flex-row items-center gap-2 space-y-0 pb-2">
              <Radio className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <CardTitle className="text-sm font-medium text-muted-foreground">
                Active channels
              </CardTitle>
            </CardHeader>
            <CardContent>
              {loading ? <Skeleton className="h-8 w-16" /> : (
                <p className="text-2xl font-bold">{channels.length}</p>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex flex-row items-center gap-2 space-y-0 pb-2">
              <TrendingUp className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <CardTitle className="text-sm font-medium text-muted-foreground">
                Total uploads today
              </CardTitle>
            </CardHeader>
            <CardContent>
              {loading ? <Skeleton className="h-8 w-16" /> : (
                <p className="text-2xl font-bold text-green-600">
                  {channels.reduce((s, c) => s + c.uploads, 0)}
                </p>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex flex-row items-center gap-2 space-y-0 pb-2">
              <AlertTriangle className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <CardTitle className="text-sm font-medium text-muted-foreground">
                Total blocked today
              </CardTitle>
            </CardHeader>
            <CardContent>
              {loading ? <Skeleton className="h-8 w-16" /> : (
                <p className={`text-2xl font-bold ${channels.reduce((s, c) => s + c.blocked, 0) > 0 ? 'text-amber-600' : ''}`}>
                  {channels.reduce((s, c) => s + c.blocked, 0)}
                </p>
              )}
            </CardContent>
          </Card>
        </div>
      </section>

      {/* Per-channel table */}
      <section aria-labelledby="ch-table-heading">
        <Card>
          <CardHeader>
            <CardTitle id="ch-table-heading" className="text-base">
              Channel breakdown
            </CardTitle>
          </CardHeader>
          <CardContent className="p-0">
            {loading ? (
              <div className="space-y-2 p-4">
                {Array.from({ length: 4 }).map((_, i) => (
                  <Skeleton key={i} className="h-12 w-full" />
                ))}
              </div>
            ) : (
              <Table aria-label="Channel performance metrics">
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">Channel</TableHead>
                    <TableHead scope="col" className="text-right">Scrapes</TableHead>
                    <TableHead scope="col" className="text-right">Uploaded</TableHead>
                    <TableHead scope="col" className="text-right">Blocked</TableHead>
                    <TableHead scope="col">Last activity</TableHead>
                    <TableHead scope="col">Health</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {channels.length === 0 ? (
                    <TableRow>
                      <TableCell colSpan={6} className="text-center text-muted-foreground py-10">
                        No channel activity in the last 24 hours
                      </TableCell>
                    </TableRow>
                  ) : (
                    channels.map(ch => {
                      const total   = ch.uploads + ch.blocked
                      const healthy = ch.blocked === 0 || (total > 0 && ch.blocked / total < 0.1)
                      return (
                        <TableRow key={ch.channel}>
                          <TableCell className="font-medium">{ch.channel}</TableCell>
                          <TableCell className="text-right">{ch.scrapes}</TableCell>
                          <TableCell className="text-right text-green-700 font-medium">
                            {ch.uploads}
                          </TableCell>
                          <TableCell className="text-right">
                            {ch.blocked > 0 ? (
                              <span className="text-amber-600 font-medium">{ch.blocked}</span>
                            ) : (
                              <span className="text-muted-foreground">0</span>
                            )}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {formatRelative(ch.last_event)}
                          </TableCell>
                          <TableCell>
                            <Badge variant={healthy ? 'success' : 'warning'}>
                              {healthy ? 'Healthy' : 'Degraded'}
                            </Badge>
                          </TableCell>
                        </TableRow>
                      )
                    })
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
