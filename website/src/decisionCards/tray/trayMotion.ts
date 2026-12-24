/**
 * The tray's own motions besides the row's open, close and switch (`rowMotion`): the row
 * closing the place an answered card left (`slideOut`); one frame of a withdrawn card
 * (`withdrawFrame`, `withdrawLastFrame`: its frame collapses sideways, never scales) and of an open
 * card held in place while the row changes under it (`holdOpen`), which the row's clock draws
 * (`rowMotion`); the tray's pin; and the parts every motion
 * shares: a card back at rest (`rest`), its two faces (`faces`) and its one title (`titleAt`).
 */
import { animate } from 'framer-motion'
import { EASE_GROW, GAP, RIDER, SLIDE_MS, SMALL_H, TRAY_PAD } from './constants'
import { win } from './flightPath'
import { textLines } from './motionFrame'
import { openGeometry, pinOffset, readPage } from './openFit'
import './tray.css'

export interface CardParts {
  tray: HTMLElement
  strip: HTMLElement
  slot: HTMLElement
  card: HTMLElement
  small: HTMLElement | null
  large: HTMLElement | null
  rider: HTMLElement | null
  /** The one title a person sees in every state (`TrayCard`'s shared title). */
  title: HTMLElement | null
}

const clamp = (v: number, a: number, b: number) => Math.max(a, Math.min(b, v))
const lerp = (a: number, b: number, p: number) => a + (b - a) * p

export interface Motion { stop: () => void; finished: Promise<void> }

const DONE: Motion = { stop: () => {}, finished: Promise.resolve() }

function run(ms: number, reduced: boolean, draw: (p: number) => void, end: () => void, ease: readonly number[] | 'linear' = EASE_GROW): Motion {
  if (reduced) {
    draw(1)
    end()
    return DONE
  }
  draw(0)
  let stopped = false
  const a = animate(0, 1, { duration: ms / 1000, ease: ease === 'linear' ? 'linear' : [...ease] as [number, number, number, number], onUpdate: draw })
  const finished = a.then(() => { if (!stopped) end() })
  return { stop: () => { stopped = true; a.stop() }, finished: Promise.resolve(finished) }
}

/** The tray's offset from its centred place, so its left edge stays at *left* (clamped to the area). */
export function pinTray(tray: HTMLElement, left: number | null): void {
  const page = readPage(tray, false)
  const offset = left == null ? 0 : pinOffset(left - (page.trayLeft - page.pin), openGeometry(page, null))
  tray.dataset.pin = String(offset)
  tray.style.transform = offset ? `translateX(${offset.toFixed(2)}px)` : ''
}

/** Where on the page a lifted card *w* wide stands on its slot, kept inside the tray. */
function leftOnSlot(T: DOMRect, slotLeft: number, w: number): number {
  const lo = T.left + TRAY_PAD.left, hi = T.right - TRAY_PAD.right - w
  return hi >= lo ? clamp(slotLeft, lo, hi) : T.left + (T.width - w) / 2
}

/**
 * Put a lifted card on its slot: *w* wide, *h* tall, bottom on the row's bottom, inside
 * the tray; with *at*, at that page x instead.
 */
export function placeOnSlot(p: CardParts, w: number, h: number, at?: number): void {
  const T = p.tray.getBoundingClientRect(), S = p.slot.getBoundingClientRect()
  // The card is placed in its offset parent's box (the row's frame), the tray only bounds it.
  const C = ((p.card.offsetParent as HTMLElement | null) ?? p.tray).getBoundingClientRect()
  const l = (at ?? leftOnSlot(T, S.left, w)) - C.left
  Object.assign(p.card.style, {
    position: 'absolute', left: `${l.toFixed(2)}px`, top: `${(S.bottom - C.top - h).toFixed(2)}px`,
    width: `${w.toFixed(2)}px`, height: `${h.toFixed(2)}px`, zIndex: '2',
  })
}

