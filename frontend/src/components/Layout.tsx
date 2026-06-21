import { Outlet } from 'react-router-dom'
import { Navigation } from './Navigation'
import { Separator } from './ui/separator'

export function Layout() {
  return (
    <div className="flex min-h-screen bg-background">
      {/* Sidebar navigation */}
      <aside
        className="hidden w-60 shrink-0 border-r lg:flex lg:flex-col"
        aria-label="Sidebar"
      >
        <Navigation />
      </aside>

      {/* Mobile nav strip */}
      <div className="lg:hidden fixed bottom-0 left-0 right-0 z-50 border-t bg-background px-4 py-2">
        <nav aria-label="Mobile navigation" className="flex justify-around">
          {/* Mobile links are handled inside Navigation but kept minimal here */}
        </nav>
      </div>

      {/* Main content area */}
      <div className="flex flex-1 flex-col min-w-0">
        {/* Page header bar */}
        <header className="sticky top-0 z-40 flex h-14 items-center border-b bg-background/95 backdrop-blur px-6">
          <h1 className="text-sm font-semibold text-muted-foreground">
            Zedmora Orchestrator &mdash; Pipeline Dashboard
          </h1>
        </header>

        <Separator />

        {/* Routed page */}
        <main id="main-content" tabIndex={-1} className="flex-1 p-6 focus:outline-none">
          <Outlet />
        </main>
      </div>
    </div>
  )
}
