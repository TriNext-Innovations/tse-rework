import { describe, expect, it } from 'vitest'
// UpdateProduct is the schema the Admin route wraps (AdminUpdateProduct adds
// additional_data). The dist path is what the pnpm patch edits; the export map does
// not expose validators, so resolve the file directly.
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const medusaRoot = require.resolve('@medusajs/medusa/package.json').replace(/package\.json$/, '')
const { UpdateProduct } = require(`${medusaRoot}dist/api/admin/products/validators.js`)

// Medusa 2.17.2 shipped `options: z.any().superRefine(...)` without
// .optional(), so every Admin product save failed with "Field 'options' is
// required". patches/@medusajs__medusa@2.17.2.patch adds .optional(); upstream
// has it from a later release. If this fails after an upgrade or lockfile
// change, the patch was dropped without the upstream fix.
describe('Admin product update validator (patched)', () => {
  it('accepts the Admin edit form payload, which has no options key', () => {
    const result = UpdateProduct.safeParse({
      title: 'Canon 075',
      discountable: true,
      handle: 'canon-075',
      status: 'published',
      subtitle: null,
      material: null,
      description: null,
    })
    expect(result.success).toBe(true)
  })

  it('accepts a status-only update', () => {
    expect(UpdateProduct.safeParse({ status: 'draft' }).success).toBe(true)
  })

  it('still rejects the removed options property', () => {
    const result = UpdateProduct.safeParse({ options: [{ title: 'Colour', values: ['Black'] }] })
    expect(result.success).toBe(false)
  })
})