/** Back in the row with nothing the motions set left on it. */
export function rest(p: CardParts): void {
  for (const k of ['position', 'left', 'top', 'width', 'height', 'zIndex', 'visibility', 'opacity', 'transform', 'transformOrigin', 'clipPath', 'pointerEvents'] as const) p.card.style[k] = ''
  if (p.small) for (const k of ['left', 'right', 'width', 'height', 'bottom'] as const) p.small.style[k] = ''
  if (p.large) for (const k of ['top', 'bottom', 'transformOrigin'] as const) p.large.style[k] = ''
  for (const e of [p.small, p.large, p.title, p.rider]) if (e) e.style.translate = ''
  delete p.card.dataset.leaving
  delete p.card.dataset.cut
  p.card.style.removeProperty(LEAVE_TEXT_VAR)
  p.card.inert = false
  if (p.title) for (const k of TITLE_KEYS) p.title.style[k] = ''
  // The resting width is the slot's own (`data-w`): a cleared width would collapse it.
  p.slot.style.width = p.slot.dataset.w ? `${p.slot.dataset.w}px` : ''
  p.slot.style.marginRight = ''
}

/**
 * A card whose leave was called off (it came back into the gateway's list): every style a
 * leave set on it goes, its faces and rider back to the resting card's.
 */
export function backInRow(p: CardParts): void {
  rest(p)
  if (p.small) p.small.style.opacity = ''
  if (p.large) p.large.style.opacity = '0'
  if (p.rider) {
    Object.assign(p.rider.style, { width: `${RIDER.size}px`, height: `${RIDER.size}px`, left: `${RIDER.left}px`, top: `${RIDER.top}px`, opacity: '' })
  }
}

/** The tray as it rests: no fade or sink a leave left on it. */
export function trayAtRest(tray: HTMLElement): void {
  tray.style.opacity = ''
  tray.style.translate = ''
}

const TITLE_KEYS = ['left', 'top', 'width', 'fontSize', 'lineHeight', 'whiteSpace', 'textOverflow', 'opacity', 'transform', 'transformOrigin', 'clipPath', 'maskImage'] as const

/** Where a title sits in the card's box and how it is set: the small one's, or the open heading's. */
export interface TitleBox { l: number; t: number; w: number; fs: number; lh: number; first: number; lines: number }

/** Its place and set; *first* is how wide its first line is drawn (its whole width when it does not wrap). */
function titleBox(el: HTMLElement): TitleBox {
  const cs = getComputedStyle(el), fs = parseFloat(cs.fontSize) || 12
  const range = document.createRange()
  range.selectNodeContents(el)
  const lh = parseFloat(cs.lineHeight) || fs * 1.25
  // The rects are drawn sizes: the open face is scaled while the card is small, and the
  // other fields are layout sizes, so the first line is taken back to layout size.
  const drawn = el.getBoundingClientRect().width / (el.offsetWidth || 1) || 1
  const text = textLines([...range.getClientRects()], lh * drawn)
  const first = text.lines ? text.first / drawn : el.offsetWidth
  return { l: el.offsetLeft, t: el.offsetTop, w: el.offsetWidth, fs, lh, first, lines: text.lines || 1 }
}

/** How far past its own left edge an element's text is drawn, in layout px (0 with no text). */
function lineEnd(el: HTMLElement): number {
  const R = el.getBoundingClientRect(), drawn = R.width / (el.offsetWidth || 1) || 1
  const range = document.createRange()
  range.selectNodeContents(el)
  let right = -Infinity
  for (const r of range.getClientRects()) if (r.right - r.left > 0.01) right = Math.max(right, r.right)
  return Number.isFinite(right) ? Math.max(0, (right - R.left) / drawn) : 0
}

/**
 * The two places of the card's one title: at rest and open. The small face fills the
 * card at whatever size it has now, so its title's width is taken back to the resting
 * width *w0*.
 */
