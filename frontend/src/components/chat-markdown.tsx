import { CollapsibleContent } from "./collapsible-content.tsx";
import { Markdown } from "./markdown.tsx";

export function ChatMarkdown({ text, user = false, preview = false }: {
  text: string;
  user?: boolean;
  preview?: boolean;
}) {
  // Count Unicode code points as Python does when deciding whether to archive.
  const length = preview ? 0 : Array.from(text.trim()).length;
  const markdown = <Markdown text={text} inline={user} chatCode={!user} />;
  return (user ? length >= 900 : length > 1500)
    ? <CollapsibleContent>{markdown}</CollapsibleContent>
    : markdown;
}
