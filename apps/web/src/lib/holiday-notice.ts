// Festive-season notice: one source of truth for the copy and the dates.
//
// The notice switches itself off. An inline script in the root layout's <head>
// (the same pattern as the theme script) compares the visitor's clock with
// `endsAt` before first paint and stamps `data-holiday` on <html>. CSS does the
// rest: the banner, its layout offset (--holiday-h) and the checkout notices
// only show while that attribute is present. No date logic runs in React, so
// statically rendered pages can't freeze the notice on, and there is no
// hydration mismatch or layout shift.
//
// Next year: change the dates and copy here, nothing else.
//
// TODO(claus): remove this module and its call sites after 5 Jan 2027 (it is
// inert by then, but dead code).

export const HOLIDAY_NOTICE = {
  /** Shown on sm+ screens. */
  message:
    'Merry Christmas and a Happy New Year from all of us at TSE! Orders placed over the festive season will be fulfilled from',
  /** Shown on narrow screens, where the banner has room for two short lines. */
  shortMessage: 'Merry Christmas & Happy New Year! Orders will be fulfilled from',
  /** Human date, used in every message. */
  fulfilmentDate: '5 January 2027',
  /** Same date for tight spaces (badges, the cart drawer). */
  fulfilmentDateShort: '5 Jan',
  /** Homepage greeting card, under its "Merry Christmas & a Happy New Year" heading. */
  cardMessage:
    'Thank you for choosing TSE this year. We wish you and your family a joyful festive season. Orders placed over the holidays will be fulfilled from',
  /** Homepage card graphic (generated with fal.ai, Nano Banana 3; no text or logos in it). */
  image: '/holiday/festive-season.webp',
  /** Inline notice at checkout and in the cart. */
  checkoutMessage:
    'Festive season notice: you can still order now, but orders will only be fulfilled from',
  /** Pay-time confirmation pop-up at checkout. */
  dialogTitle: 'Your order will be delivered from',
  dialogMessage:
    "Thank you for ordering with TSE! Orders placed over the festive season are only fulfilled from that date, so your cartridges won't be dispatched or ready for collection before then.",
  /** The notice disappears at this instant: midnight at the end of 5 Jan, SAST. */
  endsAt: '2027-01-06T00:00:00+02:00',
} as const

/** sessionStorage key set when a shopper closes the banner. */
export const HOLIDAY_DISMISS_KEY = 'tse_holiday_dismissed'

export function isHolidayNoticeActive(now: number = Date.now()): boolean {
  return now < Date.parse(HOLIDAY_NOTICE.endsAt)
}

/**
 * Runs in <head> before paint. Kept tiny and dependency-free; the end instant is
 * baked in as a number so the script does no date parsing of its own.
 */
export const holidayNoticeScript = `try{var d=document.documentElement;if(Date.now()<${Date.parse(
  HOLIDAY_NOTICE.endsAt,
)}){d.dataset.holiday='1';if(sessionStorage.getItem('${HOLIDAY_DISMISS_KEY}'))d.dataset.holidayDismissed='1'}}catch(e){}`
