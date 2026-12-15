import { describeEvent, formatTime, type RunEvent } from "../format";

export function Timeline({ events, live }: { events: RunEvent[]; live: boolean }) {
  return (
    <section className="panel">
      <h2>
        Progress {live ? <span className="live-dot" aria-label="live" title="Live updates" /> : null}
      </h2>
      {events.length === 0 ? <p className="muted">Waiting for the first event…</p> : null}
      <ol className="timeline">
        {events.map((event) => (
          <li key={event.seq} className={`event event-${event.type}`}>
            <span className="event-text">{describeEvent(event)}</span>
            <time dateTime={event.at}>{formatTime(event.at)}</time>
          </li>
        ))}
      </ol>
    </section>
  );
}
