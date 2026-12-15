type Props = {
  code: string | null | undefined;
  label?: string;
  diff?: boolean;
};

function lineClass(line: string, diff: boolean): string {
  if (!diff) {
    return "line";
  }
  if (line.startsWith("+++") || line.startsWith("---")) {
    return "line diff-file";
  }
  if (line.startsWith("@@")) {
    return "line diff-hunk";
  }
  if (line.startsWith("+")) {
    return "line diff-add";
  }
  if (line.startsWith("-")) {
    return "line diff-del";
  }
  return "line";
}

export function CodeBlock({ code, label, diff = false }: Props) {
  if (!code) {
    return null;
  }
  return (
    <figure className="code">
      {label ? <figcaption>{label}</figcaption> : null}
      <pre aria-label={label}>
        {code.split("\n").map((line, index) => (
          <span key={index} className={lineClass(line, diff)}>
            {line}
            {"\n"}
          </span>
        ))}
      </pre>
    </figure>
  );
}