export function titleEnds(p: CardParts, w0: number): [TitleBox, TitleBox] | null {
  const a = p.small?.querySelector<HTMLElement>('[data-title-slot]'), b = p.large?.querySelector<HTMLElement>('[data-title-slot]')
  if (!p.title || !a || !b) return null
  const small = titleBox(a)
  // The small title's width on a small card: measured against the small face's own width, which
  // is the card's at rest and a small card's while the card opens or stands open.
  small.w = Math.max(0, a.offsetWidth - ((p.small?.offsetWidth ?? p.card.offsetWidth) - w0))
  return [small, titleBox(b)]
}

/**
 * The moving title's box width at size *fs* and *k* (from `TITLE_SEAM` on), in px at that size.
 * Eased in from the seam, so the frames either side of it have the same box, toward the
 * heading's first line at this size (not the heading's box: past the text the box shows
 * nothing). It is never wider than that line, so a heading that wraps shows the same text on one
 * line as on its first line once it wraps, and it holds the whole line once the card is
 * `TITLE_WHOLE_AT` of its open size (`titleWholeK`): the title's size follows the card's, so the
 * title reaches the heading's size only on the motion's last, slowest frames, and a box that
 * widened on toward k = 1 cut the first line on the frames where the card already stood open.
 */
export function movingTitleWidth(a: Pick<TitleBox, 'w' | 'fs'>, b: Pick<TitleBox, 'first' | 'fs'> & { lines?: number }, fs: number, k: number): number {
  const grown = (a.w * fs) / a.fs
  // Text set at another size is not exactly that much wider (glyphs are fitted to whole pixels
  // at each size), so the box keeps some room past the line rather than cut its last letters by
  // a few px: half an em when the heading is one line (nothing comes after it), a fifth of an em
  // when it wraps (less than the space before the next line's first word).
  const line = (b.first * fs) / b.fs + ((b.lines ?? 2) < 2 ? fs / 2 : fs / 5)
  return Math.max(grown, grown + (line - grown) * win(k, TITLE_SEAM, titleWholeK(a.fs, b.fs)) ** 2)
}

/** How open (its size over its open size) a card is when its moving title shows its whole first line. */
export const TITLE_WHOLE_AT = 0.88

/**
 * The *k* at which the moving title holds the heading's whole first line. The title is drawn at
 * the heading's size times the card's scale, so k is (scale x heading size - small size) over
 * (heading size - small size); this is that k at `TITLE_WHOLE_AT`, kept between the seam and
 * `TITLE_WRAP`.
 */
export function titleWholeK(smallFs: number, headFs: number): number {
  const k = (TITLE_WHOLE_AT * headFs - smallFs) / Math.max(headFs - smallFs, 0.01)
  return Math.min(TITLE_WRAP, Math.max(TITLE_SEAM + 0.1, k))
}

/**
 * The title at *k* (0 rest, 1 open): one node that moves and grows between the small
 * card's title and the open heading, so its left edge and first line never step. It
 * keeps to one line while it moves. Near rest (k < `TITLE_SEAM`) it is the small title as
 * laid out at rest, only scaled, so its ellipsis never moves a character and its last
 * frame is the resting one. From there its box widens on from that size to the heading's
 * first line, eased in so the two parts meet in the same box at the same speed, whole by
 * `titleWholeK` (`movingTitleWidth`), and it is cut by its box rather than ended with an
 * ellipsis. The seam sits near rest, where the motion is slow, so the widening spreads over
 * most of it. It wraps like the heading near open, its
 * later lines faded by *later* (0 to 1; on an open they come in over the last part of the
 * motion). *dx* moves it with the small face when the card lands in a small card the row cuts.
 * *whole* (a card that opens): its box holds its whole first line at its size from its first
 * frame, the rest of the motion as above; the box it stands in cuts it with an ellipsis at its
 * room while that line does not fit (`cutTitle`).
 */
