import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import React from 'react'
import { HolidayDeliveryDialog } from '@/components/HolidayNotice'
import { HOLIDAY_NOTICE } from '@/lib/holiday-notice'

describe('HolidayDeliveryDialog', () => {
  it('renders nothing while closed', () => {
    render(<HolidayDeliveryDialog open={false} onOpenChange={() => {}} onConfirm={() => {}} />)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('tells the shopper the delivery date', async () => {
    render(<HolidayDeliveryDialog open onOpenChange={() => {}} onConfirm={() => {}} />)
    const dialog = await screen.findByRole('dialog')
    expect(dialog.textContent).toContain(`${HOLIDAY_NOTICE.dialogTitle} ${HOLIDAY_NOTICE.fulfilmentDate}`)
  })

  it('continues to payment only on explicit confirmation', async () => {
    const onConfirm = vi.fn()
    const onOpenChange = vi.fn()
    render(<HolidayDeliveryDialog open onOpenChange={onOpenChange} onConfirm={onConfirm} />)

    await userEvent.click(await screen.findByRole('button', { name: 'Go back' }))
    expect(onConfirm).not.toHaveBeenCalled()
    expect(onOpenChange).toHaveBeenCalledWith(false)

    await userEvent.click(screen.getByRole('button', { name: /continue to payment/i }))
    expect(onConfirm).toHaveBeenCalledTimes(1)
  })
})
