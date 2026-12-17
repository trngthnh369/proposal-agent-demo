import { useEffect, useState } from "react";

// Two routes only (`/` and `/runs/<id>`), so the History API is enough; nginx serves
// index.html for every path (try_files).
export type Route = { page: "brief" } | { page: "run"; runId: string };

export function parseRoute(pathname: string): Route {
  const match = /^\/runs\/([^/]+)\/?$/.exec(pathname);
  if (match?.[1]) {
    return { page: "run", runId: decodeURIComponent(match[1]) };
  }
  return { page: "brief" };
}

const NAVIGATE_EVENT = "app:navigate";

export function navigate(path: string): void {
  window.history.pushState(null, "", path);
  window.dispatchEvent(new Event(NAVIGATE_EVENT));
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.pathname));
  useEffect(() => {
    const update = () => setRoute(parseRoute(window.location.pathname));
    window.addEventListener("popstate", update);
    window.addEventListener(NAVIGATE_EVENT, update);
    return () => {
      window.removeEventListener("popstate", update);
      window.removeEventListener(NAVIGATE_EVENT, update);
    };
  }, []);
  return route;
}
