import { afterEach, describe, expect, it, vi } from 'vitest'
import { cutTitle, titleSize } from './rowMotion'
import { movingTitleWidth, titleAt, titleWholeK, type CardParts, type TitleBox } from './trayMotion'

// A 1280 px card's title (144 px at 12 px) going to a 16 px one-line heading whose line is 305 px,
// as Chromium on Linux drew card 203305 of the switch run: at 15.02 px (the card 0.939 open) the
// text is laid out 296 px wide, not 305 x 15.02 / 16 = 286.3, so the box the scaled line gives
// (293.8 px with its half em of room) cut its last letters by 2 px.
const a: TitleBox = { l: 10, t: 20, w: 144, fs: 12, lh: 14.4, first: 144, lines: 1 }
const b: TitleBox = { l: 16, t: 38, w: 388, fs: 16, lh: 20, first: 305, lines: 1 }

function parts(textRight: number): CardParts {
  const card = document.createElement('article'), title = document.createElement('div')
  title.textContent = 'x'.repeat(40)
  card.appendChild(title)
  document.body.appendChild(card)
  const rects = [{ left: 0, top: 0, right: textRight, bottom: 18, width: textRight, height: 18 }]
  vi.spyOn(document, 'createRange').mockImplementation(() => ({ selectNodeContents: () => {}, getClientRects: () => rects }) as unknown as Range)
  return { tray: card, strip: card, slot: card, card, small: null, large: null, rider: null, title }
}
afterEach(() => { vi.restoreAllMocks(); document.body.replaceChildren() })

describe('the moving title holds its text as the engine lays it out', () => {
  it('a one-line heading shown whole is never cut where its text is drawn wider than its line scaled', () => {
    const p = parts(296)
    const k = (15.02 - 12) / 4
    expect(k).toBeGreaterThanOrEqual(titleWholeK(a.fs, b.fs))
    expect(movingTitleWidth(a, b, 15.02, k)).toBeLessThan(296)
    titleAt(p, [a, b], k, false)
    expect(parseFloat(p.title!.style.width)).toBeGreaterThanOrEqual(296)
    expect(p.title!.style.whiteSpace).toBe('nowrap')
  })

  it('keeps the eased box before the title shows whole, and the scaled box when the text fits it', () => {
    const early = parts(296)
    const k0 = titleWholeK(a.fs, b.fs) - 0.1, fs0 = 12 + 4 * k0
    titleAt(early, [a, b], k0, false)
    expect(parseFloat(early.title!.style.width)).toBeCloseTo(movingTitleWidth(a, b, fs0, k0), 2)
    vi.restoreAllMocks()
    const fits = parts(280)
    titleAt(fits, [a, b], 0.755, false)
    expect(parseFloat(fits.title!.style.width)).toBeCloseTo(movingTitleWidth(a, b, 15.02, 0.755), 2)
  })
})

describe('an opening card\u2019s title shows its whole first line on every frame', () => {
  // The switch-webkit-light-1280 run's card 0d2f0c: a 144 px small title at 12 px going to a 16 px
  // one-line heading 305 px long. On the open's first frames the title was still the small title
  // (ellipsis, "Which headline for the ...") while the box had grown, then a box cut past "releas".
  it.each([0, 0.05, 0.1, 0.19, 0.2, 0.4, 0.6, 0.8, 0.95])('at k %s: never the ellipsis, its box as wide as its line', k => {
    const fs = 12 + 4 * k, line = (b.first * fs) / b.fs
    const p = parts(line)
    titleAt(p, [a, b], k, false, 0, null, true)
    const st = p.title!.style
    expect(st.textOverflow).not.toBe('ellipsis')
    expect(st.whiteSpace).toBe('nowrap')
    expect(parseFloat(st.width)).toBeGreaterThanOrEqual(line)
  })

  it('a title wider than its box\u2019s room ends with an ellipsis there, at its own size, never drawn smaller', () => {
    const title = document.createElement('div')
    document.body.appendChild(title)
    title.style.whiteSpace = 'nowrap'
    title.style.width = '229px'
    vi.spyOn(title, 'getBoundingClientRect').mockReturnValue({ left: 0, top: 0, right: 229, bottom: 14, width: 229, height: 14, x: 0, y: 0, toJSON: () => ({}) } as DOMRect)
    cutTitle(title, 144)
    expect(title.style.transform).toBe('')
    expect(parseFloat(title.style.width)).toBeCloseTo(144, 2)
    expect(title.style.textOverflow).toBe('ellipsis')
    // One that fits is left as it is.
    const fits = document.createElement('div')
    fits.style.width = '229px'
    vi.spyOn(fits, 'getBoundingClientRect').mockReturnValue({ left: 0, top: 0, right: 229, bottom: 14, width: 229, height: 14, x: 0, y: 0, toJSON: () => ({}) } as DOMRect)
    cutTitle(fits, 300)
    expect(fits.style.width).toBe('229px')
    expect(fits.style.textOverflow).toBe('')
  })
})

describe('an opening card\u2019s title only grows', () => {
  // The one-chromium-light-390 run: a 12 px small title going to a 16 px heading, the content drawn
  // at the box's scale from 0.39, and shown from the open's first frames. f53 drew the small title at
  // 12 px, f54 drew it at about 9 px, and it grew from there.
  it('starts at the small title\u2019s size and never draws it smaller on any frame', () => {
    let was = 12
    for (let i = 0; i <= 20; i++) {
      const u = i / 20, s = 0.39 + 0.61 * u, show = Math.min(1, u * 4)
      const F = titleSize(true, 12, 16 * s, show)
      expect(F).toBeGreaterThanOrEqual(12)
      expect(F).toBeGreaterThanOrEqual(was - 1e-9)
      was = F
    }
    expect(titleSize(true, 12, 16, 1)).toBe(16)
  })

  it('a closing card\u2019s title keeps the heading\u2019s size while the content shows', () => {
    expect(titleSize(false, 12, 9, 1)).toBe(9)
    expect(titleSize(false, 12, 9, 0)).toBe(12)
  })

})
