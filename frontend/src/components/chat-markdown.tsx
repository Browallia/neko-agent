import { CollapsibleContent } from "./collapsible-content.tsx";
import { Markdown } from "./markdown.tsx";

export function ChatMarkdown({ text, user = false, unfolded = false }: {
  text: string;
  user?: boolean;
  unfolded?: boolean;
}) {
  // A report is selected by server metadata, not length, so historical
  // reports and oversized replies that could not be archived remain readable.
  const length = unfolded ? 0 : Array.from(text.trim()).length;
  const markdown = <Markdown text={text} inline={user} chatCode={!user} />;
  return (user ? length >= 900 : length > 1500)
    ? <CollapsibleContent>{markdown}</CollapsibleContent>
    : markdown;
}
