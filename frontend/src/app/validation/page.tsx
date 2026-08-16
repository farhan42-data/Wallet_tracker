"use client";

/**
 * Scientific Validation (Phase E).
 *
 * Out-of-sample walk-forward results. This page is deliberately blunt: it
 * shows what the validation actually concluded, including "we cannot tell
 * yet". Nothing is rounded up into a claim the statistics do not support.
 *
 * Every number is read from the persisted experiment. A null is rendered
 * as its reason, never as zero.
 */

import { useState } from "react";
import useSWR from "swr";
import {
  getValidations,
  getValidation,
  getValidationTails,
  getValidationFolds,
  getValidationComparison,
  runWalkForward,
} from "@/lib/api";

const VERDICT_STYLE: Record<string, string> = {
  GENERALIZES: "border-emerald-500/40 bg-emerald-500/10 text-emerald-300",
  DOES_NOT_GENERALIZE: "border-red-500/40 bg-red-500/10 text-red-300",
  INCONCLUSIVE: "border-amber-500/40 bg-amber-500/10 text-amber-300",
  INSUFFICIENT_SAMPLE: "border-amber-500/40 bg-amber-500/10 text-amber-300",
};

/** Renders a value, or the reason it is missing — never a fake zero. */
function Val({
  value,
  suffix = "",
  missing = "NO DATA",
}: {
  value: number | null | undefined;
  suffix?: string;
  missing?: string;
}) {
  if (value === null || value === undefined) {
    return <span className="text-[var(--text-muted)] text-xs">{missing}</span>;
  }
  const tone =
    value > 0 ? "text-emerald-400" : value < 0 ? "text-red-400" : "";
  return (
    <span className={tone}>
      {value.toFixed(2)}
      {suffix}
    </span>
  );
}

function Card({
  title,
  children,
  subtitle,
}: {
  title: string;
  subtitle?: string;
  children: React.ReactNode;
}) {
  return (
    <section className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-secondary)] p-5">
      <h2 className="text-sm font-semibold text-[var(--text-primary)]">
        {title}
      </h2>
      {subtitle && (
        <p className="mt-1 text-xs text-[var(--text-muted)]">{subtitle}</p>
      )}
      <div className="mt-4">{children}</div>
    </section>
  );
}

