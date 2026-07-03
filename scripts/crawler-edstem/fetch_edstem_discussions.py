#!/usr/bin/env python3
"""
Fetch EdStem discussion threads for a course.

Features:
- Reads token from --token, EDSTEM_TOKEN, AI_TOKEN, ~/.config/edstem/token, or ./.edstem_token
- Accepts a course URL or numeric course id
- Pulls the thread list from the official Ed API
- Best-effort expands each thread with replies/comments
- Outputs JSON or CSV
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen


DEFAULT_API_BASE = "https://edstem.org/api"
DEFAULT_PAGE_SIZE = 100
DEFAULT_TOKEN_PATHS = [
    Path("~/.config/edstem/token").expanduser(),
    Path(".edstem_token"),
]


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def parse_course_input(value: str) -> Tuple[str, str]:
    if re.fullmatch(r"\d+", value):
        return value, ""

    parsed = urlparse(value)
    path = parsed.path or value
    m = re.search(r"/courses/(\d+)", path)
    if not m:
        raise ValueError(f"Could not extract course id from: {value}")

    region_prefix = ""
    m_region = re.match(r"^/([^/]+)/courses/\d+", path)
    if m_region:
        region_prefix = f"/{m_region.group(1)}"
    return m.group(1), region_prefix


def build_region_base(api_base: str, region_prefix: str) -> str:
    if not region_prefix:
        return api_base

    parsed = urlparse(api_base)
    current_path = parsed.path.rstrip("/")
    prefix = region_prefix.rstrip("/")
    if current_path.endswith("/api"):
        return api_base
    if current_path.endswith(prefix):
        return api_base
    return api_base.rstrip("/") + region_prefix


def normalize_url(api_base: str, path: str) -> str:
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return urljoin(api_base.rstrip("/") + "/", path.lstrip("/"))


def build_headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; edstem-fetch/1.0)",
    }


def load_token_from_file(path: Path) -> Optional[str]:
    try:
        content = path.expanduser().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"Could not read token file {path}: {exc}") from exc
    token = content.strip()
    return token or None


def resolve_token(cli_token: Optional[str], token_file: Optional[str]) -> str:
    if cli_token:
        return cli_token

    env_token = os.environ.get("EDSTEM_TOKEN") or os.environ.get("AI_TOKEN")
    if env_token:
        return env_token

    if token_file:
        token = load_token_from_file(Path(token_file))
        if token:
            return token

    for path in DEFAULT_TOKEN_PATHS:
        token = load_token_from_file(path)
        if token:
            return token

    raise RuntimeError("Missing token. Set EDSTEM_TOKEN, AI_TOKEN, pass --token, or create a token file.")


def http_get(url: str, token: str) -> Tuple[int, Dict[str, str], Any]:
    req = Request(url, headers=build_headers(token), method="GET")
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")
            if "json" in ctype.lower() or raw.lstrip().startswith(("{", "[")):
                body: Any = json.loads(raw)
            else:
                body = raw
            return getattr(resp, "status", 200), {k.lower(): v for k, v in resp.headers.items()}, body
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            body = json.loads(raw)
        except Exception:
            body = raw
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, body
    except URLError as exc:
        raise RuntimeError(f"Network error fetching {url}: {exc}") from exc


def body_to_items(body: Any) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if isinstance(body, list):
        return [x for x in body if isinstance(x, dict)], None
    if isinstance(body, dict):
        for key in ("data", "results", "items", "discussions", "posts", "threads"):
            value = body.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)], body
        if isinstance(body.get("data"), dict):
            return [body["data"]], body
    return [], body if isinstance(body, dict) else None


def extract_next_url(headers: Dict[str, str], payload: Optional[Dict[str, Any]]) -> Optional[str]:
    link_header = headers.get("link") or headers.get("links")
    if link_header:
        for part in link_header.split(","):
            segment = part.strip()
            if 'rel="next"' in segment or "rel=next" in segment:
                m = re.search(r"<([^>]+)>", segment)
                if m:
                    return m.group(1)

    if isinstance(payload, dict):
        for container_key in ("meta", "pagination", "page_info"):
            container = payload.get(container_key)
            if isinstance(container, dict):
                for key in ("next", "next_url", "nextPage", "next_page"):
                    nxt = container.get(key)
                    if isinstance(nxt, str) and nxt:
                        return nxt
        for key in ("next", "next_url", "next_page", "nextPage"):
            nxt = payload.get(key)
            if isinstance(nxt, str) and nxt:
                return nxt
    return None


def candidate_endpoints(api_base: str, course_id: str, region_prefix: str = "") -> List[str]:
    base = build_region_base(api_base, region_prefix)
    return [
        normalize_url(base, f"/courses/{course_id}/threads"),
        normalize_url(base, f"/courses/{course_id}/threads/search"),
    ]


def fetch_all_threads(url: str, token: str, output_limit: Optional[int], page_size: int) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    parsed_initial = urlparse(url)
    initial_qs = parse_qs(parsed_initial.query)
    if parsed_initial.path.endswith("/threads"):
        initial_qs.setdefault("limit", [str(page_size)])
        initial_qs.setdefault("offset", ["0"])
        url = parsed_initial._replace(query=urlencode({k: v[0] for k, v in initial_qs.items()})).geturl()

    next_url: Optional[str] = url
    seen: set[str] = set()
    while next_url:
        if next_url in seen:
            break
        seen.add(next_url)

        status, headers, body = http_get(next_url, token)
        if status >= 400:
            raise RuntimeError(f"HTTP {status} from {next_url}: {body}")

        items, payload = body_to_items(body)
        if not items:
            if isinstance(body, dict):
                results.append(body)
            break

        results.extend(items)
        if output_limit is not None and len(results) >= output_limit:
            return results[:output_limit]

        nxt = extract_next_url(headers, payload)
        if nxt:
            next_url = nxt
            continue

        parsed = urlparse(next_url)
        qs = parse_qs(parsed.query)
        if parsed.path.endswith("/threads") or "offset" in qs or "limit" in qs:
            current_page_size = int(qs.get("limit", [str(page_size)])[0])
            offset = int(qs.get("offset", ["0"])[0])
            if len(items) < current_page_size:
                break
            query = urlencode({**{k: v[0] for k, v in qs.items() if k != "offset"}, "offset": str(offset + len(items))})
            next_url = parsed._replace(query=query).geturl()
        else:
            break

    return results[:output_limit] if output_limit is not None else results


def normalize_comment_tree(nodes: Any) -> List[Dict[str, Any]]:
    if not isinstance(nodes, list):
        return []
    flattened: List[Dict[str, Any]] = []

    def walk(node: Dict[str, Any], parent_id: Any = None, depth: int = 0) -> None:
        if not isinstance(node, dict):
            return
        item = dict(node)
        item["parent_id"] = parent_id
        item["depth"] = depth
        children = item.pop("comments", None)
        flattened.append(item)
        if isinstance(children, list):
            for child in children:
                walk(child, item.get("id"), depth + 1)

    for node in nodes:
        walk(node)
    return flattened


def fetch_thread_detail(
    api_base: str,
    course_id: str,
    thread: Dict[str, Any],
    token: str,
    region_prefix: str = "",
) -> Optional[Dict[str, Any]]:
    base = build_region_base(api_base, region_prefix)
    candidates: List[str] = []
    for ident in [thread.get("number"), thread.get("id")]:
        if ident is None:
            continue
        candidates.extend([
            normalize_url(base, f"/courses/{course_id}/threads/{ident}"),
            normalize_url(base, f"/threads/{ident}"),
        ])

    for candidate in candidates:
        for suffix in ("", "?view=1", "?no_comments=1", "?view=1&no_comments=1"):
            url = candidate + suffix
            status, _headers, body = http_get(url, token)
            if status >= 400 or not isinstance(body, dict):
                continue

            thread_detail = body.get("thread") if isinstance(body.get("thread"), dict) else body
            if not isinstance(thread_detail, dict):
                continue

            detail = dict(thread)
            detail["thread_detail_url"] = url
            detail["detail"] = thread_detail
            detail["users"] = body.get("users", [])
            detail["comments"] = normalize_comment_tree(thread_detail.get("comments"))
            detail["answers"] = normalize_comment_tree(thread_detail.get("answers"))
            return detail

    return None


def enrich_threads_with_details(
    api_base: str,
    course_id: str,
    threads: List[Dict[str, Any]],
    token: str,
    region_prefix: str = "",
    debug: bool = False,
) -> List[Dict[str, Any]]:
    enriched: List[Dict[str, Any]] = []
    for idx, thread in enumerate(threads, start=1):
        detail = fetch_thread_detail(api_base, course_id, thread, token, region_prefix=region_prefix)
        if detail is None:
            if debug:
                eprint(f"[{idx}/{len(threads)}] detail unavailable for thread #{thread.get('number')}")
            enriched.append(thread)
        else:
            if debug:
                eprint(f"[{idx}/{len(threads)}] expanded thread #{thread.get('number')}")
            enriched.append(detail)
    return enriched


def compact_row(item: Dict[str, Any]) -> Dict[str, Any]:
    def pick(*keys: str) -> Any:
        for key in keys:
            if key in item and item[key] not in (None, ""):
                return item[key]
        return ""

    author = item.get("detail", {}).get("author") if isinstance(item.get("detail"), dict) else {}
    if not isinstance(author, dict):
        author = {}
    course = item.get("course") if isinstance(item.get("course"), dict) else {}

    return {
        "id": pick("id", "discussion_id", "post_id", "thread_id"),
        "number": pick("number"),
        "title": pick("title", "subject", "name"),
        "author": pick("author_name") or author.get("name", ""),
        "author_id": author.get("id", ""),
        "created_at": pick("created_at", "createdAt", "timestamp", "posted_at"),
        "updated_at": pick("updated_at", "updatedAt", "modified_at"),
        "course_id": course.get("id", pick("course_id")),
        "category": pick("category"),
        "subcategory": pick("subcategory"),
        "reply_count": pick("reply_count"),
        "url": pick("url", "html_url", "link", "thread_detail_url"),
        "raw": json.dumps(item, ensure_ascii=False),
    }


def write_json(items: List[Dict[str, Any]]) -> None:
    json.dump(items, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def write_csv(items: List[Dict[str, Any]]) -> None:
    rows = [compact_row(item) for item in items]
    fieldnames = list(rows[0].keys()) if rows else [
        "id",
        "number",
        "title",
        "author",
        "author_id",
        "created_at",
        "updated_at",
        "course_id",
        "category",
        "subcategory",
        "reply_count",
        "url",
        "raw",
    ]
    writer = csv.DictWriter(sys.stdout, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)


def choose_endpoint(api_base: str, course_id: str, token: str, explicit: Optional[str], region_prefix: str = "") -> str:
    if explicit:
        return normalize_url(api_base, explicit.format(course_id=course_id))

    last_error: Optional[str] = None
    for candidate in candidate_endpoints(api_base, course_id, region_prefix):
        status, _headers, body = http_get(candidate, token)
        if status < 400:
            items, _ = body_to_items(body)
            if items or isinstance(body, dict):
                return candidate
        last_error = f"{candidate} -> HTTP {status}"

    raise RuntimeError(
        "Could not discover a working EdStem endpoint automatically. "
        f"Last attempt: {last_error}. "
        "Try passing --endpoint with the exact API path you see in devtools."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch EdStem discussions/posts with a bearer token.")
    parser.add_argument("course", help="Course URL or numeric course id, e.g. https://edstem.org/au/courses/24536/discussion")
    parser.add_argument("--token", help="Access token. Defaults to EDSTEM_TOKEN or AI_TOKEN.")
    parser.add_argument("--token-file", help="Path to a local file containing the token.")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help=f"API base URL (default: {DEFAULT_API_BASE})")
    parser.add_argument("--endpoint", help="Override API path. You may include {course_id}.")
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of records to fetch.")
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help=f"Threads to request per page (default: {DEFAULT_PAGE_SIZE}).")
    parser.add_argument("--format", choices=("json", "csv"), default="json", help="Output format.")
    parser.add_argument("--expand-replies", action="store_true", default=True, help="Fetch thread details and include replies/comments.")
    parser.add_argument("--no-expand-replies", action="store_false", dest="expand_replies", help="Disable per-thread detail expansion.")
    parser.add_argument("--debug", action="store_true", help="Print endpoint discovery details to stderr.")
    args = parser.parse_args()

    try:
        token = resolve_token(args.token, args.token_file)
    except RuntimeError as exc:
        eprint(str(exc))
        return 2

    try:
        course_id, region_prefix = parse_course_input(args.course)
    except ValueError as exc:
        eprint(str(exc))
        return 2

    try:
        endpoint = choose_endpoint(args.api_base, course_id, token, args.endpoint, region_prefix=region_prefix)
        eprint(f"Using endpoint: {endpoint}")
        items = fetch_all_threads(endpoint, token, args.limit, page_size=args.page_size)
        if args.expand_replies:
            items = enrich_threads_with_details(
                args.api_base,
                course_id,
                items,
                token,
                region_prefix=region_prefix,
                debug=args.debug,
            )
    except Exception as exc:
        eprint(str(exc))
        return 1

    if args.format == "csv":
        write_csv(items)
    else:
        write_json(items)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
