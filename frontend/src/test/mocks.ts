/**
 * Shared mock factories for component render tests.
 * All hooks that touch Firebase or the network are mocked here so tests
 * run in jsdom without real Firestore or fetch calls.
 */
import { vi } from 'vitest'
import type { ActivityEvent, VideoEntry, FailedVideo, ChannelMetric, PipelineStats } from '@/types'

export const SAMPLE_STATS: PipelineStats = {
  uploads_24h:      42,
  blocked_24h:      3,
  failed_24h:       1,
  success_rate:     91.3,
  uploads_per_hour: 1.75,
  total_events:     210,
}

export const SAMPLE_EVENTS: ActivityEvent[] = [
  { id: 'e1', event_type: 'VIDEO_UPLOADED',   timestamp: new Date().toISOString(), video_id: 'vid-001' },
  { id: 'e2', event_type: 'SCRAPE_COMPLETED', timestamp: new Date().toISOString(), channel: 'sport-chan' },
  { id: 'e3', event_type: 'VIDEO_BLOCKED',    timestamp: new Date().toISOString(), video_id: 'vid-002' },
]

export const SAMPLE_CHANNELS: ChannelMetric[] = [
  { channel: 'sport-chan',  scrapes: 5, uploads: 30, blocked: 2, last_event: new Date().toISOString() },
  { channel: 'news-chan',   scrapes: 3, uploads: 12, blocked: 0, last_event: new Date().toISOString() },
]

export const SAMPLE_VIDEOS: VideoEntry[] = [
  { video_id: 'vid-001', title: 'Test video one', status: 'COMPLETED', channel: 'sport-chan', updated_at: new Date().toISOString() },
  { video_id: 'vid-002', title: 'Test video two', status: 'BLOCKED',   channel: 'news-chan',  updated_at: new Date().toISOString() },
]

export const SAMPLE_FAILED: FailedVideo[] = [
  { video_id: 'vid-bad', reason: 'Network timeout after 3 attempts', attempts: 3, channel: 'sport-chan', failed_at: new Date().toISOString() },
]

/** Mock the useStats hook */
export function mockUseStats(overrides: Partial<{ loading: boolean; stats: PipelineStats }> = {}) {
  return vi.fn().mockReturnValue({ stats: SAMPLE_STATS, loading: false, ...overrides })
}

/** Mock the useActivityLog hook */
export function mockUseActivityLog(overrides: Partial<{ loading: boolean; events: ActivityEvent[] }> = {}) {
  return vi.fn().mockReturnValue({ events: SAMPLE_EVENTS, loading: false, error: null, ...overrides })
}

/** Mock the useChannelMetrics hook */
export function mockUseChannelMetrics(overrides: Partial<{ loading: boolean; channels: ChannelMetric[] }> = {}) {
  return vi.fn().mockReturnValue({ channels: SAMPLE_CHANNELS, loading: false, ...overrides })
}

/** Mock the useVideos hook */
export function mockUseVideos(overrides = {}) {
  return vi.fn().mockReturnValue({
    data: SAMPLE_VIDEOS,
    isFetching: false,
    isError: false,
    ...overrides,
  })
}

/** Mock the useFailedVideos hook */
export function mockUseFailedVideos(overrides: Partial<{ loading: boolean; videos: FailedVideo[] }> = {}) {
  return vi.fn().mockReturnValue({ videos: SAMPLE_FAILED, loading: false, error: null, ...overrides })
}

/** Mock the useRetry hook */
export function mockUseRetry(overrides = {}) {
  return vi.fn().mockReturnValue({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    isSuccess: false,
    ...overrides,
  })
}
