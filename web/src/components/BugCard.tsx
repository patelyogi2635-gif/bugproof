import { Link } from "react-router";
import type { ReportBug } from "../api/client";
import { CodeBlock } from "./CodeBlock";
import { SafeMarkdown } from "./SafeMarkdown";

export function BugCard({ bug, runId }: { bug: ReportBug; runId: string }) {
  const fix = bug.fix;
  return (
    <article className="bug" data-testid={`bug-${bug.seq}`}>
      <header>
        <h3>{bug.claim}</h3>
        <p className="muted">
          <code>
            {bug.file}
            {bug.line ? `:${bug.line}` : ""}
          </code>{" "}
          in <code>{bug.function}</code> · {bug.severity} ·{" "}
          <Link to={`/runs/${runId}/findings/${bug.seq}`}>finding #{bug.seq}</Link>
        </p>
      </header>
      <dl className="facts">
        <dt>Expected</dt>
        <dd>{bug.expected}</dd>
        <dt>Observed</dt>
        <dd>
          <code>{bug.observed ?? `${bug.predicted_actual.kind}: ${bug.predicted_actual.value}`}</code>
        </dd>
      </dl>
      <h4>Evidence from the repository</h4>
      <ul className="evidence">
        {bug.evidence.map((item, index) => (
          <li key={index}>
            <span className="tag">{item.kind}</span>{" "}
            {item.file ? (
              <code>
                {item.file}
                {item.line ? `:${item.line}` : ""}
              </code>
            ) : null}{" "}
            {item.explanation}
            {item.cited_text ? <blockquote>{item.cited_text}</blockquote> : null}
          </li>
        ))}
      </ul>
      <CodeBlock code={bug.repro_test} label="Failing test (proof)" />
      <details>
        <summary>How it failed on the original code</summary>
        <CodeBlock code={bug.failure_output} />
      </details>
      {fix ? (
        <section className={`fix fix-${fix.status}`}>
          <h4>
            Fix: {fix.status}
            {fix.reason ? ` (${fix.reason.replaceAll("_", " ")})` : ""} after {fix.attempts} attempt
            {fix.attempts === 1 ? "" : "s"}
          </h4>
          {(fix.warnings ?? []).length > 0 ? (
            <ul className="warnings">
              {(fix.warnings ?? []).map((warning, index) => (
                <li key={index}>{warning}</li>
              ))}
            </ul>
          ) : null}
          <SafeMarkdown text={fix.rationale} />
          <CodeBlock code={fix.diff} label="Patch" diff />
          {fix.suite ? (
            <p className="muted">
              Full suite with the patch: {fix.suite.passed} passed, {fix.suite.failed} failed (baseline{" "}
              {fix.suite.baseline_passed} passed)
            </p>
          ) : null}
        </section>
      ) : null}
    </article>
  );
}
