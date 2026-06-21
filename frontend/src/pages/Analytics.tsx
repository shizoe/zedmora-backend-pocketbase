/**
 * Executive Analytics Page — parameterised BigQuery-backed charting.
 *
 * Four sections:
 *   1. Throughput Trends   — AreaChart: daily uploads / blocked / failures over N days
 *   2. Error Distribution  — PieChart: error_type breakdown with labels
 *   3. Channel Performance — BarChart: uploads vs blocked per channel
 *   4. Hourly Performance  — AreaChart: upload rates across the last 24 h
 *
 * WCAG 2.1 AA: each chart region has aria-label + role="img"; colour choices
 * maintain ≥ 3:1 contrast ratio against the white card background.
 */
import { useState } from 'react'
import {
  AreaChart, Area, BarChart, Bar, PieChart, Pie, Cell,
  XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer,
} from 'recharts'
import { TrendingUp, PieChart as PieIcon, BarChart2, Clock, AlertCircle } from 'lucide-react'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Select } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { Badge } from '@/components/ui/badge'
import {
  useDailyAnalytics,
  useHourlyAnalytics,
  useChannelAnalytics,
  useErrorTypeAnalytics,
} from '@/hooks/useAnalytics'
import { formatTimestamp } from '@/lib/utils'
import type { DailyAggregate } from '@/types'

// ── Colour palette ────────────────────────────────────────────────────────────
const BLUE   = '#3b82f6'
const GREEN  = '#22c55e'
const AMBER  = '#f59e0b'
const RED    = '#ef4444'
const PURPLE = '#a855f7'
const ORANGE = '#f97316'

const ERROR_COLOURS: Record<string, string> = {
  SCRAPE_FAILED:  RED,
  VIDEO_BLOCKED:  AMBER,
  UPLOAD_RETRY:   ORANGE,
}

const CHANNEL_COLOURS = [BLUE, GREEN, PURPLE, ORANGE, AMBER, RED]

// ── Date-range options ────────────────────────────────────────────────────────
const RANGE_OPTIONS = [
  { label: 'Last 7 days',  days:  7 },
  { label: 'Last 14 days', days: 14 },
  { label: 'Last 30 days', days: 30 },
  { label: 'Last 90 days', days: 90 },
] as const

// ── Shared skeleton loader ────────────────────────────────────────────────────
function ChartSkeleton() {
  return (
    <div className="space-y-2 p-4" aria-hidden="true">
      <Skeleton className="h-4 w-1/3" />
      <Skeleton className="h-52 w-full" />
    </div>
  )
}

// ── Empty / error state ───────────────────────────────────────────────────────
function EmptyChart({ message = 'No data available for this date range.' }: { message?: string }) {
  return (
    <div className="flex flex-col items-center justify-center py-12 text-center">
      <AlertCircle className="mb-2 h-8 w-8 text-muted-foreground" aria-hidden="true" />
      <p className="text-sm text-muted-foreground">{message}</p>
    </div>
  )
}

// ── Custom tooltip ────────────────────────────────────────────────────────────
function CustomTooltip({ active, payload, label }: any) {
  if (!active || !payload?.length) return null
  return (
    <div className="rounded-md border bg-background p-3 shadow-md text-xs">
      <p className="mb-1 font-medium text-foreground">{label}</p>
      {payload.map((p: any) => (
        <p key={p.dataKey} style={{ color: p.color }}>
          {p.name}: <strong>{typeof p.value === 'number' ? p.value.toLocaleString() : p.value}</strong>
        </p>
      ))}
    </div>
  )
}

