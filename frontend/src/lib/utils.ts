import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function shortenAddress(address: string, chars = 4): string {
  return `${address.slice(0, chars)}...${address.slice(-chars)}`;
}

export function formatUSD(value: number): string {
  if (Math.abs(value) >= 1_000_000) {
    return `$${(value / 1_000_000).toFixed(2)}M`;
  }
  if (Math.abs(value) >= 1_000) {
    return `$${(value / 1_000).toFixed(1)}K`;
  }
  return `$${value.toFixed(2)}`;
}

export function formatSOL(value: number): string {
  if (Math.abs(value) >= 1_000) {
    return `${(value / 1_000).toFixed(2)}K SOL`;
  }
  return `${value.toFixed(4)} SOL`;
}

export function formatPct(value: number): string {
  const sign = value >= 0 ? "+" : "";
  return `${sign}${value.toFixed(2)}%`;
}

export function formatLatency(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export function riskColor(level: string): string {
  switch (level.toUpperCase()) {
    case "LOW":
      return "text-accent-green";
    case "MEDIUM":
      return "text-accent-yellow";
    case "HIGH":
      return "text-accent-red";
    default:
      return "text-text-muted";
  }
}

export function pnlColor(value: number): string {
  if (value > 0) return "text-accent-green";
  if (value < 0) return "text-accent-red";
  return "text-text-muted";
}

export function modeColor(mode: string): string {
  switch (mode.toUpperCase()) {
    case "RESEARCH":
      return "text-accent-purple";
    case "PAPER":
      return "text-accent-yellow";
    case "SHADOW":
      return "text-accent-blue";
    case "LIVE":
      return "text-accent-red";
    default:
      return "text-text-muted";
  }
}

export function modeEmoji(mode: string): string {
  switch (mode.toUpperCase()) {
    case "RESEARCH":
      return "🟣";
    case "PAPER":
      return "🟡";
    case "SHADOW":
      return "🔵";
    case "LIVE":
      return "🔴";
    default:
      return "⚪";
  }
}
