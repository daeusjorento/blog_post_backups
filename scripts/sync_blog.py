#!/usr/bin/env python3
"""Synchronize readable text backups with published posts on both blogs."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BLOGS = (
    (
        "daeus.blog",
        ROOT,
        {"my-favorite-memes-of-the-year-since-2020"},
        {"my-college-personal-essay-2008": "20080101_my_personal_essay_2008.txt"},
    ),
    ("midnightnoodle.blog", ROOT / "midnightnoodle.blog", set(), {}),
)
BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "div",
    "figcaption",
    "figure",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "main",
    "p",
    "pre",
    "section",
}


class VisibleTextRenderer(HTMLParser):
    """Render WordPress HTML into deterministic, readable plain text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.ignored_depth = 0
        self.list_stack: list[dict[str, int | str]] = []
        self.in_row = False
        self.row_cell_count = 0

    def boundary(self) -> None:
        self.parts.append("\n\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self.ignored_depth += 1
            return
        if self.ignored_depth:
            return
        if tag in BLOCK_TAGS:
            self.boundary()
        elif tag == "br":
            self.parts.append("\n")
        elif tag in {"ul", "ol"}:
            self.boundary()
            self.list_stack.append({"tag": tag, "index": 0})
        elif tag == "li":
            self.parts.append("\n")
            if self.list_stack and self.list_stack[-1]["tag"] == "ol":
                self.list_stack[-1]["index"] = int(self.list_stack[-1]["index"]) + 1
                self.parts.append(f"{self.list_stack[-1]['index']}. ")
            else:
                self.parts.append("- ")
        elif tag == "tr":
            self.boundary()
            self.in_row = True
            self.row_cell_count = 0
        elif tag in {"td", "th"}:
            if self.in_row and self.row_cell_count:
                self.parts.append("\t")
            self.row_cell_count += 1
        elif tag == "hr":
            self.boundary()
            self.parts.append("-" * 78)
            self.boundary()

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"}:
            if self.ignored_depth:
                self.ignored_depth -= 1
            return
        if self.ignored_depth:
            return
        if tag in BLOCK_TAGS or tag == "li":
            self.boundary()
        elif tag in {"ul", "ol"}:
            if self.list_stack:
                self.list_stack.pop()
            self.boundary()
        elif tag == "tr":
            self.in_row = False
            self.boundary()

    def handle_data(self, data: str) -> None:
        if not self.ignored_depth:
            self.parts.append(data)

    def text(self) -> str:
        raw = html.unescape("".join(self.parts)).replace("\u00a0", " ")
        lines = []
        for line in raw.splitlines():
            cells = [re.sub(r"[ \f\v]+", " ", cell).strip() for cell in line.split("\t")]
            lines.append("\t".join(cells).strip())

        output: list[str] = []
        previous_blank = True
        for line in lines:
            blank = not line
            if blank and previous_blank:
                continue
            output.append(line)
            previous_blank = blank
        while output and not output[-1]:
            output.pop()
        return "\n".join(output) + "\n"


def render_text(rendered_html: str) -> str:
    renderer = VisibleTextRenderer()
    renderer.feed(rendered_html)
    renderer.close()
    return renderer.text()


def fetch_posts(site: str) -> list[dict]:
    api_url = f"https://public-api.wordpress.com/wp/v2/sites/{site}/posts"
    fields = "id,date,modified,slug,link,title,content"
    posts: list[dict] = []
    page = 1
    while True:
        query = urllib.parse.urlencode({"per_page": 100, "page": page, "_fields": fields})
        request = urllib.request.Request(
            f"{api_url}?{query}",
            headers={"User-Agent": "daeus-blog-backup/1.0"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            batch = json.load(response)
            total_pages = response.headers.get("X-WP-TotalPages")
        posts.extend(batch)
        if len(batch) < 100 or (total_pages is not None and page >= int(total_pages)):
            return posts
        page += 1


def words(value: str) -> set[str]:
    ignored = {"a", "an", "and", "at", "for", "in", "into", "my", "of", "on", "the", "to", "with"}
    return {word for word in re.findall(r"[a-z0-9]+", value.lower()) if word not in ignored}


def canonical_filename(post: dict) -> str:
    date = post["date"][:10].replace("-", "")
    slug = re.sub(r"[^a-z0-9]+", "_", post["slug"].lower()).strip("_")
    return f"{date}_{slug}.txt"


def choose_existing_filename(
    post: dict, manifest: dict, available: set[Path], directory: Path,
    special_filenames: dict[str, str],
) -> str:
    previous = manifest.get("posts", {}).get(post["slug"], {}).get("file")
    if previous:
        available.discard(directory / previous)
        return previous

    special = special_filenames.get(post["slug"])
    if special and directory / special in available:
        available.discard(directory / special)
        return special

    canonical = canonical_filename(post)
    if directory / canonical in available:
        available.discard(directory / canonical)
        return canonical

    prefix = post["date"][:10].replace("-", "") + "_"
    candidates = [path for path in available if path.name.startswith(prefix)]
    if candidates:
        post_words = words(post["slug"] + " " + post["title"]["rendered"])
        selected = max(candidates, key=lambda path: (len(post_words & words(path.stem)), path.name))
        if post_words & words(selected.stem):
            available.discard(selected)
            return selected.name
    return canonical


def load_manifest(manifest_path: Path, site: str, excluded_slugs: set[str]) -> dict:
    if not manifest_path.exists():
        return {"site": f"https://{site}/", "excluded_slugs": sorted(excluded_slugs), "posts": {}}
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def synchronize(
    check: bool, site: str, directory: Path, excluded_slugs: set[str],
    special_filenames: dict[str, str],
) -> int:
    print(f"Synchronizing {site}")
    posts = [post for post in fetch_posts(site) if post["slug"] not in excluded_slugs]
    manifest_path = directory / ".blog-backup-manifest.json"
    old_manifest = load_manifest(manifest_path, site, excluded_slugs)
    # Reserve existing mappings so a new post cannot steal another post's file.
    reserved = {directory / entry["file"] for entry in old_manifest.get("posts", {}).values()}
    available = set(directory.glob("*.txt")) - reserved
    changes: list[tuple[str, Path, str]] = []
    manifest_posts: dict[str, dict] = {}
    claimed: set[Path] = set()

    for post in sorted(posts, key=lambda item: (item["date"], item["slug"])):
        filename = choose_existing_filename(post, old_manifest, available, directory, special_filenames)
        path = directory / filename
        previous = old_manifest.get("posts", {}).get(post["slug"], {}).get("file")
        if path in claimed or (path in reserved and filename != previous):
            raise RuntimeError(f"Backup filename collision for {site}: {filename}")
        claimed.add(path)
        content = render_text(post["content"]["rendered"])
        existing = path.read_text(encoding="utf-8") if path.exists() else None
        if existing != content:
            changes.append(("UPDATED" if path.exists() else "CREATED", path, content))
        manifest_posts[post["slug"]] = {
            "file": filename,
            "modified": post["modified"],
            "plain_text_sha256": sha256(content),
            "source": post["link"],
            "title": html.unescape(post["title"]["rendered"]).replace("\u00a0", " "),
        }

    new_manifest = {
        "site": f"https://{site}/",
        "excluded_slugs": sorted(excluded_slugs),
        "posts": manifest_posts,
    }
    manifest_content = json.dumps(new_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    old_manifest_content = manifest_path.read_text(encoding="utf-8") if manifest_path.exists() else None
    if old_manifest_content != manifest_content:
        changes.append(("UPDATED" if manifest_path.exists() else "CREATED", manifest_path, manifest_content))

    for action, path, content in changes:
        print(f"{action}: {path.relative_to(ROOT)}")
        if not check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    if check and changes:
        print(f"{len(changes)} file(s) are out of date.", file=sys.stderr)
        return 1

    if not check:
        for post in posts:
            entry = new_manifest["posts"][post["slug"]]
            actual = (directory / entry["file"]).read_text(encoding="utf-8")
            if sha256(actual) != entry["plain_text_sha256"]:
                raise RuntimeError(f"Verification failed for {entry['file']}")
    print(f"Verified {len(posts)} posts on {site}; excluded {len(excluded_slugs)} post(s).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Report drift without changing files")
    args = parser.parse_args()
    # Check both blogs even if the first has drift.
    return max(synchronize(args.check, *blog) for blog in BLOGS)


if __name__ == "__main__":
    raise SystemExit(main())
