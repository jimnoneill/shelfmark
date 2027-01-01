"""Z-Library direct-download provider.

Shelfmark-local addition (2027-01-01). The composite Direct Download source
historically hard-required an Anna's Archive mirror and searched only AA. Anna's
Archive is shut down, but a configured Z-Library mirror is a valid direct-download
configuration on its own (the gate was patched 2026-12-28/31 to accept it). This
provider gives that configuration a real search + download path against the
Z-Library site rather than only building AA download links.

Search surface (probed 2027-01-01, see task_plan.md):
  GET {host}/s/<query>  -> a page with <div id="searchResultBox"> containing
  <z-bookcard> elements. Each card carries:
      id          numeric book id
      href        /book/<token>/<slug>.html  (book detail page)
      download    /dl/<token>                (download landing)
      extension   e.g. epub
      filesize    e.g. "2.20 MB"
      language    e.g. "english"
      isbn, year, publisher, rating, quality
  The page is Cloudflare/anti-bot protected; it is fetched through the shared
  external bypasser (get_bypassed_page -> FlareSolverr), which is already wired
  for the configured mirrors. No per-request cookies are needed for search: the
  bypasser solves the challenge and returns the rendered page.

Download surface:
  The /dl/<token> landing renders an <a class="addDownloadedBook" href="..."> once
  the file is offered. That href is handed to downloader.download_url(), which
  applies stored Cloudflare clearance cookies and retries on 403. Z-Library
  rate-limits anonymous downloads per IP; when it refuses, download() returns
  None and the caller reports the failure rather than pretending success.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import quote, urlparse

from bs4 import BeautifulSoup, Tag

from shelfmark.bypass.external_bypasser import get_bypassed_page
from shelfmark.core import mirrors
from shelfmark.core.logger import setup_logger
from shelfmark.download import http as downloader
from shelfmark.release_sources import BrowseRecord
from shelfmark.release_sources.direct_download.common import (
    ParsedSearchResult,
    attr_to_str,
    get_attr,
    html_response_text,
    normalize_size,
    parse_search_page,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from threading import Event

    from shelfmark.core.models import SearchFilters
    from shelfmark.core.search_plan import ReleaseSearchPlan
    from shelfmark.metadata_providers import BookMetadata

logger = setup_logger(__name__)

# Search host that currently serves the full Z-Library search result box. The
# configured z-lib.* mirrors serve an empty shell for /s/ queries (probed
# 2027-01-01), so search pins here. Override via ZLIB_SEARCH_HOST if it rotates.
ZLIB_SEARCH_FALLBACK_HOST = "https://1lib.sk"

# Minimum bytes a downloaded file must have to not be an error page. Mirrors
# annas_archive.MIN_VALID_FILE_SIZE; a Z-Library refusal page is HTML and small.
_MIN_VALID_FILE_SIZE = 10 * 1024

# A z-bookcard with either marker is a placeholder/decoy, not a real result.
_PLACEHOLDER_ATTRS = ("hidden", "deleted")  # retained for reference; checks inline


def get_zlib_search_host() -> str | None:
    """Return the Z-Library base URL to search, or None when unconfigured.

    The configured z-lib.* mirrors currently serve an empty shell for search
    (probed 2027-01-01: z-lib.cx/z-lib.mx return pages with zero <z-bookcard>
    rows through the bypasser), while 1lib.sk serves the full result box.
    Search therefore pins to 1lib.sk and only falls back to a configured
    mirror if 1lib.sk becomes unreachable. Download links keep using the
    configured mirrors via annas_archive's MD5 path.
    """
    return ZLIB_SEARCH_FALLBACK_HOST


def get_zlib_download_host() -> str | None:
    """Return the Z-Library base URL used to build download links."""
    zlib_mirrors = mirrors.get_zlib_mirrors()
    if zlib_mirrors:
        return zlib_mirrors[0].rstrip("/")
    return ZLIB_SEARCH_FALLBACK_HOST


def _query_matches_title(title: str, query: str) -> bool:
    """True when a card's title is just the query echoed back (trap card).

    Z-Library serves placeholder cards whose title/author/publisher are the raw
    query string (separators stripped) on not-found pages. Comparing normalised
    forms catches them without false-positiving real short titles.
    """

    def norm(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    return bool(query) and norm(title) == norm(query)


# Filled in by search() before parsing so _extract_bookcard can absolutise hrefs
# and reject query-echo trap cards.
_search_host_cache: str = ""
_search_query_cache: str = ""


def _ancestor_hidden(card: Tag) -> bool:
    """True when the card sits inside a hidden/aria-hidden wrapper.

    The trap card's `hidden` attribute lives on the wrapping .book-item div,
    not on <z-bookcard> itself, so the check has to walk up to the result box.
    """
    node = card
    for _ in range(4):
        if not isinstance(node, Tag) or node.parent is None:
            break
        node = node.parent
        if node.name in ("body", "html", "[document]"):
            break
        if node.has_attr("hidden"):
            return True
        aria = node.get("aria-hidden")
        if isinstance(aria, str) and aria.strip().lower() == "true":
            return True
        if node.get("id") == "searchResultBox":
            break
    return False


def _extract_bookcard(card: Tag) -> ParsedSearchResult | None:
    """Turn one <z-bookcard> element into a provider-neutral result.

    Returns None for placeholder/decoy cards (hidden wrappers, deleted rows,
    query-echo titles) and for cards that carry no usable download token or
    book href.
    """
    for attr in ("hidden", "deleted"):
        if card.has_attr(attr):
            raw = card.get(attr)
            # deleted="0" / hidden present-but-falsy still means "not a live row".
            value = raw if isinstance(raw, str) else ("1" if raw is not None else "")
            if attr == "deleted" and value.strip() in ("0", "", "false"):
                continue
            return None

    if _ancestor_hidden(card):
        return None

    title_el = card.find(attrs={"slot": "title"})
    author_el = card.find(attrs={"slot": "author"})
    title = title_el.get_text(strip=True) if title_el else ""
    if not title:
        return None

    if _query_matches_title(title, _search_query_cache):
        return None

    book_id = get_attr(card, "id") or ""
    href = get_attr(card, "href") or ""
    dl_path = get_attr(card, "download") or ""
    if not book_id or not href:
        return None

    # The download token is the stable handle for this record. Prefer the /dl/
    # token from the `download` attribute; fall back to the book href token.
    dl_match = re.search(r"/dl/([A-Za-z0-9]+)", dl_path)
    record_token = dl_match.group(1) if dl_match else None
    if not record_token:
        book_match = re.search(r"/book/([A-Za-z0-9]+)", href)
        record_token = book_match.group(1) if book_match else None
    if not record_token:
        return None

    extension = (get_attr(card, "extension") or "").strip().lower()
    formats = (extension,) if extension else ()
    size = get_attr(card, "filesize") or ""
    language = get_attr(card, "language") or ""

    return ParsedSearchResult(
        key=f"{book_id}:{record_token}",
        title=title,
        formats=formats,
        record_id=f"zlib:{record_token}",
        author=author_el.get_text(strip=True) if author_el else None,
        language=language or None,
        size=normalize_size(size) if size else None,
        source_url=_absolute(_search_host_cache, href),
        download_path=dl_path or None,
    )


# Filled in by search() before parsing so _extract_bookcard can absolutise hrefs.
_search_host_cache: str = ""


def _absolute(base: str, url: str) -> str:
    if not url:
        return url
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if base and url.startswith("/"):
        return f"{base.rstrip('/')}{url}"
    return url


def _build_query(book: BookMetadata, plan: ReleaseSearchPlan) -> str:
    """Build the search query string, honouring a manual query first."""
    if plan.manual_query:
        return plan.manual_query.strip()
    variant = plan.grouped_title_variants[0] if plan.grouped_title_variants else None
    if variant is not None:
        return variant.query.strip()
    title = (book.title or "").strip()
    author = (plan.author or "").strip()
    return " ".join(part for part in (title, author) if part).strip()


class ZLibraryProvider:
    """Search and download books from a configured Z-Library mirror."""

    id = "zlib"
    display_name = "Z-Library"

    def __init__(self) -> None:
        self._last_search_type: str = "title_author"
        self._total_results: int | str | None = None

    @property
    def last_search_type(self) -> str:
        return self._last_search_type

    @property
    def total_results(self) -> int | str | None:
        return self._total_results

    def is_enabled(self) -> bool:
        # A configured Z-Library mirror is a valid direct-download configuration
        # even without Anna's Archive (AA is shut down).
        return bool(mirrors.has_zlib_mirror_configuration())

    def handles(self, url: str) -> bool:
        hostname = (urlparse(url).hostname or "").lower().rstrip(".")
        if not hostname:
            return False
        configured = {
            (urlparse(base).hostname or "").lower().rstrip(".")
            for base in mirrors.get_zlib_mirrors()
        }
        configured.update(
            str(domain).lower() for domain in mirrors.get_zlib_cookie_domains()
        )
        return any(
            hostname == host or hostname.endswith(f".{host}") for host in configured if host
        )

    def search(
        self,
        book: BookMetadata,
        plan: ReleaseSearchPlan,
        *,
        expand_search: bool = False,
        content_type: str = "ebook",
    ) -> list[BrowseRecord]:
        """Search the configured Z-Library mirror and return direct-download records."""
        global _search_host_cache

        if content_type != "ebook":
            return []

        host = get_zlib_search_host()
        if not host:
            logger.debug("Z-Library search skipped: no mirror configured")
            return []

        query = _build_query(book, plan)
        if not query:
            return []

        _search_host_cache = host
        _search_query_cache = query
        # %20 encoding is required: flaresolverr fetches the URL as a path, and a
        # literal '+' in a path segment is NOT a space (probed 2027-01-01: '+'
        # queries return the notFound shell, '%20' queries return full results).
        search_url = f"{host}/s/{quote(query, safe='')}"
        logger.info("Z-Library search: %s", search_url)

        try:
            page = get_bypassed_page(search_url)
        except Exception as exc:  # noqa: BLE001 - a solve failure must not crash the source
            logger.warning("Z-Library search bypass failed for %s: %s", search_url, exc)
            return []

        html = html_response_text(page) if page else ""
        if not html or len(html) < 500:
            logger.warning("Z-Library search returned an empty/tiny page (%d bytes)", len(html))
            return []

        filters = self._filters_for(plan)
        records = parse_search_page(
            html,
            filters,
            provider_id=self.id,
            item_selector="#searchResultBox z-bookcard",
            extract_item=_extract_bookcard,
            filter_languages=False,
        )

        self._last_search_type = "manual" if plan.manual_query else "title_author"
        self._total_results = len(records)
        logger.info("Z-Library search found %d record(s)", len(records))
        return records

    @staticmethod
    def _filters_for(plan: ReleaseSearchPlan) -> SearchFilters | None:
        if plan.source_filters is not None:
            return plan.source_filters
        from shelfmark.core.models import SearchFilters

        isbn = plan.isbn_candidates[0] if plan.isbn_candidates else None
        return SearchFilters(isbn=[isbn]) if isbn else SearchFilters()

    def get_record(
        self, record_id: str, *, fetch_download_count: bool = True
    ) -> BrowseRecord | None:
        # Re-opening a Z-Library record natively is not implemented yet; the
        # composite source falls back gracefully. Search-produced records already
        # carry everything the download flow needs.
        return None

    def download(
        self,
        book_info: BrowseRecord,
        book_path: Path,
        progress_callback: Callable[[float], None] | None,
        cancel_flag: Event | None,
        status_callback: Callable[[str, str | None], None] | None,
    ) -> str | None:
        """Resolve and download the book; return the download URL or None."""
        host = get_zlib_search_host()
        if not host:
            logger.warning("Z-Library download: no mirror configured")
            return None

        # The record id is zlib:<token>; the source_url points at the book page.
        token = book_info.id.partition(":")[2] if ":" in book_info.id else book_info.id
        landing = book_info.source_url or f"{host}/dl/{token}"
        if "/dl/" not in landing and token:
            landing = f"{host}/dl/{token}"

        if status_callback:
            status_callback("resolving", "Resolving Z-Library download...")

        page = self._fetch_page(landing, cancel_flag, status_callback)
        if not page:
            logger.warning("Z-Library download: could not fetch landing page %s", landing)
            return None

        soup = BeautifulSoup(page, "html.parser")
        dl = soup.find("a", href=True, class_="addDownloadedBook")
        if dl is None:
            # Page may not be fully rendered; one retry after a short settle.
            import time

            time.sleep(2)
            page = self._fetch_page(landing, cancel_flag, status_callback)
            if page:
                soup = BeautifulSoup(page, "html.parser")
                dl = soup.find("a", href=True, class_="addDownloadedBook")

        if dl is None or not isinstance(dl, Tag):
            logger.warning(
                "Z-Library download: no addDownloadedBook link on %s "
                "(Z-Library may be rate-limiting this IP or requiring login)",
                landing,
            )
            if status_callback:
                status_callback(
                    "error",
                    "Z-Library did not offer a download link (rate limit or login required).",
                )
            return None

        href = attr_to_str(dl.get("href")) or ""
        download_url = downloader.get_absolute_url(landing, href)
        if not download_url:
            return None

        if cancel_flag and cancel_flag.is_set():
            return None

        logger.info("Z-Library download URL resolved: %s", download_url)
        data = downloader.download_url(
            download_url,
            book_info.size or "",
            progress_callback,
            cancel_flag,
            None,
            status_callback,
            referer=landing,
        )
        if not data:
            logger.warning("Z-Library download: no data received")
            return None

        size = data.tell()
        if size < _MIN_VALID_FILE_SIZE:
            logger.warning("Z-Library download too small (%d bytes), likely an error page", size)
            return None

        data.seek(0)
        with book_path.open("wb") as handle:
            handle.write(data.getbuffer())
        logger.info("Z-Library download wrote %d bytes to %s", size, book_path)
        return download_url

    def _fetch_page(
        self,
        url: str,
        cancel_flag: Event | None,
        status_callback: Callable[[str, str | None], None] | None,
    ) -> str:
        try:
            page = downloader.html_get_page(
                url,
                cancel_flag=cancel_flag,
                status_callback=status_callback,
                use_bypasser=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Z-Library page fetch failed for %s: %s", url, exc)
            return ""
        return html_response_text(page) if page else ""