# WordPress Site Archiver

This folder contains a zero-dependency crawler for public WordPress sites.

It is designed for sites like `https://zehaoliucp373.wordpress.com` and:

- Prefers the public WordPress REST API
- Exports posts, pages, and public custom post types
- Best-effort exports comments
- Downloads media assets when available
- Falls back to sitemap + HTML snapshots if REST is unavailable

## Folder Layout

```text
scripts/
└── crawler-wordpress/
    ├── README.md
    └── fetch_wordpress_site.py
```

## Requirements

- Python 3.11+ recommended
- No third-party packages

## Usage

Archive the site into the default output directory:

```bash
python3 fetch_wordpress_site.py \
  "https://zehaoliucp373.wordpress.com"
```

Choose a custom output directory:

```bash
python3 fetch_wordpress_site.py \
  "https://zehaoliucp373.wordpress.com" \
  --output ./out/zehaoliucp373
```

Disable comments:

```bash
python3 fetch_wordpress_site.py \
  "https://zehaoliucp373.wordpress.com" \
  --no-comments
```

Disable media downloads:

```bash
python3 fetch_wordpress_site.py \
  "https://zehaoliucp373.wordpress.com" \
  --no-media
```

## Output

The script writes:

- `manifest.json` with crawl summary
- `summary.json` with a compact summary
- `content/<type>/*.json` for REST-backed content
- `content/<type>.index.json` for per-type indexes
- `media/*` for downloaded assets
- `pages/*.json` when sitemap fallback is used

Each content item keeps the raw REST payload and a normalized layer with:

- `id`
- `slug`
- `title`
- `content`
- `excerpt`
- `link`
- `date`
- `modified`
- `taxonomies`
- `featured_media_detail`
- `comments`
- `downloaded_media`

## Notes

- The crawler only fetches public content.
- REST mode is preferred because it returns richer metadata than raw HTML.
- Sitemap fallback is a safety net for sites where the REST API is unavailable or restricted.
