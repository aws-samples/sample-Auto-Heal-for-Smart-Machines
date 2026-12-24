/** Sanitized Markdown rendering for agent replies (marked + DOMPurify). */
import { marked } from "marked";
import DOMPurify from "dompurify";

/**
 * Render agent text as sanitized GitHub-flavored Markdown, returned as DOM nodes (a
 * DocumentFragment) so callers insert nodes rather than an HTML string. Returns null if
 * rendering fails so callers fall back to plain text. Mirrors the vanilla chat.js
 * renderMarkdown().
 */
export function renderMarkdown(text: string | null | undefined): DocumentFragment | null {
  const raw = text == null ? "" : String(text);
  try {
    const html = marked.parse(raw, { breaks: true, gfm: true, async: false }) as string;
    return DOMPurify.sanitize(html, { RETURN_DOM_FRAGMENT: true });
  } catch (e) {
    console.error("Markdown render failed:", e);
    return null;
  }
}
