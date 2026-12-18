import { describe, it, expect, afterEach, vi } from 'vitest'
import {
  HOLIDAY_NOTICE,
  HOLIDAY_DISMISS_KEY,
  holidayNoticeScript,
  isHolidayNoticeActive,
} from '@/lib/holiday-notice'

const END = Date.parse(HOLIDAY_NOTICE.endsAt)

describe('isHolidayNoticeActive', () => {
  it('is on during the festive season', () => {
    expect(isHolidayNoticeActive(Date.parse('2026-12-18T09:00:00+02:00'))).toBe(true)
  })

  it('is still on in the last minute of 5 January (SAST)', () => {
    expect(isHolidayNoticeActive(Date.parse('2027-01-05T23:59:00+02:00'))).toBe(true)
  })

  it('switches off at midnight SAST at the end of 5 January', () => {
    expect(isHolidayNoticeActive(END)).toBe(false)
    expect(isHolidayNoticeActive(Date.parse('2027-01-06T08:00:00+02:00'))).toBe(false)
  })
})

describe('holidayNoticeScript', () => {
  const html = document.documentElement
  const run = () => new Function(holidayNoticeScript)()

  afterEach(() => {
    vi.useRealTimers()
    delete html.dataset.holiday
    delete html.dataset.holidayDismissed
    sessionStorage.clear()
  })

  it('stamps data-holiday while the notice is in date', () => {
    vi.useFakeTimers()
    vi.setSystemTime(END - 60_000)
    run()
    expect(html.dataset.holiday).toBe('1')
    expect(html.dataset.holidayDismissed).toBeUndefined()
  })

  it('remembers a dismissal for the session', () => {
    vi.useFakeTimers()
    vi.setSystemTime(END - 60_000)
    sessionStorage.setItem(HOLIDAY_DISMISS_KEY, '1')
    run()
    expect(html.dataset.holiday).toBe('1')
    expect(html.dataset.holidayDismissed).toBe('1')
  })

  it('does nothing once the notice has expired', () => {
    vi.useFakeTimers()
    vi.setSystemTime(END)
    sessionStorage.setItem(HOLIDAY_DISMISS_KEY, '1')
    run()
    expect(html.dataset.holiday).toBeUndefined()
    expect(html.dataset.holidayDismissed).toBeUndefined()
  })
})
