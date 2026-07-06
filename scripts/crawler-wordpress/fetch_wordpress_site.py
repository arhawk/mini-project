#!/usr/bin/env python3
"""
Archive a public WordPress site.

The crawler prefers the public WordPress REST API and falls back to sitemap/
HTML scraping when the REST API is unavailable.

It exports:
- JSON manifests for discovered content types
- One JSON file per post/page/custom post item
- Best-effort comment exports per item
- Downloaded media assets
- HTML snapshots for sitemap fallback pages
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET


DEFAULT_TIMEOUT = 30
DEFAULT_PAGE_SIZE = 100
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; wordpress-archive/1.0)"
DEFAULT_INTERNAL_TYPE_SLUGS = {
    "attachment",
    "revision",
    "nav_menu_item",
    "custom_css",
    "oembed_cache",
    "user_request",
    "wp_block",
    "wp_template",
    "wp_template_part",
    "wp_navigation",
    "wp_font_family",
    "wp_font_face",
}


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def ensure_trailing_slash(value: str) -> str:
    return value if value.endswith("/") else value + "/"


def normalize_site_url(value: str) -> str:
    parsed = urlparse(value if "://" in value else f"https://{value}")
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc
    path = parsed.path or "/"
    if not netloc:
        netloc = path
        path = "/"
    if not path.endswith("/"):
        path = path.rsplit("/", 1)[0] + "/" if "/" in path else "/"
    return urlunparse((scheme, netloc, path, "", "", ""))


def join_url(base: str, path: str) -> str:
    return urljoin(ensure_trailing_slash(base), path.lstrip("/"))


def safe_name(value: str, fallback: str = "item") -> str:
    value = html_lib.unescape(value or "").strip()
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
    value = value.strip("._-")
    return value or fallback


def json_default(value: Any) -> Any:
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=json_default) + "\n", encoding="utf-8")


def retry_sleep(attempt: int, retry_after: Optional[str] = None) -> None:
    if retry_after:
        try:
            delay = max(1.0, float(retry_after))
            time.sleep(min(delay, 60.0))
            return
        except ValueError:
            pass
    time.sleep(min(2 ** attempt, 30))


def request_url(
    url: str,
    *,
    accept: str = "application/json, text/html;q=0.9, */*;q=0.8",
    timeout: int = DEFAULT_TIMEOUT,
    max_retries: int = 4,
) -> Tuple[int, Dict[str, str], bytes]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": accept,
    }
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        req = Request(url, headers=headers, method="GET")
        try:
            with urlopen(req, timeout=timeout) as resp:
                return (
                    getattr(resp, "status", 200),
                    {k.lower(): v for k, v in resp.headers.items()},
                    resp.read(),
                )
        except HTTPError as exc:
            raw = exc.read() if exc.fp else b""
            headers_map = {k.lower(): v for k, v in (exc.headers or {}).items()}
            if exc.code in {429, 500, 502, 503, 504} and attempt < max_retries:
                retry_sleep(attempt, headers_map.get("retry-after"))
                last_exc = exc
                continue
            return exc.code, headers_map, raw
        except URLError as exc:
            if attempt < max_retries:
                retry_sleep(attempt)
                last_exc = exc
                continue
            raise RuntimeError(f"Network error fetching {url}: {exc}") from exc
    raise RuntimeError(f"Request failed for {url}: {last_exc}")


def fetch_text(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> Tuple[int, Dict[str, str], str]:
    status, headers, body = request_url(url, accept="text/html, application/xml;q=0.9, */*;q=0.8", timeout=timeout)
    return status, headers, body.decode("utf-8", errors="replace")


def fetch_json(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> Tuple[int, Dict[str, str], Any]:
    status, headers, body = request_url(url, timeout=timeout)
    text = body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = text
    return status, headers, parsed


def discover_rest_root(site_url: str) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    candidates = [
        join_url(site_url, "wp-json/"),
        join_url(site_url, "?rest_route=/"),
    ]
    for candidate in candidates:
        status, _headers, body = fetch_json(candidate)
        if status < 400 and isinstance(body, dict):
            return candidate, body, candidate
    return None, None, None


def discover_api_base(site_url: str, rest_root_url: Optional[str]) -> str:
    if not rest_root_url:
        return ensure_trailing_slash(site_url)
    parsed = urlparse(rest_root_url)
    if parsed.path.endswith("wp-json/"):
        return ensure_trailing_slash(urlunparse((parsed.scheme, parsed.netloc, parsed.path[: -len("wp-json/")], "", "", "")))
    if parsed.query.startswith("rest_route=/"):
        return ensure_trailing_slash(site_url)
    return ensure_trailing_slash(site_url)


def fetch_types(api_base: str) -> List[Dict[str, Any]]:
    url = join_url(api_base, "wp-json/wp/v2/types?context=view")
    status, _headers, body = fetch_json(url)
    if status >= 400 or not isinstance(body, dict):
        return []
    result: List[Dict[str, Any]] = []
    for slug, meta in body.items():
        if not isinstance(meta, dict):
            continue
        item = dict(meta)
        item.setdefault("slug", slug)
        result.append(item)
    return result


def fetch_paginated_collection(url: str, *, per_page: int = DEFAULT_PAGE_SIZE, max_items: Optional[int] = None) -> List[Dict[str, Any]]:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    qs["per_page"] = [str(per_page)]
    qs.setdefault("page", ["1"])
    next_url = urlunparse(parsed._replace(query=urlencode({k: v[0] for k, v in qs.items()})))
    results: List[Dict[str, Any]] = []
    seen_pages: set[str] = set()
    while next_url:
        if next_url in seen_pages:
            break
        seen_pages.add(next_url)
        status, headers, body = fetch_json(next_url)
        if status >= 400:
            if isinstance(body, dict) and body.get("code") == "rest_post_invalid_page_number":
                break
            raise RuntimeError(f"HTTP {status} from {next_url}: {body}")
        if isinstance(body, list):
            items = [x for x in body if isinstance(x, dict)]
        elif isinstance(body, dict):
            items = [x for x in body.get("items", []) if isinstance(x, dict)] if isinstance(body.get("items"), list) else []
            if not items:
                items = [body]
        else:
            items = []

        results.extend(items)
        if max_items is not None and len(results) >= max_items:
            return results[:max_items]

        total_pages = headers.get("x-wp-totalpages")
        current_page = int(parse_qs(urlparse(next_url).query).get("page", ["1"])[0])
        if total_pages and current_page >= int(total_pages):
            break
        if len(items) < per_page:
            break
        next_page = current_page + 1
        parsed_next = urlparse(next_url)
        next_qs = parse_qs(parsed_next.query)
        next_qs["page"] = [str(next_page)]
        next_url = urlunparse(parsed_next._replace(query=urlencode({k: v[0] for k, v in next_qs.items()})))
    return results[:max_items] if max_items is not None else results


def pick_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return ""


def extract_item_slug(item: Dict[str, Any]) -> str:
    for key in ("slug", "post_name", "name", "title"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return safe_name(value)
        if isinstance(value, dict):
            rendered = value.get("rendered")
            if isinstance(rendered, str) and rendered.strip():
                return safe_name(rendered)
    return safe_name(str(item.get("id", "item")))


def extract_item_title(item: Dict[str, Any]) -> str:
    title = item.get("title")
    if isinstance(title, dict):
        rendered = title.get("rendered")
        if isinstance(rendered, str):
            return html_lib.unescape(rendered)
    if isinstance(title, str):
        return html_lib.unescape(title)
    return ""


def extract_item_content(item: Dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, dict):
        rendered = content.get("rendered")
        if isinstance(rendered, str):
            return rendered
    if isinstance(content, str):
        return content
    return ""


def extract_embedded_media(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    embedded = item.get("_embedded")
    if not isinstance(embedded, dict):
        return []
    media = embedded.get("wp:featuredmedia")
    if isinstance(media, list):
        return [m for m in media if isinstance(m, dict)]
    if isinstance(media, dict):
        return [media]
    return []


def extract_embedded_terms(item: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    embedded = item.get("_embedded")
    if not isinstance(embedded, dict):
        return {}
    terms = embedded.get("wp:term")
    result: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(terms, list):
        for group in terms:
            if not isinstance(group, list):
                continue
            for term in group:
                if not isinstance(term, dict):
                    continue
                taxonomy = pick_text(term.get("taxonomy")) or "term"
                result.setdefault(taxonomy, []).append(term)
    return result


def gather_urls_from_html(content: str) -> List[str]:
    urls: set[str] = set()
    for attr in ("src", "href", "data-src", "data-large-file", "srcset"):
        pattern = rf'{attr}=["\']([^"\']+)["\']'
        for match in re.findall(pattern, content, flags=re.IGNORECASE):
            if attr == "srcset":
                for part in match.split(","):
                    candidate = part.strip().split(" ")[0]
                    if candidate:
                        urls.add(candidate)
            else:
                urls.add(match)
    return sorted(urls)


def is_probably_media_url(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path.lower()
    return any(path.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".ico", ".pdf", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".zip"))


def extract_media_urls(item: Dict[str, Any]) -> List[str]:
    urls: set[str] = set()
    for media in extract_embedded_media(item):
        for key in ("source_url", "guid"):
            value = media.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                urls.add(value)
    for key in ("link", "guid"):
        value = item.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            if is_probably_media_url(value):
                urls.add(value)
    content = extract_item_content(item)
    if content:
        for url in gather_urls_from_html(content):
            if url.startswith(("http://", "https://")) and is_probably_media_url(url):
                urls.add(url)
    return sorted(urls)


def download_file(url: str, output_dir: Path, seen: Dict[str, str]) -> Optional[str]:
    if url in seen:
        return seen[url]
    parsed = urlparse(url)
    filename = safe_name(Path(parsed.path).name or "media")
    if "." not in filename and parsed.path:
        ext = Path(parsed.path).suffix
        if ext:
            filename += ext
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    rel_path = Path("media") / f"{digest}_{filename}"
    dest = output_dir / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        seen[url] = str(rel_path)
        return str(rel_path)
    status, headers, body = request_url(url, accept="*/*")
    if status >= 400 or not body:
        return None
    dest.write_bytes(body)
    seen[url] = str(rel_path)
    return str(rel_path)


def normalize_term(term: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": term.get("id"),
        "taxonomy": term.get("taxonomy"),
        "slug": term.get("slug"),
        "name": term.get("name"),
        "link": term.get("link"),
        "description": term.get("description"),
        "count": term.get("count"),
    }


def normalize_media(media: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": media.get("id"),
        "slug": media.get("slug"),
        "title": media.get("title"),
        "source_url": media.get("source_url"),
        "mime_type": media.get("mime_type"),
        "media_type": media.get("media_type"),
        "alt_text": media.get("alt_text"),
        "caption": media.get("caption"),
        "description": media.get("description"),
        "width": media.get("media_details", {}).get("width") if isinstance(media.get("media_details"), dict) else None,
        "height": media.get("media_details", {}).get("height") if isinstance(media.get("media_details"), dict) else None,
    }


def normalize_post(item: Dict[str, Any]) -> Dict[str, Any]:
    terms = extract_embedded_terms(item)
    embedded_media = extract_embedded_media(item)
    term_map = {k: [normalize_term(t) for t in v] for k, v in terms.items()}
    media_map = [normalize_media(m) for m in embedded_media]
    return {
        "id": item.get("id"),
        "type": item.get("type"),
        "slug": item.get("slug"),
        "status": item.get("status"),
        "link": item.get("link"),
        "date": item.get("date"),
        "date_gmt": item.get("date_gmt"),
        "modified": item.get("modified"),
        "modified_gmt": item.get("modified_gmt"),
        "title": extract_item_title(item),
        "content": extract_item_content(item),
        "excerpt": item.get("excerpt", {}).get("rendered") if isinstance(item.get("excerpt"), dict) else item.get("excerpt"),
        "author": item.get("author"),
        "featured_media": item.get("featured_media"),
        "featured_media_detail": media_map[0] if media_map else None,
        "taxonomies": term_map,
        "categories": item.get("categories", []),
        "tags": item.get("tags", []),
        "acf": item.get("acf"),
        "raw": item,
    }


def fetch_post_detail(api_base: str, rest_base: str, item_id: Any) -> Optional[Dict[str, Any]]:
    if item_id in (None, ""):
        return None
    url = join_url(api_base, f"wp-json/wp/v2/{rest_base}/{quote(str(item_id))}?context=view&_embed=1")
    status, _headers, body = fetch_json(url)
    if status >= 400 or not isinstance(body, dict):
        return None
    return body


def fetch_comments(api_base: str, post_id: Any, max_items: Optional[int] = None) -> List[Dict[str, Any]]:
    if post_id in (None, ""):
        return []
    url = join_url(api_base, f"wp-json/wp/v2/comments?post={quote(str(post_id))}&context=view&per_page=100&page=1")
    comments = fetch_paginated_collection(url, per_page=100, max_items=max_items)
    flattened: List[Dict[str, Any]] = []
    by_parent: Dict[Any, List[Dict[str, Any]]] = {}
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        by_parent.setdefault(comment.get("parent") or 0, []).append(comment)

    def walk(node: Dict[str, Any], parent_id: Any = None, depth: int = 0) -> None:
        item = {
            "id": node.get("id"),
            "post": node.get("post"),
            "parent": node.get("parent"),
            "parent_id": parent_id,
            "depth": depth,
            "author": node.get("author_name"),
            "author_email": node.get("author_email"),
            "author_url": node.get("author_url"),
            "date": node.get("date"),
            "date_gmt": node.get("date_gmt"),
            "content": node.get("content", {}).get("rendered") if isinstance(node.get("content"), dict) else node.get("content"),
            "link": node.get("link"),
            "status": node.get("status"),
            "author_avatar_urls": node.get("author_avatar_urls"),
            "raw": node,
        }
        flattened.append(item)
        for child in by_parent.get(node.get("id"), []):
            walk(child, node.get("id"), depth + 1)

    for root in by_parent.get(0, []) + by_parent.get(None, []):
        walk(root, None, 0)
    if not flattened:
        flattened = [
            {
                "id": comment.get("id"),
                "post": comment.get("post"),
                "parent": comment.get("parent"),
                "parent_id": None,
                "depth": 0,
                "author": comment.get("author_name"),
                "date": comment.get("date"),
                "content": comment.get("content", {}).get("rendered") if isinstance(comment.get("content"), dict) else comment.get("content"),
                "link": comment.get("link"),
                "status": comment.get("status"),
                "raw": comment,
            }
            for comment in comments
            if isinstance(comment, dict)
        ]
    return flattened


def should_include_type(meta: Dict[str, Any]) -> bool:
    slug = pick_text(meta.get("slug"))
    if not slug or slug in DEFAULT_INTERNAL_TYPE_SLUGS:
        return False
    if slug == "attachment":
        return False
    if meta.get("rest_base") in (None, ""):
        return False
    if meta.get("viewable") is False and meta.get("public") is False:
        return False
    return True


def crawl_rest_site(
    api_base: str,
    types: Sequence[Dict[str, Any]],
    output_dir: Path,
    *,
    page_size: int,
    download_media: bool,
    include_comments: bool,
    max_items: Optional[int],
    max_comments: Optional[int],
    debug: bool,
) -> Dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest: Dict[str, Any] = {
        "mode": "rest",
        "api_base": api_base,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "types": [],
    }
    media_seen: Dict[str, str] = {}
    total_items = 0
    for type_meta in types:
        if not should_include_type(type_meta):
            continue
        rest_base = pick_text(type_meta.get("rest_base")) or pick_text(type_meta.get("slug"))
        slug = pick_text(type_meta.get("slug")) or rest_base
        if not rest_base:
            continue
        if debug:
            eprint(f"Fetching type {slug} from {rest_base}")
        collection_url = join_url(api_base, f"wp-json/wp/v2/{rest_base}?context=view&_embed=1&per_page={page_size}&page=1")
        items = fetch_paginated_collection(collection_url, per_page=page_size, max_items=max_items)
        type_dir = output_dir / "content" / safe_name(slug)
        type_records: List[Dict[str, Any]] = []
        for item in items:
            item_id = item.get("id")
            detail = fetch_post_detail(api_base, rest_base, item_id) or item
            record = normalize_post(detail)
            record["rest_base"] = rest_base
            record["type_meta"] = type_meta
            record["media_urls"] = extract_media_urls(detail)
            record["downloaded_media"] = []
            if download_media:
                for media_url in record["media_urls"]:
                    downloaded = download_file(media_url, output_dir, media_seen)
                    if downloaded:
                        record["downloaded_media"].append({"url": media_url, "path": downloaded})
            if include_comments:
                record["comments"] = fetch_comments(api_base, item_id, max_items=max_comments)
            else:
                record["comments"] = []
            slug_value = extract_item_slug(detail)
            filename = f"{item_id}_{slug_value}.json" if item_id is not None else f"{slug_value}.json"
            write_json(type_dir / filename, record)
            type_records.append(
                {
                    "id": item_id,
                    "slug": record.get("slug"),
                    "title": record.get("title"),
                    "link": record.get("link"),
                    "path": str(Path("content") / safe_name(slug) / filename),
                    "comment_count": len(record.get("comments", [])),
                    "media_count": len(record.get("downloaded_media", [])),
                }
            )
            total_items += 1
            if max_items is not None and total_items >= max_items:
                break
        write_json(output_dir / "content" / f"{safe_name(slug)}.index.json", type_records)
        manifest["types"].append(
            {
                "slug": slug,
                "rest_base": rest_base,
                "count": len(type_records),
            }
        )
        if max_items is not None and total_items >= max_items:
            break
    manifest["item_count"] = total_items
    manifest["media_count"] = len(media_seen)
    write_json(output_dir / "manifest.json", manifest)
    return manifest


def parse_xml_urls(xml_text: str) -> List[str]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    namespaces = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    urls: List[str] = []
    for loc in root.findall(".//sm:loc", namespaces):
        if loc.text:
            urls.append(loc.text.strip())
    if not urls:
        for elem in root.iter():
            if elem.tag.endswith("loc") and elem.text:
                urls.append(elem.text.strip())
    return urls


def collect_sitemap_entries(site_url: str) -> List[str]:
    candidates = [
        join_url(site_url, "wp-sitemap.xml"),
        join_url(site_url, "sitemap_index.xml"),
        join_url(site_url, "sitemap.xml"),
    ]
    queue: List[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate not in seen:
            queue.append(candidate)
            seen.add(candidate)

    entries: List[str] = []
    visited: set[str] = set()
    while queue:
        sitemap_url = queue.pop(0)
        if sitemap_url in visited:
            continue
        visited.add(sitemap_url)
        status, _headers, text = fetch_text(sitemap_url)
        if status >= 400:
            continue
        urls = parse_xml_urls(text)
        if not urls:
            continue
        for candidate in urls:
            parsed = urlparse(candidate)
            if parsed.path.lower().endswith((".xml", ".xml.gz")):
                if candidate not in seen:
                    queue.append(candidate)
                    seen.add(candidate)
            else:
                entries.append(candidate)
    return entries


class SimpleHTMLExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._capture_title = False
        self._capture_text = False
        self.text_chunks: List[str] = []
        self.media_urls: set[str] = set()
        self.links: set[str] = set()
        self.canonical: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attrs_dict = {k.lower(): v for k, v in attrs if v is not None}
        if tag.lower() == "title":
            self._capture_title = True
        elif tag.lower() == "meta" and attrs_dict.get("property", "").lower() == "og:title" and attrs_dict.get("content"):
            if not self.title:
                self.title = html_lib.unescape(attrs_dict["content"])
        elif tag.lower() == "link" and attrs_dict.get("rel", "").lower() == "canonical" and attrs_dict.get("href"):
            self.canonical = attrs_dict["href"]
        elif tag.lower() in {"article", "main"}:
            self._capture_text = True
        for key in ("src", "href", "data-src"):
            value = attrs_dict.get(key)
            if value and value.startswith(("http://", "https://")):
                if key == "href":
                    self.links.add(value)
                else:
                    self.media_urls.add(value)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._capture_title = False
        elif tag.lower() in {"article", "main"}:
            self._capture_text = False

    def handle_data(self, data: str) -> None:
        if self._capture_title:
            self.title += data.strip()
        if self._capture_text:
            txt = data.strip()
            if txt:
                self.text_chunks.append(txt)


def crawl_sitemap_site(site_url: str, output_dir: Path, *, debug: bool) -> Dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    discovered_pages = collect_sitemap_entries(site_url)
    if not discovered_pages:
        raise RuntimeError("Could not discover any sitemap URLs.")

    manifest = {
        "mode": "sitemap",
        "site_url": site_url,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "page_count": 0,
        "pages": [],
    }
    pages_dir = output_dir / "pages"
    for index, page_url in enumerate(discovered_pages, start=1):
        if debug:
            eprint(f"[{index}/{len(discovered_pages)}] {page_url}")
        status, headers, html_text = fetch_text(page_url)
        if status >= 400:
            continue
        extractor = SimpleHTMLExtractor()
        extractor.feed(html_text)
        slug = safe_name(Path(urlparse(page_url).path).name or f"page-{index}")
        record = {
            "url": page_url,
            "status": status,
            "title": extractor.title,
            "canonical": extractor.canonical,
            "text": " ".join(extractor.text_chunks).strip(),
            "links": sorted(extractor.links),
            "media_urls": sorted(extractor.media_urls),
            "headers": headers,
        }
        filename = f"{index:05d}_{slug}.json"
        write_json(pages_dir / filename, record)
        manifest["pages"].append(
            {
                "url": page_url,
                "title": extractor.title,
                "path": str(Path("pages") / filename),
            }
        )
    manifest["page_count"] = len(manifest["pages"])
    write_json(output_dir / "manifest.json", manifest)
    return manifest


def build_summary(manifest: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "mode": manifest.get("mode"),
        "item_count": manifest.get("item_count", manifest.get("page_count", 0)),
        "media_count": manifest.get("media_count", 0),
        "types": manifest.get("types", []),
        "pages": manifest.get("page_count", 0),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Archive a public WordPress site using the REST API or sitemap fallback.")
    parser.add_argument("site", help="WordPress site URL, e.g. https://example.wordpress.com")
    parser.add_argument("--output", help="Output directory. Defaults to ./wordpress_archive/<host>.")
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help=f"REST page size (default: {DEFAULT_PAGE_SIZE}).")
    parser.add_argument("--max-items", type=int, default=None, help="Maximum number of posts/pages/custom items to archive.")
    parser.add_argument("--max-comments", type=int, default=None, help="Maximum number of comments per item.")
    parser.add_argument("--no-comments", action="store_true", help="Skip comment export.")
    parser.add_argument("--no-media", action="store_true", help="Skip media downloads.")
    parser.add_argument("--no-sitemap-fallback", action="store_true", help="Fail instead of falling back to sitemap/HTML scraping.")
    parser.add_argument("--debug", action="store_true", help="Print progress details to stderr.")
    args = parser.parse_args()

    site_url = normalize_site_url(args.site)
    parsed = urlparse(site_url)
    host_dir = safe_name(parsed.netloc or parsed.path, fallback="wordpress_site")
    output_dir = Path(args.output) if args.output else Path("wordpress_archive") / host_dir

    rest_root_url, rest_root_body, _ = discover_rest_root(site_url)
    manifest: Dict[str, Any]
    rest_error: Optional[Exception] = None
    manifest = None
    if rest_root_url and isinstance(rest_root_body, dict):
        try:
            api_base = discover_api_base(site_url, rest_root_url)
            types = fetch_types(api_base)
            if not types:
                raise RuntimeError("REST API discovered but no public content types were returned.")
            # Keep comments/media behavior configurable without forcing auth.
            manifest = crawl_rest_site(
                api_base,
                types,
                output_dir,
                page_size=args.page_size,
                download_media=not args.no_media,
                include_comments=not args.no_comments,
                max_items=args.max_items,
                max_comments=args.max_comments,
                debug=args.debug,
            )
        except Exception as exc:
            rest_error = exc
            if args.debug:
                eprint(f"REST crawl failed, will consider fallback: {exc}")
    if manifest is None:
        if args.no_sitemap_fallback:
            if rest_error is not None:
                eprint(str(rest_error))
            else:
                eprint("REST API was not available and sitemap fallback was disabled.")
            return 1
        try:
            manifest = crawl_sitemap_site(site_url, output_dir, debug=args.debug)
        except Exception as exc:
            eprint(str(rest_error) if rest_error is not None else str(exc))
            if rest_error is not None and not args.debug:
                eprint(str(exc))
            return 1

    write_json(output_dir / "summary.json", build_summary(manifest))
    print(json.dumps(build_summary(manifest), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
