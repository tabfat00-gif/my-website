#!/usr/bin/env python3
"""Generate static HTML pages for published BEXO articles.

Safety rules:
  * Read-only against Supabase. This script never inserts, updates or deletes.
  * Uses SUPABASE_URL + SUPABASE_ANON_KEY (publishable key) only.
  * Never reads or uses SUPABASE_SERVICE_ROLE_KEY.
  * Writes only inside the chosen output directory (default: ./dist).
  * Does not modify any source file in the repository.

Typical local run (PowerShell):
  $env:SUPABASE_URL = "https://<project>.supabase.co"
  $env:SUPABASE_ANON_KEY = "<publishable/anon key>"
  python tools/generate_articles.py --output-dir dist

Offline rendering test (no Supabase call):
  python tools/generate_articles.py --input-json C:\\temp\\articles.json --output-dir dist

The generated directory is disposable and can be deleted at any time.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
DEFAULT_OUTPUT = ROOT / "dist"
DEFAULT_SITE_URL = "https://tabfat00-gif.github.io/my-website"

# Pages that should appear in sitemap.xml. Keep this list aligned with the
# indexable pages validated by .github/workflows/bexo-seo.yml.
STATIC_INDEXABLE = [
    "index.html",
    "about.html",
    "pricing.html",
    "services.html",
    "blog.html",
    "software.html",
    "videos.html",
    "contact.html",
    "privacy-policy.html",
]

# Never copy these into the public output.
EXCLUDED_TOP_LEVEL = {
    ".git",
    ".github",
    "dist",
    "node_modules",
    "supabase",
    "tools",
    "AGENTS.md",
    "README.md",
    "LICENCE",
    "COPYRIGHT",
    "_config.yml",
}

SITE_URL = DEFAULT_SITE_URL
BASE_PATH = ""


class BuildError(RuntimeError):
    """A safe, user-facing build failure."""


# ---------------------------------------------------------------------------
# Configuration / HTTP
# ---------------------------------------------------------------------------


def env_value(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def supabase_settings() -> tuple[str, str]:
    base_url = env_value("SUPABASE_URL").rstrip("/")
    api_key = env_value("SUPABASE_ANON_KEY") or env_value("SUPABASE_PUBLISHABLE_KEY")

    if not base_url:
        raise BuildError(
            "SUPABASE_URL is missing. Set it to https://<project>.supabase.co "
            "before running the generator."
        )
    if not api_key:
        raise BuildError(
            "SUPABASE_ANON_KEY (or SUPABASE_PUBLISHABLE_KEY) is missing. "
            "Use the public publishable/anon key, never service_role."
        )

    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise BuildError("SUPABASE_URL must be a valid http(s) URL.")

    if env_value("SUPABASE_SERVICE_ROLE_KEY"):
        print(
            "[info] SUPABASE_SERVICE_ROLE_KEY is present in the environment but "
            "is ignored on purpose. This generator only uses the publishable key.",
            file=sys.stderr,
        )

    return base_url, api_key


def supabase_get(base_url: str, api_key: str, params: dict[str, str]) -> list:
    """GET /rest/v1/articles with the public key. Never logs the key."""
    query = urllib.parse.urlencode(params)
    url = f"{base_url}/rest/v1/articles?{query}"
    request = urllib.request.Request(
        url,
        headers={
            "apikey": api_key,
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise BuildError(
            f"Supabase returned HTTP {exc.code}. Check the URL, key and RLS "
            f"policy. Response: {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise BuildError(f"Could not reach Supabase: {exc.reason}") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuildError("Supabase returned a response that is not valid JSON.") from exc

    if not isinstance(payload, list):
        raise BuildError("Supabase returned an unexpected payload (expected a list).")
    return payload


def verify_public_rls_scope(base_url: str, api_key: str) -> None:
    """Fail if the publishable key can read unpublished rows.

    With correct RLS this query returns an empty list. If it returns a row,
    the anon role can read unpublished articles and the build must stop.
    """
    rows = supabase_get(
        base_url,
        api_key,
        {
            "select": "id,is_published",
            "is_published": "eq.false",
            "limit": "1",
        },
    )
    if rows:
        raise BuildError(
            "RLS check failed: the publishable/anon key can read unpublished "
            "articles. Aborting before generating any public page. Fix the "
            "articles SELECT policy so anon sees only is_published = true."
        )
    print("[ok] RLS check: anon cannot read unpublished articles.")


def fetch_published_articles(base_url: str, api_key: str) -> list[dict]:
    """Fetch every published article, following PostgREST pagination."""
    page_size = 1000
    offset = 0
    articles: list[dict] = []

    while True:
        rows = supabase_get(
            base_url,
            api_key,
            {
                "select": "*",
                "is_published": "eq.true",
                "order": "created_at.desc",
                "limit": str(page_size),
                "offset": str(offset),
            },
        )
        articles.extend(row for row in rows if isinstance(row, dict))
        if len(rows) < page_size:
            break
        offset += len(rows)

    # Defense in depth: never publish a row that is not explicitly published.
    articles = [row for row in articles if row.get("is_published") is True]
    print(f"[ok] Fetched {len(articles)} published article(s) from Supabase.")
    return articles


def load_articles_from_json(path: Path) -> list[dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BuildError(f"Could not read --input-json file: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise BuildError(f"--input-json is not valid JSON: {exc}") from exc

    if isinstance(payload, dict) and isinstance(payload.get("articles"), list):
        payload = payload["articles"]
    if not isinstance(payload, list):
        raise BuildError("--input-json must contain a JSON array of article rows.")

    rows = [row for row in payload if isinstance(row, dict)]
    rows = [
        row
        for row in rows
        if "is_published" not in row or row.get("is_published") is True
    ]
    print(f"[info] Loaded {len(rows)} article row(s) from {path} (offline test mode).")
    return rows


# ---------------------------------------------------------------------------
# Text / URL helpers
# ---------------------------------------------------------------------------


def clean_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def truncate(value: str, limit: int) -> str:
    value = clean_text(value)
    if len(value) <= limit:
        return value
    cut = value[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    return (cut or value[:limit]).rstrip() + "..."


def slugify(value, fallback: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    # Non-Latin titles (e.g. Arabic) collapse to digits only. URLs must stay
    # readable and unique, so fall back to the stable "article-<id>" form.
    if not re.search(r"[a-z]", text):
        text = re.sub(r"[^a-z0-9]+", "-", fallback.lower()).strip("-")
    return (text[:80].strip("-") or "article")


def detect_language(text) -> str:
    """Arabic-script content is very common on this site; tag it correctly."""
    return "ar" if re.search(r"[\u0600-\u06FF\u0750-\u077F]", str(text or "")) else "en"



def parse_datetime(value) -> datetime:
    if value:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def human_date(value: datetime) -> str:
    return value.strftime("%B %d, %Y").replace(" 0", " ")


def iso_date(value: datetime) -> str:
    return value.isoformat()


def sitemap_date(value: datetime) -> str:
    return value.date().isoformat()


def safe_image_url(value) -> str:
    text = str(value or "").strip()
    if not text:
        return f"{SITE_URL}/assets/images/blog/blog-01.jpg"

    parsed = urllib.parse.urlparse(text)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return text
    if not parsed.scheme and not parsed.netloc:
        return urllib.parse.urljoin(f"{SITE_URL}/", text)
    return f"{SITE_URL}/assets/images/blog/blog-01.jpg"


def article_url(slug: str) -> str:
    return f"{SITE_URL}/articles/{urllib.parse.quote(slug)}/"


def category_url(category: str) -> str:
    return f"{SITE_URL}/blog.html?category={urllib.parse.quote(category, safe='')}"


def content_to_html(content) -> str:
    """Render plain-text article content as safe paragraphs.

    The current site treats article content as plain text and only splits on
    blank lines. Keep the same behaviour and escape every character so a
    database row can never inject markup.
    """
    text = str(content or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return "<p>No article content is available yet.</p>"

    blocks = re.split(r"\n\s*\n", text)
    paragraphs = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        safe = html.escape(block).replace("\n", "<br>")
        paragraphs.append(f"<p>{safe}</p>")
    return "\n".join(paragraphs) or "<p>No article content is available yet.</p>"


def description_for(article: dict) -> str:
    description = clean_text(article.get("description"))
    if description:
        return truncate(description, 160)
    body = clean_text(article.get("content"))
    if body:
        return truncate(body, 160)
    return "Read this article on Bexo."


def build_article(row: dict, index: int, used_slugs: set[str]) -> dict:
    title = clean_text(row.get("title")) or "Untitled article"
    category = clean_text(row.get("category")) or "Articles"
    description = description_for(row)
    raw_id = row.get("id")
    if raw_id is None:
        raw_id = f"row-{index}"

    base = row.get("slug") or title
    slug = slugify(base, f"article-{raw_id}")
    candidate = slug
    if candidate in used_slugs:
        # Keep the URL stable across rebuilds by deriving collisions from the
        # row id instead of a positional counter.
        candidate = slugify(f"{slug}-{raw_id}", f"article-{raw_id}")
        counter = 2
        while candidate in used_slugs:
            candidate = f"{slug}-{raw_id}-{counter}"
            counter += 1
    used_slugs.add(candidate)

    created = parse_datetime(row.get("created_at"))
    updated = parse_datetime(row.get("updated_at")) if row.get("updated_at") else created
    language = detect_language(f"{title} {row.get('content') or ''}")

    return {
        "id": str(raw_id),
        "slug": candidate,
        "title": title,
        "description": description,
        "content": str(row.get("content") or ""),
        "category": category,
        "image_url": safe_image_url(row.get("image_url")),
        "created": created,
        "updated": updated,
        "url": article_url(candidate),
        "category_url": category_url(category),
        "sitemap_lastmod": sitemap_date(updated),
        "language": language,
        "direction": "rtl" if language == "ar" else "ltr",
    }


def prepare_articles(rows: list[dict]) -> list[dict]:
    used_slugs: set[str] = set()
    articles = [build_article(row, index, used_slugs) for index, row in enumerate(rows)]
    articles.sort(key=lambda item: item["created"], reverse=True)
    return articles


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------


def render_template(name: str, values: dict[str, str]) -> str:
    template_path = TEMPLATE_DIR / name
    try:
        text = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BuildError(f"Could not read template {template_path}: {exc}") from exc

    for key, value in values.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def build_breadcrumb(article: dict) -> str:
    title = html.escape(article["title"])
    category = html.escape(article["category"])
    return (
        '<nav class="static-breadcrumb" aria-label="Breadcrumb">'
        "<ol>"
        f'<li><a href="{html.escape(BASE_PATH + "/index.html")}">Home</a></li>'
        f'<li><a href="{html.escape(BASE_PATH + "/blog.html")}">Articles</a></li>'
        f'<li><a href="{html.escape(article["category_url"])}">{category}</a></li>'
        f'<li aria-current="page">{title}</li>'
        "</ol>"
        "</nav>"
    )


def build_related_section(article: dict, articles: list[dict]) -> str:
    candidates = [item for item in articles if item["slug"] != article["slug"]]
    same_category = [
        item
        for item in candidates
        if item["category"].casefold() == article["category"].casefold()
    ]
    selected = same_category[:3]
    selected_slugs = {item["slug"] for item in selected}
    if len(selected) < 3:
        selected.extend(
            item for item in candidates if item["slug"] not in selected_slugs
        )
        selected = selected[:3]

    if not selected:
        return ""

    cards = []
    for item in selected:
        title = html.escape(item["title"])
        category = html.escape(item["category"])
        image = html.escape(item["image_url"])
        url = html.escape(item["url"])
        cards.append(
            '<div class="col-md-4">'
            '<article class="static-related-card h-100">'
            f'<a href="{url}"><img src="{image}" alt="{title}" loading="lazy" '
            'decoding="async"></a>'
            '<div class="static-related-body">'
            f'<span class="static-related-category">{category}</span>'
            f'<h3><a href="{url}">{title}</a></h3>'
            "</div>"
            "</article>"
            "</div>"
        )

    return (
        '<section class="static-related">'
        "<h2>Related Articles</h2>"
        '<div class="row g-4">'
        + "".join(cards)
        + "</div>"
        "</section>"
    )


def build_json_ld(article: dict) -> str:
    article_ld = {
        "@type": "Article",
        "headline": article["title"],
        "description": article["description"],
        "image": [article["image_url"]],
        "datePublished": iso_date(article["created"]),
        "dateModified": iso_date(article["updated"]),
        "articleSection": article["category"],
        "inLanguage": article["language"],
        "author": {"@type": "Organization", "name": "Bexo"},
        "publisher": {
            "@type": "Organization",
            "name": "Bexo",
            "logo": {
                "@type": "ImageObject",
                "url": f"{SITE_URL}/assets/images/favicon.svg",
            },
        },
        "mainEntityOfPage": {"@type": "WebPage", "@id": article["url"]},
    }
    breadcrumb_ld = {
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": 1,
                "name": "Home",
                "item": f"{SITE_URL}/",
            },
            {
                "@type": "ListItem",
                "position": 2,
                "name": "Articles",
                "item": f"{SITE_URL}/blog.html",
            },
            {
                "@type": "ListItem",
                "position": 3,
                "name": article["category"],
                "item": article["category_url"],
            },
            {
                "@type": "ListItem",
                "position": 4,
                "name": article["title"],
                "item": article["url"],
            },
        ],
    }
    payload = {"@context": "https://schema.org", "@graph": [article_ld, breadcrumb_ld]}
    # Keep the JSON valid while preventing </script> or HTML-significant chars
    # from terminating the script element.
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def render_article(article: dict, articles: list[dict]) -> str:
    title = html.escape(article["title"])
    description = html.escape(article["description"])
    category = html.escape(article["category"])
    category_query = html.escape(urllib.parse.quote(article["category"], safe=""))
    image_url = html.escape(article["image_url"])
    canonical = html.escape(article["url"])
    published_iso = html.escape(iso_date(article["created"]))
    updated_iso = html.escape(iso_date(article["updated"]))
    published_human = html.escape(human_date(article["created"]))
    related = build_related_section(article, articles)
    description_block = (
        f'<p class="static-article-lead">{description}</p>' if description else ""
    )
    generated_comment = (
        f"<!-- Generated from Supabase article id={html.escape(article['id'])}; "
        "source of truth is Supabase. Do not edit this file. -->"
    )

    return render_template(
        "article.html",
        {
            "BASE": html.escape(BASE_PATH),
            "TITLE": title,
            "LANG": article["language"],
            "DIR": article["direction"],
            "META_DESCRIPTION": description,
            "DESCRIPTION_BLOCK": description_block,
            "CANONICAL": canonical,
            "OG_IMAGE": image_url,
            "PUBLISHED_ISO": published_iso,
            "UPDATED_ISO": updated_iso,
            "PUBLISHED_HUMAN": published_human,
            "CATEGORY": category,
            "CATEGORY_QUERY": category_query,
            "CATEGORY_URL": html.escape(article["category_url"]),
            "IMAGE_URL": image_url,
            "CONTENT_HTML": content_to_html(article["content"]),
            "BREADCRUMB": build_breadcrumb(article),
            "RELATED_SECTION": related,
            "JSON_LD": build_json_ld(article),
            "GENERATED_COMMENT": generated_comment,
            "YEAR": str(datetime.now(timezone.utc).year),
        },
    )


def build_archive_cards(articles: list[dict]) -> str:
    if not articles:
        return '<p class="text-center">No published articles yet.</p>'

    cards = []
    for article in articles:
        title = html.escape(article["title"])
        description = html.escape(article["description"])
        category = html.escape(article["category"])
        image = html.escape(article["image_url"])
        url = html.escape(article["url"])
        date = html.escape(human_date(article["created"]))
        cards.append(
            '<div class="col-lg-4 col-md-6">'
            '<article class="static-related-card h-100">'
            f'<a href="{url}"><img src="{image}" alt="{title}" loading="lazy" '
            'decoding="async"></a>'
            '<div class="static-related-body">'
            f'<span class="static-related-category">{category}</span>'
            f'<h2 class="static-card-title"><a href="{url}">{title}</a></h2>'
            f'<p class="static-card-description">{description}</p>'
            f'<p class="static-card-date">{date}</p>'
            f'<a href="{url}" class="ud-main-btn">Read Article</a>'
            "</div>"
            "</article>"
            "</div>"
        )
    return "".join(cards)


def render_archive(articles: list[dict]) -> str:
    archive_url = f"{SITE_URL}/articles/"
    return render_template(
        "archive.html",
        {
            "BASE": html.escape(BASE_PATH),
            "CANONICAL": html.escape(archive_url),
            "OG_IMAGE": html.escape(safe_image_url(None)),
            "ARTICLE_CARDS": build_archive_cards(articles),
            "ARTICLE_COUNT": str(len(articles)),
            "YEAR": str(datetime.now(timezone.utc).year),
        },
    )


# ---------------------------------------------------------------------------
# Output / sitemap
# ---------------------------------------------------------------------------


def prepare_output(root: Path, output: Path, force: bool) -> None:
    if output.exists():
        if not force:
            raise BuildError(
                f"Output directory already exists: {output}. "
                "Use --force to replace generated output, or choose another "
                "--output-dir. Existing source files are never touched."
            )
        if output.resolve() == root.resolve():
            raise BuildError("Refusing to use the repository root as the output directory.")
        shutil.rmtree(output)

    output.mkdir(parents=True, exist_ok=True)

    for item in root.iterdir():
        if item.name in EXCLUDED_TOP_LEVEL:
            continue
        target = output / item.name
        if item.is_dir():
            shutil.copytree(
                item,
                target,
                ignore=shutil.ignore_patterns("*.map", "*.scss", "__pycache__"),
            )
        elif item.is_file():
            shutil.copy2(item, target)

    (output / ".nojekyll").write_text("", encoding="utf-8")


def write_articles(output: Path, articles: list[dict]) -> None:
    articles_dir = output / "articles"
    articles_dir.mkdir(parents=True, exist_ok=True)

    for article in articles:
        page_dir = articles_dir / article["slug"]
        page_dir.mkdir(parents=True, exist_ok=True)
        (page_dir / "index.html").write_text(
            render_article(article, articles), encoding="utf-8"
        )

    (articles_dir / "index.html").write_text(
        render_archive(articles), encoding="utf-8"
    )

    manifest = [
        {
            "id": article["id"],
            "slug": article["slug"],
            "url": article["url"],
            "title": article["title"],
            "description": article["description"],
            "category": article["category"],
            "image_url": article["image_url"],
            "created_at": iso_date(article["created"]),
        }
        for article in articles
    ]
    (articles_dir / "index.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[ok] Wrote {len(articles)} article page(s) to {articles_dir}.")


def build_sitemap(root: Path, articles: list[dict]) -> str:
    entries: list[tuple[str, str]] = []

    for page in STATIC_INDEXABLE:
        source = root / page
        url = f"{SITE_URL}/" if page == "index.html" else f"{SITE_URL}/{page}"
        try:
            modified = datetime.fromtimestamp(source.stat().st_mtime, tz=timezone.utc)
            lastmod = sitemap_date(modified)
        except OSError:
            lastmod = ""
        entries.append((url, lastmod))

    entries.append((f"{SITE_URL}/articles/", sitemap_date(datetime.now(timezone.utc))))
    for article in articles:
        entries.append((article["url"], article["sitemap_lastmod"]))

    chunks = []
    for url, lastmod in entries:
        escaped_url = html.escape(url, quote=True)
        if lastmod:
            chunks.append(
                f"  <url>\n"
                f"    <loc>{escaped_url}</loc>\n"
                f"    <lastmod>{lastmod}</lastmod>\n"
                f"  </url>"
            )
        else:
            chunks.append(
                f"  <url>\n"
                f"    <loc>{escaped_url}</loc>\n"
                f"  </url>"
            )

    return render_template("sitemap.xml", {"URLS": "\n".join(chunks)})


def write_sitemap_and_robots(output: Path, root: Path, articles: list[dict]) -> None:
    (output / "sitemap.xml").write_text(
        build_sitemap(root, articles), encoding="utf-8"
    )
    (output / "robots.txt").write_text(
        render_template("robots.txt", {"SITEMAP_URL": f"{SITE_URL}/sitemap.xml"}),
        encoding="utf-8",
    )
    print("[ok] Wrote sitemap.xml and robots.txt.")


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class SeoParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_title = False
        self.title = ""
        self.description = ""
        self.canonical = ""
        self.robots = ""
        self.og_image = ""
        self.h1_count = 0
        self.json_ld_count = 0

    def handle_starttag(self, tag, attrs) -> None:
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        elif tag == "h1":
            self.h1_count += 1
        elif tag == "meta":
            name = (attrs.get("name") or "").lower()
            prop = (attrs.get("property") or "").lower()
            content = attrs.get("content") or ""
            if name == "description":
                self.description = content
            elif name == "robots":
                self.robots = content.lower()
            elif prop == "og:image":
                self.og_image = content
        elif tag == "link" and (attrs.get("rel") or "").lower() == "canonical":
            self.canonical = attrs.get("href") or ""
        elif tag == "script" and "ld+json" in (attrs.get("type") or "").lower():
            self.json_ld_count += 1

    def handle_endtag(self, tag) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, data) -> None:
        if self.in_title:
            self.title += data


def validate_output(output: Path, articles: list[dict]) -> list[str]:
    errors: list[str] = []
    seen_titles: dict[str, str] = {}
    seen_canonicals: dict[str, str] = {}

    for article in articles:
        page = output / "articles" / article["slug"] / "index.html"
        if not page.exists():
            errors.append(f"Missing generated page: {page}")
            continue
        text = page.read_text(encoding="utf-8", errors="replace")
        parser = SeoParser()
        parser.feed(text)

        if not parser.title.strip():
            errors.append(f"{page}: missing <title>")
        if not parser.description.strip():
            errors.append(f"{page}: missing meta description")
        if parser.h1_count != 1:
            errors.append(f"{page}: expected exactly one <h1>, found {parser.h1_count}")
        if parser.canonical != article["url"]:
            errors.append(
                f"{page}: canonical is {parser.canonical!r}, expected {article['url']!r}"
            )
        if "noindex" in parser.robots:
            errors.append(f"{page}: unexpected noindex")
        if not parser.og_image:
            errors.append(f"{page}: missing og:image")
        if parser.json_ld_count < 1:
            errors.append(f"{page}: missing JSON-LD")
        if "Loading article" in text:
            errors.append(f"{page}: contains the old loading placeholder")

        title_key = parser.title.strip().casefold()
        if title_key in seen_titles:
            errors.append(
                f"{page}: duplicate <title> also used by {seen_titles[title_key]}"
            )
        else:
            seen_titles[title_key] = str(page)
        if parser.canonical in seen_canonicals:
            errors.append(
                f"{page}: duplicate canonical also used by {seen_canonicals[parser.canonical]}"
            )
        else:
            seen_canonicals[parser.canonical] = str(page)

    archive = output / "articles" / "index.html"
    if archive.exists():
        parser = SeoParser()
        parser.feed(archive.read_text(encoding="utf-8", errors="replace"))
        if not parser.title.strip():
            errors.append("articles/index.html: missing <title>")
        if parser.h1_count != 1:
            errors.append(
                f"articles/index.html: expected exactly one <h1>, found {parser.h1_count}"
            )

    sitemap = (output / "sitemap.xml").read_text(encoding="utf-8", errors="replace")
    for article in articles:
        if article["url"] not in sitemap:
            errors.append(f"sitemap.xml: missing {article['url']}")

    manifest_path = output / "articles" / "index.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"articles/index.json: unreadable ({exc})")
    else:
        if len(manifest) != len(articles):
            errors.append(
                "articles/index.json: count does not match the number of articles"
            )

    forbidden_paths = [
        output / "AGENTS.md",
        output / "README.md",
        output / "_config.yml",
        output / "supabase",
        output / "tools",
    ]
    for path in forbidden_paths:
        if path.exists():
            errors.append(f"Public output contains an internal path: {path}")

    for path in output.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {
            ".html",
            ".js",
            ".json",
            ".xml",
            ".txt",
            ".md",
        }:
            continue
        content = path.read_text(encoding="utf-8", errors="replace").lower()
        if "service_role" in content:
            errors.append(f"{path}: contains the forbidden string 'service_role'")

    return errors


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate static BEXO article pages from published Supabase rows."
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT),
        help="Generated output directory (default: ./dist).",
    )
    parser.add_argument(
        "--site-url",
        default=os.environ.get("SITE_URL", DEFAULT_SITE_URL),
        help="Public site base URL, without a trailing slash.",
    )
    parser.add_argument(
        "--input-json",
        help="Offline test mode: read article rows from a local JSON file.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Only render the first N articles (local testing).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing output directory. Source files are never touched.",
    )
    parser.add_argument(
        "--skip-copy",
        action="store_true",
        help="Do not copy the site; only write articles/sitemap into an existing output dir.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    global SITE_URL, BASE_PATH

    SITE_URL = args.site_url.rstrip("/")
    parsed_site = urllib.parse.urlparse(SITE_URL)
    if parsed_site.scheme not in {"http", "https"} or not parsed_site.netloc:
        raise BuildError("--site-url must be a valid http(s) URL.")
    BASE_PATH = parsed_site.path.rstrip("/")

    root = ROOT.resolve()
    output = Path(args.output_dir).expanduser().resolve()

    if args.input_json:
        rows = load_articles_from_json(Path(args.input_json))
    else:
        base_url, api_key = supabase_settings()
        verify_public_rls_scope(base_url, api_key)
        rows = fetch_published_articles(base_url, api_key)

    if args.limit and args.limit > 0:
        rows = rows[: args.limit]
        print(f"[info] --limit applied: rendering only {len(rows)} article(s).")

    articles = prepare_articles(rows)
    if not articles:
        print("[info] No published articles found; generating an empty archive.")

    if args.skip_copy:
        output.mkdir(parents=True, exist_ok=True)
    else:
        prepare_output(root, output, args.force)

    write_articles(output, articles)
    write_sitemap_and_robots(output, root, articles)

    errors = validate_output(output, articles)
    if errors:
        print("\nValidation failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    print("\nBuild completed successfully.")
    print(f"Output: {output}")
    print(f"Articles: {len(articles)}")

    base_segment = BASE_PATH.strip("/").split("/")[-1]
    if base_segment and output.name != base_segment:
        print(
            f"Note: generated pages use root-absolute paths under /{base_segment}. "
            f"For a local preview, generate into a folder named '{base_segment}' "
            "and serve its parent directory."
        )
        serve_dir = output
    else:
        serve_dir = output.parent if base_segment else output

    print(f'Preview locally with: python -m http.server 8000 --directory "{serve_dir}"')
    print(f"Then open: http://localhost:8000{BASE_PATH}/articles/")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BuildError as error:
        print(f"\nERROR: {error}", file=sys.stderr)
        raise SystemExit(2)
