import * as React from "react";
import { api, health, HEALTH_DETAILS } from "@/lib/api";

export function useHash(): [string[], (h: string) => void] {
  const parse = () => (location.hash.replace(/^#\/?/, "") || "").split("/").filter(Boolean);
  const [p, setP] = React.useState(parse);
  React.useEffect(() => { const f = () => setP(parse()); addEventListener("hashchange", f); return () => removeEventListener("hashchange", f); }, []);
  return [p, (h: string) => { location.hash = "#/" + h.replace(/^\//, ""); }];
}

/* poll an endpoint; the interval can change with the data (faster while something runs) */
export function usePoll<T>(path: string | null, every: (d: T | null) => number, deps: any[] = []) {
  const [data, setData] = React.useState<T | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [tick, setTick] = React.useState(0);
  const ref = React.useRef<T | null>(null);
  React.useEffect(() => {
    if (!path) return;
    let alive = true, t: any;
    const run = async () => {
      try { const d = path === HEALTH_DETAILS ? await health<T>() : await api<T>(path); if (!alive) return; ref.current = d; setData(d); setError(null); }
      catch (e) { if (alive) setError((e as Error).message); }
      if (alive) t = setTimeout(run, every(ref.current));
    };
    run();
    return () => { alive = false; clearTimeout(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, tick, ...deps]);
  return { data, error, reload: () => setTick((x) => x + 1), setData };
}

export function useTheme(): [string, () => void] {
  const [t, setT] = React.useState(() => { try { return localStorage.getItem("agos_theme") || "dark"; } catch { return "dark"; } });
  React.useEffect(() => {
    document.documentElement.classList.toggle("dark", t === "dark");
    try { localStorage.setItem("agos_theme", t); } catch { /* */ }
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", t === "dark" ? "#0f1115" : "#f7f8fa");
  }, [t]);
  return [t, () => setT(t === "dark" ? "light" : "dark")];
}
