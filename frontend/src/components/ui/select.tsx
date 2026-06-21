/**
 * Minimal accessible <Select> built on a native <select> element.
 * This avoids the Radix Select portal complexity in tests while still
 * satisfying WCAG 2.1 AA keyboard / screen-reader requirements.
 */
import * as React from 'react'
import { cn } from '@/lib/utils'
import { ChevronDown } from 'lucide-react'

export interface SelectProps extends React.SelectHTMLAttributes<HTMLSelectElement> {
  label?: string
}

const Select = React.forwardRef<HTMLSelectElement, SelectProps>(
  ({ className, label, id, children, ...props }, ref) => {
    const innerId = id ?? React.useId()
    return (
      <div className="relative">
        {label && (
          <label htmlFor={innerId} className="sr-only">
            {label}
          </label>
        )}
        <select
          id={innerId}
          ref={ref}
          className={cn(
            'h-10 w-full appearance-none rounded-md border border-input bg-background pl-3 pr-8 py-2 text-sm ring-offset-background focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50',
            className,
          )}
          {...props}
        >
          {children}
        </select>
        <ChevronDown
          className="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground"
          aria-hidden="true"
        />
      </div>
    )
  },
)
Select.displayName = 'Select'

export { Select }
