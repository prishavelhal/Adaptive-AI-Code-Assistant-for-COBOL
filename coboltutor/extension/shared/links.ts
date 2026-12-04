// -----------------------------------------------------------------------------
// Which links the webview may ask the extension host to open.
//
// Used by both the extension host (before opening a link) and the webview
// (before rendering one). No `vscode` or DOM dependencies, so it also runs in
// plain Node for unit tests.
// -----------------------------------------------------------------------------

/**
 * Whether a link from the webview may be opened in the browser.
 *
 * Only web pages (http/https). Links come from model output and from the
 * knowledge base, so other schemes are refused: `file:` could open local
 * files, and `command:` links can run VS Code commands.
 */
export function isOpenableUrl(url: string): boolean {
  try {
    const { protocol } = new URL(url);
    return protocol === "https:" || protocol === "http:";
  } catch {
    return false; // not a valid absolute URL
  }
}
