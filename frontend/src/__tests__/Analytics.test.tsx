/**
 * Component render tests for the Analytics (Executive Analytics) page.
 *
 * Recharts SVG rendering is not available in jsdom, so Recharts is mocked
 * to lightweight placeholder divs.  Tests focus on:
 *   - Page heading and section structure
 *   - Loading skeleton display
 *   - Loaded data display (summary strip, legends, percentile boxes)
 *   - Empty / no-data states
 *   - Date-range selector interaction
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Analytics } from '@/pages/Analytics'

// ── Mock Recharts (SVG not available in jsdom) ────────────────────────────────
vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: any) => <div data-testid="responsive-container">{children}</div>,
  AreaChart:     ({ children }: any) => <div data-testid="area-chart">{children}</div>,
  BarChart:      ({ children }: any) => <div data-testid="bar-chart">{children}</div>,
  PieChart:      ({ children }: any) => <div data-testid="pie-chart">{children}</div>,
  Area:          () => null,
  Bar:           () => null,
  Pie:           ({ children }: any) => <g>{children}</g>,
  Cell:          () => null,
  XAxis:         () => null,
  YAxis:         () => null,
  CartesianGrid: () => null,
  Tooltip:       () => null,
  Legend:        () => null,
  linearGradient: () => null,
  stop: () => null,
}))

// ── Mock all four analytics hooks ─────────────────────────────────────────────
vi.mock('@/hooks/useAnalytics', () => ({
  useDailyAnalytics:     vi.fn(),
  useHourlyAnalytics:    vi.fn(),
  useChannelAnalytics:   vi.fn(),
  useErrorTypeAnalytics: vi.fn(),
}))

import {
  useDailyAnalytics,
  useHourlyAnalytics,
  useChannelAnalytics,
  useErrorTypeAnalytics,
} from '@/hooks/useAnalytics'

const mockDaily     = useDailyAnalytics     as ReturnType<typeof vi.fn>
const mockHourly    = useHourlyAnalytics    as ReturnType<typeof vi.fn>
const mockChannels  = useChannelAnalytics   as ReturnType<typeof vi.fn>
const mockErrors    = useErrorTypeAnalytics as ReturnType<typeof vi.fn>

// ── Sample fixture data ───────────────────────────────────────────────────────

const SAMPLE_DAILY = Array.from({ length: 7 }, (_, i) => ({
  date:            `2025-06-${(14 + i).toString().padStart(2, '0')}`,
  total_events:    200,
  videos_uploaded: 40,
  videos_blocked:  3,
  scrape_failures: 1,
  upload_retries:  5,
  success_rate:    90.9,
}))

const SAMPLE_HOURLY = Array.from({ length: 24 }, (_, i) => ({
  hour_ts:         `2025-06-20T${i.toString().padStart(2, '0')}:00:00Z`,
  total_events:    20,
  videos_uploaded: i % 4 === 0 ? 10 : 3,
  videos_blocked:  0,
  scrape_failures: 0,
  upload_retries:  0,
  success_rate:    100,
}))

const SAMPLE_CHANNELS = [
  { channel: 'sport-chan', videos_uploaded: 80, videos_blocked: 5, scrapes_completed: 10, videos_discovered: 100, avg_success_rate: 94.1 },
  { channel: 'news-chan',  videos_uploaded: 60, videos_blocked: 2, scrapes_completed: 8,  videos_discovered: 70,  avg_success_rate: 96.8 },
]

const SAMPLE_ERRORS = [
  { error_type: 'VIDEO_BLOCKED',   total_count: 12, avg_percentage: 60.0 },
  { error_type: 'SCRAPE_FAILED',   total_count: 5,  avg_percentage: 25.0 },
  { error_type: 'UPLOAD_RETRY',    total_count: 3,  avg_percentage: 15.0 },
]

// ── Helper: render with QueryClientProvider ───────────────────────────────────
function setup() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <Analytics />
    </QueryClientProvider>,
  )
}

function setLoadingState() {
  mockDaily.mockReturnValue({ data: undefined, isLoading: true,  isFetching: true,  isError: false })
  mockHourly.mockReturnValue({ data: undefined, isLoading: true,  isFetching: true,  isError: false })
  mockChannels.mockReturnValue({ data: undefined, isLoading: true,  isFetching: true,  isError: false })
  mockErrors.mockReturnValue({ data: undefined, isLoading: true,  isFetching: true,  isError: false })
}

function setLoadedState() {
  mockDaily.mockReturnValue({ data: SAMPLE_DAILY,    isLoading: false, isFetching: false, isError: false })
  mockHourly.mockReturnValue({ data: SAMPLE_HOURLY,  isLoading: false, isFetching: false, isError: false })
  mockChannels.mockReturnValue({ data: SAMPLE_CHANNELS, isLoading: false, isFetching: false, isError: false })
  mockErrors.mockReturnValue({ data: SAMPLE_ERRORS,  isLoading: false, isFetching: false, isError: false })
}

function setEmptyState() {
  mockDaily.mockReturnValue({ data: [], isLoading: false, isFetching: false, isError: false })
  mockHourly.mockReturnValue({ data: [], isLoading: false, isFetching: false, isError: false })
  mockChannels.mockReturnValue({ data: [], isLoading: false, isFetching: false, isError: false })
  mockErrors.mockReturnValue({ data: [], isLoading: false, isFetching: false, isError: false })
}

// ══════════════════════════════════════════════════════════════════════════════

describe('Analytics page', () => {
  beforeEach(() => vi.clearAllMocks())

  // ── Page structure ─────────────────────────────────────────────────────────
  it('renders the Executive Analytics heading', () => {
    setLoadedState()
    setup()
    expect(screen.getByRole('heading', { name: /executive analytics/i })).toBeInTheDocument()
  })

  it('renders the date-range selector', () => {
    setLoadedState()
    setup()
    expect(screen.getByLabelText(/date range/i)).toBeInTheDocument()
  })

  it('renders all four chart section headings', () => {
    setLoadedState()
    setup()
    expect(screen.getByText('Throughput Trends')).toBeInTheDocument()
    expect(screen.getByText('Error Split')).toBeInTheDocument()
    expect(screen.getByText('Channel Performance')).toBeInTheDocument()
    expect(screen.getByText(/Hourly Upload Rate/i)).toBeInTheDocument()
  })

  it('renders four ARIA-labelled chart sections (landmarks)', () => {
    setLoadedState()
    setup()
    const regions = screen.getAllByRole('region')
    expect(regions.length).toBeGreaterThanOrEqual(4)
  })

  // ── Loading state ──────────────────────────────────────────────────────────
  it('shows skeleton loaders while data is loading', () => {
    setLoadingState()
    setup()
    expect(screen.getAllByTestId('skeleton-loader').length).toBeGreaterThan(0)
  })

  it('shows "Loading…" badge while fetching', () => {
    setLoadingState()
    setup()
    expect(screen.getByText('Loading…')).toBeInTheDocument()
  })

  it('does not show charts while loading', () => {
    setLoadingState()
    setup()
    expect(screen.queryByTestId('area-chart')).not.toBeInTheDocument()
  })

  // ── Loaded state ───────────────────────────────────────────────────────────
  it('renders area charts when daily data is loaded', () => {
    setLoadedState()
    setup()
    expect(screen.getAllByTestId('area-chart').length).toBeGreaterThan(0)
  })

  it('renders bar chart when channel data is loaded', () => {
    setLoadedState()
    setup()
    expect(screen.getByTestId('bar-chart')).toBeInTheDocument()
  })

  it('renders pie chart when error data is loaded', () => {
    setLoadedState()
    setup()
    expect(screen.getByTestId('pie-chart')).toBeInTheDocument()
  })

  it('renders KPI summary strip with success rate', () => {
    setLoadedState()
    setup()
    expect(screen.getByText('Success rate')).toBeInTheDocument()
    expect(screen.getByText('Total uploads')).toBeInTheDocument()
  })

  it('displays correct total uploads in summary strip', () => {
    setLoadedState()
    setup()
    // 7 days × 40 uploads = 280
    expect(screen.getByText('280')).toBeInTheDocument()
  })

  it('renders error type legend with all three error types', () => {
    setLoadedState()
    setup()
    const legend = screen.getByRole('list', { name: /error type legend/i })
    expect(within(legend).getByText(/video blocked/i)).toBeInTheDocument()
    expect(within(legend).getByText(/scrape failed/i)).toBeInTheDocument()
    expect(within(legend).getByText(/upload retry/i)).toBeInTheDocument()
  })

  it('renders percentile distribution boxes (P50, P75, P95, Peak)', () => {
    setLoadedState()
    setup()
    // Percentile labels are rendered in <dl aria-label="Upload rate percentile distribution">
    expect(screen.getByLabelText(/upload rate percentile distribution/i)).toBeInTheDocument()
    expect(screen.getByText('P50')).toBeInTheDocument()
    expect(screen.getByText('P95')).toBeInTheDocument()
    expect(screen.getByText('Peak')).toBeInTheDocument()
  })

  // ── Empty state ────────────────────────────────────────────────────────────
  it('shows empty state message when no data available', () => {
    setEmptyState()
    setup()
    const emptyMessages = screen.getAllByText(/no data available/i)
    expect(emptyMessages.length).toBeGreaterThanOrEqual(3)
  })

  it('shows healthy-pipeline message for empty error data', () => {
    setEmptyState()
    setup()
    expect(screen.getByText(/no errors recorded/i)).toBeInTheDocument()
  })

  // ── Date range interaction ─────────────────────────────────────────────────
  it('changing date range calls hooks with new days value', () => {
    setLoadedState()
    setup()
    const select = screen.getByLabelText(/date range/i)
    fireEvent.change(select, { target: { value: '7' } })
    // After changing, mockDaily should have been called with days=7
    // (hooks re-render on state change — useDailyAnalytics will be called with 7)
    expect(mockDaily).toHaveBeenCalledWith(7)
  })

  it('date range select has all four options', () => {
    setLoadedState()
    setup()
    const select = screen.getByLabelText(/date range/i) as HTMLSelectElement
    expect(select.options.length).toBe(4)
  })
})
