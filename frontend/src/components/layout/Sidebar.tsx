"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { cn } from "@/lib/utils";

const navigation = [
  {
    name: "Overview",
    href: "/",
    icon: "📊",
  },
  {
    name: "Wallets",
    href: "/wallets",
    icon: "👛",
  },
  {
    name: "Live Activity",
    href: "/dashboard",
    icon: "⚡",
  },
  {
    name: "Trading",
    href: "/trading",
    icon: "📈",
  },
  {
    name: "Research",
    href: "/research",
    icon: "🔬",
  },
  {
    name: "Risk",
    href: "/risk",
    icon: "🛡️",
  },
  {
    name: "Analytics",
    href: "/analytics",
    icon: "📉",
  },
  {
    name: "Tail Research",
    href: "/research/tail",
    icon: "🧬",
  },
  {
    name: "Validation",
    href: "/validation",
    icon: "🧪",
  },
  {
    name: "Settings",
    href: "/settings",
    icon: "⚙️",
  },
];

export function Sidebar() {
  const pathname = usePathname();

  return (
    <aside className="flex w-64 flex-col border-r border-[var(--border-color)] bg-[var(--bg-secondary)]">
      {/* Logo */}
      <div className="flex h-16 items-center gap-3 border-b border-[var(--border-color)] px-6">
        <span className="text-2xl">🤖</span>
        <div>
          <h1 className="text-sm font-bold tracking-wide text-[var(--text-primary)]">
            WALLET AUTOPILOT
          </h1>
          <p className="text-[10px] font-medium tracking-widest text-[var(--text-muted)]">
            SOLANA
          </p>
        </div>
      </div>

      {/* Navigation */}
      <nav className="flex-1 space-y-1 px-3 py-4">
        {navigation.map((item) => {
          const isActive =
            pathname === item.href ||
            (item.href !== "/" && pathname.startsWith(item.href));
          return (
            <Link
              key={item.name}
              href={item.href}
              className={cn(
                "flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium transition-colors",
                isActive
                  ? "bg-[var(--bg-tertiary)] text-[var(--text-primary)]"
                  : "text-[var(--text-secondary)] hover:bg-[var(--bg-tertiary)] hover:text-[var(--text-primary)]"
              )}
            >
              <span className="text-lg">{item.icon}</span>
              {item.name}
            </Link>
          );
        })}
      </nav>

      {/* System Status */}
      <div className="border-t border-[var(--border-color)] p-4">
        <div className="flex items-center gap-2">
          <span className="status-dot online" />
          <span className="text-xs text-[var(--text-secondary)]">
            System Online
          </span>
        </div>
        <p className="mt-1 text-[10px] text-[var(--text-muted)]">v0.1.0</p>
      </div>
    </aside>
  );
}
