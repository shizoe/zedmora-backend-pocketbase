/**
 * TanStack Query hooks for the four BigQuery analytics API endpoints.
 *
 * All hooks accept a `days` (or `hours`) parameter that drives the date range
 * query. staleTime is 5 minutes — analytics aggregates change infrequently.
 */
import { useQuery } from '@tanstack/react-query'
import type { DailyAggregate, HourlyAggregate, ChannelAggregate, ErrorTypeAggregate } from '@/types'

const STALE = 5 * 60 * 1000  // 5 min

// ── Fetchers ──────────────────────────────────────────────────────────────────

async function fetchDaily(days: number): Promise<DailyAggregate[]> {
  const res = await fetch(`/api/analytics/daily?days=${days}`)
  if (!res.ok) throw new Error(`analytics/daily: ${res.status}`)
  return res.json()
}

async function fetchHourly(hours: number): Promise<HourlyAggregate[]> {
  const res = await fetch(`/api/analytics/hourly?hours=${hours}`)
  if (!res.ok) throw new Error(`analytics/hourly: ${res.status}`)
  return res.json()
}

async function fetchByChannel(days: number): Promise<ChannelAggregate[]> {
  const res = await fetch(`/api/analytics/by-channel?days=${days}`)
  if (!res.ok) throw new Error(`analytics/by-channel: ${res.status}`)
  return res.json()
}

async function fetchByErrorType(days: number): Promise<ErrorTypeAggregate[]> {
  const res = await fetch(`/api/analytics/by-error-type?days=${days}`)
  if (!res.ok) throw new Error(`analytics/by-error-type: ${res.status}`)
  return res.json()
}

// ── Hooks ─────────────────────────────────────────────────────────────────────

export function useDailyAnalytics(days = 30) {
  return useQuery({
    queryKey: ['analytics', 'daily', days],
    queryFn:  () => fetchDaily(days),
    staleTime: STALE,
    retry: 1,
  })
}

export function useHourlyAnalytics(hours = 24) {
  return useQuery({
    queryKey: ['analytics', 'hourly', hours],
    queryFn:  () => fetchHourly(hours),
    staleTime: STALE,
    retry: 1,
  })
}

export function useChannelAnalytics(days = 30) {
  return useQuery({
    queryKey: ['analytics', 'by-channel', days],
    queryFn:  () => fetchByChannel(days),
    staleTime: STALE,
    retry: 1,
  })
}

export function useErrorTypeAnalytics(days = 30) {
  return useQuery({
    queryKey: ['analytics', 'by-error-type', days],
    queryFn:  () => fetchByErrorType(days),
    staleTime: STALE,
    retry: 1,
  })
}
