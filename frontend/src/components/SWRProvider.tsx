"use client";

/**
 * One place that decides how every hook in the app revalidates.
 *
 * `layout.tsx` is a server component and cannot hold context, so the
 * provider lives here and the layout wraps its children in it.
 */

import { SWRConfig } from "swr";
import { swrDefaults } from "@/lib/swr";

export function SWRProvider({ children }: { children: React.ReactNode }) {
  return <SWRConfig value={swrDefaults}>{children}</SWRConfig>;
}
