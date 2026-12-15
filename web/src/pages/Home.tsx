import { useEffect, useState, type FormEvent } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { api, isApiError, LOGIN_URL, type Quota } from "../api/client";
import { LOGIN_ERRORS } from "../format";
import { useSession } from "../session";

export function Home() {
  const { me, loading } = useSession();
  const [params] = useSearchParams();
  const loginError = params.get("login_error");

  if (loading) {
    return <p className="muted">Loading…</p>;
  }
  return (
    <>
      <section className="hero">
        <h1>Bugs, proven by failing tests.</h1>
        <p>
          BugProof reads a public Python repository, runs its tests in a sandbox, and lets AI agents hunt for bugs. A bug
          is reported as confirmed only when a generated test fails on the original code. Fixes are checked against the
          full suite and published as a draft pull request only after you approve.
        </p>
        {loginError ? (
          <p className="alert" role="alert">
            {LOGIN_ERRORS[loginError] ?? "Login failed. Please try again."}
          </p>
        ) : null}
        {me ? null : (
          <a className="button primary" href={LOGIN_URL}>
            Log in with GitHub
          </a>
        )}
      </section>
      {me ? <SubmitRun /> : null}
    </>
  );
}

function SubmitRun() {
  const navigate = useNavigate();
  const [repoUrl, setRepoUrl] = useState("");
  const [ref, setRef] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [quota, setQuota] = useState<Quota | null>(null);

  useEffect(() => {
    api
      .quota()
      .then(setQuota)
      .catch(() => setQuota(null));
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const run = await api.createRun(repoUrl.trim(), ref.trim() || undefined);
      navigate(`/runs/${run.id}`);
    } catch (caught) {
      setError(isApiError(caught) ? caught.message : "Something went wrong. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel">
      <h2>Check a repository</h2>
      <form onSubmit={submit} className="submit">
        <label>
          Public GitHub repository (Python, pytest)
          <input
            type="url"
            required
            placeholder="https://github.com/owner/name"
            value={repoUrl}
            onChange={(event) => setRepoUrl(event.target.value)}
            maxLength={300}
          />
        </label>
        <label>
          Branch, tag or commit (optional)
          <input value={ref} onChange={(event) => setRef(event.target.value)} maxLength={200} placeholder="main" />
        </label>
        <button className="button primary" type="submit" disabled={busy || quota?.remaining === 0}>
          {busy ? "Starting…" : "Start run"}
        </button>
      </form>
      {quota ? (
        <p className="muted">
          {quota.per_day === null
            ? `${quota.used_today} runs today (no limit).`
            : `${quota.remaining} of ${quota.per_day} runs left today (resets ${new Date(quota.resets_at).toLocaleTimeString()}).`}
        </p>
      ) : null}
      {error ? (
        <p className="alert" role="alert">
          {error}
        </p>
      ) : null}
    </section>
  );
}
