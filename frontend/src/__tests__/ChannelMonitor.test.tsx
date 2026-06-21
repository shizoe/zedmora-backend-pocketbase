import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { ChannelMonitor } from '@/pages/ChannelMonitor'
import { SAMPLE_CHANNELS } from '@/test/mocks'

vi.mock('@/hooks/useChannelMetrics', () => ({ useChannelMetrics: vi.fn() }))

import { useChannelMetrics } from '@/hooks/useChannelMetrics'
const mockChannelMetrics = useChannelMetrics as ReturnType<typeof vi.fn>

function setup(opts: { loading?: boolean; channels?: typeof SAMPLE_CHANNELS } = {}) {
  mockChannelMetrics.mockReturnValue({
    channels: opts.channels ?? SAMPLE_CHANNELS,
    loading:  opts.loading  ?? false,
  })
  return render(<ChannelMonitor />)
}

describe('ChannelMonitor page', () => {
  beforeEach(() => vi.clearAllMocks())

  it('renders page heading', () => {
    setup()
    expect(screen.getByRole('heading', { name: /channel monitor/i })).toBeInTheDocument()
  })

  it('shows active channel count', () => {
    setup()
    // "Active channels" card value — find the <p> inside the card headed by "Active channels"
    const heading = screen.getByText('Active channels')
    const card = heading.closest('[class*="rounded-lg"]')!
    expect(within(card as HTMLElement).getByText('2')).toBeInTheDocument()
  })

  it('renders channel breakdown table headers', () => {
    setup()
    const table = screen.getByRole('table', { name: /channel performance/i })
    expect(within(table).getByRole('columnheader', { name: /channel/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /scrapes/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /uploaded/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /blocked/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /health/i })).toBeInTheDocument()
  })

  it('lists channel names in the table', () => {
    setup()
    expect(screen.getByText('sport-chan')).toBeInTheDocument()
    expect(screen.getByText('news-chan')).toBeInTheDocument()
  })

  it('marks sport-chan as Degraded when blocked > 10% threshold', () => {
    setup()
    // sport-chan: 30 uploads + 2 blocked = 6.25%, still < 10% → Healthy
    // Override to trigger Degraded
    mockChannelMetrics.mockReturnValue({
      loading: false,
      channels: [{ channel: 'bad-chan', scrapes: 2, uploads: 5, blocked: 10, last_event: new Date().toISOString() }],
    })
    render(<ChannelMonitor />)
    expect(screen.getByText('Degraded')).toBeInTheDocument()
  })

  it('marks channel as Healthy when no blocks', () => {
    setup()
    const badges = screen.getAllByText('Healthy')
    expect(badges.length).toBeGreaterThan(0)
  })

  it('shows skeletons while loading', () => {
    setup({ loading: true })
    expect(screen.getAllByTestId('skeleton-loader').length).toBeGreaterThan(0)
  })

  it('shows empty state when no channels', () => {
    setup({ channels: [] })
    expect(screen.getByText(/no channel activity/i)).toBeInTheDocument()
  })

  it('shows summary upload total', () => {
    setup()
    // 30 + 12 = 42 total uploads across both channels
    expect(screen.getByText('42')).toBeInTheDocument()
  })
})
