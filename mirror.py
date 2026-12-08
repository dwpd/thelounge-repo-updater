#!/usr/bin/env python3
"""Mirror The Lounge .deb releases into one flat apt site.

The Lounge publishes stable, pre-release and release-candidate builds from the
same GitHub release feed. This tool splits them into two directories:

    stable/    newest stable release that ships a .deb
    testing/   newest pre/rc release that ships a .deb

and builds a flat deployment tree:

    index.html
    _redirects
    wrangler.jsonc
    .assetsignore
    stable/{Packages,Packages.gz,Release,SHA256SUMS,index.html,...}
    testing/{...}

Everything is committed to the current branch (normally `main`) and pushed.
The .deb archives are not committed; `_redirects` points each package path at
the original GitHub release asset, so Cloudflare redirects the download.

Requires Python 3.8+, git and dpkg-deb.
"""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

API_URL = "https://api.github.com/repos/thelounge/thelounge/releases"
USER_AGENT = "thelounge-deb-mirror/2.0 (+https://github.com/thelounge/thelounge)"
DEFAULT_DEST = "~/domains/thelounge-repo"
DEFAULT_REMOTE = "https://github.com/dwpd/thelounge-repo.git"
DEFAULT_BASE_URL = "https://thelounge-repo.peterborough.dev/"
DEFAULT_WORKER_NAME = "thelounge-repo"
WORKER_COMPAT_DATE = "2026-12-08"
CHANNELS = ("stable", "testing")

# thelounge_4.5.2_all.deb, thelounge_4.5.2.rc.1_all.deb
DEB_RE = re.compile(
    r"^thelounge_(?P<version>[0-9][A-Za-z0-9.+~:-]*)_"
    r"(?P<arch>all|amd64|arm64|armhf|i386)\.deb$"
)
# v4.5.2, v4.5.2-rc.1, v4.6.0-pre.2 (tolerates a leading space)
TAG_RE = re.compile(
    r"^\s*v?(?P<version>\d+\.\d+\.\d+)"
    r"(?:-(?P<kind>pre|rc|beta|alpha)\.(?P<num>\d+))?\s*$"
)


