import './globals.css'
import type { Metadata } from 'next'
import { Newsreader } from 'next/font/google'

import { Providers } from './providers'
import { Navbar } from '@/components/Navbar'
import { cn, CONTAINER_CLASS } from '@/lib/utils'
import { Toaster } from '@/components/ui/sonner'

// ---------------------------------------------------------------------------
// Root shell (WP5). Establishes the <html>/<body> spine, the metadataBase +
// '%s | MetaMage' title template, the Gathering Ledger fonts (the display face
// is Newsreader, self-hosted via next/font below and exposed as
// --font-display-face; body and data stay system stacks in globals.css), the
// client Providers (next-themes + PostHog, owned by WP3), the site Navbar
// (WP3), the WUBRG hairline under the header (§9 rule 6), and the toaster
// mount.
//
// WP7: the OG defaults below are static; the per-route generateMetadata blocks
// point openGraph.images at the /og route once lib/seo lands.
// ---------------------------------------------------------------------------

// Display face (§9 "Type"): an editorial serif with a real weight range and an
// optical-size axis, so the 44px H1 and the 22px brand mark are cut from the
// same masthead. Downloaded at build, served from this origin — no runtime
// Google request. adjustFontFallback keeps the metric-matched fallback so the
// swap does not shift layout; the Optima/Candara stack in globals.css remains
// the last resort.
const displayFace = Newsreader({
  subsets: ['latin'],
  weight: 'variable',
  style: ['normal'],
  axes: ['opsz'],
  display: 'swap',
  adjustFontFallback: true,
  variable: '--font-display-face',
})

// Cap every route's function at 15 s (Vercel's default is 300 s). A normal
// render takes ~15 ms, and a cold one with Neon waking up takes a few seconds.
// In the Nov 2026 bot flood, renders queued on the DB pool were billed for the
// full 300 s. Segment config merges down, so this layout export covers every
// page and route.
export const maxDuration = 15

export const metadata: Metadata = {
  metadataBase: new URL(
    process.env.NEXT_PUBLIC_SITE_URL || 'http://localhost:3000'
  ),
  title: {
    default: 'MetaMage — MTG Metagame Explorer',
    template: '%s | MetaMage',
  },
  description:
    'Self-serve Magic: The Gathering tournament metagame explorer — presence, win rates, and matchup matrices by format.',
  icons: {
    icon: [
      { url: '/favicon-16x16.png', sizes: '16x16', type: 'image/png' },
      { url: '/favicon-32x32.png', sizes: '32x32', type: 'image/png' },
    ],
    shortcut: '/favicon.ico',
    apple: '/android-chrome-192x192.png',
  },
}

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode
}>) {
  return (
    <html lang="en" className={displayFace.variable} suppressHydrationWarning>
      <body>
        <Providers>
          <div className={cn(CONTAINER_CLASS, 'w-full pb-24')}>
            {/* Navbar (WP3) renders the MetaMage brand + primary nav; it derives
                the active format from usePathname and preserves the lens via
                buildHref. The WUBRG hairline sits directly beneath it (§9). */}
            <Navbar />
            <main>{children}</main>
          </div>
        </Providers>
        <Toaster position="top-center" />
      </body>
    </html>
  )
}
