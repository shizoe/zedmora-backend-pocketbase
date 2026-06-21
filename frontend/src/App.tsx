import { BrowserRouter, Route, Routes } from 'react-router-dom'
import { QueryClientProvider } from '@tanstack/react-query'
import { queryClient } from '@/lib/queryClient'
import { Layout } from '@/components/Layout'
import { ErrorBoundary } from '@/components/ErrorBoundary'
import { Overview } from '@/pages/Overview'
import { ChannelMonitor } from '@/pages/ChannelMonitor'
import { VideoInspector } from '@/pages/VideoInspector'
import { ErrorLog } from '@/pages/ErrorLog'
import { Analytics } from '@/pages/Analytics'

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter basename="/dashboard">
        <ErrorBoundary>
          <Routes>
            <Route path="/" element={<Layout />}>
              <Route index              element={<Overview />} />
              <Route path="channels"   element={<ChannelMonitor />} />
              <Route path="videos"     element={<VideoInspector />} />
              <Route path="errors"     element={<ErrorLog />} />
              <Route path="analytics"  element={<Analytics />} />
            </Route>
          </Routes>
        </ErrorBoundary>
      </BrowserRouter>
    </QueryClientProvider>
  )
}
