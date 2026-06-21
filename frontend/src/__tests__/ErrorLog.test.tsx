import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within } from '@testing-library/react'
import { ErrorLog } from '@/pages/ErrorLog'
import { SAMPLE_FAILED } from '@/test/mocks'

vi.mock('@/hooks/useFailedVideos', () => ({ useFailedVideos: vi.fn() }))
vi.mock('@/hooks/useRetry',        () => ({ useRetry:        vi.fn() }))

import { useFailedVideos } from '@/hooks/useFailedVideos'
import { useRetry }        from '@/hooks/useRetry'

const mockFailed = useFailedVideos as ReturnType<typeof vi.fn>
const mockRetry  = useRetry        as ReturnType<typeof vi.fn>

const RETRY_FN = vi.fn()

function setup(opts: {
  loading?: boolean
  videos?:  typeof SAMPLE_FAILED
  retryPending?: boolean
  retrySuccess?: boolean
  retryError?:   boolean
} = {}) {
  mockFailed.mockReturnValue({
    videos:  opts.videos  ?? SAMPLE_FAILED,
    loading: opts.loading ?? false,
    error:   null,
  })
  mockRetry.mockReturnValue({
    mutate:    RETRY_FN,
    isPending: opts.retryPending ?? false,
    isSuccess: opts.retrySuccess ?? false,
    isError:   opts.retryError   ?? false,
  })
  return render(<ErrorLog />)
}

describe('ErrorLog page', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    RETRY_FN.mockReset()
  })

  it('renders page heading', () => {
    setup()
    expect(screen.getByRole('heading', { name: /error log/i })).toBeInTheDocument()
  })

  it('shows the failed video count', () => {
    setup()
    expect(screen.getByText(/1 failed video/i)).toBeInTheDocument()
  })

  it('renders the dead-letter table with headers', () => {
    setup()
    const table = screen.getByRole('table', { name: /dead-letter/i })
    expect(within(table).getByRole('columnheader', { name: /video id/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /reason/i })).toBeInTheDocument()
    expect(within(table).getByRole('columnheader', { name: /attempts/i })).toBeInTheDocument()
    // Use exact "Failed" column header, not the "Failed videos" card title
    const headers = within(table).getAllByRole('columnheader')
    expect(headers.some(h => h.textContent === 'Failed')).toBe(true)
  })

  it('shows video_id in the table', () => {
    setup()
    expect(screen.getByText('vid-bad')).toBeInTheDocument()
  })

  it('shows reason text', () => {
    setup()
    expect(screen.getByText(/network timeout/i)).toBeInTheDocument()
  })

  it('shows select-all checkbox', () => {
    setup()
    expect(screen.getByRole('checkbox', { name: /select all/i })).toBeInTheDocument()
  })

  it('retry button is disabled when nothing selected', () => {
    setup()
    expect(screen.getByRole('button', { name: /retry/i })).toBeDisabled()
  })

  it('enables retry button after selecting a row', () => {
    setup()
    const rowCheckbox = screen.getByRole('checkbox', { name: /select video vid-bad/i })
    fireEvent.click(rowCheckbox)
    expect(screen.getByRole('button', { name: /retry/i })).toBeEnabled()
  })

  it('calls retry mutate with selected video IDs', () => {
    setup()
    fireEvent.click(screen.getByRole('checkbox', { name: /select video vid-bad/i }))
    fireEvent.click(screen.getByRole('button', { name: /retry/i }))
    expect(RETRY_FN).toHaveBeenCalledWith(['vid-bad'], expect.any(Object))
  })

  it('shows skeletons while loading', () => {
    setup({ loading: true })
    expect(screen.getAllByTestId('skeleton-loader').length).toBeGreaterThan(0)
  })

  it('shows empty state when no failed videos', () => {
    setup({ videos: [] })
    expect(screen.getByText(/no failed videos/i)).toBeInTheDocument()
  })

  it('shows success banner after successful retry', () => {
    setup({ retrySuccess: true })
    expect(screen.getByRole('status')).toHaveTextContent(/retry queued/i)
  })

  it('shows error banner when retry fails', () => {
    setup({ retryError: true })
    expect(screen.getByRole('alert')).toBeInTheDocument()
  })

  it('shows "Retrying…" label while pending', () => {
    setup({ retryPending: true })
    // aria-label is derived from selected count (0), not button text — check text content instead
    expect(screen.getByText('Retrying…')).toBeInTheDocument()
    // The retry button is disabled when pending
    expect(screen.getByRole('button', { name: /retry/i })).toBeDisabled()
  })

  it('select-all checkbox selects all rows', () => {
    setup({
      videos: [
        { video_id: 'a', reason: 'err', attempts: 1, channel: 'c', failed_at: new Date().toISOString() },
        { video_id: 'b', reason: 'err', attempts: 1, channel: 'c', failed_at: new Date().toISOString() },
      ],
    })
    fireEvent.click(screen.getByRole('checkbox', { name: /select all/i }))
    const boxes = screen.getAllByRole('checkbox', { name: /select video/i })
    boxes.forEach(cb => expect(cb).toBeChecked())
  })
})
