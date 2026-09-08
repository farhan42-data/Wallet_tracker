"use client";

/**
 * Tail-aware research (Phase F).
 *
 * Discovery, not optimisation. The page is arranged so the confound
 * verdict is read before the correlation table — a pooled correlation is
 * not a finding until wallet identity and the time trend are ruled out.
 *
 * Every number traces to a persisted research experiment. Nulls render as
 * their reason.
 */

import { useState } from "react";
import useSWR from "swr";
import { STEADY_MS, SLOW_MS } from "@/lib/swr";
import {
  getResearchRuns,
  getResearchRun,
  getResearchFeatures,
  getResearchFilterFailures,
  getResearchArchetypes,
  getResearchModels,
  getResearchReport,
  runResearch,
} from "@/lib/api";

const VERDICT_STYLE: Record<string, string> = {
  SURVIVES_WITHIN_WALLET: "bg-emerald-500/15 text-emerald-300",
  CONFOUNDED_BY_WALLET: "bg-red-500/15 text-red-300",
  CONFOUNDED_BY_TIME: "bg-orange-500/15 text-orange-300",
  UNVERIFIABLE: "bg-amber-500/15 text-amber-300",
  NO_EVIDENCE: "bg-[var(--bg-tertiary)] text-[var(--text-muted)]",
};

const HYP_STYLE: Record<string, string> = {
  SUPPORTED: "bg-emerald-500/15 text-emerald-300",
  CONTRADICTED: "bg-red-500/15 text-red-300",
  INSUFFICIENT_SAMPLE: "bg-amber-500/15 text-amber-300",
};

function Num({
  v,
  suffix = "",
  missing = "—",
  digits = 2,
}: {
  v: number | null | undefined;
  suffix?: string;
  missing?: string;
  digits?: number;
}) {
  if (v === null || v === undefined)
    return <span className="text-xs text-[var(--text-muted)]">{missing}</span>;
  const tone = v > 0 ? "text-emerald-400" : v < 0 ? "text-red-400" : "";
  return (
    <span className={tone}>
      {v.toFixed(digits)}
      {suffix}
    </span>
  );
}

