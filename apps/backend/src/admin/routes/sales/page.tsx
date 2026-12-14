import { defineRouteConfig } from '@medusajs/admin-sdk'
import { ChartBar } from '@medusajs/icons'
import { Container, Heading, Select, Table, Text } from '@medusajs/ui'
import { useEffect, useMemo, useRef, useState } from 'react'

// Admin "Sales" page: revenue, orders and top products for a date range,
// compared with the period before. Data: GET /admin/sales-overview.

type Totals = { revenue: number; orders: number; average_order: number; items_sold: number; refunds: number }
type Overview = {
  range: { from: string; to: string }
  previous_range: { from: string; to: string }
  bucket: 'day' | 'month'
  current: Totals
  previous: Totals
  series: Array<{ key: string; revenue: number; orders: number }>
  top_products: Array<{ product_id: string | null; title: string; quantity: number; sales: number }>
  delivery: Array<{ name: string; orders: number }>
  awaiting_payment: { orders: number; value: number }
}

const SAST_OFFSET_MS = 2 * 60 * 60 * 1000
const todaySast = () => new Date(Date.now() + SAST_OFFSET_MS).toISOString().slice(0, 10)
const shift = (date: string, days: number) =>
  new Date(Date.parse(`${date}T00:00:00Z`) + days * 86_400_000).toISOString().slice(0, 10)

const PRESETS: Array<{ value: string; label: string; range: () => { from: string; to: string } }> = [
  { value: 'today', label: 'Today', range: () => ({ from: todaySast(), to: todaySast() }) },
  { value: '7d', label: 'Last 7 days', range: () => ({ from: shift(todaySast(), -6), to: todaySast() }) },
  { value: '30d', label: 'Last 30 days', range: () => ({ from: shift(todaySast(), -29), to: todaySast() }) },
  { value: 'month', label: 'This month', range: () => ({ from: `${todaySast().slice(0, 7)}-01`, to: todaySast() }) },
  {
    value: 'last-month',
    label: 'Last month',
    range: () => {
      const end = shift(`${todaySast().slice(0, 7)}-01`, -1)
      return { from: `${end.slice(0, 7)}-01`, to: end }
    },
  },
  { value: 'year', label: 'This year', range: () => ({ from: `${todaySast().slice(0, 4)}-01-01`, to: todaySast() }) },
  { value: '12m', label: 'Last 12 months', range: () => ({ from: shift(todaySast(), -364), to: todaySast() }) },
]

const rand = new Intl.NumberFormat('en-ZA', { style: 'currency', currency: 'ZAR', maximumFractionDigits: 0 })
const randExact = new Intl.NumberFormat('en-ZA', { style: 'currency', currency: 'ZAR' })
const count = new Intl.NumberFormat('en-ZA')

function formatKey(key: string, bucket: 'day' | 'month', long = false) {
  if (bucket === 'month') {
    return new Date(`${key}-01T00:00:00Z`).toLocaleDateString('en-ZA', { month: long ? 'long' : 'short', year: 'numeric', timeZone: 'UTC' })
  }
  return new Date(`${key}T00:00:00Z`).toLocaleDateString('en-ZA', {
    day: 'numeric',
    month: 'short',
    ...(long ? { weekday: 'short', year: 'numeric' } : {}),
    timeZone: 'UTC',
  })
}