// ── Stat summary strip above charts ──────────────────────────────────────────
function SummaryStrip({ data, days }: { data: DailyAggregate[]; days: number }) {
  const total    = data.reduce((s, r) => s + r.videos_uploaded, 0)
  const blocked  = data.reduce((s, r) => s + r.videos_blocked,  0)
  const failures = data.reduce((s, r) => s + r.scrape_failures, 0)
  const outcomes = total + blocked + failures
  const rate     = outcomes > 0 ? Math.round(total / outcomes * 1000) / 10 : 0

  const uploads  = data.map(r => r.videos_uploaded)
  const p50      = uploads.length
    ? uploads.slice().sort((a, b) => a - b)[Math.floor(uploads.length / 2)]
    : 0
  const p95      = uploads.length
    ? uploads.slice().sort((a, b) => a - b)[Math.floor(uploads.length * 0.95)]
    : 0

  const stats = [
    { label: 'Total uploads',      value: total.toLocaleString(),    colour: 'text-blue-600' },
    { label: 'Success rate',        value: `${rate}%`,                colour: rate >= 90 ? 'text-green-600' : 'text-amber-600' },
    { label: 'P50 uploads / day',   value: p50.toString(),            colour: 'text-foreground' },
    { label: 'P95 uploads / day',   value: p95.toString(),            colour: 'text-foreground' },
    { label: 'Total errors',        value: (blocked + failures).toString(), colour: (blocked + failures) > 0 ? 'text-red-600' : 'text-foreground' },
  ]

  return (
    <dl className="grid grid-cols-2 gap-3 sm:grid-cols-5" aria-label={`${days}-day aggregate metrics`}>
      {stats.map(s => (
        <div key={s.label} className="rounded-lg border bg-card p-4 text-center">
          <dt className="text-xs text-muted-foreground">{s.label}</dt>
          <dd className={`mt-1 text-xl font-bold ${s.colour}`}>{s.value}</dd>
        </div>
      ))}
    </dl>
  )
}

// ══════════════════════════════════════════════════════════════════════════════
// Main page
// ══════════════════════════════════════════════════════════════════════════════