function Card({
  title,
  subtitle,
  children,
  wide,
}: {
  title: string;
  subtitle?: string;
  children: React.ReactNode;
  wide?: boolean;
}) {
  return (
    <section
      className={`rounded-lg border border-[var(--border-color)] bg-[var(--bg-secondary)] p-5 ${
        wide ? "lg:col-span-2" : ""
      }`}
    >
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

export default function TailResearchPage() {
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const { data: list, mutate } = useSWR("research-runs", getResearchRuns, {
    // A run started elsewhere should appear without a manual reload.
    refreshInterval: STEADY_MS,
  });
  const id: string | null = list?.experiments?.[0]?.id ?? null;

  const { data: run } = useSWR(id ? ["r", id] : null, () =>
    getResearchRun(id as string)
  );
  const { data: feats } = useSWR(id ? ["rf", id] : null, () =>
    getResearchFeatures(id as string)
  );
  const { data: fails } = useSWR(id ? ["rx", id] : null, () =>
    getResearchFilterFailures(id as string)
  );
  const { data: arch } = useSWR(id ? ["ra", id] : null, () =>
    getResearchArchetypes(id as string)
  );
  const { data: models } = useSWR(id ? ["rm", id] : null, () =>
    getResearchModels(id as string)
  );
  const { data: report } = useSWR(id ? ["rr", id] : null, () =>
    getResearchReport(id as string)
  );

  async function onRun() {
    setRunning(true);
    setError(null);
    try {
      await runResearch({ n_folds: 4, test_fraction: 0.2 });
      await mutate();
    } catch (e: any) {
      setError(e?.message ?? "Research run failed");
    } finally {
      setRunning(false);
    }
  }

  const ds = run?.dataset;
  const suff = run?.data_sufficiency;
  const conf = feats?.confounds;
  const ff = fails?.filter_failures;
  const rob = models?.robustness;

  return (
    <div className="space-y-6 p-8">
      <header className="flex items-start justify-between gap-6">
        <div>
          <h1 className="text-xl font-bold text-[var(--text-primary)]">
            Tail-Aware Research
          </h1>
          <p className="mt-1 max-w-3xl text-sm text-[var(--text-muted)]">
            Which characteristics — observable before entry — predict the
            outcome we would actually obtain after latency, slippage, fees
            and capital limits. Discovery only: no production weight or
            threshold is changed by anything on this page.
          </p>
        </div>
        <button
          onClick={onRun}
          disabled={running}
          className="shrink-0 rounded-md bg-[var(--accent)] px-4 py-2 text-sm font-medium text-black disabled:opacity-50"
        >
          {running ? "Running…" : "Run research"}
        </button>
      </header>

      {error && (
        <div className="rounded-md border border-red-500/40 bg-red-500/10 p-3 text-sm text-red-300">
          {error}
        </div>
      )}

      {!id && (
        <div className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-secondary)] p-6 text-sm text-[var(--text-muted)]">
          No research experiment has been run yet.
        </div>
      )}

      {run?.validity && !run.validity.is_valid && (
        <div className="rounded-lg border border-red-500/40 bg-red-500/10 p-5">
          <div className="text-xs uppercase tracking-wider text-red-300/70">
            Research validity
          </div>
          <div className="mt-1 text-lg font-bold text-red-300">
            {run.validity.status}
          </div>
          <p className="mt-2 text-sm text-red-200/90">
            This result is not current evidence. It was produced under
            assumptions that have since changed, so its numbers describe
            data or code that no longer exists in that form.
          </p>
          <ul className="mt-2 space-y-1 text-xs text-red-200/80">
            {(run.validity.reasons ?? []).slice(0, 6).map((r: any, i: number) => (
              <li key={i}>
                <span className="font-mono">{r.field}</span>: {r.reason}
              </li>
            ))}
          </ul>
        </div>
      )}

      {run?.dataset_identity_fingerprint && (
        <p className="text-xs text-[var(--text-muted)]">
          Dataset fingerprint {run.dataset_identity_fingerprint}
        </p>
      )}

      {suff && (
        <div
          className={`rounded-lg border p-5 ${
            suff.sufficient_to_optimise_production_filter
              ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
              : "border-amber-500/40 bg-amber-500/10 text-amber-300"
          }`}
        >
          <div className="text-xs uppercase tracking-wider opacity-70">
            Data sufficiency
          </div>
          <div className="mt-1 text-lg font-bold">
            {suff.sufficient_to_optimise_production_filter
              ? "SUFFICIENT"
              : "NOT SUFFICIENT TO OPTIMISE"}
          </div>
          <p className="mt-2 text-sm opacity-90">{suff.headline}</p>
          <p className="mt-2 text-xs opacity-75">
            {suff.confidence_limitation}
          </p>
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        {ds && (
          <Card title="Dataset" subtitle="What the research actually ran on.">
            <dl className="space-y-2 text-sm">
              {[
                ["Observations", ds.observations],
                ["Settled (executable outcome)", ds.settled_observations],
                ["Funded", ds.funded_observations],
                ["Wallets", ds.wallets?.length],
                [
                  "Date range",
                  `${String(ds.date_range_start).slice(0, 10)} → ${String(
                    ds.date_range_end
                  ).slice(0, 10)}`,
                ],
              ].map(([k, v]) => (
                <div key={String(k)} className="flex justify-between gap-4">
                  <dt className="text-[var(--text-muted)]">{k}</dt>
                  <dd className="font-mono">{String(v)}</dd>
                </div>
              ))}
            </dl>
            {ds.unavailable_features?.length > 0 && (
              <p className="mt-3 border-t border-[var(--border-color)] pt-3 text-xs text-[var(--text-muted)]">
                <span className="text-amber-400/90">Unavailable in data:</span>{" "}
                {ds.unavailable_features.join(", ")} — these are reported
                missing rather than defaulted to a value.
              </p>
            )}
            {run?.production_scoring_fingerprint && (
              <p className="mt-2 text-xs text-[var(--text-muted)]">
                Production scoring fingerprint{" "}
                {run.production_scoring_fingerprint.unchanged
                  ? "unchanged"
                  : "CHANGED"}{" "}
                ({run.production_scoring_fingerprint.before}).
              </p>
            )}
          </Card>
        )}

        {conf && (
          <Card
            title="Confound check"
            subtitle="Read this before the correlation table."
          >
            <p className="text-sm text-[var(--text-primary)]">
              {conf.headline}
            </p>
            <div className="mt-3 space-y-2 text-xs">
              <div className="flex justify-between gap-4">
                <span className="text-[var(--text-muted)]">
                  Test rows by wallet
                </span>
                <span className="font-mono">
                  {conf.wallet_composition?.per_wallet
                    ?.map((w: any) => `${w.wallet.slice(0, 4)}…:${w.rows}`)
                    .join("  ")}
                </span>
              </div>
              <div className="flex justify-between gap-4">
                <span className="text-[var(--text-muted)]">
                  Outcome drift over time (rho)
                </span>
                <span className="font-mono">
                  <Num v={conf.time_trend?.rho} digits={3} /> (p{" "}
                  {conf.time_trend?.p_value})
                </span>
              </div>
            </div>
            <p className="mt-3 text-xs text-[var(--text-muted)]">
              {conf.why_this_matters}
            </p>
          </Card>
        )}

        {feats?.features && (
          <Card
            title="Feature evidence"
            subtitle="Pooled correlation, then what survives the confound checks."
            wide
          >
            <div className="max-h-96 overflow-auto">
              <table className="w-full text-left text-sm">
                <thead className="sticky top-0 bg-[var(--bg-secondary)] text-xs uppercase text-[var(--text-muted)]">
                  <tr>
                    <th className="pb-2">Feature</th>
                    <th className="pb-2 text-right">n</th>
                    <th className="pb-2 text-right">rho</th>
                    <th className="pb-2 text-right">p</th>
                    <th className="pb-2">After confounds</th>
                  </tr>
                </thead>
                <tbody className="font-mono">
                  {feats.features.map((f: any) => {
                    const a = conf?.assessments?.find(
                      (x: any) => x.feature === f.feature
                    );
                    const v = a?.confound_verdict ?? "—";
                    return (
                      <tr
                        key={f.feature}
                        className="border-t border-[var(--border-color)]"
                      >
                        <td className="py-1.5 text-xs">{f.feature}</td>
                        <td className="py-1.5 text-right text-xs">
                          {f.spearman?.n ?? "—"}
                        </td>
                        <td className="py-1.5 text-right text-xs">
                          <Num v={f.spearman?.rho} digits={3} />
                        </td>
                        <td className="py-1.5 text-right text-xs">
                          {f.spearman?.p_value ?? "—"}
                        </td>
                        <td className="py-1.5">
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] ${
                              VERDICT_STYLE[v] ?? ""
                            }`}
                          >
                            {v}
                          </span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </Card>
        )}

        {ff && (
          <Card
            title="Filter failure analysis"
            subtitle="What the current filter's rejections actually cost."
          >
            {ff.status === "OK" ? (
              <>
                <dl className="space-y-2 text-sm">
                  {[
                    ["Copied", ff.copied],
                    ["Rejected (evaluable)", ff.rejected_evaluable],
                    ["Correct rejections", `${ff.correct_rejection_rate_pct}%`],
                    ["False rejections", `${ff.false_rejection_rate_pct}%`],
                    ["Tail misses", `${ff.tail_misses} (${ff.tail_miss_rate_pct}%)`],
                  ].map(([k, v]) => (
                    <div key={String(k)} className="flex justify-between gap-4">
                      <dt className="text-[var(--text-muted)]">{k}</dt>
                      <dd className="font-mono">{String(v)}</dd>
                    </div>
                  ))}
                  <div className="flex justify-between gap-4 border-t border-[var(--border-color)] pt-2">
                    <dt className="text-[var(--text-muted)]">P&L avoided</dt>
                    <dd className="font-mono">
                      <Num v={ff.pnl_avoided_sol} suffix=" SOL" digits={3} />
                    </dd>
                  </div>
                  <div className="flex justify-between gap-4">
                    <dt className="text-[var(--text-muted)]">P&L forgone</dt>
                    <dd className="font-mono">
                      <Num v={-ff.pnl_forgone_sol} suffix=" SOL" digits={3} />
                    </dd>
                  </div>
                  <div className="flex justify-between gap-4">
                    <dt className="text-[var(--text-muted)]">
                      …of which from tails
                    </dt>
                    <dd className="font-mono">
                      <Num
                        v={-ff.tail_pnl_forgone_sol}
                        suffix=" SOL"
                        digits={3}
                      />
                    </dd>
                  </div>
                  <div className="flex justify-between gap-4 border-t border-[var(--border-color)] pt-2 font-semibold">
                    <dt>Net filter effect</dt>
                    <dd className="font-mono">
                      <Num
                        v={ff.net_filter_effect_sol}
                        suffix=" SOL"
                        digits={3}
                      />
                    </dd>
                  </div>
                </dl>
                <p className="mt-3 text-xs text-[var(--text-muted)]">
                  {ff.interpretation}
                </p>
              </>
            ) : (
              <p className="text-sm text-[var(--text-muted)]">{ff.reason}</p>
            )}
          </Card>
        )}

        {fails?.hypotheses && (
          <Card
            title="FILTER_HURT hypotheses"
            subtitle="Each tested against evidence. None assumed true."
          >
            <ul className="space-y-2">
              {fails.hypotheses.map((h: any) => (
                <li key={h.hypothesis} className="text-xs">
                  <div className="flex items-start gap-2">
                    <span
                      className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] ${
                        HYP_STYLE[h.verdict] ?? ""
                      }`}
                    >
                      {h.verdict}
                    </span>
                    <span className="text-[var(--text-primary)]">
                      {h.statement}
                    </span>
                  </div>
                </li>
              ))}
            </ul>
          </Card>
        )}

        {arch?.wallet_archetypes && (
          <Card
            title="Wallet DNA"
            subtitle="Archetypes derived from measured behaviour, not hardcoded."
          >
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="text-xs uppercase text-[var(--text-muted)]">
                  <tr>
                    <th className="pb-2">Wallet</th>
                    <th className="pb-2">Archetype</th>
                    <th className="pb-2 text-right">Expectancy</th>
                    <th className="pb-2 text-right">Tail dep.</th>
                    <th className="pb-2">Copyable</th>
                  </tr>
                </thead>
                <tbody className="font-mono">
                  {Object.entries(arch.wallet_archetypes.wallets ?? {}).map(
                    ([addr, w]: [string, any]) => (
                      <tr
                        key={addr}
                        className="border-t border-[var(--border-color)]"
                      >
                        <td className="py-2 text-xs">
                          {addr.slice(0, 6)}…{addr.slice(-4)}
                        </td>
                        <td className="py-2 text-xs">{w.archetype}</td>
                        <td className="py-2 text-right text-xs">
                          <Num v={w.expectancy_pct} suffix="%" />
                        </td>
                        <td className="py-2 text-right text-xs">
                          <Num v={w.tail_dependence_pct} suffix="%" />
                        </td>
                        <td className="py-2 text-xs">
                          {w.copyability ?? w.status}
                        </td>
                      </tr>
                    )
                  )}
                </tbody>
              </table>
            </div>
            <p className="mt-3 text-xs text-[var(--text-muted)]">
              {arch.wallet_archetypes.caveat}
            </p>
          </Card>
        )}

        {models?.models && (
          <Card
            title="Models (out-of-sample)"
            subtitle="Simple and interpretable. A model must beat the constant baseline."
            wide
          >
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="text-xs uppercase text-[var(--text-muted)]">
                  <tr>
                    <th className="pb-2">Fold</th>
                    <th className="pb-2">Model</th>
                    <th className="pb-2">Status</th>
                    <th className="pb-2">Result</th>
                  </tr>
                </thead>
                <tbody className="font-mono text-xs">
                  {models.models.flatMap((m: any) =>
                    Object.entries(m.models).map(([name, r]: [string, any]) => (
                      <tr
                        key={`${m.fold}-${name}`}
                        className="border-t border-[var(--border-color)]"
                      >
                        <td className="py-1.5">{m.fold}</td>
                        <td className="py-1.5">{name}</td>
                        <td className="py-1.5">
                          <span
                            className={
                              r.status === "OK"
                                ? "text-[var(--text-primary)]"
                                : "text-amber-400"
                            }
                          >
                            {r.status}
                          </span>
                        </td>
                        <td className="py-1.5">
                          {r.status !== "OK" ? (
                            <span className="text-[var(--text-muted)]">
                              {r.reason}
                            </span>
                          ) : name === "ridge_regression" ? (
                            <>
                              MAE {r.test_mae} vs baseline{" "}
                              {r.constant_baseline_mae} —{" "}
                              <span
                                className={
                                  r.beats_constant_baseline
                                    ? "text-emerald-400"
                                    : "text-red-400"
                                }
                              >
                                {r.beats_constant_baseline
                                  ? "beats baseline"
                                  : "worse than baseline"}
                              </span>
                            </>
                          ) : name === "score_threshold" ? (
                            <>
                              threshold {r.fitted_threshold}, selected mean{" "}
                              {r.test_mean_selected ?? "—"} vs all{" "}
                              {r.test_mean_all} —{" "}
                              <span
                                className={
                                  r.beats_copy_everything
                                    ? "text-emerald-400"
                                    : "text-red-400"
                                }
                              >
                                {r.beats_copy_everything
                                  ? "beats copy-everything"
                                  : "no gain"}
                              </span>
                            </>
                          ) : name === "logistic_tail_classifier" ? (
                            <>
                              precision {r.precision ?? "—"} vs base rate{" "}
                              {r.test_base_rate}
                            </>
                          ) : (
                            <>MAE {r.test_mae}</>
                          )}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </Card>
        )}

        {rob && (
          <Card
            title="Robustness"
            subtitle="Does the result survive different execution assumptions?"
            wide
          >
            <p className="mb-3 text-sm">
              Sign stability:{" "}
              <span
                className={
                  rob.sign_stable ? "text-emerald-400" : "text-red-400"
                }
              >
                {rob.sign_stable ? "STABLE" : "FLIPS"}
              </span>
            </p>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="text-xs uppercase text-[var(--text-muted)]">
                  <tr>
                    <th className="pb-2">Assumptions</th>
                    <th className="pb-2 text-right">Settled</th>
                    <th className="pb-2 text-right">Mean return</th>
                    <th className="pb-2 text-right">Total P&L</th>
                    <th className="pb-2 text-right">Positive</th>
                  </tr>
                </thead>
                <tbody className="font-mono text-xs">
                  {rob.sweeps?.map((s: any) => (
                    <tr
                      key={s.label}
                      className="border-t border-[var(--border-color)]"
                    >
                      <td className="py-1.5">{s.label}</td>
                      <td className="py-1.5 text-right">{s.settled}</td>
                      <td className="py-1.5 text-right">
                        <Num v={s.mean_return_pct} suffix="%" />
                      </td>
                      <td className="py-1.5 text-right">
                        <Num v={s.total_pnl_sol} suffix=" SOL" digits={3} />
                      </td>
                      <td className="py-1.5 text-right">
                        {s.positive_share_pct}%
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="mt-3 text-xs text-[var(--text-muted)]">
              {rob.interpretation}
            </p>
          </Card>
        )}

        {report?.report && (
          <Card
            title="Research report"
            subtitle="The twelve questions, answered from persisted evidence only."
            wide
          >
            <ol className="space-y-4">
              {report.report.answers.map((a: any, i: number) => (
                <li key={i} className="text-sm">
                  <div className="flex items-start gap-2">
                    <span className="shrink-0 font-mono text-xs text-[var(--text-muted)]">
                      {i + 1}.
                    </span>
                    <div>
                      <p className="font-medium text-[var(--text-primary)]">
                        {a.question}
                      </p>
                      <p className="mt-1 text-xs text-[var(--text-muted)]">
                        <span
                          className={`mr-2 rounded px-1.5 py-0.5 text-[10px] ${
                            a.status === "OK"
                              ? "bg-[var(--bg-tertiary)]"
                              : "bg-amber-500/15 text-amber-300"
                          }`}
                        >
                          {a.status}
                        </span>
                        {a.answer}
                      </p>
                    </div>
                  </div>
                </li>
              ))}
            </ol>
            <p className="mt-4 border-t border-[var(--border-color)] pt-3 text-xs text-amber-300/80">
              {report.report.standing_caveat}
            </p>
          </Card>
        )}
      </div>

      {run && (
        <p className="text-xs text-[var(--text-muted)]">
          Experiment {run.id} · accounting engine {run.accounting_engine} ·
          seed {run.config?.seed} · research {run.config?.research_version}
        </p>
      )}
    </div>
  );
}
