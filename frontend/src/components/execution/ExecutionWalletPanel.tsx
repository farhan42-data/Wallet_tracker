"use client";

/**
 * Execution wallet panel — connect Phantom, delegate signing, fund.
 *
 * THE THING THIS UI MUST NOT IMPLY
 *
 * That connecting Phantom enables automatic trading. It does not, and no
 * amount of engineering makes it. Phantom signs one transaction, in
 * response to one click, in an open tab; Solana has no standing spend
 * approval, so a browser wallet cannot authorise a swap while the user is
 * away from the keyboard.
 *
 * So the panel shows TWO wallets with two different jobs, and states the
 * limitation in the interface rather than burying it in documentation:
 *
 *   Phantom          identity + funding source. Cannot trade unattended.
 *   Autopilot signer backend-held key. Trades unattended. Holds only
 *                    what the user sends it.
 *
 * PHANTOM IS TALKED TO DIRECTLY, NOT THROUGH AN ADAPTER
 *
 * `@solana/wallet-adapter-react` is in package.json but was never
 * mounted. Adding a provider tree to the root layout for one panel would
 * put a wallet context around every page — including pages that must
 * never prompt for a signature — to obtain `connect()` and
 * `signMessage()`, both of which `window.solana` already exposes. The
 * injected provider is the same object the adapter wraps, so this is the
 * smaller change, not a workaround.
 */

import { useCallback, useEffect, useState } from "react";
import useSWR from "swr";
import {
  ApiError,
  BalanceResponse,
  ExecutionWalletState,
  beginConnect,
  completeConnect,
  createSigner,
  getExecutionBalances,
  getExecutionWallets,
} from "@/lib/api";

/** The subset of Phantom's injected provider this panel uses. */
interface PhantomProvider {
  isPhantom?: boolean;
  connect: (opts?: {
    onlyIfTrusted?: boolean;
  }) => Promise<{ publicKey: { toString: () => string } }>;
  signMessage: (
    message: Uint8Array,
    encoding?: string
  ) => Promise<{ signature: Uint8Array }>;
}

function getPhantom(): PhantomProvider | null {
  if (typeof window === "undefined") return null;
  const anyWindow = window as unknown as {
    phantom?: { solana?: PhantomProvider };
    solana?: PhantomProvider;
  };
  // `window.phantom.solana` is the current location; `window.solana` is
  // the legacy one and is also claimed by other wallets, so it is only
  // accepted when it identifies itself as Phantom.
  const provider = anyWindow.phantom?.solana ?? anyWindow.solana;
  return provider?.isPhantom ? provider : null;
}

/**
 * base58, because that is what Solana signatures are and the backend
 * decodes with `Signature.from_string`.
 *
 * Hand-written rather than pulling in a dependency for one 30-line
 * function on a page that already ships a wallet SDK it does not use.
 */
const B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";

function toBase58(bytes: Uint8Array): string {
  if (bytes.length === 0) return "";
  const digits: number[] = [0];
  for (let i = 0; i < bytes.length; i++) {
    let carry = bytes[i];
    for (let j = 0; j < digits.length; j++) {
      carry += digits[j] << 8;
      digits[j] = carry % 58;
      carry = (carry / 58) | 0;
    }
    while (carry > 0) {
      digits.push(carry % 58);
      carry = (carry / 58) | 0;
    }
  }
  // Leading zero bytes are significant and encode as '1'.
  let out = "";
  for (let i = 0; bytes[i] === 0 && i < bytes.length - 1; i++) out += "1";
  for (let i = digits.length - 1; i >= 0; i--) out += B58[digits[i]];
  return out;
}

function short(address: string, size = 6): string {
  if (!address) return "—";
  return `${address.slice(0, size)}…${address.slice(-size)}`;
}

function sol(v: number | null | undefined, dp = 4): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return `${v.toFixed(dp)} SOL`;
}

