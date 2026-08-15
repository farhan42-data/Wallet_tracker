"use client";

export default function LiveActivityPage() {
  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-[var(--text-primary)]">
          Live Activity
        </h2>
        <p className="text-sm text-[var(--text-muted)]">
          Real-time wallet events and copy decisions
        </p>
      </div>

      <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-[var(--border-color)] bg-[var(--bg-card)] py-16">
        <span className="text-4xl">⚡</span>
        <h3 className="mt-4 text-lg font-semibold text-[var(--text-primary)]">
          Live Feed
        </h3>
        <p className="mt-2 max-w-sm text-center text-sm text-[var(--text-muted)]">
          When wallet monitoring is active, real-time events will appear here
          with COPY/SKIP decisions, scores, and price analysis.
        </p>
      </div>
    </div>
  );
}
