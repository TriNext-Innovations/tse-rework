import { describe, expect, it } from 'vitest'
import {
  isDateString,
  previousRange,
  rangeBounds,
  sastDate,
  summariseSales,
  type SalesOrder,
} from '../../lib/sales-overview'

const paid = (over: Partial<SalesOrder> & { id: string; created_at: string }): SalesOrder => ({
  status: 'pending',
  payment_status: 'captured',
  total: 100,
  summary: { paid_total: 100, refunded_total: 0 },
  items: [{ product_id: 'prod_a', product_title: 'HP 123', quantity: 1, total: 100 }],
  shipping_methods: [{ name: 'The Courier Guy — Economy' }],
  ...over,
})

describe('dates', () => {
  it('puts a late-evening SAST order on its own SAST day', () => {
    // 22:30 UTC on 1 Dec = 00:30 SAST on 2 Dec
    expect(sastDate('2026-12-01T22:30:00Z')).toBe('2026-12-02')
    expect(sastDate('2026-12-01T21:59:59Z')).toBe('2026-12-01')
  })

  it('bounds a SAST range in UTC', () => {
    const { start, end } = rangeBounds({ from: '2026-12-01', to: '2026-12-01' })
    expect(start.toISOString()).toBe('2026-11-30T22:00:00.000Z')
    expect(end.toISOString()).toBe('2026-12-01T22:00:00.000Z')
  })

  it('compares with the same number of days just before', () => {
    expect(previousRange({ from: '2026-12-01', to: '2026-12-31' })).toEqual({ from: '2026-10-31', to: '2026-11-30' })
    expect(previousRange({ from: '2026-12-14', to: '2026-12-14' })).toEqual({ from: '2026-12-13', to: '2026-12-13' })
  })

  it('validates date strings', () => {
    expect(isDateString('2026-12-14')).toBe(true)
    expect(isDateString('2026-02-30')).toBe(false)
    expect(isDateString('14/12/2026')).toBe(false)
    expect(isDateString(undefined)).toBe(false)
  })
})

describe('summariseSales', () => {
  const range = { from: '2026-12-01', to: '2026-12-03' }

  it('counts money received net of refunds, and ignores unpaid and cancelled orders', () => {
    const s = summariseSales(
      [
        paid({ id: 'a', created_at: '2026-12-01T08:00:00Z', summary: { paid_total: 1050, refunded_total: 0 }, items: [{ product_id: 'p1', product_title: 'Brother TN 277', quantity: 2, total: 900 }] }),
        paid({ id: 'b', created_at: '2026-12-02T08:00:00Z', summary: { paid_total: 500, refunded_total: 200 } }),
        paid({ id: 'c', created_at: '2026-12-02T09:00:00Z', payment_status: 'authorized', summary: { paid_total: 0, refunded_total: 0 }, total: 750 }),
        paid({ id: 'd', created_at: '2026-12-03T09:00:00Z', status: 'canceled', summary: { paid_total: 300, refunded_total: 300 } }),
      ],
      range,
    )
    expect(s.current.revenue).toBe(1350)
    expect(s.current.orders).toBe(2)
    expect(s.current.average_order).toBe(675)
    expect(s.current.items_sold).toBe(3)
    expect(s.current.refunds).toBe(200)
    expect(s.awaiting_payment).toEqual({ orders: 1, value: 750 })
  })

  it('fills every day of the range, including empty ones', () => {
    const s = summariseSales([paid({ id: 'a', created_at: '2026-12-02T10:00:00Z' })], range)
    expect(s.bucket).toBe('day')
    expect(s.series).toEqual([
      { key: '2026-12-01', revenue: 0, orders: 0 },
      { key: '2026-12-02', revenue: 100, orders: 1 },
      { key: '2026-12-03', revenue: 0, orders: 0 },
    ])
  })

  it('switches to monthly buckets for long ranges', () => {
    const s = summariseSales(
      [paid({ id: 'a', created_at: '2026-03-10T10:00:00Z' }), paid({ id: 'b', created_at: '2026-03-20T10:00:00Z' })],
      { from: '2026-01-01', to: '2026-12-31' },
    )
    expect(s.bucket).toBe('month')
    expect(s.series).toHaveLength(12)
    expect(s.series[2]).toEqual({ key: '2026-03', revenue: 200, orders: 2 })
  })

  it('reports the previous period separately', () => {
    const s = summariseSales(
      [paid({ id: 'old', created_at: '2026-11-29T10:00:00Z' }), paid({ id: 'new', created_at: '2026-12-01T10:00:00Z' })],
      range,
    )
    expect(s.previous_range).toEqual({ from: '2026-11-28', to: '2026-11-30' })
    expect(s.previous.revenue).toBe(100)
    expect(s.current.revenue).toBe(100)
  })

  it('ranks products by sales and counts delivery methods', () => {
    const s = summariseSales(
      [
        paid({ id: 'a', created_at: '2026-12-01T10:00:00Z', items: [{ product_id: 'p1', product_title: 'HP 123', quantity: 1, total: 100 }] }),
        paid({
          id: 'b',
          created_at: '2026-12-01T11:00:00Z',
          shipping_methods: [{ name: 'Collect from Kya Sands Warehouse' }],
          items: [
            { product_id: 'p2', product_title: 'Canon 075', quantity: 3, total: 600 },
            { product_id: 'p1', product_title: 'HP 123', quantity: 1, total: 100 },
          ],
        }),
      ],
      range,
    )
    expect(s.top_products.map((p) => [p.title, p.quantity, p.sales])).toEqual([
      ['Canon 075', 3, 600],
      ['HP 123', 2, 200],
    ])
    expect(s.delivery).toEqual([
      { name: 'The Courier Guy — Economy', orders: 1 },
      { name: 'Collect from Kya Sands Warehouse', orders: 1 },
    ])
  })
})
