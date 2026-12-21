#!/usr/bin/env python3
"""
Thorium Browser automated updater.
Polls GitHub releases for gz83/thorium, downloads/streams AppImage assets,
computes sha256 SRI hashes, and updates hashes.json.
Modeled after numtide/llm-agents.nix updater pattern.
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

REPO = "gz83/thorium"
GITHUB_API = f"https://api.github.com/repos/{REPO}/releases"
HASHES_PATH = Path(__file__).parent / "hashes.json"
API_TIMEOUT = 60
DOWNLOAD_TIMEOUT = 120

VARIANT_MAP = {
    "AVX512": ("x86_64-linux", "avx512"),
    "AVX2": ("x86_64-linux", "avx2"),
    "AVX": ("x86_64-linux", "avx"),
    "SSE4": ("x86_64-linux", "sse4"),
    "SSE3": ("x86_64-linux", "sse3"),
    "arm64": ("aarch64-linux", "arm64"),
}
EXPECTED_VARIANTS = set(VARIANT_MAP.values())


def log(level, message):
    stream = sys.stderr if level in ("WARN", "ERROR") else sys.stdout
    print(f"[{level}] {message}", file=stream, flush=True)


def gha_annotate(level, title, message):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        safe_msg = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{level} title={title}::{safe_msg}", flush=True)


def write_summary(markdown):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(markdown + "\n")


def get_headers():
    headers = {
        "User-Agent": "Thorium-Nix-Updater",
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def format_http_error(err):
    parts = [f"HTTP {err.code} {err.reason} for {err.url}"]
    rl_rem = err.headers.get("X-RateLimit-Remaining")
    rl_reset = err.headers.get("X-RateLimit-Reset")
    if rl_rem is not None:
        parts.append(f"rate_limit_remaining={rl_rem}")
    if rl_reset is not None:
        parts.append(f"rate_limit_reset={rl_reset}")
    try:
        body = err.read().decode("utf-8", errors="replace").strip()
        if body:
            parts.append(f"body={body[:500]}")
    except Exception:
        pass
    return " | ".join(parts)


def fetch_releases():
    log("INFO", f"Fetching releases from {GITHUB_API} (GITHUB_TOKEN={'set' if os.environ.get('GITHUB_TOKEN') else 'unset'})")
    req = urllib.request.Request(GITHUB_API, headers=get_headers())
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
            rl_rem = resp.headers.get("X-RateLimit-Remaining")
            if rl_rem is not None:
                log("INFO", f"GitHub API rate limit remaining: {rl_rem}")
            data = json.loads(resp.read().decode("utf-8"))
            log("INFO", f"Fetched {len(data)} release(s) from {REPO}")
            return data
    except urllib.error.HTTPError as err:
        detail = format_http_error(err)
        log("ERROR", f"Failed to fetch releases: {detail}")
        gha_annotate("error", "Thorium release API error", detail)
        raise SystemExit(1)
    except urllib.error.URLError as err:
        detail = f"Network error fetching {GITHUB_API}: {err.reason}"
        log("ERROR", detail)
        gha_annotate("error", "Thorium release network error", detail)
        raise SystemExit(1)


def match_appimage_assets(release):
    matched = {}
    all_assets = release.get("assets", [])
    for asset in all_assets:
        name = asset["name"]
        dl_url = asset["browser_download_url"]
        size = asset.get("size", 0)
        for key, (sys_name, var_name) in VARIANT_MAP.items():
            if f"_{key}.AppImage" in name or name.endswith(f"_{key}.AppImage"):
                matched[name] = (sys_name, var_name, dl_url, size)
                break
    return matched, all_assets


def hash_asset(asset_name, download_url, expected_size):
    start = time.monotonic()
    size_mb = expected_size / (1024 * 1024) if expected_size else 0
    log("INFO", f"Hashing {asset_name} ({size_mb:.1f} MiB)...")
    req = urllib.request.Request(download_url, headers=get_headers())
    hasher = hashlib.sha256()
    bytes_read = 0
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:
            while chunk := resp.read(1024 * 1024):
                hasher.update(chunk)
                bytes_read += len(chunk)
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"{asset_name}: {format_http_error(err)}") from err
    except urllib.error.URLError as err:
        raise RuntimeError(f"{asset_name}: Network error: {err.reason}") from err

    elapsed = time.monotonic() - start
    sri = f"sha256-{base64.b64encode(hasher.digest()).decode()}"
    log("INFO", f"Hashed {asset_name}: {bytes_read / (1024 * 1024):.1f} MiB in {elapsed:.1f}s -> {sri}")
    return asset_name, sri


def main():
    parser = argparse.ArgumentParser(description="Update Thorium browser hashes")
    parser.add_argument("--force", action="store_true", help="Force update even if version matches")
    parser.add_argument("--tag", type=str, help="Specific release tag to target")
    parser.add_argument("--allow-partial", action="store_true", help="Allow updating even if some expected variants are missing")
    args = parser.parse_args()

    current_data = {}
    if HASHES_PATH.exists():
        with open(HASHES_PATH, "r", encoding="utf-8") as f:
            current_data = json.load(f)
    current_tag = current_data.get("tag", "<none>")
    current_version = current_data.get("version", "<none>")
    log("INFO", f"Current hashes.json: tag={current_tag}, version={current_version}")

    releases = fetch_releases()
    target_release = None
    skipped_incomplete = []

    if args.tag:
        for r in releases:
            if r.get("tag_name") == args.tag:
                target_release = r
                break
        if not target_release:
            available = ", ".join(r.get("tag_name", "?") for r in releases[:10])
            msg = f"Target release tag '{args.tag}' not found. Recent tags: {available}"
            log("ERROR", msg)
            gha_annotate("error", "Thorium target tag not found", msg)
            return 1
    else:
        for r in releases:
            tag = r.get("tag_name", "<unknown>")
            if r.get("draft"):
                log("INFO", f"Skipping {tag}: draft release")
                continue
            if r.get("prerelease", False):
                log("INFO", f"Skipping {tag}: prerelease")
                continue

            matched, all_assets = match_appimage_assets(r)
            if not matched:
                asset_names = [a.get("name", "?") for a in all_assets]
                summary = ", ".join(asset_names[:10]) if asset_names else "<no assets uploaded>"
                if len(asset_names) > 10:
                    summary += f", ... (+{len(asset_names) - 10} more)"
                log("WARN", f"Skipping {tag}: 0 matching AppImage assets (published_at={r.get('published_at')}, assets=[{summary}])")
                skipped_incomplete.append((tag, f"0 matching AppImage assets; found: {summary}"))
                continue

            found_variants = {(s, v) for s, v, _, _ in matched.values()}
            missing_variants = sorted(f"{s}/{v}" for s, v in (EXPECTED_VARIANTS - found_variants))
            if missing_variants and not args.allow_partial:
                log("WARN", f"Skipping {tag}: incomplete AppImage set (missing: {', '.join(missing_variants)}; found {len(matched)}/{len(EXPECTED_VARIANTS)})")
                skipped_incomplete.append((tag, f"missing variants: {', '.join(missing_variants)}"))
                continue

            target_release = r
            break

    if skipped_incomplete:
        for tag, reason in skipped_incomplete:
            gha_annotate("warning", f"Skipped incomplete release {tag}", reason)

    if not target_release:
        msg = "No eligible complete release found."
        log("WARN", msg)
        gha_annotate("warning", "Thorium updater", msg)
        write_summary(f"### Thorium Updater\n\n- **Result:** Skipped (no eligible complete release found)\n- **Current:** `{current_tag}` (`{current_version}`)\n")
        return 0

    tag_name = target_release["tag_name"]
    version = tag_name.lstrip("Mv")
    log("INFO", f"Selected release: tag={tag_name}, version={version}, published_at={target_release.get('published_at')}")

    if not args.force and current_tag == tag_name:
        log("INFO", f"Thorium is already up to date at tag {tag_name} (version {version}).")
        write_summary(
            "### Thorium Updater\n\n"
            f"- **Result:** Already up to date\n"
            f"- **Current:** `{current_tag}` (`{current_version}`)\n"
        )
        return 0

    log("INFO", f"Updating Thorium from {current_tag} to {tag_name} (version {version})...")

    matched_variants, all_assets = match_appimage_assets(target_release)
    if not matched_variants:
        asset_names = [a.get("name", "?") for a in all_assets]
        msg = (
            f"No matching AppImage assets found for release {tag_name} "
            f"(assets={asset_names if asset_names else '<none>'})."
        )
        log("ERROR", msg)
        gha_annotate("error", f"No AppImage assets for {tag_name}", msg)
        return 1

    found_variants = {(s, v) for s, v, _, _ in matched_variants.values()}
    missing_variants = sorted(f"{s}/{v}" for s, v in (EXPECTED_VARIANTS - found_variants))
    if missing_variants:
        log("WARN", f"Missing variants for {tag_name}: {', '.join(missing_variants)}")
        if not args.allow_partial:
            msg = f"Release {tag_name} is missing expected variants: {', '.join(missing_variants)}. Re-run later or pass --allow-partial."
            log("ERROR", msg)
            gha_annotate("error", f"Incomplete release {tag_name}", msg)
            return 1

    asset_tasks = [(name, dl_url, size) for name, (_, _, dl_url, size) in matched_variants.items()]
    log("INFO", f"Downloading and hashing {len(asset_tasks)} AppImage asset(s)...")

    results = []
    errors = []
    with ThreadPoolExecutor(max_workers=min(len(asset_tasks), 6)) as executor:
        future_map = {
            executor.submit(hash_asset, name, url, size): name
            for name, url, size in asset_tasks
        }
        for future, name in future_map.items():
            try:
                results.append(future.result())
            except Exception as exc:
                log("ERROR", f"Failed to hash {name}: {exc}")
                errors.append((name, str(exc)))

    if errors:
        msg = "; ".join(f"{n}: {e}" for n, e in errors)
        gha_annotate("error", f"Failed hashing assets for {tag_name}", msg)
        return 1

    variants_data = {"x86_64-linux": {}, "aarch64-linux": {}}
    for name, sri in results:
        sys_name, var_name, dl_url, _ = matched_variants[name]
        variants_data[sys_name][var_name] = {"url": dl_url, "hash": sri}

    # Sort variant keys
    variants_data["x86_64-linux"] = dict(sorted(variants_data["x86_64-linux"].items()))
    variants_data["aarch64-linux"] = dict(sorted(variants_data["aarch64-linux"].items()))

    new_hashes = {
        "version": version,
        "tag": tag_name,
        "variants": variants_data,
    }

    with open(HASHES_PATH, "w", encoding="utf-8") as f:
        json.dump(new_hashes, f, indent=2)
        f.write("\n")

    log("INFO", f"Successfully updated {HASHES_PATH} from {current_tag} to {tag_name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
