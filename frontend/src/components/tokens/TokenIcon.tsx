"use client";

/**
 * A token's icon, rendered defensively.
 *
 * THE URL IS CHOSEN BY WHOEVER MINTED THE TOKEN. Observed hosts on this
 * deployment's own data: `ipfs.io`, `api.vortexdeployer.com`,
 * `metadata.j7tracker.io`. None of them are ours, and a watched wallet
 * receives airdropped spam constantly, so any of them may be hostile,
 * dead, or enormous.
 *
 * Mitigations, each for a specific thing that goes wrong:
 *
 *   referrerPolicy="no-referrer"
 *       Without it the browser sends the dashboard's URL to that third
 *       party on every render, leaking the hostname of a private
 *       trading dashboard to whoever minted a spam token. The most
 *       direct privacy problem here and the one nobody would notice.
 *
 *   fixed width and height
 *       16px whatever the source is. A 4000px PNG cannot push a table
 *       column off screen.
 *
 *   loading="lazy" + decoding="async"
 *       A wallet holding 25 tokens must not make 25 blocking requests
 *       to 25 unrelated hosts to render one row.
 *
 *   gateway fallback (below)
 *
 *   onError → initials
 *       Once the candidates are exhausted, render the symbol's first
 *       characters. A broken-image glyph in a trading table reads as a
 *       broken app.
 *
 * WHY IPFS URLS ARE REWRITTEN
 *
 * Most icons are IPFS links and the provider hands them out pointing at
 * `ipfs.io`, which rate-limits hard. Measured from a browser: `ipfs.io`
 * errored, `ipfs.filebase.io` timed out, `gateway.pinata.cloud` served
 * the image (512x512). Rendering the URL as given would have shown
 * fallback initials for nearly every token while looking, from the
 * code, entirely correct.
 *
 * The CID is the identity; the gateway is only a delivery choice, so
 * rewriting one is not falsifying anything. It is done HERE and not at
 * store time so the database keeps the provider's canonical URL and a
 * dead gateway is a one-line change rather than a re-backfill.
 *
 * NOT next/image, deliberately. It requires every host to be declared
 * in `next.config.js`, and this host set is unbounded — it changes
 * whenever a wallet receives a new token. Optimising through our own
 * server would proxy arbitrary remote images through the deployment,
 * which is a worse position than not optimising them.
 *
 * IDENTITY IS NEVER THE ICON. A token can display any image, including
 * a real project's logo. Every caller shows the mint address alongside;
 * this is decoration on top of that, never a substitute.
 */

import { useMemo, useState } from "react";

/** Ordered by what actually served images when measured. */
const IPFS_GATEWAYS = [
  "https://gateway.pinata.cloud/ipfs/",
  "https://ipfs.io/ipfs/",
  "https://dweb.link/ipfs/",
];

/** `<gateway>/ipfs/<cid>` or `ipfs://<cid>` → the bare CID path. */
function ipfsPath(url: string): string | null {
  if (url.startsWith("ipfs://")) return url.slice("ipfs://".length);
  const marker = "/ipfs/";
  const at = url.indexOf(marker);
  return at === -1 ? null : url.slice(at + marker.length);
}

/**
 * Every URL worth trying for this icon, best first.
 *
 * A non-IPFS URL yields exactly one candidate — its own. We do not
 * invent alternatives for a host we know nothing about.
 */
function candidatesFor(src: string): string[] {
  const path = ipfsPath(src);
  if (!path) return [src];
  return IPFS_GATEWAYS.map((g) => g + path);
}

export function TokenIcon({
  src,
  symbol,
  size = 16,
}: {
  src?: string | null;
  symbol?: string | null;
  /** Rendered size in px. Fixed, so a huge source cannot break layout. */
  size?: number;
}) {
  const candidates = useMemo(() => (src ? candidatesFor(src) : []), [src]);
  const [attempt, setAttempt] = useState(0);

  const current = candidates[attempt];

  if (!current) {
    const fallbackText = (symbol ?? "?").slice(0, 2).toUpperCase();
    return (
      <span
        aria-hidden
        className="inline-flex shrink-0 items-center justify-center rounded-full bg-[var(--bg-tertiary)] text-[var(--text-muted)]"
        style={{
          width: size,
          height: size,
          fontSize: Math.max(7, size * 0.42),
          lineHeight: 1,
        }}
      >
        {fallbackText}
      </span>
    );
  }

  return (
    // eslint-disable-next-line @next/next/no-img-element -- see the
    // module comment: the host set is unbounded, so next/image's
    // per-host allowlist cannot express it.
    <img
      // Keyed by URL so switching gateways remounts rather than
      // reusing an element the browser has already marked broken.
      key={current}
      src={current}
      alt=""
      aria-hidden
      width={size}
      height={size}
      loading="lazy"
      decoding="async"
      referrerPolicy="no-referrer"
      onError={() => setAttempt((n) => n + 1)}
      className="inline-block shrink-0 rounded-full bg-[var(--bg-tertiary)] object-cover"
      style={{ width: size, height: size }}
    />
  );
}
