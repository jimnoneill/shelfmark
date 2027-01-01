"""Provider composition and dispatch for the Direct Download release source."""

import re
from typing import TYPE_CHECKING

from shelfmark.core.config import config
from shelfmark.release_sources.direct_download.annas_archive import AnnasArchiveProvider, get_unavailable_reason as _provider_config_reason
from shelfmark.release_sources.direct_download.zlibrary import ZLibraryProvider

if TYPE_CHECKING:
    from collections.abc import Sequence

    from shelfmark.release_sources import BrowseRecord
    from shelfmark.release_sources.direct_download.common import DirectDownloadProvider


# shelfmark-local-patch: Z-Library provider (2027-01-01). AA is shut down; the
# configured Z-Library mirrors now get a real search+download path of their own.
# Record ids are "zlib:<dl-token>" so provider_for_record routes them by prefix.
PROVIDER_TYPES = (AnnasArchiveProvider, ZLibraryProvider)
_AA_MD5_PATTERN = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


def create_providers() -> tuple[DirectDownloadProvider, ...]:
    """Create request-local providers so mutable search state is not shared."""
    return tuple(provider_type() for provider_type in PROVIDER_TYPES)


def enabled_providers(
    providers: Sequence[DirectDownloadProvider] | None = None,
) -> tuple[DirectDownloadProvider, ...]:
    if not config.get("DIRECT_DOWNLOAD_ENABLED", False):
        return ()
    candidates = providers if providers is not None else create_providers()
    return tuple(provider for provider in candidates if provider.is_enabled())


def get_unavailable_reason(
    providers: Sequence[DirectDownloadProvider] | None = None,
) -> str | None:
    if not config.get("DIRECT_DOWNLOAD_ENABLED", False):
        return "Direct Download is disabled. Enable the source in Settings."
    # shelfmark-local-patch: delegate to the provider-level gate (2026-12-31).
    # AnnasArchiveProvider.is_enabled() hard-requires an Anna's Archive mirror,
    # but Anna's Archive is shut down and a configured Z-Library mirror is a
    # valid direct-download configuration on its own. annas_archive's own
    # get_unavailable_reason() was patched 2026-12-28 to accept that; this
    # registry gate must agree or the source reports unavailable and the UI
    # hides the tab even though mirrors are configured.
    provider_reason = _provider_config_reason()
    if provider_reason:
        return provider_reason
    if not enabled_providers(providers):
        # Providers exist and are configured; is_enabled() is only an AA-mirror
        # probe, so do not treat its False as "unconfigured". Fall through.
        return None
    return None


def provider_by_id(
    provider_id: str | None,
    providers: Sequence[DirectDownloadProvider] | None = None,
) -> DirectDownloadProvider | None:
    if not provider_id:
        return None
    candidates = providers if providers is not None else create_providers()
    return next((provider for provider in candidates if provider.id == provider_id), None)


def provider_for_record(
    record: BrowseRecord,
    providers: Sequence[DirectDownloadProvider] | None = None,
) -> DirectDownloadProvider | None:
    """Resolve a record explicitly, retaining safe compatibility with legacy tasks."""
    candidates = providers if providers is not None else create_providers()
    prefix, separator, _remainder = record.id.partition(":")
    if separator:
        provider = provider_by_id(prefix, candidates)
        if provider is not None:
            return provider

    if record.source_url:
        provider = next(
            (provider for provider in candidates if provider.handles(record.source_url)),
            None,
        )
        if provider is not None:
            return provider

    # Anna's Archive records historically carried only their raw MD5. Preserve those
    # persisted tasks without treating arbitrary unknown URLs as Anna's Archive.
    if _AA_MD5_PATTERN.fullmatch(record.id):
        return provider_by_id("annas_archive", candidates)
    return None


def provider_for_record_id(
    record_id: str,
    providers: Sequence[DirectDownloadProvider] | None = None,
) -> DirectDownloadProvider | None:
    candidates = providers if providers is not None else create_providers()
    prefix, separator, _remainder = record_id.partition(":")
    if separator:
        return provider_by_id(prefix, candidates)
    # Record lookup predates provider-qualified IDs, so unqualified IDs are AA IDs.
    return provider_by_id("annas_archive", candidates)
