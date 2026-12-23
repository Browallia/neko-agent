"""Compact UTF-8 half-block QR rendering for interactive terminals."""

from __future__ import annotations


def render_terminal_qr(data: str, *, border: int = 2) -> str:
    """Render a QR code using UTF-8 half-block characters (two rows per line)."""
    import segno

    qr = segno.make(data, error="l")
    matrix = [list(row) for row in qr.matrix_iter(scale=1, border=border)]
    lines: list[str] = []
    height = len(matrix)
    width = len(matrix[0]) if height else 0
    for row in range(0, height, 2):
        top = matrix[row]
        bottom = matrix[row + 1] if row + 1 < height else [0] * width
        chars = []
        for t, b in zip(top, bottom, strict=True):
            if t and b:
                chars.append("█")
            elif t and not b:
                chars.append("▀")
            elif not t and b:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)
