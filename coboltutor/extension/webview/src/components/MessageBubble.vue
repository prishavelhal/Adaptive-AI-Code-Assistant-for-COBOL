<!--
  One chat message. User messages are shown as plain text (exactly what they
  typed); assistant messages are rendered from Markdown.

  In agent mode (setting `coboltutor.useAgents`) an assistant message can also
  carry the pipeline step that's running (`stage`) and, once the answer is
  finished, the Critic's findings (`verification`), shown under the answer.

  With RAG, an assistant message also carries `sources`: the knowledge-base
  passages the answer was based on. Citations like [S1] in the answer become
  links, and the sources are listed under the answer. Clicking any link asks
  the extension host to open it in the browser (the webview can't navigate).
-->
<script setup lang="ts">
import { computed } from "vue";
import type { UiMessage } from "../../../shared/protocol";
import { isOpenableUrl } from "../../../shared/links";
import { citedLabels } from "../citations";
import { renderMarkdown } from "../markdown";
import { postToHost } from "../vscode";

const props = defineProps<{
  message: UiMessage;
  /** true for the assistant message currently being generated. */
  streaming: boolean;
}>();

// Re-renders whenever `content` changes, i.e. on every streamed token. That's
// cheap at chat-answer sizes, and the answer always shows correctly formatted
// Markdown, even partway through.
// The sources are passed in so [S1]-style citations render as links.
const html = computed(() => renderMarkdown(props.message.content, props.message.sources));

/**
 * Sources to list under the answer: only safe web links, with a flag for
 * whether the answer actually cited each one. Uncited ones are still shown
 * (dimmed), since the model was given them, but don't claim to support it.
 */
const sources = computed(() => {
  const cited = citedLabels(props.message.content);
  return (props.message.sources ?? [])
    .filter((s) => isOpenableUrl(s.url))
    .map((s) => ({ ...s, cited: cited.has(s.label) }));
});

/**
 * One click handler for every link in the message (citations, the sources
 * list, and ordinary links in the answer). The webview can't open pages
 * itself, so the extension host opens them; it re-checks the URL first.
 */
function onClick(event: MouseEvent): void {
  const link = (event.target as HTMLElement | null)?.closest("a");
  const href = link?.getAttribute("href");
  if (!href) return;
  event.preventDefault();
  if (isOpenableUrl(href)) postToHost({ type: "openLink", url: href });
}

/** Friendly text for each pipeline step (names come from the backend orchestrator). */
const STAGE_LABELS: Record<string, string> = {
  analyze: "Analyzing the code…",
  retrieve: "Looking up the COBOL reference material…",
  explain: "Writing the explanation…",
  verify: "Checking the answer…",
};
const stageLabel = computed(() =>
  props.message.stage ? (STAGE_LABELS[props.message.stage] ?? "Working…") : undefined,
);

const issues = computed(() => props.message.verification?.issues ?? []);

/**
 * Split an issue message on `backticks` so names like `4000-WRITE-FILE` can be
 * shown as code. Odd-numbered parts were inside backticks. The parts are
 * rendered with {{ }} interpolation, so this never interprets the text as HTML.
 */
function splitCode(text: string): { text: string; code: boolean }[] {
  return text
    .split("`")
    .map((part, i) => ({ text: part, code: i % 2 === 1 }))
    .filter((part) => part.text !== "");
}
</script>

<template>
  <div class="message" :class="message.role" @click="onClick">
    <div class="role">{{ message.role === "user" ? "You" : "CobolTutor" }}</div>

    <div v-if="message.contextLabel" class="context-chip" title="Code attached to this message">
      📎 {{ message.contextLabel }}
    </div>

    <div v-if="message.role === 'user'" class="body user-text">{{ message.content }}</div>
    <template v-else>
      <!-- v-html is safe here: renderMarkdown sanitises its output. -->
      <div v-if="message.content" class="body markdown" v-html="html"></div>
      <!-- Before the first token: the current step in agent mode, else "Thinking…". -->
      <div v-else-if="streaming" class="body thinking">{{ stageLabel ?? "Thinking…" }}</div>
      <!-- After the answer has streamed, the Critic runs: say so instead of going quiet. -->
      <div v-if="streaming && message.content && message.stage === 'verify'" class="note">
        {{ stageLabel }}
      </div>
    </template>

    <!-- Knowledge-base sources. Plain interpolation ({{ }}) for the text; the
         URLs were checked by isOpenableUrl above. -->
    <div v-if="sources.length && message.content" class="sources">
      <div class="sources-title">Sources</div>
      <ul>
        <li v-for="s in sources" :key="s.label" :class="{ uncited: !s.cited }">
          <a :href="s.url" :title="s.url">[{{ s.label }}] {{ s.title }}</a>
          <span v-if="s.location" class="source-location">{{ " – " + s.location }}</span>
          <span v-if="!s.cited" class="source-location">{{ " (not cited)" }}</span>
        </li>
      </ul>
    </div>

    <!-- The Critic's findings. Plain text interpolation ({{ }}), never v-html,
         because the messages can quote text from the model's answer. -->
    <div v-if="issues.length" class="verification warn">
      <div class="verification-title">
        ⚠ Possible {{ issues.length === 1 ? "problem" : "problems" }} in this answer
      </div>
      <ul>
        <li v-for="(issue, i) in issues" :key="i">
          <template v-for="(part, j) in splitCode(issue.message)" :key="j">
            <code v-if="part.code">{{ part.text }}</code>
            <template v-else>{{ part.text }}</template>
          </template>
          <!-- The space is inside {{ }} because Vue drops whitespace between tags here. -->
          <span v-if="issue.source === 'review'" class="issue-source">{{ " (model review)" }}</span>
        </li>
      </ul>
    </div>
    <div v-else-if="message.verification" class="verification ok">
      ✓ Checked against the code{{ message.verification.reviewed_by_model ? " and reviewed" : "" }}:
      no problems found.
    </div>

    <div v-if="message.stopped" class="note">Stopped.</div>
    <div v-if="message.error" class="error">⚠ {{ message.error }}</div>
  </div>
</template>
