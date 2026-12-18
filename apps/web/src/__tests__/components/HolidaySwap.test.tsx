import { describe, it, expect } from 'vitest'
import { render } from '@testing-library/react'
import React from 'react'
import { HolidaySwap } from '@/components/HolidaySwap'

describe('HolidaySwap', () => {
  it('renders both versions, each tagged for the CSS switch on html[data-holiday]', () => {
    const { container } = render(<p><HolidaySwap normal="Next-day delivery" holiday="Ships from 5 Jan" /></p>)
    expect(container.querySelector('.holiday-hide')?.textContent).toBe('Next-day delivery')
    expect(container.querySelector('.holiday-only-inline')?.textContent).toBe('Ships from 5 Jan')
  })
})
