/**
 * Overview: the batch dashboard.
 *
 * Answers one question — how much money did this batch actually recover —
 * and shows the filtering that got there. Display only.
 */

import AiContribution from "../components/AiContribution";
import GuidedDemo from "../components/GuidedDemo";
import { useState } from "react";

import KpiTiles from "../components/KpiTiles";
import LiveFeed from "../components/LiveFeed";
import OutcomesBar from "../components/OutcomesBar";
import RecoveryActions from "../components/RecoveryActions";
import RecoveryByScenario from "../components/RecoveryByScenario";
import RecoveryFunnel from "../components/RecoveryFunnel";
import Restraint from "../components/Restraint";
import TimeToRecovery from "../components/TimeToRecovery";
import RevenueAtRisk from "../components/RevenueAtRisk";
import { formatRupeesWhole } from "../utils/format";
import type {
  BatchCaseFrame,
  BatchSummary,
  RiskSummary,
} from "../types/dashboard";

interface OverviewProps {
  summary: BatchSummary | null;
  risk: RiskSummary | null;
  error: string | null;
  running: boolean;
  /** Cases streamed by the current or most recent run. */
  feed?: BatchCaseFrame[];
  /** Raises a toast when the guided demo finishes. */
  onNotify?: (message: string) => void;
}

export default function Overview({
  summary,
  risk,
  error,
  running,
  feed = [],
  onNotify,
}: OverviewProps) {
  const [demoOpen, setDemoOpen] = useState(false);
  // The one claim worth stamping: the model never overrode policy.
  const overrides = summary?.reasoning?.overrode_policy ?? null;

  return (
    <div className="view" data-testid="view-overview">
      <header className="statement">
        <div>
          {summary ? (
            <>
              <p className="statement__lead">
                Latest batch of {summary.transactions_processed} failed payments
              </p>
              <h1 className="statement__figure">
                {formatRupeesWhole(summary.total_recovered_amount)}{" "}
                <span className="statement__figure-word">recovered</span>
              </h1>
              <p className="statement__sub">
                out of <strong>{formatRupeesWhole(summary.total_attempted_amount)}</strong>{" "}
                that failed. Policy allowed chasing{" "}
                <strong>{formatRupeesWhole(summary.total_recoverable_amount)}</strong>;
                the rest was held back or sent to a person.
              </p>
            </>
          ) : (
            <>
              <h1 className="statement__figure">Overview</h1>
              <p className="statement__sub">
                Run a batch to measure how much revenue the agent recovers.
              </p>
            </>
          )}
        </div>
        <div className="statement__actions">
          {overrides !== null && (
            <span
              key={summary?.transactions_processed}
              className={`status-badge stamp-in status-badge--${
                overrides === 0 ? "recovered" : "escalated"
              }`}
              data-testid="policy-stamp"
              title="Times the model's verdict differed from policy in this batch"
            >
              {overrides === 0 ? "Within policy" : "Policy breached"}
              <span className="sr-only">
                {overrides === 0
                  ? ": the model overrode no policy decision in this batch"
                  : `: the model overrode ${overrides} policy decision${overrides === 1 ? "" : "s"}`}
              </span>
            </span>
          )}
          <button
            type="button"
            className="btn btn--ghost"
            onClick={() => setDemoOpen(true)}
            data-testid="open-guided-demo"
          >
            Run guided demo
          </button>
        </div>
      </header>

      <GuidedDemo
        open={demoOpen}
        onClose={() => setDemoOpen(false)}
        onRecovered={(message) => onNotify?.(message)}
      />

      {error && (
        <div className="banner banner--error" role="alert">
          <strong>Couldn't run the batch.</strong> {error}
        </div>
      )}

      {summary?.simulated && (
        <div className="banner banner--note">
          Test mode: payments are simulated, so recovered amounts come from a
          sandbox capture rather than a live gateway.
        </div>
      )}

      {summary?.recommendation && (
        <div className="banner banner--note" data-testid="overview-ai-summary">
          AI advisor <span className="mono">{summary.recommendation.model}</span>
          {summary.recommendation.mode === "skipped"
            ? " was skipped for this batch"
            : " gave live recommendations"}
          {summary.recommendation.average_latency_ms
            ? `, averaging ${Math.round(summary.recommendation.average_latency_ms)}ms.`
            : "; latency was not measured."}
        </div>
      )}

      <KpiTiles summary={summary} />

      {!summary && !running && !error && (
        <div className="empty-state" data-testid="overview-empty">
          <div className="empty-state__title">No batch run yet</div>
          <div className="empty-state__description">
            Use “Run batch” above to process a fresh set of failed payments
            through the recovery pipeline.
          </div>
        </div>
      )}

      {/* Two content-driven columns: the left keeps its explanatory panels in
          flow, while the right can grow independently with its risk data. */}
      <div className="view__grid">
        <div className="view__col">
          <RecoveryFunnel
            funnel={summary?.funnel ?? null}
            outreach={summary?.outreach ?? null}
          />
          <RecoveryActions actions={summary?.recovery_actions ?? null} />
          <RecoveryByScenario scenarios={summary?.by_scenario ?? []} />
          <AiContribution summary={summary} />
        </div>
        <div className="view__stack">
          <LiveFeed cases={feed} running={running} />
          <OutcomesBar outcomes={summary?.outcomes ?? null} />
          <TimeToRecovery timing={summary?.timing} />
          <Restraint restraint={summary?.restraint} />
          <RevenueAtRisk risk={risk} />
        </div>
      </div>
    </div>
  );
}