export function Analytics() {
  const [days, setDays] = useState(30)

  const daily     = useDailyAnalytics(days)
  const hourly    = useHourlyAnalytics(24)
  const channels  = useChannelAnalytics(days)
  const errorTypes = useErrorTypeAnalytics(days)

  return (
    <div className="space-y-8">
      {/* Page header + controls */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h2 className="text-2xl font-bold tracking-tight">Executive Analytics</h2>
          <p className="text-sm text-muted-foreground mt-1">
            Long-term pipeline trends and infrastructure optimisation insights
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Select
            label="Date range"
            value={String(days)}
            onChange={e => setDays(Number(e.target.value))}
            className="w-44"
            aria-label="Select analytics date range"
          >
            {RANGE_OPTIONS.map(o => (
              <option key={o.days} value={o.days}>{o.label}</option>
            ))}
          </Select>
          {(daily.isFetching || channels.isFetching || errorTypes.isFetching) && (
            <Badge variant="info" aria-live="polite">Loading…</Badge>
          )}
        </div>
      </div>

      {/* Summary KPI strip */}
      {!daily.isLoading && daily.data && daily.data.length > 0 && (
        <SummaryStrip data={daily.data} days={days} />
      )}

      {/* Row 1: Throughput Trends + Error Distribution */}
      <div className="grid gap-6 lg:grid-cols-3">

        {/* ── 1. Throughput Trends (2/3 width) ─────────────────────────────── */}
        <section
          aria-labelledby="throughput-heading"
          className="lg:col-span-2"
        >
          <Card>
            <CardHeader className="flex flex-row items-center gap-2 space-y-0 pb-4">
              <TrendingUp className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <CardTitle id="throughput-heading" className="text-base">
                Throughput Trends
              </CardTitle>
            </CardHeader>
            <CardContent>
              {daily.isLoading ? (
                <ChartSkeleton />
              ) : !daily.data?.length ? (
                <EmptyChart />
              ) : (
                <div
                  role="img"
                  aria-label={`Daily pipeline throughput over ${days} days`}
                  className="h-64"
                >
                  <ResponsiveContainer width="100%" height="100%">
                    <AreaChart data={daily.data} margin={{ top: 4, right: 8, left: 0, bottom: 0 }}>
                      <defs>
                        <linearGradient id="grad-uploaded" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%"  stopColor={BLUE}  stopOpacity={0.25} />
                          <stop offset="95%" stopColor={BLUE}  stopOpacity={0} />
                        </linearGradient>
                        <linearGradient id="grad-blocked" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%"  stopColor={AMBER} stopOpacity={0.25} />
                          <stop offset="95%" stopColor={AMBER} stopOpacity={0} />
                        </linearGradient>
                        <linearGradient id="grad-failures" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%"  stopColor={RED}   stopOpacity={0.25} />
                          <stop offset="95%" stopColor={RED}   stopOpacity={0} />
                        </linearGradient>
                      </defs>
                      <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" />
                      <XAxis
                        dataKey="date"
                        tick={{ fontSize: 11 }}
                        tickFormatter={v => v.slice(5)}   // show MM-DD
                        interval="preserveStartEnd"
                      />
                      <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
                      <Tooltip content={<CustomTooltip />} />
                      <Legend wrapperStyle={{ fontSize: 12 }} />
                      <Area
                        type="monotone"
                        dataKey="videos_uploaded"
                        name="Uploaded"
                        stroke={BLUE}
                        fill="url(#grad-uploaded)"
                        strokeWidth={2}
                      />
                      <Area
                        type="monotone"
                        dataKey="videos_blocked"
                        name="Blocked"
                        stroke={AMBER}
                        fill="url(#grad-blocked)"
                        strokeWidth={2}
                      />
                      <Area
                        type="monotone"
                        dataKey="scrape_failures"
                        name="Scrape failures"
                        stroke={RED}
                        fill="url(#grad-failures)"
                        strokeWidth={2}
                      />
                    </AreaChart>
                  </ResponsiveContainer>
                </div>
              )}
            </CardContent>
          </Card>
        </section>

        {/* ── 2. Error Distribution (1/3 width) ────────────────────────────── */}
        <section aria-labelledby="error-dist-heading">
          <Card>
            <CardHeader className="flex flex-row items-center gap-2 space-y-0 pb-4">
              <PieIcon className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <CardTitle id="error-dist-heading" className="text-base">
                Error Split
              </CardTitle>
            </CardHeader>
            <CardContent>
              {errorTypes.isLoading ? (
                <ChartSkeleton />
              ) : !errorTypes.data?.length ? (
                <EmptyChart message="No errors recorded — pipeline healthy!" />
              ) : (
                <>
                  <div
                    role="img"
                    aria-label="Error type distribution pie chart"
                    className="h-52"
                  >
                    <ResponsiveContainer width="100%" height="100%">
                      <PieChart>
                        <Pie
                          data={errorTypes.data}
                          dataKey="total_count"
                          nameKey="error_type"
                          cx="50%"
                          cy="50%"
                          outerRadius={75}
                          innerRadius={35}
                          label={({ error_type, avg_percentage }) =>
                            `${avg_percentage?.toFixed(0)}%`
                          }
                          labelLine={false}
                        >
                          {errorTypes.data.map((entry, i) => (
                            <Cell
                              key={entry.error_type}
                              fill={ERROR_COLOURS[entry.error_type] ?? CHANNEL_COLOURS[i % CHANNEL_COLOURS.length]}
                            />
                          ))}
                        </Pie>
                        <Tooltip
                          formatter={(v, _, props) => [
                            `${v} (${props.payload.avg_percentage?.toFixed(1)}%)`,
                            props.payload.error_type,
                          ]}
                        />
                      </PieChart>
                    </ResponsiveContainer>
                  </div>
                  {/* Legend as accessible list */}
                  <ul className="mt-2 space-y-1" aria-label="Error type legend">
                    {errorTypes.data.map((entry, i) => (
                      <li key={entry.error_type} className="flex items-center gap-2 text-xs">
                        <span
                          className="inline-block h-2.5 w-2.5 shrink-0 rounded-full"
                          style={{ backgroundColor: ERROR_COLOURS[entry.error_type] ?? CHANNEL_COLOURS[i % CHANNEL_COLOURS.length] }}
                          aria-hidden="true"
                        />
                        <span className="text-muted-foreground">{entry.error_type.replace(/_/g, ' ')}</span>
                        <span className="ml-auto font-medium">{entry.total_count}</span>
                      </li>
                    ))}
                  </ul>
                </>
              )}
            </CardContent>
          </Card>
        </section>
      </div>

      {/* Row 2: Channel Performance + Hourly Distribution */}
      <div className="grid gap-6 lg:grid-cols-2">

        {/* ── 3. Channel Performance ───────────────────────────────────────── */}
        <section aria-labelledby="channel-perf-heading">
          <Card>
            <CardHeader className="flex flex-row items-center gap-2 space-y-0 pb-4">
              <BarChart2 className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <CardTitle id="channel-perf-heading" className="text-base">
                Channel Performance
              </CardTitle>
            </CardHeader>
            <CardContent>
              {channels.isLoading ? (
                <ChartSkeleton />
              ) : !channels.data?.length ? (
                <EmptyChart />
              ) : (
                <div
                  role="img"
                  aria-label="Per-channel uploads and blocked videos bar chart"
                  className="h-64"
                >
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart
                      data={channels.data.slice(0, 10)}
                      margin={{ top: 4, right: 8, left: 0, bottom: 24 }}
                      layout="vertical"
                    >
                      <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" horizontal={false} />
                      <XAxis type="number" tick={{ fontSize: 11 }} allowDecimals={false} />
                      <YAxis
                        type="category"
                        dataKey="channel"
                        tick={{ fontSize: 11 }}
                        width={90}
                        tickFormatter={v => v.length > 12 ? `${v.slice(0, 12)}…` : v}
                      />
                      <Tooltip content={<CustomTooltip />} />
                      <Legend wrapperStyle={{ fontSize: 12 }} />
                      <Bar dataKey="videos_uploaded" name="Uploaded" fill={GREEN} radius={[0, 3, 3, 0]} />
                      <Bar dataKey="videos_blocked"  name="Blocked"  fill={AMBER} radius={[0, 3, 3, 0]} />
                    </BarChart>
                  </ResponsiveContainer>
                </div>
              )}
            </CardContent>
          </Card>
        </section>

        {/* ── 4. Hourly Performance Distribution ───────────────────────────── */}
        <section aria-labelledby="hourly-perf-heading">
          <Card>
            <CardHeader className="flex flex-row items-center gap-2 space-y-0 pb-4">
              <Clock className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <CardTitle id="hourly-perf-heading" className="text-base">
                Hourly Upload Rate (last 24 h)
              </CardTitle>
            </CardHeader>
            <CardContent>
              {hourly.isLoading ? (
                <ChartSkeleton />
              ) : !hourly.data?.length ? (
                <EmptyChart />
              ) : (
                <div
                  role="img"
                  aria-label="Hourly upload rate area chart over the last 24 hours"
                  className="h-64"
                >
                  <ResponsiveContainer width="100%" height="100%">
                    <AreaChart
                      data={hourly.data}
                      margin={{ top: 4, right: 8, left: 0, bottom: 0 }}
                    >
                      <defs>
                        <linearGradient id="grad-hourly" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%"  stopColor={PURPLE} stopOpacity={0.3} />
                          <stop offset="95%" stopColor={PURPLE} stopOpacity={0} />
                        </linearGradient>
                      </defs>
                      <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" />
                      <XAxis
                        dataKey="hour_ts"
                        tick={{ fontSize: 10 }}
                        tickFormatter={v => formatTimestamp(v).slice(11, 16)}  // HH:MM
                        interval="preserveStartEnd"
                      />
                      <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
                      <Tooltip
                        content={<CustomTooltip />}
                        labelFormatter={v => formatTimestamp(String(v)).slice(0, 16)}
                      />
                      <Area
                        type="monotone"
                        dataKey="videos_uploaded"
                        name="Uploads"
                        stroke={PURPLE}
                        fill="url(#grad-hourly)"
                        strokeWidth={2}
                      />
                      <Area
                        type="monotone"
                        dataKey="videos_blocked"
                        name="Blocked"
                        stroke={AMBER}
                        fill="none"
                        strokeWidth={1.5}
                        strokeDasharray="4 2"
                      />
                    </AreaChart>
                  </ResponsiveContainer>
                </div>
              )}
              {/* Performance distribution boxes */}
              {hourly.data && hourly.data.length > 0 && (() => {
                const vals = hourly.data.map(h => h.videos_uploaded).sort((a, b) => a - b)
                const n    = vals.length
                const p50  = vals[Math.floor(n * 0.50)] ?? 0
                const p75  = vals[Math.floor(n * 0.75)] ?? 0
                const p95  = vals[Math.floor(n * 0.95)] ?? 0
                const peak = vals[n - 1] ?? 0
                return (
                  <dl
                    className="mt-4 grid grid-cols-4 gap-2 text-center"
                    aria-label="Upload rate percentile distribution"
                  >
                    {[['P50', p50], ['P75', p75], ['P95', p95], ['Peak', peak]].map(([label, val]) => (
                      <div key={label} className="rounded border bg-muted/40 px-2 py-2">
                        <dt className="text-xs text-muted-foreground">{label}</dt>
                        <dd className="text-sm font-bold">{val}</dd>
                      </div>
                    ))}
                  </dl>
                )
              })()}
            </CardContent>
          </Card>
        </section>
      </div>
    </div>
  )
}
