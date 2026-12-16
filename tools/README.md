# tools/ — static article generator (Phase 1, local only)

This folder contains the **build-time** generator that turns published Supabase articles into
static HTML under `dist/`. It is not wired into GitHub Pages yet.

## Safety rules baked into the script

- **Read-only against Supabase.** Only `GET /rest/v1/articles` is used. No insert/update/delete.
- **Publishable/anon key only.** `SUPABASE_URL` + `SUPABASE_ANON_KEY` (or
  `SUPABASE_PUBLISHABLE_KEY`). The script ignores `SUPABASE_SERVICE_ROLE_KEY` even if it is
  present in the environment, and the build fails if the string `service_role` shows up in the
  generated output.
- **RLS is verified before writing anything.** The script queries unpublished rows with the
  public key; if any come back, it aborts.
- **Only `dist/` is written.** Source files are never modified, and the script refuses to use the
  repository root as the output directory.
- **No secrets are printed.** Keys are never logged.

## Requirements

Python 3.9+ (standard library only, no pip installs).

## Local run

PowerShell:

```powershell
$env:SUPABASE_URL = "https://ulxreyrjtavflppahqlp.supabase.co"
$env:SUPABASE_ANON_KEY = "<publishable/anon key>"
python tools/generate_articles.py --output-dir dist --force
Remove-Item Env:\SUPABASE_URL, Env:\SUPABASE_ANON_KEY
```

Offline render test (no network, no Supabase credentials). Use any JSON file containing an
array of article rows (or `{"articles": [...]}`) with fields such as `title`, `description`,
`content`, `category`, `image_url`, `is_published`, `created_at`:

```powershell
python tools/generate_articles.py --input-json C:\path\to\rows.json --output-dir dist --force
```

Useful flags:

| Flag | Purpose |
|---|---|
| `--output-dir` | Output folder (default `./dist`). Never the repo root. |
| `--site-url` | Base URL used for canonical/OG/sitemap (default `https://tabfat00-gif.github.io/my-website`). |
| `--input-json` | Offline mode: read article rows from a local JSON file instead of Supabase. |
| `--limit N` | Render only the first N articles (local testing). |
| `--force` | Replace an existing output folder. Source files are still untouched. |
| `--skip-copy` | Do not copy the site; only write articles/sitemap into an existing output folder. |

## What it produces

```
dist/
├── articles/
│   ├── index.html          # archive of all published articles
│   ├── index.json          # manifest for listings/search (id, slug, url, title, ...)
│   └── <slug>/index.html   # one static page per published article
├── sitemap.xml             # static pages + /articles/ + every article URL
├── robots.txt              # references sitemap.xml
└── ...copy of the public site (supabase/, tools/, AGENTS.md, etc. excluded)
```

## Local preview

Generated pages use root-absolute paths (`/my-website/assets/...`) so they work on GitHub Pages
project hosting. To preview locally, generate into a folder named `my-website` and serve its
parent:

```powershell
python tools/generate_articles.py --output-dir temp-preview/my-website --force
python -m http.server 8000 --directory temp-preview
# open http://localhost:8000/my-website/articles/
```

## Before enabling this in production

1. Add a persistent `slug` column to `articles` (unique index + trigger) so URLs are stable.
   Until then the generator falls back to a title slug and de-duplicates per build.
2. Point `blog.html`, `index.html` and `search.html` at the manifest/clean URLs and turn
   `blog-details.html` into a noindex redirect shim.
3. Add a build workflow that runs the generator, validates `dist/`, and deploys the artifact.
4. Changing the GitHub Pages source to GitHub Actions is a production change and needs explicit
   approval.
