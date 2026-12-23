import { useEffect, useState } from "react";
import { Outlet } from "react-router-dom";
import { Sidebar } from "./Sidebar";
import { ToastHost } from "../ui/ToastHost";
import { ActiveRunHost } from "../validation/ActiveRunHost";

const COLLAPSE_KEY = "mv.sidebarCollapsed";

function storedCollapsed(): boolean {
  try { return localStorage.getItem(COLLAPSE_KEY) === "1"; } catch { return false; }
}

export function AppLayout() {
  const [collapsed, setCollapsed] = useState(storedCollapsed);
  useEffect(() => {
    try { localStorage.setItem(COLLAPSE_KEY, collapsed ? "1" : "0"); } catch { /* storage unavailable */ }
  }, [collapsed]);
  return (
    <div className={`app-shell${collapsed ? " app-shell--collapsed" : ""}`}>
      <Sidebar collapsed={collapsed} onToggle={() => setCollapsed(value => !value)} />
      <main className="app-main">
        <Outlet />
      </main>
      <ActiveRunHost />
      <ToastHost />
    </div>
  );
}
