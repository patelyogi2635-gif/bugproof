import { useEffect, useState } from "react";
import { useParams } from "react-router";
import { api, isApiError, type Publication, type Report, type Run } from "../api/client";
import { useRunEvents } from "../api/events";
import { BugCard } from "../components/BugCard";
import { StatusBadge } from "../components/StatusBadge";
import { Timeline } from "../components/Timeline";
import { APPROVABLE, isGitHubUrl, REPORT_READY, shortSha } from "../format";
import { useSession } from "../session";

const PUBLISH_STATUSES = new Set(["publishing", "published", "publish_failed"]);

export function RunDetail() {
  const { runId = "" } = useParams();
  const { me } = useSession();
  const [generation, setGeneration] = useState(0);
  const stream = useRunEvents(runId, generation);
  const [run, setRun] = useState<Run | null>(null);
  const [report, setReport] = useState<Report | null>(null);
  const [publication, setPublication] = useState<Publication | null>(null);
  const [error, setError] = useState<string | null>(null);
  const statusChanges = stream.events.filter((event) => event.type === "status_changed").length;
  const status = run?.status;

  useEffect(() => {
    api
      .getRun(runId)
      .then(setRun)
      .catch((caught: unknown) => setError(isApiError(caught) ? caught.message : "Could not load the run."));
  }, [runId, statusChanges]);

  useEffect(() => {
    if (status && REPORT_READY.has(status)) {
      api
        .report(runId)
        .then(setReport)
        .catch(() => setReport(null));
    }
  }, [runId, status]);

  useEffect(() => {
    if (status && PUBLISH_STATUSES.has(status)) {
      api
        .publication(runId)
        .then(setPublication)
        .catch(() => setPublication(null));
    }
  }, [runId, status, statusChanges]);

  if (error) {
    return <p className="alert">{error}</p>;
  }
  if (run === null) {
    return <p className="muted">Loading…</p>;
  }
  return (
    <>
      <section className="panel run-head">
        <h1>
          {run.repo_full_name} <StatusBadge status={run.status} />
        </h1>
        <p className="muted">
          Commit <code>{shortSha(run.commit_sha)}</code> ({run.ref}) ·{" "}
          {isGitHubUrl(run.repo_url) ? (
            <a href={`${run.repo_url}/tree/${run.commit_sha}`} target="_blank" rel="noopener noreferrer">
              view on GitHub
            </a>
          ) : null}
        </p>
        {run.error_message ? <p className="alert">{run.error_message}</p> : null}
      </section>
      <Timeline events={stream.events} live={stream.live} />
      {stream.failed ? <p className="muted">{stream.failed}</p> : null}
      {publication ? <PublicationPanel publication={publication} /> : null}
      {me?.publish_enabled && APPROVABLE.has(run.status) ? (
        <ApprovalPanel
          run={run}
          onDone={(updated) => {
            setRun(updated);
            setGeneration((value) => value + 1);
          }}
        />
      ) : null}
      {report ? <ReportView report={report} runId={run.id} /> : null}
    </>
  );
}

function ApprovalPanel({ run, onDone }: { run: Run; onDone: (run: Run) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function act(action: "approve" | "reject") {
    if (action === "reject" && !window.confirm("Reject these fixes? Nothing will be published.")) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (action === "approve") {
        await api.approve(run.id);
      } else {
        await api.reject(run.id);
      }
      onDone(await api.getRun(run.id));
    } catch (caught) {
      setError(isApiError(caught) ? caught.message : "The request failed.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel approval">
      <h2>Your decision</h2>
      <p>
        Approving pushes a new branch <code>bugproof/{run.id}</code> with the fixes and their failing tests, and opens
        a <strong>draft</strong> pull request. The default branch is never touched.
      </p>
      <div className="actions">
        <button className="button primary" disabled={busy} onClick={() => void act("approve")}>
          Approve and open a draft PR
        </button>
        <button className="button" disabled={busy} onClick={() => void act("reject")}>
          Reject
        </button>
      </div>
      {error ? <p className="alert">{error}</p> : null}
    </section>
  );
}

function PublicationPanel({ publication }: { publication: Publication }) {
  return (
    <section className="panel">
      <h2>Draft pull request</h2>
      {isGitHubUrl(publication.pr_url) ? (
        <p>
          <a href={publication.pr_url} target="_blank" rel="noopener noreferrer">
            #{publication.pr_number} on {publication.repo_full_name}
          </a>{" "}
          from <code>{publication.branch}</code>
        </p>
      ) : (
        <p className="muted">
          {publication.status === "failed"
            ? `Publishing failed: ${publication.error_message ?? publication.error_code ?? "unknown error"}`
            : "Publishing…"}
        </p>
      )}
    </section>
  );
}

function ReportView({ report, runId }: { report: Report; runId: string }) {
  const counts = report.counts;
  return (
    <section className="report">
      <h2>Report</h2>
      <ul className="counts">
        <li>
          <strong>{counts.fixed}</strong> fixed
        </li>
        <li>
          <strong>{counts.confirmed_not_fixed}</strong> confirmed, not fixed
        </li>
        <li>
          <strong>{counts.rejected}</strong> disproved
        </li>
        <li>
          <strong>{counts.unverified}</strong> unverified
        </li>
      </ul>
      {report.baseline ? (
        <p className="muted">
          Baseline: {report.baseline.passed} of {report.baseline.total} tests passed on Python{" "}
          {report.baseline.python ?? "?"}.
        </p>
      ) : null}
      {report.fixed.length + report.confirmed.length === 0 ? (
        <p>No bug was proven by a failing test in this run.</p>
      ) : null}
      {[...report.fixed, ...report.confirmed].map((bug) => (
        <BugCard key={bug.seq} bug={bug} runId={runId} />
      ))}
      {report.rejected.length > 0 ? (
        <details className="panel">
          <summary>Disproved hypotheses ({report.rejected.length})</summary>
          <ul>
            {report.rejected.map((item) => (
              <li key={item.seq}>
                <code>
                  {item.file}
                  {item.line ? `:${item.line}` : ""}
                </code>{" "}
                {item.claim} <span className="muted">({item.reason ?? "rejected"})</span>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
      {report.unverified.length > 0 ? (
        <details className="panel">
          <summary>Unverified suggestions ({report.unverified.length}): not proven, review before acting</summary>
          <ul>
            {report.unverified.map((item) => (
              <li key={item.seq}>
                <span className="tag">{item.rule_id ?? item.source}</span>{" "}
                <code>
                  {item.file}
                  {item.line ? `:${item.line}` : ""}
                </code>{" "}
                {item.title} <span className="muted">({item.note})</span>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  );
}