function formatRange(r: { from: string; to: string }) {
  const f = (d: string) => new Date(`${d}T00:00:00Z`).toLocaleDateString('en-ZA', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
  return r.from === r.to ? f(r.from) : `${f(r.from)} – ${f(r.to)}`
}

function Delta({ now, before }: { now: number; before: number }) {
  if (before === 0) {
    return <Text size="xsmall" className="text-ui-fg-muted">{now === 0 ? 'No change' : 'None in previous period'}</Text>
  }
  const pct = Math.round(((now - before) / before) * 100)
  const arrow = pct > 0 ? '↑' : pct < 0 ? '↓' : '→'
  return (
    <Text size="xsmall" className="text-ui-fg-subtle">
      {arrow} {Math.abs(pct)}% vs previous period
    </Text>
  )
}

function Stat({ label, value, now, before }: { label: string; value: string; now: number; before: number }) {
  return (
    <div className="flex flex-col gap-y-1 px-6 py-4">
      <Text size="small" className="text-ui-fg-subtle">{label}</Text>
      <Text size="xlarge" weight="plus" className="text-ui-fg-base tabular-nums">{value}</Text>
      <Delta now={now} before={before} />
    </div>
  )
}

// The backend tsconfig carries Node types only (no DOM lib); type the one
// browser API this page needs instead of widening the whole project.
type SizeObserver = { observe(el: object): void; disconnect(): void }
const ResizeObserverCtor = (
  globalThis as unknown as {
    ResizeObserver: new (cb: (entries: Array<{ contentRect: { width: number } }>) => void) => SizeObserver
  }
).ResizeObserver

/** Single-series revenue bars with a hover tooltip. */
function RevenueChart({ data }: { data: Overview }) {
  const [hover, setHover] = useState<number | null>(null)
  // Draw at the container's real width so axis text stays at its true size.
  const box = useRef<HTMLDivElement>(null)
  const [W, setW] = useState(720)
  useEffect(() => {
    const el = box.current
    if (!el) return
    const ro = new ResizeObserverCtor((entries) => {
      const width = entries[0]?.contentRect.width
      if (width) setW(Math.max(320, Math.round(width)))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  const points = data.series
  const max = Math.max(...points.map((p) => p.revenue), 0)
  // A rounded axis maximum so the gridlines land on readable numbers.
  const step = max <= 0 ? 1 : Math.pow(10, Math.floor(Math.log10(max)))
  const top = max <= 0 ? 1000 : Math.ceil(max / step) * step
  const H = 220
  const padL = 56
  const padB = 24
  const plotW = W - padL
  const plotH = H - padB - 8
  const slot = plotW / Math.max(points.length, 1)
  const barW = Math.max(2, Math.min(32, slot - 2))
  const labelEvery = Math.ceil(points.length / 8)
  const grid = [0, 0.5, 1].map((f) => f * top)

  if (max <= 0) {
    return (
      <div ref={box} className="flex h-[220px] items-center justify-center">
        <Text size="small" className="text-ui-fg-muted">No paid orders in this period.</Text>
      </div>
    )
  }

  const hovered = hover != null ? points[hover] : null
  return (
    <div ref={box} className="relative">
      <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} className="block" role="img" aria-label="Revenue per period">
        {grid.map((g) => {
          const y = 8 + plotH - (g / top) * plotH
          return (
            <g key={g}>
              <line x1={padL} x2={W} y1={y} y2={y} className="stroke-ui-border-base" strokeWidth={1} />
              <text x={padL - 8} y={y + 4} textAnchor="end" className="fill-ui-fg-muted" fontSize={11}>
                {rand.format(g)}
              </text>
            </g>
          )
        })}
        {points.map((p, i) => {
          const h = (p.revenue / top) * plotH
          const x = padL + i * slot + (slot - barW) / 2
          const y = 8 + plotH - h
          const r = Math.min(4, barW / 2, h)
          return (
            <g key={p.key} onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)}>
              {/* Hit target: the full slot height, wider than the bar */}
              <rect x={padL + i * slot} y={8} width={slot} height={plotH} fill="transparent" />
              {h > 0 && (
                <path
                  d={`M${x},${y + h} V${y + r} Q${x},${y} ${x + r},${y} H${x + barW - r} Q${x + barW},${y} ${x + barW},${y + r} V${y + h} Z`}
                  className={hover === i ? 'fill-ui-fg-interactive-hover' : 'fill-ui-fg-interactive'}
                />
              )}
              {i % labelEvery === 0 && (
                <text x={padL + i * slot + slot / 2} y={H - 6} textAnchor="middle" className="fill-ui-fg-muted" fontSize={11}>
                  {formatKey(p.key, data.bucket)}
                </text>
              )}
              <title>{`${formatKey(p.key, data.bucket, true)}: ${randExact.format(p.revenue)}, ${p.orders} order${p.orders === 1 ? '' : 's'}`}</title>
            </g>
          )
        })}
      </svg>
      {hovered && hover != null && (
        <div
          className="pointer-events-none absolute top-0 rounded-md border border-ui-border-base bg-ui-bg-base px-3 py-2 shadow-elevation-tooltip"
          style={{ left: `${((padL + hover * slot + slot / 2) / W) * 100}%`, transform: 'translateX(-50%)' }}
        >
          <Text size="xsmall" className="text-ui-fg-subtle">{formatKey(hovered.key, data.bucket, true)}</Text>
          <Text size="small" weight="plus" className="text-ui-fg-base tabular-nums">{randExact.format(hovered.revenue)}</Text>
          <Text size="xsmall" className="text-ui-fg-subtle">
            {hovered.orders} order{hovered.orders === 1 ? '' : 's'}
          </Text>
        </div>
      )}
    </div>
  )
}

const SalesPage = () => {
  const [preset, setPreset] = useState('30d')
  const range = useMemo(() => PRESETS.find((p) => p.value === preset)!.range(), [preset])
  const [data, setData] = useState<Overview | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError(null)
    fetch(`/admin/sales-overview?from=${range.from}&to=${range.to}`, { credentials: 'include' })
      .then(async (r) => {
        if (!r.ok) {
          const body = (await r.json().catch(() => null)) as { message?: string } | null
          throw new Error(body?.message ?? `Request failed (${r.status})`)
        }
        return r.json() as Promise<Overview>
      })
      .then((d) => !cancelled && setData(d))
      .catch((e: Error) => !cancelled && setError(e.message))
      .finally(() => !cancelled && setLoading(false))
    return () => {
      cancelled = true
    }
  }, [range.from, range.to])

  return (
    <div className="flex flex-col gap-y-3">
      <Container className="divide-y p-0">
        <div className="flex items-center justify-between px-6 py-4">
          <div>
            <Heading level="h1">Sales</Heading>
            <Text size="small" className="text-ui-fg-subtle">
              {formatRange(range)}
              {data && ` · compared with ${formatRange(data.previous_range)}`}
            </Text>
          </div>
          <div className="w-[180px]">
            <Select value={preset} onValueChange={setPreset}>
              <Select.Trigger>
                <Select.Value />
              </Select.Trigger>
              <Select.Content>
                {PRESETS.map((p) => (
                  <Select.Item key={p.value} value={p.value}>
                    {p.label}
                  </Select.Item>
                ))}
              </Select.Content>
            </Select>
          </div>
        </div>

        {error && (
          <div className="px-6 py-4">
            <Text size="small" className="text-ui-fg-error">Could not load sales: {error}</Text>
          </div>
        )}

        {data && (
          <div className={`grid grid-cols-2 divide-x lg:grid-cols-4 ${loading ? 'opacity-50' : ''}`}>
            <Stat label="Revenue" value={rand.format(data.current.revenue)} now={data.current.revenue} before={data.previous.revenue} />
            <Stat label="Paid orders" value={count.format(data.current.orders)} now={data.current.orders} before={data.previous.orders} />
            <Stat
              label="Average order"
              value={rand.format(data.current.average_order)}
              now={data.current.average_order}
              before={data.previous.average_order}
            />
            <Stat label="Items sold" value={count.format(data.current.items_sold)} now={data.current.items_sold} before={data.previous.items_sold} />
          </div>
        )}

        {data && (
          <div className={`px-6 py-4 ${loading ? 'opacity-50' : ''}`}>
            <Text size="small" weight="plus" className="mb-2 text-ui-fg-base">
              Revenue per {data.bucket === 'day' ? 'day' : 'month'}
            </Text>
            <RevenueChart data={data} />
          </div>
        )}

        {!data && loading && (
          <div className="px-6 py-10">
            <Text size="small" className="text-ui-fg-muted">Loading…</Text>
          </div>
        )}

        {data && (data.current.refunds > 0 || data.awaiting_payment.orders > 0) && (
          <div className="flex flex-wrap gap-x-8 gap-y-1 px-6 py-3">
            {data.current.refunds > 0 && (
              <Text size="small" className="text-ui-fg-subtle">
                Refunded: <span className="text-ui-fg-base tabular-nums">{randExact.format(data.current.refunds)}</span> (already taken off revenue)
              </Text>
            )}
            {data.awaiting_payment.orders > 0 && (
              <Text size="small" className="text-ui-fg-subtle">
                Awaiting payment: <span className="text-ui-fg-base tabular-nums">{data.awaiting_payment.orders}</span> order
                {data.awaiting_payment.orders === 1 ? '' : 's'} worth{' '}
                <span className="text-ui-fg-base tabular-nums">{randExact.format(data.awaiting_payment.value)}</span> (not in revenue)
              </Text>
            )}
          </div>
        )}
      </Container>

      {data && (
        <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
          <Container className="p-0 lg:col-span-2">
            <div className="px-6 py-4">
              <Heading level="h2">Top products</Heading>
            </div>
            <Table>
              <Table.Header>
                <Table.Row>
                  <Table.HeaderCell>Product</Table.HeaderCell>
                  <Table.HeaderCell className="text-right">Units</Table.HeaderCell>
                  <Table.HeaderCell className="text-right">Sales</Table.HeaderCell>
                </Table.Row>
              </Table.Header>
              <Table.Body>
                {data.top_products.length === 0 && (
                  <Table.Row>
                    <td colSpan={3} className="text-ui-fg-muted txt-compact-small px-6 py-3">No sales in this period.</td>
                  </Table.Row>
                )}
                {data.top_products.map((p) => (
                  <Table.Row key={p.product_id ?? p.title}>
                    <Table.Cell>
                      {p.product_id ? (
                        <a href={`/app/products/${p.product_id}`} className="text-ui-fg-interactive hover:text-ui-fg-interactive-hover">
                          {p.title}
                        </a>
                      ) : (
                        p.title
                      )}
                    </Table.Cell>
                    <Table.Cell className="text-right tabular-nums">{count.format(p.quantity)}</Table.Cell>
                    <Table.Cell className="text-right tabular-nums">{randExact.format(p.sales)}</Table.Cell>
                  </Table.Row>
                ))}
              </Table.Body>
            </Table>
          </Container>

          <Container className="p-0">
            <div className="px-6 py-4">
              <Heading level="h2">Delivery</Heading>
            </div>
            <Table>
              <Table.Header>
                <Table.Row>
                  <Table.HeaderCell>Method</Table.HeaderCell>
                  <Table.HeaderCell className="text-right">Orders</Table.HeaderCell>
                </Table.Row>
              </Table.Header>
              <Table.Body>
                {data.delivery.length === 0 && (
                  <Table.Row>
                    <td colSpan={2} className="text-ui-fg-muted txt-compact-small px-6 py-3">No paid orders.</td>
                  </Table.Row>
                )}
                {data.delivery.map((d) => (
                  <Table.Row key={d.name}>
                    <Table.Cell>{d.name}</Table.Cell>
                    <Table.Cell className="text-right tabular-nums">{d.orders}</Table.Cell>
                  </Table.Row>
                ))}
              </Table.Body>
            </Table>
          </Container>
        </div>
      )}

      <Text size="xsmall" className="px-1 text-ui-fg-muted">
        Revenue is payments received minus refunds, including VAT and delivery. Orders count on the day they were
        placed (SA time). Product sales are line totals, before any refunds.
      </Text>
    </div>
  )
}

export const config = defineRouteConfig({
  label: 'Sales',
  icon: ChartBar,
})

export default SalesPage
