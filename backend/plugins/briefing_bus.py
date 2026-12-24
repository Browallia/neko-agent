"""Compatibility entry points for callers of the pre-digest briefing bus."""

from backend.plugins.digest_bus import (
    DigestAggregator,
    collect_sync,
    digest_providers,
    pull_request,
)
from backend.plugins.digest_bus import (
    _sanitize_briefing_section as _sanitize_briefing_section,
)


def briefing_providers(period_type, *, packages):
    return digest_providers(period_type, packages=packages)


async def collect_briefing_sections(
    *, briefing_providers, track_call, section_timeout, **kwargs
):
    request, options = pull_request(**kwargs)
    aggregator = DigestAggregator(
        {}, track_call=track_call, section_timeout=section_timeout
    )
    return await aggregator.collect_display(
        request, providers=briefing_providers(request.scope), **options
    )


def collect_briefing_sections_sync(
    *, loop, collect_briefing_sections, timeout, **kwargs
):
    return collect_sync(
        loop=loop, collect=collect_briefing_sections, timeout=timeout, **kwargs
    )
