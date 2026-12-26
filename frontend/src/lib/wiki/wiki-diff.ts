export type WikiChange = { removed: string[]; added: string[] };
const maxCells = 300_000;

/** Only show changes, grouped by the unchanged lines between them. Keep long unrelated versions bounded. */
export function wikiLineDiff(before: string, after: string): WikiChange[] {
  if (before === after) return [];
  const a = before ? before.split(/\r?\n/) : [];
  const b = after ? after.split(/\r?\n/) : [];
  let start = 0, endA = a.length, endB = b.length;
  while (start < endA && start < endB && a[start] === b[start]) start++;
  if (start === endA && start === endB) return [];
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) { endA--; endB--; }
  const height = endA - start + 1, width = endB - start + 1;
  if (height === 1 || width === 1 || height * width > maxCells) {
    return [{ removed: a.slice(start, endA), added: b.slice(start, endB) }];
  }
  const lengths = new Uint32Array(height * width);
  for (let i = height - 2; i >= 0; i--) for (let j = width - 2; j >= 0; j--) {
    const at = i * width + j;
    lengths[at] = a[start + i] === b[start + j] ? lengths[at + width + 1] + 1
      : Math.max(lengths[at + width], lengths[at + 1]);
  }
  const changes: WikiChange[] = [];
  let group: WikiChange | undefined;
  let i = 0, j = 0;
  while (i < height - 1 || j < width - 1) {
    if (j < width - 1 && i < height - 1 && a[start + i] === b[start + j]) {
      group = undefined; i++; j++; continue;
    }
    if (!group) { group = { removed: [], added: [] }; changes.push(group); }
    if (i < height - 1 && (j === width - 1 || lengths[(i + 1) * width + j] >= lengths[i * width + j + 1])) {
      group.removed.push(a[start + i++]);
    } else group.added.push(b[start + j++]);
  }
  return changes;
}
