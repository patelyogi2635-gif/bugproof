import { useEffect, useState } from "react";
import { Link } from "react-router";
import { api, isApiError, type Run } from "../api/client";
import { StatusBadge } from "../components/StatusBadge";
import { formatTime, shortSha } from "../format";

export function Runs() {
  const [runs, setRuns] = useState<Run[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .listRuns()
      .then((page) => {
        setRuns(page.items);
        setCursor(page.next_cursor ?? null);
      })
      .catch((caught: unknown) => setError(isApiError(caught) ? caught.message : "Could not load runs."))
      .finally(() => setLoading(false));
  }, []);

  async function loadMore() {
    if (cursor === null) {
      return;
    }
    const page = await api.listRuns(cursor);
    setRuns((previous) => [...previous, ...page.items]);
    setCursor(page.next_cursor ?? null);
  }

  return (
    <section className="panel">
      <h1>My runs</h1>
      {loading ? <p className="muted">Loading…</p> : null}
      {error ? <p className="alert">{error}</p> : null}
      {!loading && runs.length === 0 && !error ? (
        <p className="muted">
          No runs yet. <Link to="/">Start one</Link>.
        </p>
      ) : null}
      {runs.length > 0 ? (
        <table className="runs">
          <thead>
            <tr>
              <th>Repository</th>
              <th>Commit</th>
              <th>Status</th>
              <th>Started</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((run) => (
              <tr key={run.id}>
                <td>
                  <Link to={`/runs/${run.id}`}>{run.repo_full_name}</Link>
                </td>
                <td>
                  <code>{shortSha(run.commit_sha)}</code>
                </td>
                <td>
                  <StatusBadge status={run.status} />
                </td>
                <td>{formatTime(run.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {cursor ? (
        <button className="button" onClick={() => void loadMore()}>
          Load more
        </button>
      ) : null}
    </section>
  );
}
