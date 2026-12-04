// Tests the [S1] -> link rewriting (webview/src/citations.ts) with a plain
// markdown-it instance, so no DOM is needed.
import MarkdownIt from "markdown-it";
import { describe, expect, it } from "vitest";
import type { SourceCitation } from "../shared/protocol";
import { isOpenableUrl } from "../shared/links";
import { citationPlugin, citedLabels } from "../webview/src/citations";

const md = new MarkdownIt({ html: false, linkify: true }).use(citationPlugin);

function source(label: string, url = `https://example.org/${label}`): SourceCitation {
  return { label, source_id: "course", title: "COBOL course", url, location: "Data > PIC", score: 0.8 };
}

const SOURCES = [source("S1"), source("S2"), source("S3")];
const render = (text: string, sources: SourceCitation[] = SOURCES) => md.render(text, { sources });

describe("citation links", () => {
  it("turns a known label into a link with a tooltip", () => {
    const html = render("Packed decimal [S1].");
    expect(html).toContain(
      '[<a href="https://example.org/S1" class="cite" title="COBOL course: Data &gt; PIC">S1</a>]',
    );
  });

  it("handles adjacent and grouped labels", () => {
    const html = render("Two digits per byte [S1][S2], see also [S1, S3].");
    expect(html.match(/class="cite"/g)).toHaveLength(4);
    expect(html).toContain('">S1</a>, <a href="https://example.org/S3"');
  });

  it("leaves unknown labels, code, and existing links alone", () => {
    expect(render("Made up [S9].")).not.toContain("<a");
    expect(render("Mixed [S1, S9].")).not.toContain("<a");
    expect(render("Code `[S1]` here")).toContain("<code>[S1]</code>");
    expect(render("```\nMOVE [S1]\n```")).not.toContain("<a");
    const linked = render("[see [S1]](https://other.org)");
    expect(linked.match(/<a /g)).toHaveLength(1);
  });

  it("does nothing without sources, and never links unsafe URLs", () => {
    expect(render("Packed [S1].", [])).not.toContain("<a");
    expect(render("Packed [S1].", [source("S1", "javascript:alert(1)")])).not.toContain("<a");
  });

  it("escapes the source title in the tooltip", () => {
    const html = render("x [S1]", [{ ...source("S1"), title: '"><img src=x>', location: "" }]);
    expect(html).not.toContain("<img");
  });

  it("lists the labels an answer cites", () => {
    expect([...citedLabels("a [S1] b [S2, S3] c [S1]")].sort()).toEqual(["S1", "S2", "S3"]);
  });
});

describe("isOpenableUrl", () => {
  it("allows only web links", () => {
    expect(isOpenableUrl("https://github.com/x#perform-varying")).toBe(true);
    expect(isOpenableUrl("http://example.org")).toBe(true);
    expect(isOpenableUrl("javascript:alert(1)")).toBe(false);
    expect(isOpenableUrl("command:workbench.action.terminal.new")).toBe(false);
    expect(isOpenableUrl("file:///etc/passwd")).toBe(false);
    expect(isOpenableUrl("not a url")).toBe(false);
  });
});