const TITLE_SEAM = 0.2
/** From here to open, a heading that wraps shows its later lines. */
const TITLE_WRAP = 0.85

export function titleAt(p: CardParts, ends: [TitleBox, TitleBox] | null, k: number, settled: boolean, dx = 0, later: number | null = null, whole = false): void {
  if (!p.title || !ends) return
  const [a, b] = ends
  const fs = lerp(a.fs, b.fs, k)
  // On whole device pixels while it moves: a title left at a fraction of a pixel is drawn
  // again, a little shifted, when the motion ends. Its two ends keep their own places.
  const snap = (base: number, v: number) => {
    if (k <= 0 || k >= 1) return v
    const dpr = window.devicePixelRatio || 1
    return Math.round((base + v) * dpr) / dpr - base
  }
  const C = p.card.getBoundingClientRect()
  const left = `${snap(C.left, lerp(a.l, b.l, k) + dx).toFixed(3)}px`, top = `${snap(C.top, lerp(a.t, b.t, k)).toFixed(3)}px`
  if (k < TITLE_SEAM && !(whole && !settled)) {
    const scale = fs / a.fs
    Object.assign(p.title.style, {
      left, top, width: `${a.w.toFixed(2)}px`, fontSize: `${a.fs}px`, lineHeight: `${a.lh}px`,
      whiteSpace: 'nowrap', textOverflow: 'ellipsis', transformOrigin: '0 0', clipPath: '', maskImage: '',
      transform: Math.abs(scale - 1) > 1e-4 ? `scale(${scale.toFixed(4)})` : '',
    })
    return
  }
  const w = movingTitleWidth(a, b, fs, whole ? 1 : k)
  const lh = lerp(a.lh, b.lh, k)
  // A heading on one line never takes the wrapped layout: laid out at a width scaled with
  // its font, its text can measure a fraction wider than the box at some sizes and break.
  // A heading that wraps keeps it while its later lines still show (a close fades them first).
  const open = win(k, TITLE_WRAP, 1), lines = later ?? open * open * (3 - 2 * open)
  // A heading that wraps takes the heading's own layout once its first line is whole, so that
  // line ends where the heading's does, not a few px off at a width scaled with its font.
  if (settled || b.lines < 2 || (!whole && k < titleWholeK(a.fs, b.fs) && lines <= 0.001)) {
    Object.assign(p.title.style, {
      // Settled, it is the heading: the heading's own width, wrapping as the heading does.
      left, top, width: `${(settled ? b.w : w).toFixed(2)}px`, fontSize: `${fs.toFixed(3)}px`, lineHeight: `${lh.toFixed(3)}px`,
      whiteSpace: settled ? 'normal' : 'nowrap', textOverflow: 'clip', transform: '', transformOrigin: '', clipPath: '', maskImage: '',
    })
    // A one-line heading is the whole text, so once it shows whole its box holds the text as this
    // size lays it out: an engine that fits glyph advances to whole pixels at each size (Chromium
    // on Linux) draws it up to a few percent wider than the heading's line scaled, more than the
    // room `movingTitleWidth` keeps past it.
    if (!settled && b.lines < 2 && (whole || k >= titleWholeK(a.fs, b.fs))) {
      const text = Math.ceil(lineEnd(p.title) * 100) / 100
      if (text > w) p.title.style.width = `${text.toFixed(2)}px`
    }
    return
  }
  // Nearly open, a heading that wraps comes in line by line: it is laid out as the heading
  // is, at the heading's own width and size, so it breaks where the heading does (text
  // laid out at a width scaled with its font does not scale with it, and breaks a word
  // early at some sizes), and scaled down to this frame's size. Its later lines fade in or
  // out whole (never cut across their letters), and its box widens from *w* to the
  // heading's, so a later line wider than the first is not cut until the card settles.
  const scale = fs / b.fs
  Object.assign(p.title.style, {
    left, top, width: `${b.w.toFixed(2)}px`, fontSize: `${b.fs}px`, lineHeight: `${b.lh}px`,
    whiteSpace: 'normal', textOverflow: 'clip', transformOrigin: '0 0', transform: `scale(${scale.toFixed(4)})`,
  })
  // Eased in, so the box keeps the speed it had on one line rather than jumping wider at the
  // first wrapped frame.
  const shown = lerp(w / scale, b.w, open ** 2)
  p.title.style.clipPath = `inset(0px ${Math.max(0, b.w - shown).toFixed(2)}px 0px 0px)`
  // The first line shows whole and the later lines at *lines* (the gradient is in tray.css).
  p.title.style.setProperty('--title-lh', `${b.lh}px`)
  p.title.style.setProperty('--title-rest', `${(lines * 100).toFixed(1)}%`)
  p.title.style.maskImage = lines >= 0.999 ? '' : 'var(--decision-title-fade)'
}

