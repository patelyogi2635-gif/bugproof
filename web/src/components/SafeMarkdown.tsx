import Markdown from "react-markdown";
import type { Components, UrlTransform } from "react-markdown";
import rehypeSanitize from "rehype-sanitize";

const ALLOWED_ELEMENTS = ["p", "em", "strong", "code", "pre", "ul", "ol", "li", "a", "blockquote", "br", "del"];

export const safeUrl: UrlTransform = (url) => {
  try {
    return new URL(url).protocol === "https:" ? url : "";
  } catch {
    return "";
  }
};

const components: Components = {
  a: ({ href, children }) =>
    href ? (
      <a href={href} target="_blank" rel="noopener noreferrer nofollow ugc">
        {children}
      </a>
    ) : (
      <span>{children}</span>
    ),
};

export function SafeMarkdown({ text }: { text: string | null | undefined }) {
  if (!text) {
    return null;
  }
  return (
    <div className="markdown">
      <Markdown
        skipHtml
        allowedElements={ALLOWED_ELEMENTS}
        unwrapDisallowed
        urlTransform={safeUrl}
        rehypePlugins={[rehypeSanitize]}
        components={components}
      >
        {text}
      </Markdown>
    </div>
  );
}
