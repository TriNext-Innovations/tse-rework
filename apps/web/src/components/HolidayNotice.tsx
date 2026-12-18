'use client'

import Image from 'next/image'
import { HOLIDAY_NOTICE, HOLIDAY_DISMISS_KEY } from '@/lib/holiday-notice'
import { cn } from '@/lib/utils'
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '@/components/ui/dialog'

// All three components always render their markup; whether it is visible is
// decided by CSS on html[data-holiday] (see lib/holiday-notice.ts and the
// "Festive season notice" block in globals.css). No date logic runs in React.

/** Slim strip pinned above the floating navbar on every page. Dismissible. */
export function HolidayBanner() {
  function dismiss() {
    document.documentElement.dataset.holidayDismissed = '1'
    try {
      sessionStorage.setItem(HOLIDAY_DISMISS_KEY, '1')
    } catch {
      // Private mode / storage blocked: the banner just comes back next page.
    }
  }

  return (
    <div
      role="region"
      aria-label="Festive season notice"
      className="holiday-banner panel-dark fixed top-0 left-0 right-0 z-[45] items-center justify-center bg-[var(--ink)] text-white px-10 sm:px-12"
      style={{ height: 'var(--holiday-h)' }}
    >
      <p className="text-center text-[11px] leading-tight sm:text-sm sm:leading-normal text-white/90">
        <span aria-hidden="true">🎄 </span>
        <span className="sm:hidden">{HOLIDAY_NOTICE.shortMessage} </span>
        <span className="hidden sm:inline">{HOLIDAY_NOTICE.message} </span>
        <strong className="font-semibold text-[#dfe344] whitespace-nowrap">
          {HOLIDAY_NOTICE.fulfilmentDate}
        </strong>
        .
      </p>
      <button
        type="button"
        onClick={dismiss}
        aria-label="Dismiss festive season notice"
        className="absolute right-2 sm:right-3 top-1/2 -translate-y-1/2 flex h-7 w-7 items-center justify-center rounded-full text-white/60 hover:text-white hover:bg-white/10 transition-colors cursor-pointer"
      >
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
          <path d="M18 6 6 18M6 6l12 12" />
        </svg>
      </button>
    </div>
  )
}

/** Homepage greeting card with the festive graphic. Not dismissible. */
export function HolidayCard() {
  return (
    <section
      aria-labelledby="holiday-card-heading"
      className="holiday-only relative px-4 sm:px-8 lg:px-12 pt-12 sm:pt-16"
    >
      <div className="panel-dark mx-auto max-w-7xl relative overflow-hidden rounded-[28px] bg-[var(--ink)] text-white lg:aspect-[16/6] lg:flex lg:items-center">
        {/* Mobile: the graphic sits on top as its own 16:9 block.
            Desktop: it fills the card and the copy sits over its dark left side.
            Decorative either way (the heading and copy carry the message), so alt is empty. */}
        <div className="relative aspect-video lg:absolute lg:inset-0 lg:aspect-auto">
          <Image
            src={HOLIDAY_NOTICE.image}
            alt=""
            fill
            sizes="(min-width: 1280px) 1280px, 100vw"
            className="object-cover object-right"
          />
          {/* Blends the image into the copy: downward on mobile, left-to-right on desktop. */}
          <div
            aria-hidden="true"
            className="absolute inset-0 bg-gradient-to-t from-[#111827] via-transparent to-transparent lg:bg-gradient-to-r lg:from-[#111827] lg:via-[#111827]/75 lg:to-transparent"
          />
        </div>
        <div className="relative px-8 pb-8 pt-2 sm:px-12 sm:pb-12 lg:p-12 lg:max-w-[52%]">
          <div className="text-[10px] uppercase tracking-[0.22em] text-[#dfe344] mb-3">
            Festive season {new Date(HOLIDAY_NOTICE.endsAt).getFullYear() - 1}
          </div>
          <h2
            id="holiday-card-heading"
            className="font-display font-light text-4xl sm:text-5xl leading-[0.95] tracking-tight"
          >
            Merry Christmas<br />
            <span className="font-display-italic">&amp; a Happy New Year.</span>
          </h2>
          <p className="mt-5 text-sm sm:text-base leading-relaxed text-white/80 max-w-md">
            {HOLIDAY_NOTICE.cardMessage}{' '}
            <strong className="font-semibold text-[#dfe344] whitespace-nowrap">
              {HOLIDAY_NOTICE.fulfilmentDate}
            </strong>
            .
          </p>
        </div>
      </div>
    </section>
  )
}

/** Cart and checkout. Not dismissible: this is where delivery expectations are set. */
export function HolidayInlineNotice({ className }: { className?: string }) {
  return (
    <div
      role="note"
      className={cn(
        'holiday-only rounded-xl border border-[#dfe344] bg-[#dfe344]/15 px-4 py-3 text-sm leading-relaxed text-[var(--ink)]',
        className,
      )}
    >
      <span aria-hidden="true">🎄 </span>
      {HOLIDAY_NOTICE.checkoutMessage}{' '}
      <strong className="font-semibold whitespace-nowrap">{HOLIDAY_NOTICE.fulfilmentDate}</strong>.
    </div>
  )
}

/**
 * Pay-time confirmation at checkout: the shopper has to acknowledge the
 * festive-season delivery date before being sent to PayFast. The caller decides
 * whether to open it (isHolidayNoticeActive() at click time), so this is never
 * rendered open on the server.
 */
export function HolidayDeliveryDialog({
  open,
  onOpenChange,
  onConfirm,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  onConfirm: () => void
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        showCloseButton={false}
        className="sm:max-w-md p-0 gap-0 overflow-hidden rounded-[20px] bg-[var(--paper)] text-[var(--ink)] ring-[var(--line-4)]"
      >
        <div className="relative aspect-[16/7]">
          <Image src={HOLIDAY_NOTICE.image} alt="" fill sizes="448px" className="object-cover object-right" />
          <div aria-hidden="true" className="absolute inset-0 bg-gradient-to-t from-[#111827]/60 to-transparent" />
        </div>
        <div className="p-6">
          <div className="text-[10px] uppercase tracking-[0.22em] text-[var(--muted)] mb-3">
            Festive season delivery
          </div>
          <DialogTitle className="font-display font-light text-2xl leading-tight tracking-tight">
            {HOLIDAY_NOTICE.dialogTitle}{' '}
            <span className="font-display-italic whitespace-nowrap">{HOLIDAY_NOTICE.fulfilmentDate}</span>
          </DialogTitle>
          <DialogDescription className="mt-3 text-sm leading-relaxed text-[var(--ink-2)]">
            {HOLIDAY_NOTICE.dialogMessage}
          </DialogDescription>
          <div className="mt-6 flex flex-col-reverse sm:flex-row gap-3">
            <button
              type="button"
              onClick={() => onOpenChange(false)}
              className="sm:flex-none px-6 py-3 rounded-full border border-[var(--line-4)] text-sm text-[var(--ink-2)] hover:border-[var(--line-7)] transition-colors cursor-pointer"
            >
              Go back
            </button>
            <button
              type="button"
              autoFocus
              onClick={onConfirm}
              className="flex-1 bg-[var(--ink)] text-[var(--paper)] rounded-full px-6 py-3 text-sm font-medium hover:bg-[#41e0f5] hover:text-[var(--on-accent)] transition-colors cursor-pointer"
            >
              I understand, continue to payment
            </button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
