/**
 * Batch runner control.
 *
 * Each run generates fresh event ids server-side, so clicking repeatedly
 * accumulates results rather than colliding on idempotency. Reset clears
 * recovery state only — audit history is append-only and is preserved.
 */

import { useEffect, useId, useState } from "react";

const MIN_COUNT = 1;
const MAX_COUNT = 500;

interface BatchRunnerProps {
  running: boolean;
  onRun: (count: number, runScheduler: boolean, explain: boolean) => void;
  onReset: () => void;
  /** Stops a running batch; the server then skips what it has not started. */
  onCancel?: () => void;
  lastRunSeconds?: number | null;
  lastRunCount?: number | null;
  /** False in production, where the server refuses Reset. */
  canReset?: boolean;
}

function clamp(value: number): number {
  if (!Number.isFinite(value)) return MIN_COUNT;
  return Math.min(Math.max(Math.round(value), MIN_COUNT), MAX_COUNT);
}

/**
 * The count is held as text while editing.
 *
 * Clamping on every keystroke made the field unusable: clearing it yielded
 * NaN, which snapped back to the minimum of 1, so the next digit typed
 * appended to it (5 became 15). The value is only normalised on blur and
 * at submit, which is where the bound actually matters.
 */
function parseCount(text: string): number {
  return clamp(parseInt(text, 10));
}

export default function BatchRunner({
  running,
  onRun,
  onReset,
  onCancel,
  lastRunSeconds,
  lastRunCount,
  canReset = true,
}: BatchRunnerProps) {
  const [countText, setCountText] = useState("25");
  const [runScheduler, setRunScheduler] = useState(true);
  // Live reasoning is the dashboard's default experience. Users can turn it
  // off for large batches when they only need the deterministic metrics.
  const [explain, setExplain] = useState(true);
  const [optionsOpen, setOptionsOpen] = useState(false);
  const menuId = useId();

  // Escape closes the options menu, as it would any overlay.
  useEffect(() => {
    if (!optionsOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOptionsOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [optionsOpen]);

  return (
    <div className="batch-runner">
      {lastRunSeconds != null && lastRunCount != null && !running && (
        <span className="batch-runner__toast" role="status">
          Ran {lastRunCount} in {lastRunSeconds.toFixed(1)}s
        </span>
      )}

      <div className="batch-runner__options">
        <button
          type="button"
          className="btn btn--ghost"
          aria-expanded={optionsOpen}
          aria-controls={menuId}
          onClick={() => setOptionsOpen((open) => !open)}
          data-testid="run-options-toggle"
        >
          Run options
        </button>
        {optionsOpen && (
          <div id={menuId} className="batch-runner__menu" role="group" aria-label="Run options">
            <label className="batch-runner__check">
              <input
                type="checkbox"
                checked={explain}
                disabled={running}
                onChange={(e) => setExplain(e.target.checked)}
                data-testid="run-explain-toggle"
              />
              Use live Nemotron reasoning
            </label>
            <p className="batch-runner__note">
              On calls the configured model once per event. Turn it off for a
              large batch when you only need the deterministic metrics.
            </p>
            <label className="batch-runner__check">
              <input
                type="checkbox"
                checked={runScheduler}
                disabled={running}
                onChange={(e) => setRunScheduler(e.target.checked)}
                data-testid="run-scheduler-toggle"
              />
              Run deferred retries to completion
            </label>
            <p className="batch-runner__note">
              Off reports scheduled retries as pending and leaves their money
              uncounted. A demo batch runs in its own sandbox, so those
              retries end with the run; they never touch real queued work.
            </p>
            {canReset && (<>
            <button
              type="button"
              className="btn btn--adversarial"
              onClick={() => {
                setOptionsOpen(false);
                onReset();
              }}
              disabled={running}
              data-testid="reset-btn"
            >
              Reset recovery state
            </button>
            <p className="batch-runner__note">
              Audit history is append-only and is never cleared.
            </p>
            </>)}
          </div>
        )}
      </div>

      <label className="batch-runner__count">
        <span className="sr-only">Transactions to process</span>
        <input
          type="number"
          min={MIN_COUNT}
          max={MAX_COUNT}
          value={countText}
          disabled={running}
          // Store the raw text so the field can be emptied while editing.
          onChange={(e) => setCountText(e.target.value)}
          // Normalise once the user is done, not mid-keystroke.
          onBlur={() => setCountText(String(parseCount(countText)))}
          aria-label="Transactions to process"
          data-testid="batch-count"
        />
      </label>

      <button
        type="button"
        className="btn btn--primary"
        onClick={() => onRun(parseCount(countText), runScheduler, explain)}
        disabled={running}
        data-testid="run-batch-btn"
      >
        {running && <span className="btn__spinner" aria-hidden="true" />}
        {running ? "Running…" : "Run batch"}
      </button>
      {running && onCancel && (
        <button
          type="button"
          className="btn btn--ghost"
          onClick={onCancel}
          data-testid="cancel-batch-btn"
        >
          Cancel
        </button>
      )}
    </div>
  );
}
