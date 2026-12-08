import MarkdownIt from "markdown-it";
import DOMPurify from "dompurify";
import type { Source } from "./types";

// Shared parser; per-message citations are passed through env.
// MarkdownIt 实例只创建一次，所有 <Markdown> 组件共享，
// 避免在 Chat 页面每条消息都重复构建 + 配置 renderer 的开销。
// sources 通过 env 参数传入，不依赖 props 闭包。
const md = new MarkdownIt({ html: false, linkify: true, breaks: true });

interface Citation {
  number: number;
  source: Source;
}

interface MarkdownEnv {
  sourcesById: Map<string, Source>;
  citationsById: Map<string, Citation>;
  insideLink: boolean;
  wikiLinks: boolean;
}

md.renderer.rules.text = (tokens, index, _options, env: MarkdownEnv) => {
  let text = md.utils.escapeHtml(tokens[index].content);
  if (env.insideLink) return text;
  if (env.wikiLinks) {
    text = text.replace(
      /\[\[([a-zA-Z0-9][a-zA-Z0-9_-]{0,127})(?:\|([^\]]+))?\]\]/g,
      (_raw, rawSlug: string, label?: string) => {
        const slug = rawSlug.toLowerCase();
        const display = (label || rawSlug).trim();
        return `<button type="button" class="wiki-link" data-wiki-slug="${md.utils.escapeHtml(slug)}">${display}</button>`;
      },
    );
  }
  if (env.sourcesById.size === 0) return text;
  return text.replace(/\[S?([1-9]\d*)\]/g, (original, id: string) => {
    const source = env.sourcesById.get(id);
    if (!source) return original;
    let citation = env.citationsById.get(id);
    if (!citation) {
      citation = { number: env.citationsById.size + 1, source };
      env.citationsById.set(id, citation);
    }
    const number = citation.number;
    return `<button type="button" class="citation" data-cite="${number}">[${number}]</button>`;
  });
};

md.renderer.rules.link_open = (tokens, index, options, env, self) => {
  env.insideLink = true;
  const href = tokens[index].attrGet("href") || "";
  if (href.startsWith("#wiki:")) {
    const slug = href.slice(6).replace(/[^a-zA-Z0-9_-]/g, "").toLowerCase();
    tokens[index].attrSet("class", "wiki-link");
    tokens[index].attrSet("data-wiki-slug", slug);
    return self.renderToken(tokens, index, options);
  }
  tokens[index].attrSet("target", "_blank");
  tokens[index].attrSet("rel", "noopener noreferrer");
  return self.renderToken(tokens, index, options);
};
md.renderer.rules.link_close = (tokens, index, options, env, self) => {
  env.insideLink = false;
  return self.renderToken(tokens, index, options);
};

const defaultFence =
  md.renderer.rules.fence ||
  ((tokens, idx, options, _env, self) =>
    self.renderToken(tokens, idx, options));

md.renderer.rules.fence = (tokens, idx, options, env, self) => {
  const lang = md.utils.escapeHtml(
    tokens[idx].info.trim().split(/\s+/)[0] || "",
  );
  const codeHtml = defaultFence(tokens, idx, options, env, self);
  return `<div class="code-block"><div class="code-block-bar"><span>${lang || "code"}</span><button type="button" class="copy-code" data-copy="1">复制</button></div>${codeHtml}</div>`;
};

export function renderMarkdown(
  text: string,
  sources: Source[] = [],
  options: { wikiLinks?: boolean } = {},
) {
  const env: MarkdownEnv = {
    sourcesById: new Map(
      sources.map((source) => [String(source.citation_id).replace(/^S/, ""), source]),
    ),
    citationsById: new Map(),
    insideLink: false,
    wikiLinks: Boolean(options.wikiLinks),
  };
  const html = DOMPurify.sanitize(md.render(text || "", env));
  const citations = Array.from(env.citationsById.values());
  const cited = new Set(citations.map(({ source }) => source));
  return {
    html,
    citations,
    uncitedSources: sources.filter((source) => !cited.has(source)),
  };
}
