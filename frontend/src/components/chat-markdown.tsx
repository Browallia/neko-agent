import limits from "../../../backend/core/reply_limits.json" with { type: "json" };
import { CollapsibleContent } from "./collapsible-content.tsx";
import { Markdown } from "./markdown.tsx";

export function ChatMarkdown({ text, user = false, reportPath }: {
  text: string;
  user?: boolean;
  reportPath?: string | null;
}) {
  // A report is selected by server metadata, not length, so historical
  // reports and oversized replies that could not be archived remain readable.
  const length = reportPath ? 0 : Array.from(text.trim()).length;
  const markdown = <Markdown text={text} inline={user} chatCode={!user} />;
  return (user ? length >= 1000 : length > limits.LONG_REPLY_REPORT_CHARS)
    ? <CollapsibleContent>{markdown}</CollapsibleContent>
    : markdown;
}
