/** Activity event written to Firestore `activity_log` collection */
export interface ActivityEvent {
  id: string
  event_type: string
  timestamp: string
  video_id?: string
  channel?: string
  operation_id?: string
  extra?: Record<string, string>
}

/** Ingestion ledger entry from `ingestion_ledger` collection */
export interface VideoEntry {
  video_id: string
  status: 'COMPLETED' | 'IN_PROGRESS' | 'FAILED' | 'BLOCKED' | 'UNKNOWN'
  updated_at: string
  error?: string
  title?: string
  channel?: string
}

/** Dead-letter entry from `failed_videos` collection */
export interface FailedVideo {
  video_id: string
  failed_at: string
  reason?: string
  attempts: number
  channel?: string
}

/** Per-channel metrics */
export interface ChannelMetric {
  channel: string
  scrapes: number
  uploads: number
  blocked: number
  last_event: string
}

/** 24-hour pipeline summary from GET /api/stats */
export interface PipelineStats {
  uploads_24h: number
  blocked_24h: number
  failed_24h: number
  success_rate: number
  uploads_per_hour: number
  total_events: number
  error?: string
}

export type VideoStatus = VideoEntry['status']

export const STATUS_LABELS: Record<VideoStatus, string> = {
  COMPLETED:   'Completed',
  IN_PROGRESS: 'In Progress',
  FAILED:      'Failed',
  BLOCKED:     'Blocked',
  UNKNOWN:     'Unknown',
}

export const STATUS_VARIANTS: Record<VideoStatus, 'success' | 'info' | 'error' | 'warning' | 'muted'> = {
  COMPLETED:   'success',
  IN_PROGRESS: 'info',
  FAILED:      'error',
  BLOCKED:     'warning',
  UNKNOWN:     'muted',
}

// ── Analytics types (BigQuery aggregate tables) ───────────────────────────────

/** Row from analytics_daily BigQuery table */
export interface DailyAggregate {
  date:            string
  total_events:    number
  videos_uploaded: number
  videos_blocked:  number
  scrape_failures: number
  upload_retries:  number
  success_rate:    number
}

/** Row from analytics_hourly BigQuery table */
export interface HourlyAggregate {
  hour_ts:         string
  total_events:    number
  videos_uploaded: number
  videos_blocked:  number
  scrape_failures: number
  upload_retries:  number
  success_rate:    number
}

/** Row from analytics_by_channel BigQuery view (aggregated) */
export interface ChannelAggregate {
  channel:           string
  videos_uploaded:   number
  videos_blocked:    number
  scrapes_completed: number
  videos_discovered: number
  avg_success_rate:  number
}

/** Row from analytics_by_error_type BigQuery view (aggregated) */
export interface ErrorTypeAggregate {
  error_type:      string
  total_count:     number
  avg_percentage:  number
}
