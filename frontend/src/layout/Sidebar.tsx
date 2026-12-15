/**
 * Brand and view tabs, rendered inside the masthead.
 *
 * Overview is the measured-money dashboard, Cases is the per-record audit
 * chain, Agent is the model's advisory output. Presentational only.
 * (Kept under its old name; it is no longer a sidebar.)
 */

export type ViewKey = "overview" | "cases" | "agent";

interface NavItem {
  key: ViewKey;
  label: string;
  hint: string;
}

const NAV: NavItem[] = [
  { key: "overview", label: "Overview", hint: "Batch results and measured recovery" },
  { key: "cases", label: "Cases", hint: "Every record with its decision chain" },
  { key: "agent", label: "Agent", hint: "What the model contributed" },
];

interface SidebarProps {
  active: ViewKey;
  onNavigate: (view: ViewKey) => void;
}

export default function Sidebar({ active, onNavigate }: SidebarProps) {
  return (
    <div className="sidebar">
      <div className="sidebar__brand">
        <span className="sidebar__mark" aria-hidden="true">
          {/* A cheque with a returning arrow: a payment coming back. */}
          <svg viewBox="0 0 32 32" fill="none" aria-hidden="true">
            <rect x="3" y="8" width="26" height="16" rx="2" stroke="currentColor" strokeWidth="2" />
            <path d="M8 19h8" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
            <path d="M24 13.5a4.5 4.5 0 1 1-1.3-3.2" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
            <path d="M23.2 8.6l-.5 2.2 2.2.4" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
        </span>
        <span className="sidebar__brand-text">
          <span className="sidebar__name">Reflow</span>
          <span className="sidebar__tagline">Failed-payment recovery</span>
        </span>
      </div>

      <nav className="sidebar__nav" aria-label="Primary">
        {NAV.map((item) => (
          <button
            key={item.key}
            type="button"
            className={`sidebar__link${
              active === item.key ? " sidebar__link--active" : ""
            }`}
            aria-current={active === item.key ? "page" : undefined}
            onClick={() => onNavigate(item.key)}
            data-testid={`nav-${item.key}`}
            title={item.hint}
          >
            <span className="sidebar__link-label">{item.label}</span>
            <span className="sidebar__link-hint">{item.hint}</span>
          </button>
        ))}
      </nav>

    </div>
  );
}
