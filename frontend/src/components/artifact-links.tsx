import { createContext, useContext, type ReactNode } from "react";
import { splitMarkdownPaths } from "../lib/markdown-artifacts";

export const OpenMarkdownArtifact = createContext<((path: string) => void) | null>(null);

export function MarkdownArtifactLink({ path, children }: { path: string; children: ReactNode }) {
  const open = useContext(OpenMarkdownArtifact);
  return open ? (
    <a
      href="#artifact"
      role="button"
      className="markdown-artifact-link"
      title={path}
      onClick={(event) => {
        event.preventDefault();
        open(path);
      }}
      onKeyDown={(event) => {
        if (event.key === " ") {
          event.preventDefault();
          if (!event.repeat) event.currentTarget.click();
        }
      }}
    >
      {children}
    </a>
  ) : <>{children}</>;
}

export function ArtifactText({ text }: { text: string }) {
  return splitMarkdownPaths(text).map((part, index) => part.path
    ? <MarkdownArtifactLink key={index} path={part.path}>
        {part.path.startsWith("/") ? part.path.slice(part.path.lastIndexOf("/") + 1) : part.text}
      </MarkdownArtifactLink>
    : part.text);
}
