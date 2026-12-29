/**
 * BillingSuccessBanner — confirmation shown when the browser returns from
 * Stripe Checkout with `?billing=success`.
 *
 * It owns the whole return: it shows the confirmation, removes its own query
 * parameter (leaving any others, such as `category`), and reads the user's
 * plan until it is no longer "free". The plan is set by Stripe's webhook,
 * which often lands a moment after the browser does, so one read is not
 * enough.
 *
 * Render it at the same position in every branch of a page, so React keeps
 * one instance alive while the page changes around it.
 * @module components/billing/BillingSuccessBanner
 */
import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { motion, AnimatePresence } from 'framer-motion'
import apiClient from '../../lib/apiClient'
import { useAuthStore } from '../../stores/authStore'

/** Gap between reads of the plan while waiting for the webhook. */
export const PLAN_POLL_INTERVAL_MS = 2000
/** Reads before giving up (the first is immediate). */
export const PLAN_POLL_ATTEMPTS = 6
const BANNER_VISIBLE_MS = 5000

export function BillingSuccessBanner() {
  const [searchParams, setSearchParams] = useSearchParams()
  // Read once, on arrival: the parameter is removed straight afterwards.
  const [arrived] = useState(() => searchParams.get('billing') === 'success')
  const [visible, setVisible] = useState(arrived)
  const setUser = useAuthStore((s) => s.setUser)

  useEffect(() => {
    if (!arrived) return

    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        next.delete('billing')
        return next
      },
      { replace: true },
    )

    let stopped = false
    let attempts = 0
    let pollTimer: ReturnType<typeof setTimeout> | undefined

    const readPlan = async () => {
      attempts += 1
      try {
        const { data } = await apiClient.get('/auth/me')
        if (stopped) return
        setUser(data)
        if (data.account_type !== 'free') return
      } catch {
        // A failed read must not sign the user out of the store. Try again.
      }
      if (!stopped && attempts < PLAN_POLL_ATTEMPTS) {
        pollTimer = setTimeout(readPlan, PLAN_POLL_INTERVAL_MS)
      }
    }
    readPlan()

    const hideTimer = setTimeout(() => setVisible(false), BANNER_VISIBLE_MS)
    return () => {
      stopped = true
      clearTimeout(pollTimer)
      clearTimeout(hideTimer)
    }
    // Runs once per arrival; `arrived` never changes after the first render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return (
    <AnimatePresence>
      {visible && (
        <motion.div
          role="status"
          initial={{ opacity: 0, y: -20 }}
          animate={{ opacity: 1, y: 0 }}
          exit={{ opacity: 0, y: -20 }}
          className="fixed top-4 left-1/2 -translate-x-1/2 z-50 bg-green-500/20 border border-green-500/30 text-green-400 text-sm font-medium px-6 py-3 rounded-xl backdrop-blur-lg shadow-lg"
        >
          Subscription activated! Welcome to your new plan.
        </motion.div>
      )}
    </AnimatePresence>
  )
}
