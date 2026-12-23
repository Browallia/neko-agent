"""Shared character budgets for stored summaries and cold prompts."""

MAX_SUMMARY_CHARS = 2000


def complete_lines(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    """Keep a prefix of whole lines; never send a partial Markdown entry."""
    text = text.strip()
    if len(text) <= limit:
        return text
    end = text.rfind("\n", 0, limit + 1)
    return text[:end].rstrip() if end >= 0 else ""
