import { useEffect, useState } from "react";
import { NavLink } from "react-router-dom";
import {
  Database,
  FileText,
  LayoutDashboard,
  LoaderCircle,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  ScrollText,
  ShieldCheck,
  type LucideIcon,
} from "lucide-react";
import { api } from "../../api/client";
import { useSavedConnections } from "../../data/savedConnections";
import { useWorkflowStatus } from "../../state/WorkflowStatusContext";
import { useTheme } from "../../state/ThemeContext";
import { MoonIcon, SunIcon } from "../ui/icons";

interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
  end?: boolean;
  badge?: "run" | "connections";
}

const SECTIONS: { title: string; items: NavItem[] }[] = [
  {
    title: "Workspace",
    items: [
      { to: "/", label: "Dashboard", icon: LayoutDashboard, end: true },
      { to: "/run", label: "Run validation", icon: Play, badge: "run" },
      { to: "/connections", label: "Connections", icon: Database, badge: "connections" },
    ],
  },
  {
    title: "Results",
    items: [
      { to: "/reports", label: "Reports", icon: FileText },
      { to: "/logs", label: "Logs", icon: ScrollText },
    ],
  },
];

type Health = "checking" | "ok" | "down";

function useApiHealth(): Health {
  const [health, setHealth] = useState<Health>("checking");
  useEffect(() => {
    let active = true;
    const check = () => api.health().then(() => active && setHealth("ok")).catch(() => active && setHealth("down"));
    void check();
    const timer = window.setInterval(check, 30000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
  return health;
}

const HEALTH_LABEL: Record<Health, string> = { checking: "Checking API…", ok: "API connected", down: "API unreachable" };

export function Sidebar({ collapsed, onToggle }: { collapsed: boolean; onToggle: () => void }) {
  const { runBadge, guardLeave } = useWorkflowStatus();
  const saved = useSavedConnections();
  const health = useApiHealth();
  const { theme, toggle } = useTheme();
  const themeLabel = `Switch to ${theme === "light" ? "dark" : "light"} theme`;

  const badgeFor = (kind?: NavItem["badge"]) => {
    if (kind === "connections") return saved.length ? <span className="sidebar__badge">{saved.length}</span> : null;
    if (kind === "run" && runBadge) {
      return <span className={`sidebar__badge${runBadge.tone ? ` sidebar__badge--${runBadge.tone}` : ""}`}>
        {runBadge.spinning && <LoaderCircle size={12} className="sidebar__spin" aria-hidden />}{runBadge.text}
      </span>;
    }
    return null;
  };

  return (
    <aside className={`sidebar${collapsed ? " is-collapsed" : ""}`} aria-label="Main navigation">
      <div className="sidebar__brand">
        <span className="sidebar__mark" aria-hidden><ShieldCheck size={20} /></span>
        <span className="sidebar__brand-text"><strong>Migration Validator</strong><span>Data migration QA</span></span>
        <button type="button" className="sidebar__collapse" onClick={onToggle} aria-expanded={!collapsed}
          aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"} data-tip="Expand sidebar">
          {collapsed ? <PanelLeftOpen size={18} /> : <PanelLeftClose size={18} />}
        </button>
      </div>
      {SECTIONS.map(section => (
        <div key={section.title} className="sidebar__group">
          <p className="sidebar__section">{section.title}</p>
          <nav className="sidebar__nav" aria-label={section.title}>
            {section.items.map(({ to, label, icon: Icon, end, badge }) => (
              <NavLink key={to} to={to} end={end} data-tip={label}
                className={({ isActive }) => `sidebar__link${isActive ? " sidebar__link--active" : ""}`}
                onClick={event => { if (guardLeave(to)) event.preventDefault(); }}>
                <span className="sidebar__icon"><Icon size={18} /></span>
                <span className="sidebar__label">{label}</span>
                {badgeFor(badge)}
              </NavLink>
            ))}
          </nav>
        </div>
      ))}
      <div className="sidebar__footer">
        <button type="button" className="sidebar__link sidebar__theme" onClick={toggle} data-tip={themeLabel} aria-label={themeLabel}>
          <span className="sidebar__icon">{theme === "light" ? <MoonIcon size={18} /> : <SunIcon size={18} />}</span>
          <span className="sidebar__label">{theme === "light" ? "Dark mode" : "Light mode"}</span>
        </button>
        <div className={`sidebar__health sidebar__health--${health}`} role="status" data-tip={HEALTH_LABEL[health]}>
          <span className="sidebar__dot" aria-hidden /><span className="sidebar__label">{HEALTH_LABEL[health]}</span>
        </div>
      </div>
    </aside>
  );
}
