import type { Metadata } from 'next'
import { Suspense } from 'react'
import { Inter, Fraunces } from 'next/font/google'
import './globals.css'
import './motion.css'
import { cn } from '@/lib/utils'
import { CartProvider } from '@/contexts/CartContext'
import { AuthProvider } from '@/contexts/AuthContext'
import { CookieBanner } from '@/components/CookieBanner'
import { HolidayBanner } from '@/components/HolidayNotice'
import { holidayNoticeScript } from '@/lib/holiday-notice'
import { Analytics } from '@/components/Analytics'
import { PageLoading } from '@/components/motion'
import { siteConfig } from '@/lib/site-config'
import { organizationJsonLd, websiteJsonLd } from '@/lib/structured-data'
import { SITE_URL } from '@/lib/site-url'

const inter = Inter({
  subsets: ['latin'],
  variable: '--font-sans',
  display: 'swap',
})

const fraunces = Fraunces({
  subsets: ['latin'],
  variable: '--font-display',
  style: ['normal', 'italic'],
  weight: ['300', '400', '500', '700'],
  display: 'swap',
})

const SITE_NAME = siteConfig.company.brandName
// Kept under ~155 characters: Google truncates longer snippets, and this also
// feeds og:description and twitter:description (#521).
const DESCRIPTION =
  "Printer cartridge specialist since 1987. Generic compatibles for HP, Canon, Epson, Brother & Samsung, couriered countrywide; next-day to JHB & PTA."

export const metadata: Metadata = {
  title: {
    default: 'TSE Online — Printer Cartridges South Africa',
    template: '%s | TSE Online',
  },
  description: DESCRIPTION,
  metadataBase: new URL(SITE_URL),
  icons: {
    icon: '/icon.png',
    apple: '/apple-icon.png',
  },
  openGraph: {
    type: 'website',
    siteName: SITE_NAME,
    locale: 'en_ZA',
    url: SITE_URL,
    title: 'TSE Online — Printer Cartridges South Africa',
    description: DESCRIPTION,
  },
  twitter: {
    card: 'summary_large_image',
    title: 'TSE Online — Printer Cartridges South Africa',
    description: DESCRIPTION,
  },
  // Search Console is verified by DNS TXT on the Cloudflare zone, which covers
  // every subdomain at once. This meta tag is only needed if someone adds a
  // URL-prefix property later; unset, it emits nothing.
  ...(process.env.NEXT_PUBLIC_GOOGLE_SITE_VERIFICATION
    ? { verification: { google: process.env.NEXT_PUBLIC_GOOGLE_SITE_VERIFICATION } }
    : {}),
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={cn(inter.variable, fraunces.variable)} suppressHydrationWarning>
      <head>
        {/* Stamp the persisted theme before paint so dark mode doesn't flash light. */}
        <script
          dangerouslySetInnerHTML={{
            __html: `try{var t=localStorage.getItem('tse_theme');if(t==='dark')document.documentElement.dataset.theme='dark'}catch(e){}`,
          }}
        />
        {/* Festive notice: stamps data-holiday before paint while the notice is
            in date, so it switches itself off with no deploy (lib/holiday-notice.ts). */}
        <script dangerouslySetInnerHTML={{ __html: holidayNoticeScript }} />
      </head>
      <body>
        <HolidayBanner />
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify(organizationJsonLd) }}
        />
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify(websiteJsonLd) }}
        />
        {/* useSearchParams inside needs its own Suspense boundary */}
        <Suspense fallback={null}>
          <PageLoading />
        </Suspense>
        <AuthProvider>
          <CartProvider>{children}</CartProvider>
        </AuthProvider>
        <CookieBanner />
        <Analytics />
      </body>
    </html>
  )
}
