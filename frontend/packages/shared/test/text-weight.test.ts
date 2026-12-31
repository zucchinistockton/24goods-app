import { describe, expect, it } from 'vitest'
import { textWeight } from '../src/textWeight'

/** The same cases as `backend/tests/test_textlen.py`: console and server must agree. */
describe('textWeight', () => {
  it.each([
    ['', 0],
    [null, 0],
    ['  abc  ', 3],
    ['已核对', 6],
    ['已核对，ok', 10],
    ['환불 완료', 9],
    ['𠮷', 2],
    ['é', 1],
  ])('%s counts %i', (text, weight) => expect(textWeight(text)).toBe(weight))
})
