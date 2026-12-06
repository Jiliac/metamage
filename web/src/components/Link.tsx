import NextLink from 'next/link'
import type { ComponentProps } from 'react'

// The app's only Link. Prefetch is off by default: every in-viewport
// `next/link` fires a server render, and the matrix and meta table hold dozens
// of archetype links. A headless scraper loading one meta page turned into ~10
// archetype renders. In late Nov 2026 that flood queued renders on the Neon
// pool until the 300 s function timeout, and Vercel and Neon billed the whole
// wait. Pages render in ~15 ms when cached, so navigation without prefetch
// still feels instant. Pass `prefetch` explicitly to opt a link back in.
// ESLint bans direct `next/link` imports so this default cannot be bypassed.
export function Link(props: ComponentProps<typeof NextLink>) {
  return <NextLink prefetch={false} {...props} />
}