/** The open card's title set on its heading as the heading is now laid out (after the page changed). */
export function settleTitle(p: CardParts, w0: number): void {
  titleAt(p, titleEnds(p, w0), 1, true)
}

export function faces(p: CardParts, w: number, W: number, smallOp: number, largeOp: number, k: number, scale = w / W): void {
  if (p.small) p.small.style.opacity = smallOp.toFixed(3)
  if (p.large) {
    p.large.style.opacity = largeOp.toFixed(3)
    p.large.style.transform = `scale(${scale.toFixed(4)})`
  }
  if (p.rider) {
    const size = lerp(RIDER.size, RIDER.openSize, k)
    Object.assign(p.rider.style, {
      width: `${size}px`, height: `${size}px`, left: `${lerp(RIDER.left, RIDER.openLeft, k)}px`, top: `${lerp(RIDER.top, RIDER.openTop, k)}px`,
    })
  }
}

/**
 * The row closes the place an answered card left: the slot and the gap after it shrink
 * to nothing together, so the cards on its right move with its right edge and no gap
 * opens, while the tray slides from where it was pinned to its centred place.
 */
export function slideOut(tray: HTMLElement, slot: HTMLElement, reduced: boolean, done: () => void, ms: number = SLIDE_MS, keep?: () => void): Motion {
  const W0 = slot.getBoundingClientRect().width
  const pin0 = Number(tray.dataset.pin || 0)
  return run(ms, reduced, v => {
    const tot = (W0 + GAP) * (1 - v)
    slot.style.width = `${Math.max(0, tot - GAP).toFixed(2)}px`
    slot.style.marginRight = `${Math.min(0, tot - GAP).toFixed(2)}px`
    // An open card holds its place instead (*keep*): the tray stays where that puts it.
    if (keep) return keep()
    const off = lerp(pin0, 0, v)
    tray.dataset.pin = String(off)
    tray.style.transform = off ? `translateX(${off.toFixed(2)}px)` : ''
  }, done)
}

/**
 * Keep the open card *p* where it is while the row changes under it: the tray moves
 * against its slot's drift, the row scrolls for what the tray cannot take, and the card
 * stands on its slot again, the same size, so only its place can change.
 */
export function holdOpen(p: CardParts, x0: number, w: number, h: number): void {
  let dx = p.slot.getBoundingClientRect().left - x0
  if (Math.abs(dx) > 0.01) pinTray(p.tray, p.tray.getBoundingClientRect().left - dx)
  dx = p.slot.getBoundingClientRect().left - x0
  if (Math.abs(dx) > 0.5 && p.strip.scrollWidth > p.strip.clientWidth) {
    const before = p.strip.scrollLeft
    p.strip.scrollLeft = before + dx
    p.slot.dataset.scroll = String(Number(p.slot.dataset.scroll ?? before) + (p.strip.scrollLeft - before))
  }
  placeOnSlot(p, w, h)
}

