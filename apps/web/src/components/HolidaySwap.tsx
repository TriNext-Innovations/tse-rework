import type { ReactNode } from 'react'

// "Holiday version" of a piece of copy: renders both texts and lets CSS on
// html[data-holiday] pick one (see the festive block in globals.css), so it
// works in server and client components alike and switches back on 6 Jan with
// no deploy. The hidden one is display:none, so screen readers skip it too.
// TODO(claus): unwrap every <HolidaySwap> back to its `normal` text after 5 Jan 2027.
export function HolidaySwap({ normal, holiday }: { normal: ReactNode; holiday: ReactNode }) {
  return (
    <>
      <span className="holiday-hide">{normal}</span>
      <span className="holiday-only-inline">{holiday}</span>
    </>
  )
}