def log(message: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def die(message: str) -> None:
    log(f"error: {message}")
    raise SystemExit(1)


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{num} B"
        value /= 1024
    return f"{num} B"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def normalize_url(url: str) -> str:
    return url if url.endswith("/") else f"{url}/"


def url_path_prefix(url: str) -> str:
    path = urllib.parse.urlsplit(url).path or "/"
    path = path.rstrip("/")
    return "" if path in ("", "/") else path


def acquire_lock(cache: Path):
    handle = open(cache / ".lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        die(f"another mirror run is already active ({cache})")
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def fetch_releases(token: str | None) -> list[dict]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{API_URL}?per_page=100", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = json.load(response)
    except urllib.error.HTTPError as error:
        remaining = error.headers.get("x-ratelimit-remaining", "?")
        detail = f"HTTP {error.code} (rate limit remaining: {remaining})"
        if error.code == 403 and remaining == "0":
            detail += "; set GITHUB_TOKEN to raise the limit"
        die(f"GitHub API request failed: {detail}")
    except urllib.error.URLError as error:
        die(f"cannot reach GitHub API: {error.reason}")
    if not isinstance(data, list):
        die("unexpected response from GitHub API")
    return data


def classify_release(release: dict) -> str | None:
    tag = (release.get("tag_name") or "").strip()
    match = TAG_RE.match(tag)
    if not match:
        return None
    if match.group("kind") or release.get("prerelease"):
        return "testing"
    return "stable"


def deb_assets(release: dict) -> list[dict]:
    return [
        asset
        for asset in release.get("assets", [])
        if asset.get("state", "uploaded") == "uploaded"
        and DEB_RE.match(asset.get("name", ""))
    ]


def select_channels(
    releases: list[dict], keep: int
) -> tuple[dict[str, list[tuple[dict, dict]]], dict[str, list[str]]]:
    ordered = sorted(
        (r for r in releases if not r.get("draft")),
        key=lambda r: r.get("published_at") or "",
        reverse=True,
    )
    selected: dict[str, list[tuple[dict, dict]]] = {channel: [] for channel in CHANNELS}
    skipped: dict[str, list[str]] = {channel: [] for channel in CHANNELS}

    for channel in CHANNELS:
        releases_with_debs = 0
        for release in ordered:
            if classify_release(release) != channel:
                continue
            assets = deb_assets(release)
            if not assets:
                if releases_with_debs == 0:
                    skipped[channel].append(release.get("tag_name", "?"))
                continue
            for asset in assets:
                selected[channel].append((release, asset))
            releases_with_debs += 1
            if releases_with_debs >= keep:
                break

    return selected, skipped


def ensure_asset(asset: dict, cache: Path) -> Path:
    path = cache / asset["name"]
    wanted_size = int(asset["size"])
    digest = (asset.get("digest") or "").lower()
    expected = digest.split(":", 1)[1] if digest.startswith("sha256:") else None

    if path.is_file():
        if path.stat().st_size == wanted_size:
            if expected is None or sha256_file(path) == expected:
                log(f"{asset['name']}: already cached")
                return path
            log(f"{asset['name']}: checksum mismatch in cache, downloading again")
        else:
            log(f"{asset['name']}: size mismatch in cache, downloading again")

    free = shutil.disk_usage(cache).free
    if free < wanted_size + (64 << 20):
        raise RuntimeError(
            f"not enough disk space for {asset['name']}: "
            f"{human_size(free)} free, need {human_size(wanted_size + (64 << 20))}"
        )

    temp = cache / f".{asset['name']}.part-{os.getpid()}"
    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            log(f"{asset['name']}: downloading {human_size(wanted_size)} (attempt {attempt}/3)")
            request = urllib.request.Request(
                asset["browser_download_url"],
                headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"},
            )
            digest_handle = hashlib.sha256()
            total = 0
            with urllib.request.urlopen(request, timeout=120) as response, open(temp, "wb") as out:
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest_handle.update(chunk)
                    total += len(chunk)
            if total != wanted_size:
                raise RuntimeError(f"expected {wanted_size} bytes, received {total}")
            if expected is not None and digest_handle.hexdigest() != expected:
                raise RuntimeError("SHA-256 verification failed")
            os.replace(temp, path)
            log(f"{asset['name']}: saved, verified")
            return path
        except Exception as error:  # noqa: BLE001 - retry any download failure
            last_error = error
            log(f"{asset['name']}: attempt {attempt} failed: {error}")
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            if attempt < 3:
                time.sleep(2 * attempt)
    raise RuntimeError(f"could not download {asset['name']}: {last_error}")


def prune_cache(cache: Path, keep_names: set[str]) -> None:
    for path in cache.glob("thelounge_*.deb"):
        if path.name not in keep_names:
            path.unlink()
            log(f"cache: removed {path.name}")
    for path in cache.glob(".thelounge_*.deb.part-*"):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def control_fields(path: Path) -> str:
    if shutil.which("dpkg-deb") is None:
        raise RuntimeError("dpkg-deb not found; install dpkg")
    result = subprocess.run(
        ["dpkg-deb", "--field", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"dpkg-deb could not read {path.name}: {result.stderr.strip()}")
    lines = [
        line
        for line in result.stdout.replace("\r\n", "\n").splitlines()
        if not re.match(r"^(Filename|Size|SHA256|MD5sum|SHA1|SHA512):", line, re.I)
    ]
    text = "\n".join(lines).strip()
    if not text.startswith("Package:"):
        raise RuntimeError(f"unexpected control data in {path.name}")
    return text


def control_field(text: str, field: str) -> str:
    match = re.search(rf"^{re.escape(field)}:\s*(.*)$", text, re.M)
    return match.group(1).strip() if match else ""


def debian_gt(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if shutil.which("dpkg") is None:
        return left > right
    result = subprocess.run(
        ["dpkg", "--compare-versions", left, "gt", right],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def place_deb(channel_dir: Path, name: str, source: Path) -> None:
    target = channel_dir / name
    if target.exists():
        try:
            if os.path.samefile(target, source):
                return
        except OSError:
            pass
        target.unlink()
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def prune_local_debs(channel_dir: Path, keep_names: set[str]) -> None:
    for path in channel_dir.glob("thelounge_*.deb"):
        if path.name not in keep_names:
            path.unlink()
            log(f"{channel_dir.name}: removed old {path.name}")


def build_channel(
    channel_dir: Path,
    channel: str,
    items: list[tuple[dict, dict]],
    asset_info: dict[str, dict],
    public_url: str,
    other_url: str | None,
) -> dict:
    channel_dir.mkdir(parents=True, exist_ok=True)
    prefix = url_path_prefix(public_url)
    entries: list[str] = []
    rows: list[str] = []
    redirects: list[str] = []
    selected_names: set[str] = set()
    published_dates: list[str] = []
    architectures_seen: set[str] = set()
    first_version = ""
    first_tag = ""

    for release, asset in items:
        name = asset["name"]
        info = asset_info[name]
        fields = control_fields(info["path"])
        version = control_field(fields, "Version")
        arch = control_field(fields, "Architecture") or "all"
        published = release.get("published_at") or ""
        tag = release.get("tag_name", "").strip()

        place_deb(channel_dir, name, info["path"])
        selected_names.add(name)
        architectures_seen.add(arch)
        if not first_version:
            first_version = version
            first_tag = tag
        if published:
            published_dates.append(published)

        entries.append(
            f"{fields}\n"
            f"Filename: {name}\n"
            f"Size: {info['size']}\n"
            f"SHA256: {info['sha256']}\n"
        )
        rows.append(
            "<tr>"
            f'<td><a href="{urllib.parse.quote(name)}">{html.escape(name)}</a></td>'
            f"<td>{html.escape(version)}</td>"
            f"<td>{html.escape(arch)}</td>"
            f"<td>{human_size(info['size'])}</td>"
            f"<td>{html.escape(published[:10])}</td>"
            f"<td><code>{info['sha256']}</code></td>"
            "</tr>"
        )
        redirect_path = f"{prefix}/{name}" if prefix else f"/{name}"
        redirects.append(f"{redirect_path} {asset['browser_download_url']} 302")

    prune_local_debs(channel_dir, selected_names)

    packages_bytes = (
        "\n\n".join(entry.rstrip("\n") for entry in entries) + "\n"
    ).encode("utf-8")
    packages_gz = gzip.compress(packages_bytes, compresslevel=9, mtime=0)

    architectures = sorted(architectures_seen)
    newest_published = max(published_dates) if published_dates else ""
    try:
        release_dt = datetime.fromisoformat(newest_published.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        release_dt = datetime.now(timezone.utc)
    if release_dt.tzinfo is None:
        release_dt = release_dt.replace(tzinfo=timezone.utc)

    release_text = (
        "Origin: thelounge-deb-mirror\n"
        f"Label: The Lounge (unofficial {channel} mirror)\n"
        f"Suite: {channel}\n"
        "Codename: thelounge\n"
        f"Architectures: {' '.join(architectures)}\n"
        "Components: main\n"
        f"Description: Unofficial {channel} apt repository for The Lounge\n"
        f"Date: {format_datetime(release_dt, usegmt=True)}\n"
        "SHA256:\n"
        f" {hashlib.sha256(packages_bytes).hexdigest()} {len(packages_bytes)} Packages\n"
        f" {hashlib.sha256(packages_gz).hexdigest()} {len(packages_gz)} Packages.gz\n"
    )

    sums = "".join(
        f"{asset_info[name]['sha256']}  {name}\n" for name in sorted(selected_names)
    )

    source_list = (
        "# The Lounge apt repository (one-line format; keep the .list extension)\n"
        f"deb [trusted=yes] {public_url} ./\n"
    )
    source_deb822 = (
        "# The Lounge apt repository (deb822 format; keep the .sources extension)\n"
        "Types: deb\n"
        f"URIs: {public_url}\n"
        "Suites: ./\n"
        "Components:\n"
        "Trusted: yes\n"
    )

    write_atomic(channel_dir / "Packages", packages_bytes)
    write_atomic(channel_dir / "Packages.gz", packages_gz)
    write_atomic(channel_dir / "Release", release_text.encode("utf-8"))
    write_atomic(channel_dir / "SHA256SUMS", sums.encode("utf-8"))
    write_atomic(channel_dir / "latest.txt", f"{first_version}\n".encode("utf-8"))
    write_atomic(channel_dir / "thelounge.list", source_list.encode("utf-8"))
    write_atomic(channel_dir / "thelounge.sources", source_deb822.encode("utf-8"))

    channel_note = (
        "This channel carries pre-release and release-candidate builds. Upstream "
        "pre-releases without a .deb asset are skipped."
        if channel == "testing"
        else "This channel carries stable releases only."
    )
    other_link = (
        f'&middot; <a href="{html.escape(other_url)}">other channel</a>'
        if other_url
        else ""
    )
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Lounge .deb mirror &mdash; {channel}</title>
<style>
:root {{ color-scheme: light dark; --fg:#1b1b1b; --muted:#5c5c5c; --bg:#fafafa; --card:#fff; --line:#e0e0e0; --accent:#5a4fcf; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg:#e9e9e9; --muted:#9a9a9a; --bg:#161616; --card:#1e1e1e; --line:#333; --accent:#b7aaff; }} }}
* {{ box-sizing: border-box; }}
body {{ font: 16px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; max-width: 64rem; margin: 2rem auto; padding: 0 1.25rem; color: var(--fg); background: var(--bg); }}
h1 {{ margin-bottom: .25rem; }}
a {{ color: var(--accent); }}
.muted {{ color: var(--muted); }}
.badge {{ display:inline-block; padding:.15rem .55rem; border-radius:1rem; background:var(--accent); color:#fff; font-size:.75rem; text-transform:uppercase; letter-spacing:.05em; }}
table {{ width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--line); border-radius: .5rem; overflow: hidden; }}
th, td {{ text-align: left; padding: .6rem .75rem; border-bottom: 1px solid var(--line); vertical-align: top; }}
th {{ font-size: .8rem; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }}
tr:last-child td {{ border-bottom: 0; }}
code {{ font-size: .8em; word-break: break-all; }}
pre {{ background: var(--card); border: 1px solid var(--line); border-radius: .5rem; padding: 1rem; overflow-x: auto; }}
.note {{ border-left: 3px solid var(--accent); padding-left: .75rem; color: var(--muted); }}
</style>
</head>
<body>
<p><a href="../">&larr; all channels</a></p>
<h1>The Lounge .deb mirror <span class="badge">{channel}</span></h1>
<p class="muted">Latest version: <strong>{html.escape(first_version)}</strong>
&middot; upstream {html.escape(first_tag)} &middot; {release_dt:%Y-%m-%d}
&middot; <a href="https://github.com/thelounge/thelounge/releases">upstream releases</a>
{other_link}</p>
<p class="note">Unofficial mirror of The Lounge Linux packages. Not affiliated with The Lounge.
{channel_note} Package downloads are redirected to the original GitHub release assets.</p>

<h2>Installing with apt</h2>
<pre>echo "deb [trusted=yes] {html.escape(public_url)} ./" | sudo tee /etc/apt/sources.list.d/thelounge-{channel}.list
sudo apt update
sudo apt install thelounge</pre>
<p class="muted">Enable only one channel at a time, or pin the version: pre-release
packages use Debian <code>~</code> ordering and are older than the matching stable release.</p>

<h2>Ready-made source files</h2>
<p>Download <a href="thelounge.sources">thelounge.sources</a> (deb822 format) or
<a href="thelounge.list">thelounge.list</a> (one-line format), then copy <strong>one</strong>
into <code>/etc/apt/sources.list.d/</code>. The extension must match the format.</p>

<h2>Packages</h2>
<table>
<thead><tr><th>File</th><th>Version</th><th>Arch</th><th>Size</th><th>Published</th><th>SHA-256</th></tr></thead>
<tbody>
{chr(10).join(rows)}
</tbody>
</table>

<h2>Repository metadata</h2>
<p><a href="Packages">Packages</a> <a href="Packages.gz">Packages.gz</a>
<a href="Release">Release</a> <a href="SHA256SUMS">SHA256SUMS</a>
<a href="latest.txt">latest.txt</a></p>
</body>
</html>
"""
    write_atomic(channel_dir / "index.html", page.encode("utf-8"))
    return {
        "version": first_version,
        "tag": first_tag,
        "redirects": redirects,
        "published": newest_published,
    }


def build_site(
    dest: Path,
    results: dict[str, dict | None],
    public_urls: dict[str, str],
    worker_name: str,
) -> None:
    for channel in CHANNELS:
        if results.get(channel) is None:
            channel_dir = dest / channel
            if channel_dir.exists():
                shutil.rmtree(channel_dir)
                log(f"removed empty channel directory {channel}/")

    lines: list[str] = []
    seen: set[str] = set()
    for channel in CHANNELS:
        result = results.get(channel)
        if not result:
            continue
        for line in result["redirects"]:
            if line not in seen:
                seen.add(line)
                lines.append(line)

    write_atomic(dest / "_redirects", ("\n".join(lines) + "\n").encode("utf-8"))
    write_atomic(
        dest / ".gitignore",
        b"# Local .deb cache; uploads are redirected upstream.\n"
        b"*.deb\n*.part-*\n.wrangler/\nnode_modules/\n",
    )
    write_atomic(
        dest / ".assetsignore",
        (
            ".git\n"
            ".gitignore\n"
            "README.md\n"
            "wrangler.jsonc\n"
            "*.deb\n"
            "*.part-*\n"
            ".wrangler\n"
            "node_modules\n"
        ).encode("utf-8"),
    )
    wrangler_config = {
        "$schema": "node_modules/wrangler/config-schema.json",
        "name": worker_name,
        "compatibility_date": WORKER_COMPAT_DATE,
        "assets": {"directory": "."},
    }
    write_atomic(
        dest / "wrangler.jsonc",
        (json.dumps(wrangler_config, indent=2) + "\n").encode("utf-8"),
    )

    cards = []
    for channel in CHANNELS:
        result = results.get(channel)
        if not result:
            continue
        description = (
            "Stable releases" if channel == "stable" else "Pre-release / RC builds"
        )
        cards.append(
            f'<li><a href="{channel}/"><strong>{channel}</strong></a> '
            f"&mdash; {description}<br>"
            f'<span class="muted">version {html.escape(result["version"])}</span></li>'
        )

    landing = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Lounge .deb mirror</title>
<style>
:root {{ color-scheme: light dark; --fg:#1b1b1b; --muted:#5c5c5c; --bg:#fafafa; --card:#fff; --line:#e0e0e0; --accent:#5a4fcf; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg:#e9e9e9; --muted:#9a9a9a; --bg:#161616; --card:#1e1e1e; --line:#333; --accent:#b7aaff; }} }}
body {{ font: 16px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; max-width: 42rem; margin: 3rem auto; padding: 0 1.25rem; color: var(--fg); background: var(--bg); }}
a {{ color: var(--accent); }} .muted {{ color: var(--muted); }}
ul {{ line-height: 1.8; padding-left: 1.2rem; }}
li {{ margin-bottom: 1rem; }}
</style>
</head>
<body>
<h1>The Lounge .deb mirror</h1>
<p class="muted">Unofficial apt repository for The Lounge. Not affiliated with The Lounge.</p>
<ul>
{chr(10).join(cards)}
</ul>
<p class="muted">Package downloads redirect to the original GitHub release assets.</p>
</body>
</html>
"""
    write_atomic(dest / "index.html", landing.encode("utf-8"))

    write_atomic(
        dest / "README.md",
        (
            "# The Lounge apt mirror\n\n"
            "Generated by thelounge-deb-mirror. Do not edit by hand.\n\n"
            "## Layout\n\n"
            "- `stable/` - stable packages\n"
            "- `testing/` - pre-release and RC packages\n\n"
            "`wrangler.jsonc` deploys this directory as Cloudflare Workers static assets.\n"
            "The root `_redirects` maps package paths to the original GitHub release\n"
            "assets, so no `.deb` archives are stored in Git.\n\n"
            "## Installing\n\n"
            "```bash\n"
            f'echo "deb [trusted=yes] {public_urls["stable"]} ./" | sudo tee /etc/apt/sources.list.d/thelounge-stable.list\n'
            "sudo apt update && sudo apt install thelounge\n"
            "```\n\n"
            "Use `testing/` instead of `stable/` for pre-release/RC packages, and enable\n"
            "only one channel at a time (pre-releases use Debian `~` ordering).\n"
        ).encode("utf-8"),
    )


def git_run(
    repo: Path,
    args: list[str],
    check: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess:
    log("git: " + " ".join(args))
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=300,
            env=environment,
        )
    except FileNotFoundError:
        raise RuntimeError("git not found")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {' '.join(args)} timed out")

    for stream in (result.stdout, result.stderr):
        for line in stream.splitlines():
            if line.strip():
                log(f"  {line}")

    if check and result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed with exit code {result.returncode}")
    return result


def git_has_ref(repo: Path, ref: str) -> bool:
    return git_run(repo, ["show-ref", "--verify", "--quiet", ref], check=False).returncode == 0


def ensure_identity(repo: Path) -> None:
    name = git_run(repo, ["config", "user.name"], check=False).stdout.strip()
    email = git_run(repo, ["config", "user.email"], check=False).stdout.strip()
    if not name or not email:
        die("git user.name/user.email are not configured; set them before running")


def ensure_repo(dest: Path, remote: str, credential_file: str | None) -> None:
    if not (dest / ".git").exists():
        dest.mkdir(parents=True, exist_ok=True)
        git_run(dest, ["init", "-b", "main"])

    current = git_run(dest, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
    if current.returncode == 0 and current.stdout.strip() not in ("main", "HEAD"):
        die(f"DEST is on branch {current.stdout.strip()}, expected main")

    origin = git_run(dest, ["remote", "get-url", "origin"], check=False)
    if origin.returncode != 0:
        if not remote:
            die("DEST is not a git repository and no --remote was given")
        git_run(dest, ["remote", "add", "origin", remote])
    elif remote and origin.stdout.strip() != remote:
        log(f"git: using existing origin {origin.stdout.strip()}")

    if credential_file:
        credential_path = Path(credential_file).expanduser().resolve()
        if not credential_path.is_file():
            die(f"credential file not found: {credential_path}")
        git_run(
            dest,
            [
                "config",
                "--local",
                "credential.helper",
                f'store --file "{credential_path}"',
            ],
        )

    heads = git_run(dest, ["ls-remote", "--heads", "origin"], check=False)
    if heads.returncode != 0:
        die("cannot reach the git origin; check the URL and credentials")
    if heads.stdout.strip():
        git_run(dest, ["fetch", "origin", "--prune"])
    else:
        log("git: origin has no branches yet")

    if git_has_ref(dest, "refs/remotes/origin/main"):
        git_run(dest, ["reset", "--hard", "origin/main"])
        git_run(dest, ["clean", "-fd"])
    else:
        log("git: origin/main does not exist yet")


def publish_main(dest: Path) -> None:
    tracked_debs = git_run(dest, ["ls-files", "--", "*.deb"], check=False).stdout.split()
    if tracked_debs:
        log(f"git: untracking {len(tracked_debs)} .deb file(s)")
        git_run(dest, ["rm", "--cached", "--", *tracked_debs])

    git_run(dest, ["add", "-A"])
    staged = git_run(dest, ["diff", "--cached", "--name-only"], check=False).stdout.strip()
    if staged:
        git_run(dest, ["commit", "-m", "updated to latest release"])
    else:
        log("git: no file changes")

    if git_has_ref(dest, "refs/remotes/origin/main"):
        count = git_run(dest, ["rev-list", "--count", "origin/main..HEAD"], check=False)
        ahead = int(count.stdout.strip() or 0) if count.returncode == 0 else 0
        if ahead == 0:
            log("git: main is up to date")
            return
        git_run(dest, ["push", "origin", "main"])
    else:
        git_run(dest, ["push", "-u", "origin", "main"])


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Mirror The Lounge .deb releases into one flat apt site.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--dest", default=os.environ.get("THELOUNGE_REPO_DIR", DEFAULT_DEST))
    parser.add_argument("--remote", default=os.environ.get("THELOUNGE_REPO_REMOTE", DEFAULT_REMOTE))
    parser.add_argument("--base-url", default=os.environ.get("THELOUNGE_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--stable-url", default=None)
    parser.add_argument("--testing-url", default=None)
    parser.add_argument("--keep", type=int, default=1, metavar="N")
    parser.add_argument("--worker-name", default=DEFAULT_WORKER_NAME)
    parser.add_argument("--credential-file", default=None)
    parser.add_argument("--no-git", action="store_true")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    dest = Path(args.dest).expanduser().resolve()
    cache_base = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser()
    cache = cache_base / "thelounge-deb-mirror"
    cache.mkdir(parents=True, exist_ok=True)

    base = normalize_url(args.base_url)
    public_urls = {
        "stable": normalize_url(args.stable_url or f"{base}stable/"),
        "testing": normalize_url(args.testing_url or f"{base}testing/"),
    }

    lock_handle = acquire_lock(cache)
    try:
        if args.no_git:
            dest.mkdir(parents=True, exist_ok=True)
        else:
            ensure_repo(dest, args.remote, args.credential_file)
            ensure_identity(dest)

        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        releases = fetch_releases(token)
        selected, skipped = select_channels(releases, args.keep)

        for channel in CHANNELS:
            for tag in skipped[channel]:
                log(f"{channel}: skipped {tag} (no .deb asset)")
            if not selected[channel]:
                log(f"warning: {channel}: no releases with a .deb asset")
                continue
            names = ", ".join(asset["name"] for _, asset in selected[channel])
            log(f"{channel}: selected {names}")

        all_assets: dict[str, dict] = {}
        for channel in CHANNELS:
            for _, asset in selected[channel]:
                all_assets[asset["name"]] = asset

        asset_info: dict[str, dict] = {}
        for name in sorted(all_assets):
            path = ensure_asset(all_assets[name], cache)
            asset_info[name] = {
                "path": path,
                "size": path.stat().st_size,
                "sha256": sha256_file(path),
            }
        prune_cache(cache, set(all_assets))

        results: dict[str, dict | None] = {}
        for channel in CHANNELS:
            if not selected[channel]:
                results[channel] = None
                continue
            other = "testing" if channel == "stable" else "stable"
            other_url = public_urls[other] if selected[other] else None
            results[channel] = build_channel(
                dest / channel,
                channel,
                selected[channel],
                asset_info,
                public_urls[channel],
                other_url,
            )

        build_site(dest, results, public_urls, args.worker_name)

        if not args.no_git:
            publish_main(dest)

        stable_version = (results.get("stable") or {}).get("version", "")
        testing_version = (results.get("testing") or {}).get("version", "")
        if stable_version and testing_version and not debian_gt(testing_version, stable_version):
            log(
                f"warning: testing ({testing_version}) is not newer than stable "
                f"({stable_version}); newer pre-releases have no .deb assets"
            )

        for channel in CHANNELS:
            result = results.get(channel)
            if result:
                log(
                    f"done: {channel} {result['version']} "
                    f"(upstream {result['tag']}, {public_urls[channel]})"
                )
        log(f"flat site: {dest}/index.html")
        return 0
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    except Exception as error:  # noqa: BLE001 - top-level reporting
        log(f"error: {error}")
        return 1
    finally:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)
            lock_handle.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
