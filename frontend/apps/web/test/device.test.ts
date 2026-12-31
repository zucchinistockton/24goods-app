import { describe, expect, it } from 'vitest'
import { onPhone } from '../src/lib/device'

const MAC = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'

describe('the phone notice of the sign-in sheet', () => {
  it('knows phones and tablets, an iPad that says it is a Mac included', () => {
    expect(onPhone({ userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1' })).toBe(true)
    expect(onPhone({ userAgent: 'Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/143.0.0.0 Mobile Safari/537.36' })).toBe(true)
    expect(onPhone({ userAgent: MAC, maxTouchPoints: 5 })).toBe(true)
  })
  it('stays silent on computers, a Windows laptop with a touch screen included', () => {
    expect(onPhone({ userAgent: MAC, maxTouchPoints: 0 })).toBe(false)
    expect(onPhone({ userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/143.0.0.0 Safari/537.36', maxTouchPoints: 10 })).toBe(false)
    expect(onPhone(undefined)).toBe(false)
  })
})
