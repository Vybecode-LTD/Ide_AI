/**
 * Returning from Stripe Checkout (`/home?billing=success`).
 *
 * Two faults this pins down:
 * - The confirmation was drawn below Home's early return for "no category
 *   chosen yet", which is where every returning customer lands, so nobody
 *   ever saw it.
 * - The plan was read once. Stripe's webhook often lands a moment after the
 *   browser returns, so that one read still said "free".
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { ReactNode } from 'react'
import apiClient from '../lib/apiClient'
import { useAuthStore, type AuthUser } from '../stores/authStore'
import {
  BillingSuccessBanner,
  PLAN_POLL_ATTEMPTS,
  PLAN_POLL_INTERVAL_MS,
} from '../components/billing/BillingSuccessBanner'
import { Home } from '../pages/Home'

vi.mock('../lib/apiClient', () => ({ default: { get: vi.fn(), post: vi.fn() } }))
vi.mock('react-hot-toast', () => ({ default: { error: vi.fn(), success: vi.fn() } }))
vi.mock('../components/layout/Sidebar', () => ({ Sidebar: () => null }))
vi.mock('../components/nebula/IdeaNebulaCanvas', () => ({ IdeaNebulaCanvas: () => null }))
vi.mock('../components/home/TemplateGrid', () => ({ TemplateGrid: () => null }))
vi.mock('../pages/CategorySelect', () => ({
  CategorySelect: () => <div>category picker</div>,
}))
vi.mock('../components/tutorial', () => ({
  PulseBeacon: ({ children }: { children: ReactNode }) => <>{children}</>,
  Whisper: ({ children }: { children: ReactNode }) => <>{children}</>,
}))

const get = vi.mocked(apiClient.get)
const CONFIRMATION = /subscription activated/i

function user(account_type: string): AuthUser {
  return {
    id: 'u1',
    email: 'a@example.com',
    name: null,
    display_name: null,
    avatar_url: null,
    email_verified: true,
    account_type,
    is_admin: false,
    bio: null,
    inbox_email: null,
    preferences: null,
    created_at: '2026-01-01T00:00:00Z',
  }
}

/** Answer `/auth/me` with each plan in turn, then keep giving the last one. */
function plansInTurn(...plans: string[]) {
  let call = 0
  get.mockImplementation(async (url: string) => {
    if (url === '/auth/me') {
      const plan = plans[Math.min(call, plans.length - 1)]
      call += 1
      return { data: user(plan) }
    }
    return { data: [] }
  })
}

function authCalls() {
  return get.mock.calls.filter(([url]) => url === '/auth/me').length
}

function Where() {
  const { pathname, search } = useLocation()
  return <output data-testid="where">{pathname + search}</output>
}

function renderBanner(entry: string) {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <BillingSuccessBanner />
      <Where />
    </MemoryRouter>,
  )
}

async function flush(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

beforeEach(() => {
  vi.useFakeTimers()
  get.mockReset()
  useAuthStore.setState({ user: user('free'), loading: false })
})

afterEach(() => {
  vi.useRealTimers()
})

describe('BillingSuccessBanner', () => {
  it('confirms the payment and removes only its own query parameter', async () => {
    plansInTurn('pro')
    renderBanner('/home?category=software&billing=success')
    await flush()

    expect(screen.getByText(CONFIRMATION)).toBeInTheDocument()
    expect(screen.getByTestId('where').textContent).toBe('/home?category=software')
  })

  it('keeps reading the plan until the webhook has landed', async () => {
    plansInTurn('free', 'free', 'pro')
    renderBanner('/home?billing=success')
    await flush()
    expect(useAuthStore.getState().user?.account_type).toBe('free')

    await flush(PLAN_POLL_INTERVAL_MS)
    await flush(PLAN_POLL_INTERVAL_MS)

    expect(useAuthStore.getState().user?.account_type).toBe('pro')
    const callsWhenPlanArrived = authCalls()
    await flush(PLAN_POLL_INTERVAL_MS * 3)
    expect(authCalls()).toBe(callsWhenPlanArrived)
  })

  it('gives up after a fixed number of reads', async () => {
    plansInTurn('free')
    renderBanner('/home?billing=success')
    await flush(PLAN_POLL_INTERVAL_MS * (PLAN_POLL_ATTEMPTS + 5))

    expect(authCalls()).toBe(PLAN_POLL_ATTEMPTS)
  })

  it('keeps the signed-in user when a read fails, and tries again', async () => {
    let call = 0
    get.mockImplementation(async () => {
      call += 1
      if (call === 1) throw new Error('network')
      return { data: user('basic') }
    })
    renderBanner('/home?billing=success')
    await flush()
    expect(useAuthStore.getState().user).not.toBeNull()

    await flush(PLAN_POLL_INTERVAL_MS)
    expect(useAuthStore.getState().user?.account_type).toBe('basic')
  })

  it('does nothing on an ordinary visit', async () => {
    plansInTurn('free')
    renderBanner('/home')
    await flush(PLAN_POLL_INTERVAL_MS * 2)

    expect(screen.queryByText(CONFIRMATION)).not.toBeInTheDocument()
    expect(authCalls()).toBe(0)
  })
})

describe('Home after checkout', () => {
  it('shows the confirmation on the category picker, where customers land', async () => {
    plansInTurn('pro')
    render(
      <MemoryRouter initialEntries={['/home?billing=success']}>
        <Routes>
          <Route path="/home" element={<Home />} />
        </Routes>
      </MemoryRouter>,
    )
    await flush()

    expect(screen.getByText('category picker')).toBeInTheDocument()
    expect(screen.getByText(CONFIRMATION)).toBeInTheDocument()
  })
})
