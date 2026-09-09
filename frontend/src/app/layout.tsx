import type { Metadata } from "next";
import { Inter, JetBrains_Mono } from "next/font/google";
import "./globals.css";

/* THE FONT WAS NEVER ACTUALLY LOADED.
 *
 * `globals.css` asked for "Inter" in a font-family stack and nothing
 * ever fetched it, so every screen silently rendered in system-ui —
 * the stack's fallback. It looked deliberate and was not.
 *
 * `next/font` self-hosts the files at build time: no runtime request to
 * Google, no layout shift from a late swap, and no third-party host
 * learning the URL of a private trading dashboard on every page load. */
const inter = Inter({
  subsets: ["latin"],
  variable: "--font-sans",
  display: "swap",
});

/* Numbers get a real monospace with tabular figures, so a P&L updating
 * twice a second does not shift the column it lives in. */
const mono = JetBrains_Mono({
  subsets: ["latin"],
  variable: "--font-mono",
  display: "swap",
});
import { Sidebar } from "@/components/layout/Sidebar";
import { TopBar } from "@/components/layout/TopBar";
import { SWRProvider } from "@/components/SWRProvider";

export const metadata: Metadata = {
  title: "Wallet Autopilot",
  description: "Intelligent wallet replication for Solana",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en" className={`${inter.variable} ${mono.variable}`}>
      <body className="font-sans antialiased">
        <SWRProvider>
          <div className="flex h-screen overflow-hidden">
            {/* Sidebar Navigation */}
            <Sidebar />

            {/* Main Content */}
            <div className="flex flex-1 flex-col overflow-hidden">
              <TopBar />
              <main className="flex-1 overflow-y-auto p-6">{children}</main>
            </div>
          </div>
        </SWRProvider>
      </body>
    </html>
  );
}
