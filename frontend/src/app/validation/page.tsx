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
import { STEADY_MS } from "@/lib/swr";
import {
  getValidations,
  getValidation,
  getValidationTails,
  getValidationFolds,
  getValidationComparison,
  getValidationHoldout,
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

  // The LIST polls; the per-run documents below do not.
  //
  // A validation run is started here and finishes minutes later in a
  // worker, so without this the page sat on a stale list and the user
  // had to reload to discover their own run had completed. Once a run
  // IS complete its documents are immutable — folds, tails and the
  // superiority test never change for a given id — so re-fetching them
  // on a timer would spend requests to receive identical bytes.
  // Polling the list is what surfaces a new or finished run; the
  // documents then load once, keyed by that id.
  const { data: list, mutate: refetchList } = useSWR(
    "validations",
    getValidations,
    { refreshInterval: STEADY_MS }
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
  const { data: holdoutDoc } = useSWR(
    latestId ? ["validation-holdout", latestId] : null,
    () => getValidationHoldout(latestId as string).catch(() => null)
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
  const holdout = holdoutDoc?.wallet_holdout ?? exp?.wallet_holdout ?? null;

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
                <dt className="text-[var(--text-muted)]">Embargo derivation</dt>
                <dd className="font-mono text-xs">
                  {diag.embargo_derivation ?? "—"}
                </dd>
              </div>
              <div className="flex justify-between gap-4">
                <dt className="text-[var(--text-muted)]">Pinned span</dt>
                <dd className="font-mono text-xs">
                  {diag.span_start
                    ? `${String(diag.span_start).slice(0, 10)} → ${String(
                        diag.span_end
                      ).slice(0, 10)}`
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
            {Array.isArray(diag.embargo_per_fold) && (
              <div className="mt-3 border-t border-[var(--border-color)] pt-3">
                <p className="mb-2 text-xs text-[var(--text-muted)]">
                  Each fold&apos;s embargo is derived only from positions
                  closed before its own test window — never from the whole
                  dataset.
                </p>
                <table className="w-full text-left text-xs font-mono">
                  <thead className="text-[var(--text-muted)]">
                    <tr>
                      <th className="pb-1">Fold</th>
                      <th className="pb-1 text-right">Embargo</th>
                      <th className="pb-1 text-right">Derived as of</th>
                    </tr>
                  </thead>
                  <tbody>
                    {diag.embargo_per_fold.map((e: any) => (
                      <tr key={e.fold}>
                        <td className="py-0.5">{e.fold}</td>
                        <td className="py-0.5 text-right">
                          {e.embargo_seconds}s
                        </td>
                        <td className="py-0.5 text-right">
                          {String(e.embargo_training_cutoff ?? "—").slice(0, 10)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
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
              &quot;Training&quot; here is an expanding historical information
              set, not a fitted model — the scoring rules have no parameters
              learned from the fold.
            </p>
            <p className="mt-2 text-xs text-[var(--text-muted)]">
              NO_TRADES means the filter declined every opportunity in that
              fold. That is abstention, not a 0% return, and it is excluded
              from the aggregate rather than counted as break-even.
            </p>
          </Card>

          <Card
            title="Tail capture"
            subtitle="Returns are fat-tailed: missing the top few trades decides the outcome."
          >
            <p className="mb-3 rounded border border-amber-500/30 bg-amber-500/5 p-2 text-xs text-amber-300/90">
              Directionally consistent with the tail-loss hypothesis, but the
              out-of-sample pool is too small to establish replication. The
              top-1% slice is a single opportunity.
            </p>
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
          <Card
            title="Cross-wallet generalisation"
            subtitle="Whole wallets withheld, then evaluated. Executed — or declared untestable."
          >
            {holdout ? (
              <>
                <div className="mb-3 flex items-center gap-2">
                  <span
                    className={`rounded px-2 py-0.5 text-xs font-mono ${
                      holdout.status === "EXECUTED"
                        ? "bg-emerald-500/15 text-emerald-300"
                        : "bg-amber-500/15 text-amber-300"
                    }`}
                  >
                    {holdout.status}
                  </span>
                  <span className="text-xs text-[var(--text-muted)]">
                    {holdout.reason}
                  </span>
                </div>

                {holdout.rotations?.length > 0 && (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-sm">
                      <thead className="text-xs uppercase text-[var(--text-muted)]">
                        <tr>
                          <th className="pb-2">Held-out wallet</th>
                          <th className="pb-2 text-right">Trades</th>
                          <th className="pb-2 text-right">Naive</th>
                          <th className="pb-2 text-right">Intelligent</th>
                        </tr>
                      </thead>
                      <tbody className="font-mono">
                        {holdout.rotations.map((r: any) => (
                          <tr
                            key={r.holdout_wallet}
                            className="border-t border-[var(--border-color)]"
                          >
                            <td className="py-2 text-xs">
                              {r.holdout_wallet.slice(0, 6)}…
                              {r.holdout_wallet.slice(-4)}
                            </td>
                            <td className="py-2 text-right">{r.test_trades}</td>
                            <td className="py-2 text-right">
                              <Val
                                value={
                                  r.strategies?.naive_delayed?.oos_return_pct
                                }
                                suffix="%"
                                missing={r.strategies?.naive_delayed?.status}
                              />
                            </td>
                            <td className="py-2 text-right">
                              <Val
                                value={
                                  r.strategies?.intelligent?.oos_return_pct
                                }
                                suffix="%"
                                missing={r.strategies?.intelligent?.status}
                              />
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}

                {holdout.excluded_synthetic_wallets?.length > 0 && (
                  <p className="mt-3 text-xs text-[var(--text-muted)]">
                    Excluded {holdout.excluded_synthetic_wallets.length} seeded
                    test fixture(s) — those addresses are not valid Solana
                    public keys and their trades are not evidence.
                  </p>
                )}
                {holdout.scoring_note && (
                  <p className="mt-2 text-xs text-[var(--text-muted)]">
                    {holdout.scoring_note}
                  </p>
                )}
              </>
            ) : (
              <p className="text-sm text-[var(--text-muted)]">
                This experiment carries no cross-wallet holdout result.
              </p>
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
