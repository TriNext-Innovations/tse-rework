import { MedusaRequest, MedusaResponse } from '@medusajs/framework/http'
import { getOrdersListWorkflow } from '@medusajs/medusa/core-flows'
import {
  isDateString,
  previousRange,
  rangeBounds,
  sastDate,
  summariseSales,
  type SalesOrder,
} from '../../../lib/sales-overview'

// Computed totals (total, summary, item totals) only come out right through the
// order-list workflow the Admin itself uses; query.graph returns them as 0.
const FIELDS = [
  'id',
  'created_at',
  'status',
  'payment_status',
  'total',
  'summary',
  'items.*',
  'shipping_methods.name',
]
const PAGE = 200
const MAX_DAYS = 3 * 366

/**
 * GET /admin/sales-overview?from=YYYY-MM-DD&to=YYYY-MM-DD — revenue, orders and
 * top products for the Admin Sales page. Dates are SAST and inclusive; the
 * response also carries the same-length period before, for comparison.
 * Admin-authenticated (everything under /admin is).
 */
export async function GET(req: MedusaRequest, res: MedusaResponse) {
  const today = sastDate(new Date())
  const from = req.query.from ?? today
  const to = req.query.to ?? today
  if (!isDateString(from) || !isDateString(to) || from > to) {
    return res.status(400).json({ message: 'from and to must be dates (YYYY-MM-DD), from on or before to' })
  }
  const range = { from, to }
  const days = (Date.parse(to) - Date.parse(from)) / 86_400_000 + 1
  if (days > MAX_DAYS) {
    return res.status(400).json({ message: 'Range is limited to three years' })
  }

  const start = rangeBounds(previousRange(range)).start
  const end = rangeBounds(range).end

  const orders: SalesOrder[] = []
  for (let skip = 0; ; skip += PAGE) {
    const { result } = await getOrdersListWorkflow(req.scope).run({
      input: {
        fields: FIELDS,
        variables: {
          filters: { is_draft_order: false, created_at: { $gte: start, $lt: end } },
          skip,
          take: PAGE,
          order: { created_at: 'ASC' },
        },
      },
    })
    const rows = (Array.isArray(result) ? result : (result as { rows: unknown[] }).rows) as SalesOrder[]
    orders.push(...rows)
    if (rows.length < PAGE) break
  }

  return res.json(summariseSales(orders, range))
}
