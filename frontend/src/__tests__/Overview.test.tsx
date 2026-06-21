/**
 * Component render tests for the Overview page.
 *
 * All Firestore hooks are mocked — no real Firebase connection required.
 * We validate DOM structure, WCAG landmarks, and loading/loaded states.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { Overview } from '@/pages/Overview'
import { SAMPLE_STATS, SAMPLE_EVENTS } from '@/test/mocks'

vi.mock('@/hooks/useStats',       () => ({ useStats:       vi.fn() }))
vi.mock('@/hooks/useActivityLog', () => ({ useActivityLog: vi.fn() }))

import { useStats }       from '@/hooks/useStats'
import { useActivityLog } from '@/hooks/useActivityLog'

const mockStats       = useStats       as ReturnType<typeof vi.fn>
const mockActivityLog = useActivityLog as ReturnType<typeof vi.fn>

function setup(opts: { loading?: boolean } = {}) {
  mockStats.mockReturnValue({
    stats:   SAMPLE_STATS,
    loading: opts.loading ?? false,
  })
  mockActivityLog.mockReturnValue({
    events:  SAMPLE_EVENTS,
    loading: opts.loading ?? false,
    error:   null,
  })
  return render(<Overview />)
}

describe('Overview page', () => {
  beforeEach(() => vi.clearAllMocks())

  it('renders the page heading', () => {
    setup()
    expect(screen.getByRole('heading', { name: /overview/i })).toBeInTheDocument()
  })

  it('displays stat cards when loaded', () => {
    setup()
    expect(screen.getByText('Uploads / hour')).toBeInTheDocument()
    expect(screen.getByText('Success rate')).toBeInTheDocument()
    expect(screen.getByText('Blocked / Failed')).toBeInTheDocument()
    expect(screen.getByText('Total events today')).toBeInTheDocument()
  })

  it('shows success rate value from stats', () => {
    setup()
    expect(screen.getByText('91.3%')).toBeInTheDocument()
  })

  it('shows skeleton loaders while loading', () => {
    setup({ loading: true })
    const skeletons = screen.getAllByTestId('skeleton-loader')
    expect(skeletons.length).toBeGreaterThan(0)
  })

  it('renders the recent activity table with correct column headers', () => {
    setup()
    const table = screen.getByRole('table', { name: /recent pipeline events/i })
    expect(within(table).getByRole('columnheader', { name: /event/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /video/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /when/i })).toBeInTheDocument()
  })

  it('renders event badges from activity log', () => {
    setup()
    expect(screen.getByText('VIDEO UPLOADED')).toBeInTheDocument()
    expect(screen.getByText('SCRAPE COMPLETED')).toBeInTheDocument()
    expect(screen.getByText('VIDEO BLOCKED')).toBeInTheDocument()
  })

  it('renders <section> landmarks with accessible labels', () => {
    setup()
    // Overview has two named sections — stats and feed — both become ARIA regions
    const regions = screen.getAllByRole('region')
    expect(regions.length).toBeGreaterThanOrEqual(2)
  })

  it('has no table when loading', () => {
    setup({ loading: true })
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('shows "no activity" message when event list is empty', () => {
    mockStats.mockReturnValue({ stats: SAMPLE_STATS, loading: false })
    mockActivityLog.mockReturnValue({ events: [], loading: false, error: null })
    render(<Overview />)
    expect(screen.getByText(/no activity yet/i)).toBeInTheDocument()
  })

  it('displays uploads_per_hour rounded to 1 decimal', () => {
    setup()
    expect(screen.getByText('1.8')).toBeInTheDocument()
  })
})