/**
 * A card's frame narrowed to *w* (it is *W0* wide at rest) and moved *shift* sideways: its
 * height and its content's size stay put, and the content keeps its place on the page, cut by
 * the narrowing frame (owner ruling 12-17: a withdrawn card collapses sideways, never scales).
 */
function collapseFrame(p: CardParts, W0: number, w: number, shift: number, own: boolean): void {
  if (own) p.card.style.width = `${Math.max(0, w).toFixed(2)}px`
  p.card.style.transform = Math.abs(shift) > 0.005 ? `translateX(${shift.toFixed(2)}px)` : ''
  const c = -(W0 - w) / 2
  if (p.small) Object.assign(p.small.style, { width: `${W0}px`, right: 'auto' })
  if (p.title && !p.title.style.width) p.title.style.width = `${(p.title.getBoundingClientRect().width).toFixed(2)}px`
  for (const e of [p.small, p.large, p.title]) if (e) e.style.translate = Math.abs(c) > 0.005 ? `${c.toFixed(2)}px 0px` : ''
}

/**
 * A card withdrawn from the row, at progress *e* (eased) of its leave: its frame collapses
 * sideways to nothing about the middle of the place it leaves while it fades, and the row closes
 * that place in the same frames. The slot and the gap after it shrink together (slot W0(1 - e),
 * its right margin -gap·e) and the frame sits gap·e/2 left in its slot, so the two gaps beside it
 * stay equal and every other gap is the row's: no card is drawn over another in any frame.
 */
export function withdrawFrame(p: CardParts, W0: number, gap: number, e: number): void {
  p.slot.style.width = `${(W0 * (1 - e)).toFixed(2)}px`
  p.slot.style.marginRight = `${(-gap * e).toFixed(2)}px`
  collapseFrame(p, W0, W0 * (1 - e), (-gap * e) / 2, false)
  p.card.style.opacity = leaveFade(p, e).toFixed(3)
}

/** The share of a leave its text takes to go when the card stands over the page above the row. */
export const LEAVE_TEXT_SHARE = 0.5
/** The card's content layer's opacity while it leaves (`TrayCard` reads it). */
export const LEAVE_TEXT_VAR = '--dc-leave-text'

/** Whether the card stands over the page above the row (an open card, taller than a small one). */
const standsOver = (p: CardParts) => p.card.offsetHeight > SMALL_H + 0.5

/**
 * A leaving card's fade at its progress *e*; returns its frame's opacity. A card that stands over
 * the page above the row (the composer, the chat) lets its text go first, over its frame still
 * opaque, and only then fades the frame: no frame draws its text see-through over the page's.
 */
function leaveFade(p: CardParts, e: number): number {
  if (!standsOver(p)) return 1 - sm01(e)
  p.card.style.setProperty(LEAVE_TEXT_VAR, (1 - sm01(e / LEAVE_TEXT_SHARE)).toFixed(3))
  return 1 - sm01((e - LEAVE_TEXT_SHARE) / (1 - LEAVE_TEXT_SHARE))
}

/** The last card withdrawn, at progress *e*: its frame collapses sideways about its middle and fades, as the tray sinks *px* and fades with it. */
export function withdrawLastFrame(p: CardParts, W0: number, px: number, e: number, out: number = e): void {
  const w = W0 * (1 - e)
  const over = standsOver(p)
  collapseFrame(p, W0, w, (W0 - w) / 2, true)
  p.card.style.opacity = leaveFade(p, e).toFixed(3)
  // The tray goes on *out*, the progress its room under the page closes on, so the two end together;
  // under a card that stands over the page it holds until that card's text has gone.
  p.tray.style.opacity = (1 - (over ? clamp((out - LEAVE_TEXT_SHARE) / (1 - LEAVE_TEXT_SHARE), 0, 1) : out)).toFixed(3)
  p.tray.style.translate = `0 ${(px * out).toFixed(2)}px`
}

const sm01 = (x: number) => { const c = clamp(x, 0, 1); return c * c * (3 - 2 * c) }
