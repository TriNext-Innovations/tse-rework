import { describe, it, expect, vi, afterEach } from 'vitest'
import { initPayfastSession } from '@/lib/checkout-cart'

// #611: every POST to /payment-sessions replaces the collection's previous
// session, so a double-click on "Pay" used to send the buyer to PayFast with a
// session Medusa had already deleted — the payment landed, the order never did.

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
}

function mockMedusa() {
  let sessions = 0
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.endsWith('/payment-sessions')) {
      sessions += 1
      const id = `payses_${sessions}`
      return json({
        payment_collection: {
          payment_sessions: [
            {
              provider_id: 'pp_payfast_payfast',
              data: { url: 'https://www.payfast.co.za/eng/process', params: { m_payment_id: id } },
            },
          ],
        },
      })
    }
    return json({ payment_collection: { id: 'pay_col_1' } })
  })
  vi.stubGlobal('fetch', fetchMock)
  return { fetchMock, sessionPosts: () => sessions }
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('initPayfastSession', () => {
  it('creates one PayFast session when called twice concurrently for the same cart', async () => {
    const { sessionPosts } = mockMedusa()

    const [a, b] = await Promise.all([initPayfastSession('cart_1'), initPayfastSession('cart_1')])

    expect(sessionPosts()).toBe(1)
    expect(a.params.m_payment_id).toBe('payses_1')
    expect(b.params.m_payment_id).toBe('payses_1')
  })

  it('starts a fresh session once the previous call has settled', async () => {
    const { sessionPosts } = mockMedusa()

    await initPayfastSession('cart_1')
    const second = await initPayfastSession('cart_1')

    expect(sessionPosts()).toBe(2)
    expect(second.params.m_payment_id).toBe('payses_2')
  })

  it('lets a retry through after a failed attempt', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('boom', { status: 500 })))
    await expect(initPayfastSession('cart_1')).rejects.toThrow(/failed \(500\)/)

    const { sessionPosts } = mockMedusa()
    await initPayfastSession('cart_1')
    expect(sessionPosts()).toBe(1)
  })
})
