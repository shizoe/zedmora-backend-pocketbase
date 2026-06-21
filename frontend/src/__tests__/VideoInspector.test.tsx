import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { VideoInspector } from '@/pages/VideoInspector'
import { SAMPLE_VIDEOS } from '@/test/mocks'

// VideoInspector uses TanStack Query — wrap with a minimal provider
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

vi.mock('@/hooks/useVideos', () => ({ useVideos: vi.fn() }))

import { useVideos } from '@/hooks/useVideos'
const mockUseVideos = useVideos as ReturnType<typeof vi.fn>

function setup(overrides = {}) {
  mockUseVideos.mockReturnValue({
    data: SAMPLE_VIDEOS,
    isFetching: false,
    isError: false,
    ...overrides,
  })
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <VideoInspector />
    </QueryClientProvider>,
  )
}

describe('VideoInspector page', () => {
  beforeEach(() => vi.clearAllMocks())

  it('renders page heading', () => {
    setup()
    expect(screen.getByRole('heading', { name: /video inspector/i })).toBeInTheDocument()
  })

  it('renders the search form with accessible search role', () => {
    setup()
    expect(screen.getByRole('search', { name: /video search/i })).toBeInTheDocument()
  })

  it('has a text input for video ID', () => {
    setup()
    expect(screen.getByRole('searchbox')).toBeInTheDocument()
  })

  it('has a status filter select with accessible label', () => {
    setup()
    expect(screen.getByLabelText(/filter by status/i)).toBeInTheDocument()
  })

  it('has a submit button', () => {
    setup()
    expect(screen.getByRole('button', { name: /search/i })).toBeInTheDocument()
  })

  it('does not show results table before form submission', () => {
    setup()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('shows results table after search submission', async () => {
    setup()
    fireEvent.submit(screen.getByRole('search'))
    await waitFor(() =>
      expect(screen.getByRole('table', { name: /video processing results/i })).toBeInTheDocument(),
    )
  })

  it('renders video rows with IDs after search', async () => {
    setup()
    fireEvent.submit(screen.getByRole('search'))
    await waitFor(() => {
      expect(screen.getByText('vid-001')).toBeInTheDocument()
      expect(screen.getByText('vid-002')).toBeInTheDocument()
    })
  })

  it('shows skeleton loaders when fetching', async () => {
    setup({ isFetching: true })
    fireEvent.submit(screen.getByRole('search'))
    await waitFor(() =>
      expect(screen.getAllByTestId('skeleton-loader').length).toBeGreaterThan(0),
    )
  })

  it('shows error message when fetch fails', async () => {
    setup({ isError: true, data: [] })
    fireEvent.submit(screen.getByRole('search'))
    await waitFor(() =>
      expect(screen.getByRole('alert')).toBeInTheDocument(),
    )
  })

  it('shows empty state message for no results', async () => {
    setup({ data: [] })
    fireEvent.submit(screen.getByRole('search'))
    await waitFor(() =>
      expect(screen.getByText(/no videos found/i)).toBeInTheDocument(),
    )
  })
})
