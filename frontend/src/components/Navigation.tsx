import { NavLink } from 'react-router-dom'
import { LayoutDashboard, Radio, Film, AlertTriangle, Zap, BarChart3 } from 'lucide-react'
import { cn } from '@/lib/utils'

const NAV_ITEMS = [
  { to: '/',          label: 'Overview',        icon: LayoutDashboard },
  { to: '/channels',  label: 'Channel Monitor', icon: Radio },
  { to: '/videos',    label: 'Video Inspector', icon: Film },
  { to: '/errors',    label: 'Error Log',       icon: AlertTriangle },
  { to: '/analytics', label: 'Analytics',       icon: BarChart3 },
] as const

export function Navigation() {
  return (
    <nav
      aria-label="Dashboard navigation"
      className="flex h-full flex-col gap-1 px-3 py-4"
    >
      {/* Brand */}
      <div className="mb-6 flex items-center gap-2 px-3" aria-label="Zedmora Orchestrator">
        <Zap className="h-6 w-6 text-primary" aria-hidden="true" />
        <span className="text-lg font-bold tracking-tight">Zedmora</span>
      </div>

      <ul role="list" className="flex flex-col gap-1">
        {NAV_ITEMS.map(({ to, label, icon: Icon }) => (
          <li key={to}>
            <NavLink
              to={to}
              end={to === '/'}
              className={({ isActive }) =>
                cn(
                  'flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors',
                  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                  isActive
                    ? 'bg-primary text-primary-foreground'
                    : 'text-muted-foreground hover:bg-accent hover:text-accent-foreground',
                )
              }
              aria-current={({ isActive }) => (isActive ? 'page' : undefined)}
            >
              {({ isActive }) => (
                <>
                  <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                  <span>{label}</span>
                  {isActive && <span className="sr-only">(current page)</span>}
                </>
              )}
            </NavLink>
          </li>
        ))}
      </ul>
    </nav>
  )
}
