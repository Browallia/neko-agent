import { execFileSync } from "node:child_process";
import { lstatSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const root = fileURLToPath(new URL("../../", import.meta.url));
const pluginId = /(?<![\w-])neko-plugin-[a-z0-9-]{1,36}(?![\w-])/g;
const excludedDirs = new Set(["test", "tests", "docs", "__tests__"]);
const allowedLiterals = new Map([
  // Host-owned DOM ID of the style element that applies plugin themes.
  ["frontend/src/lib/theme-runtime.ts", new Set(["neko-plugin-theme"])],
]);

export function isSourceFile(path) {
  const parts = path.split("/");
  const name = parts.pop();
  return /\.(?:[cm]?[jt]s|[jt]sx)$/.test(name)
    && !/\.(?:test|spec)\./.test(name)
    && !parts.some(part => excludedDirs.has(part));
}

export function checkPluginIds(path, text) {
  const source = ts.createSourceFile(path, text, ts.ScriptTarget.Latest);
  const allowed = allowedLiterals.get(path);
  const errors = [];

  function visit(node) {
    const prefix = ts.isTemplateHead(node) || ts.isTemplateMiddle(node);
    if ((ts.isStringLiteralLike(node) || prefix || ts.isTemplateTail(node)) && !allowed?.has(node.text)) {
      const { line } = source.getLineAndCharacterOfPosition(node.getStart(source));
      for (const match of node.text.matchAll(pluginId)) {
        if (prefix && match.index + match[0].length === node.text.length) continue;
        errors.push(`${path}:${line + 1}: hardcoded external plugin ID "${match[0]}"`);
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(source);
  return errors;
}

const norm = p => process.platform === "win32" ? resolve(p).toLowerCase() : resolve(p);
if (process.argv[1] && norm(process.argv[1]) === norm(fileURLToPath(import.meta.url))) {
  const names = execFileSync(
    "git", ["ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "frontend/src"],
    { cwd: root, encoding: "utf8" },
  ).split("\0");
  const errors = [];
  for (const name of [...new Set(names)].filter(isSourceFile).sort()) {
    const path = join(root, name);
    if (lstatSync(path, { throwIfNoEntry: false })?.isFile()) {
      errors.push(...checkPluginIds(name, readFileSync(path, "utf8")));
    }
  }
  if (errors.length) {
    console.error(errors.join("\n"));
    process.exitCode = 1;
  } else {
    console.log("Frontend plugin ID guardrail passed.");
  }
}
