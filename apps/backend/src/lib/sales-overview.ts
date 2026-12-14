// Sales overview for the Admin "Sales" page: revenue, orders and top products
// over a date range, compared with the period just before it.
//
// Revenue is money actually received: captured payments minus refunds, VAT and
// delivery included. Orders that were never paid count as "awaiting payment",
// never as revenue. Cancelled orders are left out entirely.
//
// Dates are South African (UTC+2, no daylight saving), so a fixed offset is
// exact: an order placed at 23:30 on the 1st counts on the 1st.

export const SAST_OFFSET_MS = 2 * 60 * 60 * 1000
const DAY_MS = 24 * 60 * 60 * 1000

export type SalesOrderItem = {
  product_id?: string | null
  product_title?: string | null
  quantity?: number | null
  total?: number | null
}

export type SalesOrder = {
  id: string
  created_at: string | Date
  status?: string | null
  payment_status?: string | null
  total?: number | null
  summary?: { paid_total?: number | null; refunded_total?: number | null } | null
  items?: SalesOrderItem[] | null
  shipping_methods?: Array<{ name?: string | null }> | null
}

export type SalesRange = { from: string; to: string } // YYYY-MM-DD, inclusive, SAST

export type Totals = {
  revenue: number
  orders: number
  average_order: number
  items_sold: number
  refunds: number
}

export type SalesOverview = {
  range: SalesRange
  previous_range: SalesRange
  bucket: 'day' | 'month'
  current: Totals
  previous: Totals
  series: Array<{ key: string; revenue: number; orders: number }>
  top_products: Array<{ product_id: string | null; title: string; quantity: number; sales: number }>
  delivery: Array<{ name: string; orders: number }>
  awaiting_payment: { orders: number; value: number }
}

const PAID_STATUSES = new Set([
  'captured',
  'partially_captured',
  'partially_refunded',
  'refunded',
])

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/

export function isDateString(value: unknown): value is string {
  if (typeof value !== 'string' || !DATE_RE.test(value)) return false
  const d = new Date(`${value}T00:00:00Z`)
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === value
}

/** Start of a SAST calendar day, as a UTC instant. */
export function sastDayStart(date: string): Date {
  return new Date(Date.parse(`${date}T00:00:00Z`) - SAST_OFFSET_MS)
}

/** The SAST calendar date (YYYY-MM-DD) an instant falls on. */
export function sastDate(at: string | Date): string {
  const t = typeof at === 'string' ? Date.parse(at) : at.getTime()
  return new Date(t + SAST_OFFSET_MS).toISOString().slice(0, 10)
}

function addDays(date: string, days: number): string {
  return new Date(Date.parse(`${date}T00:00:00Z`) + days * DAY_MS).toISOString().slice(0, 10)
}

function daysInclusive(range: SalesRange): number {
  return Math.round((Date.parse(`${range.to}T00:00:00Z`) - Date.parse(`${range.from}T00:00:00Z`)) / DAY_MS) + 1
}

/** The same number of days immediately before `range`. */
export function previousRange(range: SalesRange): SalesRange {
  const days = daysInclusive(range)
  return { from: addDays(range.from, -days), to: addDays(range.from, -1) }
}

/** UTC instants [start, end) covering a SAST date range. */
export function rangeBounds(range: SalesRange): { start: Date; end: Date } {
  return { start: sastDayStart(range.from), end: sastDayStart(addDays(range.to, 1)) }
}

function num(value: unknown): number {
  const n = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(n) ? n : 0
}

/** Money received for an order, net of refunds. */
export function orderRevenue(order: SalesOrder): number {
  const paid = order.summary?.paid_total
  if (paid != null) return num(paid) - num(order.summary?.refunded_total)
  // No summary on the row: fall back to the order total when payment says it was taken.
  return PAID_STATUSES.has(order.payment_status ?? '') ? num(order.total) : 0
}

export function isPaid(order: SalesOrder): boolean {
  if (order.status === 'canceled') return false
  if (num(order.summary?.paid_total) > 0) return true
  return PAID_STATUSES.has(order.payment_status ?? '')
}

