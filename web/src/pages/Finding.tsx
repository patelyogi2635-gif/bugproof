import { useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { api, isApiError, type FindingDetail } from "../api/client";
import { CodeBlock } from "../components/CodeBlock";
import { SafeMarkdown } from "../components/SafeMarkdown";

type Cited = { kind?: unknown; file?: unknown; line?: unknown; explanation?: unknown; cited_text?: unknown };

function asText(value: unknown): string {
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}

export function Finding() {
  const { runId = "", seq = "" } = useParams();
  const [finding, setFinding] = useState<FindingDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  const number = Number(seq);
  const valid = Number.isInteger(number) && number >= 1;

  useEffect(() => {
    if (!valid) {
      return;
    }
    api
      .finding(runId, number)
      .then(setFinding)
      .catch((caught: unknown) => setError(isApiError(caught) ? caught.message : "Could not load the finding."));
  }, [runId, number, valid]);

  if (!valid) {
    return <p className="alert">Unknown finding.</p>;
  }
  if (error) {
    return <p className="alert">{error}</p>;
  }
  if (finding === null) {
    return <p className="muted">Loading…</p>;
  }
  const evidence = finding.evidence;
  const cited = (evidence?.cited_evidence ?? []) as Cited[];
  return (
    <section className="panel">
      <p>
        <Link to={`/runs/${runId}`}>← back to the run</Link>
      </p>
      <h1>
        #{finding.seq} {finding.title}
      </h1>
      <p className="muted">
        <span className={`tag status-${finding.status}`}>{finding.status}</span> · {finding.source}
        {finding.rule_id ? ` · ${finding.rule_id}` : ""} · {finding.severity} ·{" "}
        <code>
          {finding.file_path}
          {finding.line ? `:${finding.line}` : ""}
        </code>
      </p>
      {finding.status === "unverified" ? (
        <p className="alert">Not proven: no failing test backs this finding.</p>
      ) : null}
      {evidence?.verdict_reason ? <p>Verifier: {evidence.verdict_reason}</p> : null}
      {cited.length > 0 ? (
        <>
          <h2>Evidence</h2>
          <ul className="evidence">
            {cited.map((item, index) => (
              <li key={index}>
                <span className="tag">{asText(item.kind)}</span> <code>{asText(item.file)}</code>{" "}
                {asText(item.explanation)}
                {asText(item.cited_text) ? <blockquote>{asText(item.cited_text)}</blockquote> : null}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      <CodeBlock code={evidence?.repro_test} label="Generated test" />
      <CodeBlock code={evidence?.verify_output} label="Test output on the original code" />
      {finding.fix ? (
        <>
          <h2>Fix: {finding.fix.status}</h2>
          {(finding.fix.warnings ?? []).length > 0 ? (
            <ul className="warnings">
              {(finding.fix.warnings ?? []).map((warning, index) => (
                <li key={index}>{warning}</li>
              ))}
            </ul>
          ) : null}
          <SafeMarkdown text={finding.fix.rationale} />
          <CodeBlock code={finding.fix.diff} label="Patch" diff />
          <CodeBlock code={finding.fix.output} label="Last failed attempt" />
        </>
      ) : null}
    </section>
  );
}
