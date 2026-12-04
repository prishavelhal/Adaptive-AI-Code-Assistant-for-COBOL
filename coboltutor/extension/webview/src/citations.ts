// -----------------------------------------------------------------------------
// Turns citation labels in an answer, like "[S1]" or "[S1, S3]", into links to
// the knowledge-base passages they refer to.
//
// The backend labels each passage it gives the model S1, S2, ... and sends the
// same labels with their URLs in a `sources` event (backend rag/context.py).
// This markdown-it plugin rewrites the labels after parsing, working on the
// parsed tokens rather than on the raw text, so:
//   - labels inside code (`[S1]` in backticks, or a code block) are left alone,
//     because those are code tokens, not text tokens;
//   - a label already inside a link isn't wrapped in a second link;
//   - the model's text is never pasted into HTML by hand; markdown-it escapes
//     everything as usual.
// A label with no matching source (the model invented it) stays plain text.
// -----------------------------------------------------------------------------
import type { MarkdownIt, StateCore, Token } from "markdown-it";
import type { SourceCitation } from "../../shared/protocol";
import { isOpenableUrl } from "../../shared/links";

/** The env object passed to md.render(); markdown-it hands it to every rule. */
// (A type alias, not an interface, so it fits markdown-it's `Env` record type.)
export type CitationEnv = {
  sources?: SourceCitation[];
};

// "[S1]", "[S1, S3]", "[S1,S3]". Group 1 is the label list.
const CITATION = /\[(S\d+(?:\s*,\s*S\d+)*)\]/g;

// New tokens are built with `state.Token`, the Token class markdown-it hands
// to every rule (so we don't import markdown-it's runtime code here).
type TokenConstructor = StateCore["Token"];

/** Hover text for a citation link: "COBOL course: Data division > PICTURE clause". */
function tooltip(source: SourceCitation): string {
  return source.location ? `${source.title}: ${source.location}` : source.title;
}

export function citationPlugin(md: MarkdownIt): void {
  // Runs after all other core rules, including "text_join", which merges
  // adjacent text fragments, so "[S1]" always arrives in one text token.
  md.core.ruler.push("citation_links", (state: StateCore) => {
    const sources = (state.env as CitationEnv | undefined)?.sources ?? [];
    const byLabel = new Map(
      sources.filter((s) => isOpenableUrl(s.url)).map((s) => [s.label, s] as const),
    );
    if (byLabel.size === 0) return false;

    for (const block of state.tokens) {
      if (block.type !== "inline" || !block.children) continue;
      const out: Token[] = [];
      let linkDepth = 0; // > 0 while inside an existing link
      for (const tok of block.children) {
        if (tok.type === "link_open") linkDepth++;
        if (tok.type === "link_close") linkDepth--;
        if (tok.type !== "text" || linkDepth > 0 || !tok.content.includes("[S")) {
          out.push(tok);
          continue;
        }
        out.push(...splitText(tok.content, byLabel, state.Token));
      }
      block.children = out;
    }
    return true;
  });
}

/** Split one text token's content into text and citation-link tokens. */
function splitText(
  content: string,
  byLabel: Map<string, SourceCitation>,
  TokenCtor: TokenConstructor,
): Token[] {
  const tokens: Token[] = [];
  const text = (value: string) => {
    if (!value) return;
    const t = new TokenCtor("text", "", 0);
    t.content = value;
    tokens.push(t);
  };

  let last = 0;
  for (const match of content.matchAll(CITATION)) {
    const labels = match[1]!.split(",").map((l) => l.trim());
    // Only rewrite if every label in the group is known; otherwise leave the
    // whole group as the model wrote it.
    if (!labels.every((l) => byLabel.has(l))) continue;
    text(content.slice(last, match.index));
    text("[");
    labels.forEach((label, i) => {
      if (i > 0) text(", ");
      const source = byLabel.get(label)!;
      const open = new TokenCtor("link_open", "a", 1);
      open.attrs = [
        ["href", source.url],
        ["class", "cite"],
        ["title", tooltip(source)],
      ];
      tokens.push(open);
      text(label);
      tokens.push(new TokenCtor("link_close", "a", -1));
    });
    text("]");
    last = match.index! + match[0].length;
  }
  text(content.slice(last));
  return tokens;
}

/** Labels the answer actually cites, e.g. {"S1", "S3"}, to mark unused sources. */
export function citedLabels(content: string): Set<string> {
  const cited = new Set<string>();
  for (const match of content.matchAll(CITATION)) {
    for (const label of match[1]!.split(",")) cited.add(label.trim());
  }
  return cited;
}