export default function ValidationPage() {
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const { data: list, mutate: refetchList } = useSWR(
    "validations",
    getValidations
  );

  const latestId = list?.experiments?.[0]?.id ?? null;

  const { data: exp } = useSWR(
    latestId ? ["validation", latestId] : null,
    () => getValidation(latestId as string)
  );
  const { data: tails } = useSWR(
    latestId ? ["validation-tails", latestId] : null,
    () => getValidationTails(latestId as string)
  );
  // Folds and the superiority test are served by their own endpoints —
  // the summary document does not carry them.
  const { data: foldDoc } = useSWR(
    latestId ? ["validation-folds", latestId] : null,
    () => getValidationFolds(latestId as string)
  );
  const { data: cmpDoc } = useSWR(
    latestId ? ["validation-comparison", latestId] : null,
    () => getValidationComparison(latestId as string)
  );

  async function onRun() {
    setRunning(true);
    setError(null);
    try {
      await runWalkForward({
        n_folds: 4,
        test_fraction: 0.2,
        embargo_hold_multiple: 1.0,
        initial_capital_sol: 10.0,
      });
      await refetchList();
    } catch (e: any) {
      setError(e?.message ?? "Validation failed");
    } finally {
      setRunning(false);
    }
  }

  // The list/detail endpoints carry the verdict as a bare string; the
  // comparison endpoint carries the reasoned object. Prefer the latter.
  const verdictObj =
    cmpDoc?.verdict && typeof cmpDoc.verdict === "object"
      ? cmpDoc.verdict
      : exp?.verdict
      ? { verdict: String(exp.verdict), reason: exp.conclusion ?? "" }
      : null;
  const folds = foldDoc?.folds ?? [];
  const diag = exp?.diagnostics ?? {};
  const comparison = cmpDoc?.comparison ?? exp?.comparison;

  return (
    <div className="space-y-6 p-8">
      <header className="flex items-start justify-between">
        <div>
          <h1 className="text-xl font-bold text-[var(--text-primary)]">
            Scientific Validation
          </h1>
          <p className="mt-1 text-sm text-[var(--text-muted)]">
            Walk-forward out-of-sample testing with purging, embargo and
            point-in-time scoring. Measures whether the edge is real — it does
            not try to make it look real.
          </p>
        </div>
        <button
          onClick={onRun}
          disabled={running}
          className="rounded-md bg-[var(--accent)] px-4 py-2 text-sm font-medium text-black disabled:opacity-50"
        >
          {running ? "Running… (may take minutes)" : "Run walk-forward"}
        </button>
      </header>

      {error && (
        <div className="rounded-md border border-red-500/40 bg-red-500/10 p-3 text-sm text-red-300">
          {error}
        </div>
      )}

      {!latestId && (
        <div className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-secondary)] p-6 text-sm text-[var(--text-muted)]">
          No validation experiment has been run yet. Nothing is shown because
          there is nothing measured.
        </div>
      )}

      {verdictObj && (
        <div
          className={`rounded-lg border p-5 ${
            VERDICT_STYLE[verdictObj.verdict] ?? "border-[var(--border-color)]"
          }`}
        >
          <div className="text-xs uppercase tracking-wider opacity-70">
            Out-of-sample verdict
          </div>
          <div className="mt-1 text-2xl font-bold">{verdictObj.verdict}</div>
          <p className="mt-2 text-sm opacity-90">{verdictObj.reason}</p>
        </div>
      )}

      {exp && (
        <div className="grid gap-6 lg:grid-cols-2">
          <Card
            title="Leakage controls"
            subtitle="How train and test were kept apart."
          >
            <dl className="space-y-2 text-sm">
              <div className="flex justify-between gap-4">
                <dt className="text-[var(--text-muted)]">Fold spacing</dt>
                <dd className="font-mono">{diag.fold_spacing ?? "—"}</dd>
              </div>
              <div className="flex justify-between gap-4">
                <dt className="text-[var(--text-muted)]">Geometry</dt>
                <dd className="font-mono">{diag.geometry ?? "—"}</dd>
              </div>
              <div className="flex justify-between gap-4">
                <dt className="text-[var(--text-muted)]">Embargo</dt>
                <dd className="font-mono">
                  {diag.embargo_seconds != null
                    ? `${diag.embargo_seconds}s`
                    : "—"}
                </dd>
              </div>
              <div className="flex justify-between gap-4">
                <dt className="text-[var(--text-muted)]">Usable folds</dt>
                <dd className="font-mono">
                  {diag.usable_folds ?? "—"} / {diag.folds_generated ?? "—"}
                </dd>
              </div>
              <div className="flex justify-between gap-4">
                <dt className="text-[var(--text-muted)]">Observations</dt>
                <dd className="font-mono">{diag.total_observations ?? "—"}</dd>
              </div>
            </dl>
            {diag.embargo_rationale && (
              <p className="mt-3 border-t border-[var(--border-color)] pt-3 text-xs text-[var(--text-muted)]">
                {diag.embargo_rationale}
              </p>
            )}
            {diag.geometry_warning && (
              <p className="mt-2 text-xs text-amber-400/80">
                {diag.geometry_warning}
              </p>
            )}
          </Card>

          <Card
            title="Superiority test"
            subtitle="Bootstrapped comparison against the naive baseline."
          >
            {comparison?.status === "OK" ? (
              <dl className="space-y-2 text-sm">
                <div className="flex justify-between">
                  <dt className="text-[var(--text-muted)]">
                    P(strategy superior)
                  </dt>
                  <dd className="font-mono">
                    <Val value={comparison.probability_superior} suffix="" />
                  </dd>
                </div>
                <div className="flex justify-between">
                  <dt className="text-[var(--text-muted)]">Samples</dt>
                  <dd className="font-mono">
                    {comparison.strategy_n} vs {comparison.baseline_n}
                  </dd>
                </div>
              </dl>
            ) : (
              <div className="text-sm">
                <div className="font-mono text-amber-400">
                  {comparison?.status ?? "NO DATA"}
                </div>
                <p className="mt-2 text-xs text-[var(--text-muted)]">
                  {comparison?.reason ??
                    "No comparison was produced for this experiment."}
                </p>
              </div>
            )}
          </Card>

          <Card
            title="Per-fold out-of-sample returns"
            subtitle="Each fold trains only on data strictly before its test window."
          >
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="text-xs uppercase text-[var(--text-muted)]">
                  <tr>
                    <th className="pb-2">Fold</th>
                    <th className="pb-2">Test</th>
                    <th className="pb-2">Purged</th>
                    <th className="pb-2">Emb.</th>
                    <th className="pb-2 text-right">Naive</th>
                    <th className="pb-2 text-right">Intelligent</th>
                  </tr>
                </thead>
                <tbody className="font-mono">
                  {folds.map((f: any) => {
                    const intel = f.strategies?.intelligent;
                    const naive = f.strategies?.naive_delayed;
                    return (
                      <tr
                        key={f.index}
                        className="border-t border-[var(--border-color)]"
                      >
                        <td className="py-2">{f.index}</td>
                        <td className="py-2">{f.test_trades}</td>
                        <td className="py-2">{f.purged_trade_count}</td>
                        <td className="py-2">{f.embargoed_trade_count}</td>
                        <td className="py-2 text-right">
                          <Val
                            value={naive?.oos_return_pct}
                            suffix="%"
                            missing={naive?.status ?? "—"}
                          />
                        </td>
                        <td className="py-2 text-right">
                          <Val
                            value={intel?.oos_return_pct}
                            suffix="%"
                            missing={intel?.status ?? "—"}
                          />
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <p className="mt-3 text-xs text-[var(--text-muted)]">
              NO_TRADES means the filter declined every opportunity in that
              fold. That is abstention, not a 0% return, and it is excluded
              from the aggregate rather than counted as break-even.
            </p>
          </Card>

          <Card
            title="Tail capture"
            subtitle="Returns are fat-tailed: missing the top few trades decides the outcome."
          >
            {tails?.status === "OK" || tails?.tail_capture?.status === "OK" ? (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead className="text-xs uppercase text-[var(--text-muted)]">
                    <tr>
                      <th className="pb-2">Slice</th>
                      <th className="pb-2 text-right">Captured</th>
                      <th className="pb-2 text-right">Skipped</th>
                      <th className="pb-2 text-right">Capture</th>
                    </tr>
                  </thead>
                  <tbody className="font-mono">
                    {["top_1pct", "top_5pct", "top_10pct", "top_20pct"].map(
                      (k) => {
                        const t = (tails.tail_capture ?? tails)[k];
                        if (!t) return null;
                        return (
                          <tr
                            key={k}
                            className="border-t border-[var(--border-color)]"
                          >
                            <td className="py-2">{k.replace("_", " ")}</td>
                            <td className="py-2 text-right">{t.captured}</td>
                            <td className="py-2 text-right">{t.skipped}</td>
                            <td className="py-2 text-right">
                              <Val value={t.capture_ratio_pct} suffix="%" />
                            </td>
                          </tr>
                        );
                      }
                    )}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="text-sm text-[var(--text-muted)]">
                {tails?.reason ??
                  tails?.tail_capture?.reason ??
                  "No tail analysis available for this experiment."}
              </div>
            )}
          </Card>
        </div>
      )}

      {exp && (
        <p className="text-xs text-[var(--text-muted)]">
          Experiment {exp.id} · accounting engine{" "}
          {cmpDoc?.accounting_note ?? "PORTFOLIO_SIMULATOR"} · seed{" "}
          {exp.config?.seed}
        </p>
      )}
    </div>
  );
}
