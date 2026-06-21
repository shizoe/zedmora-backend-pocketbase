import '@testing-library/jest-dom'

// Silence unavoidable "act()" warnings from onSnapshot mocks
const origError = console.error.bind(console.error)
console.error = (...args: unknown[]) => {
  if (typeof args[0] === 'string' && args[0].includes('act(')) return
  origError(...args)
}
