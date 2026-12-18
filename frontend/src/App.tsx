import { useCallback, useEffect, useState } from "react";
import { health as fetchHealth } from "./api/client";
import type { HealthResponse } from "./types/diff";
import AppHeader from "./components/AppHeader";
import UploadScreen from "./components/UploadScreen";
import JobScreen from "./components/JobScreen";

type Route = { name: "upload" } | { name: "job"; jobId: string };

function parseHash(): Route {
  const m = window.location.hash.match(/^#\/job\/([^/?#]+)/);
  return m ? { name: "job", jobId: decodeURIComponent(m[1]) } : { name: "upload" };
}

export default function App() {
  const [route, setRoute] = useState<Route>(parseHash);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);

  useEffect(() => {
    const onHash = () => setRoute(parseHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    let alive = true;
    fetchHealth()
      .then((h) => alive && setHealth(h))
      .catch((e: Error) => alive && setHealthError(e.message));
    return () => {
      alive = false;
    };
  }, []);

  const openJob = useCallback((jobId: string) => {
    window.location.hash = `#/job/${encodeURIComponent(jobId)}`;
  }, []);

  const goHome = useCallback(() => {
    window.location.hash = "#/";
  }, []);

  return (
    <div className="app">
      <AppHeader health={health} healthError={healthError} onHome={goHome} />
      <main className="app-main">
        {route.name === "upload" ? (
          <UploadScreen health={health} onJobCreated={openJob} onOpenJob={openJob} />
        ) : (
          <JobScreen key={route.jobId} jobId={route.jobId} onBack={goHome} onOpenJob={openJob} />
        )}
      </main>
    </div>
  );
}