export function ExecutionWalletPanel() {
  const { data, error, mutate } = useSWR<ExecutionWalletState>(
    "execution-wallets",
    getExecutionWallets,
    { refreshInterval: 20000 }
  );
  const { data: balances, mutate: mutateBalances } = useSWR<BalanceResponse>(
    "execution-balances",
    getExecutionBalances,
    { refreshInterval: 30000 }
  );

  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<{
    kind: "ok" | "err";
    text: string;
  } | null>(null);
  const [hasPhantom, setHasPhantom] = useState<boolean | null>(null);

  useEffect(() => {
    setHasPhantom(getPhantom() !== null);
  }, []);

  const balanceFor = useCallback(
    (address?: string | null) =>
      balances?.balances.find((b) => b.address === address) ?? null,
    [balances]
  );

  async function connectPhantom() {
    setBusy("connect");
    setMessage(null);
    try {
      const provider = getPhantom();
      if (!provider) throw new Error("Phantom is not installed.");

      const { publicKey } = await provider.connect();
      const address = publicKey.toString();

      // The server issues the challenge. We sign what it sends, byte for
      // byte — see the file header for why the client must not build it.
      const { message: challenge } = await beginConnect(address);
      const { signature } = await provider.signMessage(
        new TextEncoder().encode(challenge),
        "utf8"
      );

      await completeConnect(address, toBase58(signature));
      setMessage({
        kind: "ok",
        text: `Connected ${short(address)} and verified ownership by signature.`,
      });
      mutate();
      mutateBalances();
    } catch (e) {
      // A user closing the Phantom prompt is a normal outcome, not a
      // fault. Reporting it as an error trains people to ignore errors.
      const raw = e instanceof ApiError ? e.message : String(e);
      const rejected =
        raw.includes("User rejected") || raw.includes("4001");
      setMessage({
        kind: rejected ? "ok" : "err",
        text: rejected
          ? "Connection cancelled. Nothing was changed."
          : raw,
      });
    } finally {
      setBusy(null);
    }
  }

  async function makeSigner() {
    setBusy("signer");
    setMessage(null);
    try {
      const res = await createSigner();
      setMessage({ kind: "ok", text: res.funding_instructions });
      mutate();
      mutateBalances();
    } catch (e) {
      setMessage({
        kind: "err",
        text: e instanceof ApiError ? e.message : String(e),
      });
    } finally {
      setBusy(null);
    }
  }

  const identity = data?.identity ?? null;
  const signer = data?.signer ?? null;
  const network = data?.network;

  return (
    <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-card)] p-6">
      <div className="flex items-start justify-between">
        <div>
          <h3 className="text-sm font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Execution Wallets
          </h3>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            Your Phantom wallet identifies the account and funds trading.
            The Autopilot signer is what can actually trade while you are
            away.
          </p>
        </div>
        {network && (
          <span
            className="rounded-full px-3 py-1 text-xs font-bold"
            style={{
              background: network.is_mainnet
                ? "rgba(239,68,68,.15)"
                : "rgba(59,130,246,.15)",
              color: network.is_mainnet
                ? "var(--accent-red)"
                : "var(--accent-blue)",
            }}
          >
            {network.network.toUpperCase()}
          </span>
        )}
      </div>

      {error && (
        <div className="mt-4 rounded-lg border border-[var(--accent-red)] bg-[var(--accent-red)]/10 px-4 py-3">
          <p className="text-sm font-medium text-[var(--accent-red)]">
            Cannot load execution wallets
          </p>
          <p className="mt-1 text-xs text-[var(--text-secondary)]">
            {error instanceof ApiError ? error.message : String(error)}
          </p>
        </div>
      )}

      {message && (
        <div
          className={
            message.kind === "ok"
              ? "mt-4 rounded-lg border border-[var(--accent-green)]/40 bg-[var(--accent-green)]/5 px-4 py-3"
              : "mt-4 rounded-lg border border-[var(--accent-red)]/40 bg-[var(--accent-red)]/5 px-4 py-3"
          }
        >
          <p className="text-xs text-[var(--text-secondary)]">{message.text}</p>
        </div>
      )}

      {/* ── 1. Phantom identity ──────────────────────────────────── */}
      <div className="mt-5 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)] p-4">
        <div className="flex items-center justify-between">
          <div>
            <p className="text-sm font-medium text-[var(--text-primary)]">
              Phantom wallet
            </p>
            <p className="text-xs text-[var(--text-muted)]">
              Identity and funding source
            </p>
          </div>
          {identity ? (
            <div className="text-right">
              <p className="font-mono text-sm text-[var(--text-primary)]">
                {short(identity.address)}
              </p>
              <p className="text-xs text-[var(--accent-green)]">
                ✓ ownership verified
              </p>
            </div>
          ) : (
            <button
              onClick={connectPhantom}
              disabled={busy !== null || hasPhantom === false}
              title={
                hasPhantom === false
                  ? "Phantom is not installed in this browser"
                  : undefined
              }
              className="rounded-lg bg-[var(--accent-purple)] px-4 py-2 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-40"
            >
              {busy === "connect" ? "Waiting for Phantom…" : "Connect Phantom"}
            </button>
          )}
        </div>

        {identity && (
          <div className="mt-3 flex items-center justify-between border-t border-[var(--border-color)] pt-3">
            <span className="text-xs text-[var(--text-muted)]">Balance</span>
            <span className="font-mono text-sm text-[var(--text-secondary)]">
              {sol(balanceFor(identity.address)?.sol)}
              {balanceFor(identity.address)?.fresh === false && (
                // The load-bearing label. A cached balance shown without
                // it is a possibly-old number read as current.
                <span className="ml-2 text-[var(--accent-yellow)]">
                  · stale
                </span>
              )}
            </span>
          </div>
        )}

        {hasPhantom === false && (
          <p className="mt-3 text-xs text-[var(--accent-yellow)]">
            Phantom was not detected in this browser. Install it from
            phantom.app, then reload this page.
          </p>
        )}

        <p className="mt-3 text-xs text-[var(--text-muted)]">
          Connecting proves you own this wallet. It authorises no
          transaction and cannot move funds.
        </p>
      </div>

      {/* ── 2. Delegated signer ──────────────────────────────────── */}
      <div className="mt-4 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)] p-4">
        <div className="flex items-center justify-between">
          <div>
            <p className="text-sm font-medium text-[var(--text-primary)]">
              Autopilot signer
            </p>
            <p className="text-xs text-[var(--text-muted)]">
              The wallet that executes copy trades
            </p>
          </div>
          {signer ? (
            <div className="text-right">
              <p className="font-mono text-sm text-[var(--text-primary)]">
                {short(signer.address)}
              </p>
              <p className="text-xs text-[var(--accent-green)]">
                ✓ ready to sign
              </p>
            </div>
          ) : (
            <button
              onClick={makeSigner}
              disabled={busy !== null || !data?.key_vault_configured}
              title={
                data && !data.key_vault_configured
                  ? "EXECUTION_KEY_ENCRYPTION_KEY is not set, so a key cannot be encrypted at rest"
                  : undefined
              }
              className="rounded-lg bg-[var(--accent-blue)] px-4 py-2 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-40"
            >
              {busy === "signer" ? "Creating…" : "Create signing wallet"}
            </button>
          )}
        </div>

        {signer && (
          <>
            <div className="mt-3 flex items-center justify-between border-t border-[var(--border-color)] pt-3">
              <span className="text-xs text-[var(--text-muted)]">
                Trading balance
              </span>
              <span className="font-mono text-sm text-[var(--text-secondary)]">
                {sol(balanceFor(signer.address)?.sol)}
                {balanceFor(signer.address)?.fresh === false && (
                  <span className="ml-2 text-[var(--accent-yellow)]">
                    · stale
                  </span>
                )}
              </span>
            </div>
            <div className="mt-3 rounded border border-[var(--border-color)] bg-[var(--bg-primary)] p-2">
              <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
                Fund this address
              </p>
              <p className="mt-1 break-all font-mono text-xs text-[var(--text-secondary)]">
                {signer.address}
              </p>
            </div>
          </>
        )}

        {data && !data.key_vault_configured && (
          <p className="mt-3 text-xs text-[var(--accent-yellow)]">
            EXECUTION_KEY_ENCRYPTION_KEY is not set. A signing key will not
            be created without it — storing one unencrypted is not offered
            as an alternative.
          </p>
        )}

        <p className="mt-3 text-xs text-[var(--text-muted)]">
          Send only what you are willing to trade with. This wallet&apos;s
          key is held by the server — encrypted at rest — so it can trade
          while you are away. Your main holdings should stay in Phantom.
        </p>
      </div>

      {/* ── 3. Whether any of this can actually execute ──────────── */}
      {network && !network.execution_permitted && (
        <div className="mt-4 rounded-lg border border-[var(--accent-yellow)]/40 bg-[var(--accent-yellow)]/5 p-4">
          <p className="text-xs font-medium text-[var(--accent-yellow)]">
            Live execution is not enabled in this deployment
          </p>
          <ul className="mt-2 space-y-1">
            {network.blocking_reasons.map((r) => (
              <li key={r} className="text-xs text-[var(--text-muted)]">
                · {r}
              </li>
            ))}
          </ul>
          <p className="mt-2 text-xs text-[var(--text-muted)]">
            Wallets can still be connected and funded; no trade will be
            submitted until every condition above is met.
          </p>
        </div>
      )}

      {network && (
        <p className="mt-4 text-xs text-[var(--text-muted)]">{network.note}</p>
      )}
    </div>
  );
}