function round2(n: number): number {
  return Math.round(n * 100) / 100
}

function totalsFor(orders: SalesOrder[]): Totals {
  let revenue = 0
  let refunds = 0
  let itemsSold = 0
  let count = 0
  for (const o of orders) {
    if (!isPaid(o)) continue
    count += 1
    revenue += orderRevenue(o)
    refunds += num(o.summary?.refunded_total)
    for (const item of o.items ?? []) itemsSold += num(item.quantity)
  }
  return {
    revenue: round2(revenue),
    orders: count,
    average_order: count ? round2(revenue / count) : 0,
    items_sold: itemsSold,
    refunds: round2(refunds),
  }
}

function inRange(order: SalesOrder, range: SalesRange): boolean {
  const day = sastDate(order.created_at)
  return day >= range.from && day <= range.to
}

/** Daily buckets up to ~2 months, monthly beyond that. */
export function bucketFor(range: SalesRange): 'day' | 'month' {
  return daysInclusive(range) <= 62 ? 'day' : 'month'
}

function bucketKeys(range: SalesRange, bucket: 'day' | 'month'): string[] {
  const keys: string[] = []
  if (bucket === 'day') {
    for (let d = range.from; d <= range.to; d = addDays(d, 1)) keys.push(d)
    return keys
  }
  let y = Number(range.from.slice(0, 4))
  let m = Number(range.from.slice(5, 7))
  const last = range.to.slice(0, 7)
  for (;;) {
    const key = `${y}-${String(m).padStart(2, '0')}`
    keys.push(key)
    if (key >= last) break
    m += 1
    if (m > 12) {
      m = 1
      y += 1
    }
  }
  return keys
}

export function summariseSales(orders: SalesOrder[], range: SalesRange): SalesOverview {
  const prev = previousRange(range)
  const current = orders.filter((o) => inRange(o, range))
  const before = orders.filter((o) => inRange(o, prev))
  const paid = current.filter(isPaid)

  const bucket = bucketFor(range)
  const series = new Map(bucketKeys(range, bucket).map((k) => [k, { key: k, revenue: 0, orders: 0 }]))
  for (const o of paid) {
    const day = sastDate(o.created_at)
    const point = series.get(bucket === 'day' ? day : day.slice(0, 7))
    if (!point) continue
    point.revenue += orderRevenue(o)
    point.orders += 1
  }

  const products = new Map<string, { product_id: string | null; title: string; quantity: number; sales: number }>()
  for (const o of paid) {
    for (const item of o.items ?? []) {
      const key = item.product_id ?? `title:${item.product_title ?? 'Unknown'}`
      const row = products.get(key) ?? {
        product_id: item.product_id ?? null,
        title: item.product_title ?? 'Unknown product',
        quantity: 0,
        sales: 0,
      }
      row.quantity += num(item.quantity)
      row.sales += num(item.total)
      products.set(key, row)
    }
  }

  const delivery = new Map<string, number>()
  for (const o of paid) {
    const name = o.shipping_methods?.[0]?.name ?? 'No delivery method'
    delivery.set(name, (delivery.get(name) ?? 0) + 1)
  }

  const awaiting = current.filter((o) => o.status !== 'canceled' && !isPaid(o))

  return {
    range,
    previous_range: prev,
    bucket,
    current: totalsFor(current),
    previous: totalsFor(before),
    series: [...series.values()].map((p) => ({ ...p, revenue: round2(p.revenue) })),
    top_products: [...products.values()]
      .map((p) => ({ ...p, sales: round2(p.sales) }))
      .sort((a, b) => b.sales - a.sales || b.quantity - a.quantity)
      .slice(0, 10),
    delivery: [...delivery.entries()]
      .map(([name, count]) => ({ name, orders: count }))
      .sort((a, b) => b.orders - a.orders),
    awaiting_payment: {
      orders: awaiting.length,
      value: round2(awaiting.reduce((sum, o) => sum + num(o.total), 0)),
    },
  }
}
