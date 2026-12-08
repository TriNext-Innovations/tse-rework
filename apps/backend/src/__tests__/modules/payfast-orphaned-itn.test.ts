import crypto from 'crypto'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { ContainerRegistrationKeys } from '@medusajs/framework/utils'

vi.mock('../../lib/email', () => ({
  emailConfigured: () => true,
  salesEmail: () => 'sales@example.test',
  salesCc: () => [],
  sendEmail: vi.fn(async () => {}),
}))
vi.mock('../../lib/sentry', () => ({ Sentry: { captureMessage: vi.fn() } }))

import PayfastProviderService from '../../modules/payfast/service'
import { sendEmail } from '../../lib/email'
import { Sentry } from '../../lib/sentry'

const OPTIONS = { merchantId: '10000100', merchantKey: 'key', passphrase: 'secret' }

// Same encoding PayFast (and the provider) use for the MD5 signature.
function sign(params: Record<string, string>): string {
  const enc = (v: string) => encodeURIComponent(v).replace(/%20/g, '+')
  const query = Object.entries(params).map(([k, v]) => `${k}=${enc(v)}`).join('&')
  return crypto.createHash('md5').update(`${query}&passphrase=${enc(OPTIONS.passphrase)}`).digest('hex')
}

function itn(sessionId: string): Record<string, string> {
  const body: Record<string, string> = {
    m_payment_id: sessionId,
    pf_payment_id: '987654',
    payment_status: 'COMPLETE',
    amount_gross: '950.00',
    name_first: 'Test',
    name_last: 'Buyer',
    email_address: 'buyer@example.test',
    merchant_id: OPTIONS.merchantId,
  }
  return { ...body, signature: sign(body) }
}

// Minimal knex stand-in: payment_session lookups hit `liveSessions`, everything
// else (the payfast_session_status upsert) succeeds silently.
function fakePg(liveSessions: string[]) {
  return {
    raw: vi.fn(async (sql: string, bindings: string[]) => {
      if (sql.includes('FROM payment_session')) {
        return { rows: liveSessions.includes(bindings[0] ?? '') ? [{ '?column?': 1 }] : [] }
      }
      return { rows: [] }
    }),
  }
}

function provider(liveSessions: string[]) {
  const logger = { error: vi.fn(), warn: vi.fn(), info: vi.fn() }
  const container = {
    [ContainerRegistrationKeys.PG_CONNECTION]: fakePg(liveSessions),
    [ContainerRegistrationKeys.LOGGER]: logger,
  }
  return { service: new PayfastProviderService(container, OPTIONS), logger }
}

beforeEach(() => vi.clearAllMocks())
afterEach(() => vi.clearAllMocks())

describe('PayFast ITN for a session Medusa no longer has (#611)', () => {
  it('alerts the sales inbox, Bugsink and the log when the paid session is gone', async () => {
    const { service, logger } = provider([])

    const res = await service.getWebhookActionAndData({ data: itn('payses_gone'), headers: {} } as any)

    expect(res.action).toBe('captured')
    expect(logger.error).toHaveBeenCalledWith(expect.stringContaining('PAID BUT NO ORDER'))
    expect(Sentry.captureMessage).toHaveBeenCalledOnce()
    expect(sendEmail).toHaveBeenCalledOnce()
    const mail = vi.mocked(sendEmail).mock.calls[0]![0]
    expect(mail.to).toBe('sales@example.test')
    expect(mail.subject).toContain('R950.00')
    expect(mail.html).toContain('payses_gone')
    expect(mail.html).toContain('987654')
  })

  it('stays quiet for a normal payment whose session still exists', async () => {
    const { service, logger } = provider(['payses_live'])

    const res = await service.getWebhookActionAndData({ data: itn('payses_live'), headers: {} } as any)

    expect(res.action).toBe('captured')
    expect(logger.error).not.toHaveBeenCalled()
    expect(sendEmail).not.toHaveBeenCalled()
    expect(Sentry.captureMessage).not.toHaveBeenCalled()
  })

  it('does not alert on an ITN that fails signature verification', async () => {
    const { service } = provider([])
    const forged = { ...itn('payses_gone'), amount_gross: '1.00' }

    const res = await service.getWebhookActionAndData({ data: forged, headers: {} } as any)

    expect(res.action).toBe('failed')
    expect(sendEmail).not.toHaveBeenCalled()
  })
})
