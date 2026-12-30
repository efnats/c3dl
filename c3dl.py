#!/usr/bin/env python3
"""
c3dl - CCC Media Downloader

Downloads relive streams and finalized releases from Chaos Communication Congress events.

Usage:
    c3dl.py -c 39c3                   # Download HD (1080p) to ./39c3/
    c3dl.py -c 39c3 -q sd             # Download SD (576p, smaller files)
    c3dl.py -c 39c3 -q opus           # Download audio only (smallest)
    c3dl.py -c 38c3 -o ~/videos       # Custom output directory
    c3dl.py -c 39c3 --once            # Run once, don't loop
    c3dl.py -c 39c3 --releases-only   # Only download releases
    c3dl.py -c 39c3 --ntfy https://ntfy.sh/my-topic   # Push notification for new files
"""

import argparse
import difflib
import os
import re
import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup
from filelock import FileLock
from tqdm import tqdm


class Colors:
    """ANSI color codes for terminal output"""
    HEADER = '\033[95m'
    BLUE = '\033[94m'
    CYAN = '\033[96m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    RESET = '\033[0m'

    @classmethod
    def disable(cls):
        """Disable colors (e.g., for non-TTY output)"""
        cls.HEADER = cls.BLUE = cls.CYAN = cls.GREEN = ''
        cls.YELLOW = cls.RED = cls.BOLD = cls.DIM = cls.RESET = ''


# Disable colors if not a TTY
if not sys.stdout.isatty():
    Colors.disable()


def print_separator():
    """Print a visual separator between sections"""
    print(f"\n{Colors.DIM}{'─' * 50}{Colors.RESET}\n")


@dataclass
class Config:
    """Configuration container with dynamic URL generation"""
    congress: str
    base_dir: Path
    quality: str = "hd"
    wait_time: int = 120
    retries: int = 0
    ntfy_url: Optional[str] = None
    ntfy_token: Optional[str] = None
    new_files: list = field(default_factory=list)

    # Quality presets: (feed_name, file_extension, description)
    QUALITY_PRESETS = {
        "hd":    ("mp4-hq", ".mp4",  "1080p MP4"),
        "sd":    ("mp4",    ".mp4",  "576p MP4"),
        "webm":  ("webm-hq", ".webm", "1080p WebM"),
        "webm-sd": ("webm", ".webm", "576p WebM"),
        "mp3":   ("mp3",    ".mp3",  "MP3 audio"),
        "opus":  ("opus",   ".opus", "Opus audio"),
    }

    @property
    def feed_name(self) -> str:
        return self.QUALITY_PRESETS[self.quality][0]

    @property
    def file_extension(self) -> str:
        return self.QUALITY_PRESETS[self.quality][1]

    @property
    def quality_description(self) -> str:
        return self.QUALITY_PRESETS[self.quality][2]

    @property
    def relive_base_url(self) -> str:
        return f"https://streaming.media.ccc.de/{self.congress}/relive"

    @property
    def relive_cdn_base(self) -> str:
        return f"https://cdn.c3voc.de/relive/{self.congress}"

    @property
    def releases_api_url(self) -> str:
        return f"https://api.media.ccc.de/public/conferences/{self.congress}"

    @property
    def state_file(self) -> Path:
        return self.base_dir / self.congress / ".c3dl-releases.json"

    @property
    def replaced_dir(self) -> Path:
        return self.base_dir / self.congress / ".replaced"

    @property
    def releases_rss_url(self) -> str:
        return f"https://media.ccc.de/c/{self.congress}/podcast/{self.feed_name}.xml"

    @property
    def relive_dir(self) -> Path:
        return self.base_dir / self.congress / "relive"

    @property
    def releases_dir(self) -> Path:
        return self.base_dir / self.congress / "releases"

    @property
    def lock_file(self) -> Path:
        return Path(f"/tmp/{self.congress}_downloader.lock")

    def ensure_directories(self):
        """Create output directories if they don't exist"""
        self.relive_dir.mkdir(parents=True, exist_ok=True)
        self.releases_dir.mkdir(parents=True, exist_ok=True)


def sanitize_filename(title: str, extension: str, max_bytes: int = 240) -> str:
    """
    Create a safe filename from a title.
    
    - Replaces invalid characters
    - Truncates to max_bytes (accounting for UTF-8 encoding)
    - Leaves room for extension
    """
    # Replace invalid filesystem characters
    filename = re.sub(r'[\/:*?"<>|]', '_', title)
    
    # Calculate available bytes for the name (excluding extension)
    available_bytes = max_bytes - len(extension.encode('utf-8'))
    
    # Truncate to fit byte limit while keeping valid UTF-8
    encoded = filename.encode('utf-8')
    if len(encoded) > available_bytes:
        # Truncate and decode, ignoring incomplete multi-byte chars
        truncated = encoded[:available_bytes - 3]  # Room for "..."
        # Find last valid UTF-8 boundary
        while truncated and (truncated[-1] & 0xC0) == 0x80:
            truncated = truncated[:-1]
        filename = truncated.decode('utf-8', errors='ignore') + "..."
    
    return filename + extension


def format_size(size_bytes: int) -> str:
    """Format bytes as human-readable string"""
    if size_bytes >= 1024**3:
        return f"{size_bytes / (1024**3):.1f} GB"
    elif size_bytes >= 1024**2:
        return f"{size_bytes / (1024**2):.1f} MB"
    elif size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes} B"


def normalize_title(filename: str) -> str:
    """
    Normalize a filename for comparison.
    
    Removes:
    - File extension
    - Congress tags like (39c3), (38c3)
    - Common suffixes/prefixes
    - Extra whitespace and punctuation
    """
    # Remove extension
    name = Path(filename).stem
    
    # Remove congress tags like (39c3), (38c3), etc.
    name = re.sub(r'\s*\(\d{2}c\d\)\s*', '', name, flags=re.I)
    
    # Remove common separators and normalize
    name = re.sub(r'[_\-–—]', ' ', name)
    
    # Remove special characters but keep umlauts
    name = re.sub(r'[^\w\s\u00C0-\u017F]', '', name)
    
    # Normalize whitespace
    name = ' '.join(name.split())
    
    return name.lower().strip()


def find_matching_release(relive_title: str, releases_dir: Path, threshold: float = 0.85) -> Optional[Path]:
    """
    Find a release file that matches a relive title.
    
    Uses fuzzy matching to handle slight differences in naming.
    Returns the matching release path or None.
    """
    if not releases_dir.exists():
        return None
    
    normalized_relive = normalize_title(relive_title)
    
    for release_file in releases_dir.glob("*"):
        if not release_file.is_file():
            continue
        if release_file.suffix.lower() not in ('.mp4', '.webm', '.mp3', '.opus'):
            continue
            
        normalized_release = normalize_title(release_file.name)
        
        # Calculate similarity ratio
        ratio = difflib.SequenceMatcher(None, normalized_relive, normalized_release).ratio()
        
        if ratio >= threshold:
            return release_file
    
    return None


def cleanup_relive_duplicates(config: Config) -> int:
    """
    Remove relive files that have a corresponding release.
    
    Returns number of files removed.
    """
    if not config.relive_dir.exists() or not config.releases_dir.exists():
        return 0
    
    removed = 0
    
    for relive_file in list(config.relive_dir.glob("*.mp4")):
        matching_release = find_matching_release(relive_file.name, config.releases_dir)
        
        if matching_release:
            relive_size = relive_file.stat().st_size
            print(f"  {Colors.DIM}Removing relive (release exists): {relive_file.name}{Colors.RESET}")
            print(f"  {Colors.DIM}  → Matched: {matching_release.name}{Colors.RESET}")
            relive_file.unlink()
            removed += 1
    
    return removed


def find_existing_by_title(title: str, directory: Path, extension: str, threshold: float = 0.85) -> Optional[Path]:
    """
    Find an existing file in directory that matches the given title.
    
    Uses fuzzy matching to handle slight differences in naming.
    Returns the matching file path or None.
    """
    if not directory.exists():
        return None
    
    normalized_new = normalize_title(title)
    
    for existing_file in directory.glob(f"*{extension}"):
        if not existing_file.is_file():
            continue
        
        normalized_existing = normalize_title(existing_file.name)
        
        # Check if one title starts with the other
        if normalized_new.startswith(normalized_existing) or normalized_existing.startswith(normalized_new):
            return existing_file
        
        # Fuzzy match
        ratio = difflib.SequenceMatcher(None, normalized_new, normalized_existing).ratio()
        if ratio >= threshold:
            return existing_file
    
    return None


def cleanup_directory_duplicates(directory: Path, extensions: tuple = ('.mp4', '.webm', '.mp3', '.opus')) -> int:
    """
    Find and remove duplicate files in a directory.
    Keeps the file with the longer (more complete) title.
    
    Returns number of files removed.
    """
    if not directory.exists():
        return 0
    
    files = []
    for ext in extensions:
        files.extend(directory.glob(f"*{ext}"))
    
    if not files:
        return 0
    
    removed = 0
    processed = set()
    
    for i, file1 in enumerate(files):
        if file1 in processed:
            continue
        
        norm1 = normalize_title(file1.name)
        group = [file1]
        
        for file2 in files[i+1:]:
            if file2 in processed:
                continue
            
            norm2 = normalize_title(file2.name)
            
            # Check if one title starts with the other (common pattern for renamed titles)
            if norm1.startswith(norm2) or norm2.startswith(norm1):
                group.append(file2)
                processed.add(file2)
                continue
            
            # Fuzzy match
            ratio = difflib.SequenceMatcher(None, norm1, norm2).ratio()
            if ratio >= 0.85:
                group.append(file2)
                processed.add(file2)
        
        if len(group) > 1:
            # Sort by title length - keep the longest (most complete) title
            group.sort(key=lambda f: len(f.stem), reverse=True)
            keep = group[0]
            
            for to_remove in group[1:]:
                print(f"  {Colors.DIM}Removing duplicate: {to_remove.name}{Colors.RESET}")
                print(f"  {Colors.DIM}  → Keeping: {keep.name}{Colors.RESET}")
                to_remove.unlink()
                removed += 1
            
            processed.add(file1)
    
    return removed


def get_terminal_width() -> int:
    """Get terminal width, default to 80 if not available"""
    try:
        return shutil.get_terminal_size().columns
    except Exception:
        return 80


def truncate_for_display(text: str, max_width: int = 50) -> str:
    """Truncate text for display, keeping it readable"""
    if len(text) <= max_width:
        return text
    return text[:max_width - 3] + "..."


def download_file(url: str, output_path: Path, description: str, expected_size: int = 0, max_retries: int = 1) -> bool:
    """
    Download a file with progress bar, resume support, and retry logic.
    
    Downloads to a .part file first, then renames on success.
    Supports resuming partial downloads if server supports Range requests.
    Returns True on success, False on failure.
    """
    part_path = output_path.with_suffix(output_path.suffix + '.part')
    
    for attempt in range(max_retries):
        try:
            # Check if we can resume a partial download
            resume_pos = 0
            headers = {}
            mode = 'wb'
            
            if part_path.exists():
                resume_pos = part_path.stat().st_size
                headers['Range'] = f'bytes={resume_pos}-'
                mode = 'ab'  # Append mode
            
            with requests.get(url, stream=True, timeout=30, headers=headers) as r:
                # Check if server supports resume (206 Partial Content)
                if r.status_code == 206:
                    # Resuming - get total size from Content-Range header
                    content_range = r.headers.get('Content-Range', '')
                    if '/' in content_range:
                        total_size = int(content_range.split('/')[-1])
                    else:
                        total_size = resume_pos + int(r.headers.get('content-length', 0))
                    
                    if attempt == 0 and resume_pos > 0:
                        print(f"{Colors.CYAN}↻ Resuming from {format_size(resume_pos)}{Colors.RESET}")
                elif r.status_code == 200:
                    # Server doesn't support resume or fresh download
                    total_size = int(r.headers.get('content-length', 0))
                    if resume_pos > 0:
                        # Server sent full file, start over
                        resume_pos = 0
                        mode = 'wb'
                else:
                    r.raise_for_status()
                    total_size = 0

                # Calculate display width for progress bar description
                term_width = get_terminal_width()
                # Leave room for: progress bar (~30), percentage (~7), size (~20), speed (~15)
                desc_width = max(20, term_width - 75)
                short_desc = truncate_for_display(description, desc_width)

                with open(part_path, mode) as f, tqdm(
                    desc=short_desc,
                    total=total_size,
                    initial=resume_pos,
                    unit='iB',
                    unit_scale=True,
                    unit_divisor=1024,
                    bar_format='{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{rate_fmt}]',
                    ncols=term_width
                ) as pbar:
                    for chunk in r.iter_content(chunk_size=8192):
                        size = f.write(chunk)
                        pbar.update(size)

            # Verify downloaded size
            actual_size = part_path.stat().st_size
            check_size = expected_size if expected_size > 0 else total_size
            
            if check_size > 0 and actual_size < check_size * 0.99:
                print(f"{Colors.RED}✗ Size mismatch: {format_size(actual_size)} / {format_size(check_size)}{Colors.RESET}")
                # Don't delete part file - might be able to resume
                continue  # Retry

            # Rename .part to final filename on success
            part_path.rename(output_path)
            print(f"{Colors.GREEN}✓ Downloaded{Colors.RESET}")
            return True

        except Exception as e:
            retry_msg = f" (attempt {attempt + 1}/{max_retries})" if attempt < max_retries - 1 else ""
            print(f"{Colors.RED}✗ Failed{retry_msg}: {e}{Colors.RESET}")
            
            if attempt < max_retries - 1:
                # Wait before retry with exponential backoff
                wait_time = 2 ** attempt * 5  # 5s, 10s, 20s
                print(f"{Colors.YELLOW}  Retrying in {wait_time}s...{Colors.RESET}")
                time.sleep(wait_time)
    
    # All retries failed - keep .part file for future resume (if it exists)
    if part_path.exists():
        print(f"{Colors.DIM}  Partial download kept for future resume{Colors.RESET}")
    return False


def notify(config: Config, title: str, message: str, tags: str = "tv") -> None:
    """Send a push notification via ntfy (no-op without --ntfy). Never raises."""
    if not config.ntfy_url:
        return
    headers = {"Title": title.encode("utf-8"), "Tags": tags}
    if config.ntfy_token:
        headers["Authorization"] = f"Bearer {config.ntfy_token}"
    try:
        r = requests.post(config.ntfy_url, data=message.encode("utf-8"), headers=headers, timeout=15)
        r.raise_for_status()
    except Exception as e:
        print(f"{Colors.YELLOW}⚠ ntfy notification failed: {e}{Colors.RESET}")


def notify_new_files(config: Config) -> None:
    """Send one summary notification for all files downloaded in this cycle."""
    if not config.new_files:
        return
    items = config.new_files
    config.new_files = []
    kinds = sorted({k for k, _ in items})
    title = f"{config.congress}: {len(items)} new {'file' if len(items) == 1 else 'files'} ({', '.join(kinds)})"
    lines = [f"• {t}" for _, t in items[:20]]
    if len(items) > 20:
        lines.append(f"… and {len(items) - 20} more")
    notify(config, title, "\n".join(lines))


# API filter per quality preset: (mime type, high_quality or None = any)
API_FORMATS = {
    "hd":      ("video/mp4",  True),
    "sd":      ("video/mp4",  False),
    "webm":    ("video/webm", True),
    "webm-sd": ("video/webm", False),
    "mp3":     ("audio/mpeg", None),
    "opus":    ("audio/opus", None),
}


def choose_recording(event: dict, quality: str) -> Optional[dict]:
    """
    Pick the best recording of an event for the quality preset:
    1. the multi-language master (all audio tracks) that contains the original language
    2. otherwise the recording in the original language
    3. otherwise (no original-language file published yet) None, so we wait
    """
    mime, hq = API_FORMATS[quality]
    cands = [r for r in event.get("recordings", [])
             if r.get("mime_type") == mime and (hq is None or bool(r.get("high_quality")) == hq)
             and "slides" not in (r.get("folder") or "") and r.get("recording_url")]
    if not cands:
        return None
    orig = (event.get("original_language") or "").split("-")[0]
    langs = lambda r: (r.get("language") or "").split("-")
    masters = [r for r in cands if len(langs(r)) > 1 and (not orig or orig in langs(r))]
    if masters:
        return max(masters, key=lambda r: len(langs(r)))
    if orig:
        exact = [r for r in cands if langs(r) == [orig]]
        return exact[0] if exact else None
    return cands[0]


def audio_languages(path: Path) -> Optional[list]:
    """Audio track languages of a media file via ffprobe (None if ffprobe is unavailable)"""
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                              "stream_tags=language", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=60).stdout
        return [l.strip() for l in out.split() if l.strip()]
    except Exception:
        return None


def load_state(config: Config) -> dict:
    try:
        return json.loads(config.state_file.read_text())
    except Exception:
        return {}


def save_state(config: Config, state: dict):
    tmp = config.state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    tmp.replace(config.state_file)


def move_aside(config: Config, path: Path) -> Path:
    """Move a file we are about to replace into {congress}/.replaced/ instead of deleting it"""
    config.replaced_dir.mkdir(parents=True, exist_ok=True)
    target = config.replaced_dir / path.name
    n = 2
    while target.exists():
        target = config.replaced_dir / f"{path.stem}-{n}{path.suffix}"
        n += 1
    shutil.move(str(path), str(target))
    return target


def download_releases(config: Config, dry_run: bool = False) -> int:
    """
    Download finalized releases via the media.ccc.de API.

    Per talk the multi-language master (all audio tracks) is preferred, otherwise the
    original-language file. Files from earlier runs that are a different version
    (e.g. only a translation) are moved to {congress}/.replaced/ and replaced.
    Returns number of newly downloaded files.
    """
    print(f"{Colors.BOLD}Fetching {config.congress} releases...{Colors.RESET}")
    downloaded = 0
    ext = config.file_extension

    try:
        response = requests.get(config.releases_api_url, timeout=30)
        if response.status_code == 404:
            print(f"{Colors.YELLOW}No releases found for {config.congress}{Colors.RESET}")
            return 0
        response.raise_for_status()
        events = response.json().get("events", [])
        if not events:
            print(f"{Colors.YELLOW}No releases found for {config.congress}{Colors.RESET}")
            return 0

        state = load_state(config)
        downloads = []
        already_have = 0
        waiting = 0
        replace = 0

        for ev in events:
            guid = ev.get("guid")
            st = state.get(guid, {})
            title = f"{ev.get('title', '').strip()} ({config.congress})"
            filename = sanitize_filename(title, ext)
            output_path = config.releases_dir / filename

            # Only ask the API for details when the event changed since our last look
            if st.get("updated_at") == ev.get("updated_at"):
                if st.get("file") and (config.releases_dir / st["file"]).exists():
                    already_have += 1
                    continue
                if st.get("waiting"):
                    waiting += 1
                    continue
            try:
                detail = requests.get(ev["url"], timeout=30).json()
            except Exception as e:
                print(f"{Colors.YELLOW}⚠ Could not fetch details for {title}: {e}{Colors.RESET}")
                continue
            rec = choose_recording(detail, config.quality)
            if not rec:
                state[guid] = dict(st, waiting=True, updated_at=ev.get("updated_at"))
                waiting += 1
                continue
            want = rec["filename"]

            existing = output_path if output_path.exists() else find_existing_by_title(title, config.releases_dir, ext)
            if existing:
                if st.get("recording") == want:
                    match = True
                elif st.get("recording"):
                    match = False                       # we know it is another version (e.g. master now available)
                else:
                    # File from an earlier run without state: compare audio languages
                    have = audio_languages(existing)
                    match = have is None or sorted(have) == sorted((rec.get("language") or "").split("-"))
                if match:
                    if existing != output_path and len(filename) > len(existing.name):
                        existing.rename(output_path)
                        existing = output_path
                    state[guid] = dict(recording=want, language=rec.get("language"), file=existing.name, updated_at=ev.get("updated_at"))
                    already_have += 1
                    continue
                replace += 1
                downloads.append(dict(title=title, url=rec["recording_url"], filename=filename, output_path=output_path,
                                      size=(rec.get("size") or 0) * 1024 * 1024, language=rec.get("language"),
                                      guid=guid, want=want, updated_at=ev.get("updated_at"), old=existing))
                continue

            # A .part from an earlier run may belong to a different version: only resume if it is ours
            part_path = output_path.with_suffix(output_path.suffix + '.part')
            if part_path.exists() and st.get("pending") != want and not dry_run:
                moved = move_aside(config, part_path)
                print(f"{Colors.DIM}  Moved partial download of another version aside: {moved.name}{Colors.RESET}")
            downloads.append(dict(title=title, url=rec["recording_url"], filename=filename, output_path=output_path,
                                  size=(rec.get("size") or 0) * 1024 * 1024, language=rec.get("language"),
                                  guid=guid, want=want, updated_at=ev.get("updated_at"), old=None))

        if not dry_run:
            save_state(config, state)

        total_size = sum(d['size'] for d in downloads)
        print(f"Found {Colors.BOLD}{len(events)}{Colors.RESET} release(s)")
        print(f"  {Colors.GREEN}✓ Complete:{Colors.RESET} {already_have}")
        if waiting:
            print(f"  {Colors.DIM}… Not yet in {config.quality_description} / original language: {waiting}{Colors.RESET}")
        if replace:
            print(f"  {Colors.YELLOW}↻ Better version available (will replace):{Colors.RESET} {replace}")
        print(f"  {Colors.CYAN}↓ Remaining:{Colors.RESET} {len(downloads)} file(s) (~{Colors.YELLOW}{format_size(total_size)}{Colors.RESET})")

        if not downloads or dry_run:
            for dl in downloads if dry_run else []:
                print(f"  {Colors.DIM}would download [{dl['language']}] {dl['title']}{' (replaces ' + dl['old'].name + ')' if dl['old'] else ''}{Colors.RESET}")
            return 0

        for i, dl in enumerate(downloads, 1):
            print(f"\n{Colors.BOLD}[{i}/{len(downloads)}]{Colors.RESET} [{dl['language']}] {dl['title']}")
            state.setdefault(dl['guid'], {})["pending"] = dl['want']
            save_state(config, state)
            target = dl['output_path']
            if dl['old'] is not None:
                # download next to the old file first, swap only when complete
                target = dl['output_path'].with_name(dl['output_path'].stem + ".new" + dl['output_path'].suffix)
            if download_file(dl['url'], target, dl['filename'], 0, config.retries + 1):
                if dl['old'] is not None:
                    moved = move_aside(config, dl['old'])
                    target.rename(dl['output_path'])
                    print(f"{Colors.DIM}  Old version moved to {moved.relative_to(config.base_dir)}{Colors.RESET}")
                state[dl['guid']] = dict(recording=dl['want'], language=dl['language'], file=dl['filename'], updated_at=dl['updated_at'])
                save_state(config, state)
                downloaded += 1
                config.new_files.append(("release", dl['title']))

    except Exception as e:
        print(f"{Colors.RED}Error fetching releases: {e}{Colors.RESET}")

    return downloaded


def download_relive(config: Config) -> int:
    """
    Download relive streams from streaming.media.ccc.de
    
    Skips relive streams that already exist as releases.
    Returns number of newly downloaded files.
    """
    print(f"{Colors.BOLD}Fetching {config.congress} relive streams...{Colors.RESET}")
    downloaded = 0

    try:
        response = requests.get(config.relive_base_url, timeout=30)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'html.parser')

        # Extract relive IDs from links
        relive_ids = set()
        for link in soup.find_all('a', href=True):
            if '/relive/' in link['href']:
                relive_id = link['href'].split('/')[-1]
                if relive_id.isdigit():
                    relive_ids.add(relive_id)

        if not relive_ids:
            print(f"{Colors.YELLOW}No relive streams found for {config.congress}{Colors.RESET}")
            return 0

        # Build list of downloads
        downloads = []
        already_have = 0
        has_release = 0

        for relive_id in sorted(relive_ids):
            title = get_relive_title(config, relive_id)
            if not title:
                continue

            filename = sanitize_filename(title, ".mp4")
            output_path = config.relive_dir / filename

            if output_path.exists():
                already_have += 1
                continue
            
            # Check if a similar file exists (title might have been renamed)
            existing = find_existing_by_title(title, config.relive_dir, ".mp4")
            if existing:
                if len(filename) > len(existing.name):
                    # New title is longer/more complete - rename
                    print(f"{Colors.CYAN}↻ Renaming: {existing.name}{Colors.RESET}")
                    print(f"{Colors.CYAN}        → {filename}{Colors.RESET}")
                    existing.rename(output_path)
                already_have += 1
                continue

            # Check if release already exists for this talk
            if find_matching_release(title, config.releases_dir):
                has_release += 1
                continue

            downloads.append({
                'relive_id': relive_id,
                'title': title,
                'filename': filename,
                'output_path': output_path,
            })

        # Print summary
        total = already_have + has_release + len(downloads)
        print(f"Found {Colors.BOLD}{total}{Colors.RESET} relive stream(s)")
        print(f"  {Colors.GREEN}✓ Already downloaded:{Colors.RESET} {already_have}")
        if has_release:
            print(f"  {Colors.BLUE}✓ Release exists:{Colors.RESET} {has_release}")
        print(f"  {Colors.CYAN}↓ Remaining:{Colors.RESET} {len(downloads)} file(s)")

        if not downloads:
            return 0

        # Download missing files
        for i, dl in enumerate(downloads, 1):
            print(f"\n{Colors.BOLD}[{i}/{len(downloads)}] Relive #{dl['relive_id']}:{Colors.RESET} {dl['title']}")
            
            video_url = f"{config.relive_cdn_base}/{dl['relive_id']}/muxed.mp4"
            if download_file(video_url, dl['output_path'], dl['filename'], 0, config.retries + 1):
                downloaded += 1
                config.new_files.append(("relive", dl['title']))

    except Exception as e:
        print(f"{Colors.RED}Error fetching relive streams: {e}{Colors.RESET}")

    return downloaded


def get_relive_title(config: Config, relive_id: str) -> Optional[str]:
    """Fetch and parse the title for a relive stream"""
    try:
        url = f"{config.relive_base_url}/{relive_id}"
        response = requests.get(url, timeout=30)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, 'html.parser')
        title = soup.title.string if soup.title else None

        if not title or "Relive:" not in title:
            return None

        # Clean up: "Relive: Talk Title — 39C3" -> "Talk Title"
        # Split on various dash types (em-dash, en-dash, regular)
        for separator in [" — ", " – ", " - "]:
            if separator in title:
                title = title.split(separator)[0]
                break
        title = title.replace("Relive: ", "")

        return title.strip()

    except Exception:
        return None


def cleanup_partial_downloads(config: Config) -> int:
    """Remove any leftover .part files from previous runs"""
    count = 0
    for directory in [config.relive_dir, config.releases_dir]:
        if directory.exists():
            for part_file in directory.glob("*.part"):
                size = part_file.stat().st_size
                print(f"  {Colors.DIM}Removing: {part_file.name} ({format_size(size)}){Colors.RESET}")
                part_file.unlink()
                count += 1
    return count


def count_partial_downloads(config: Config) -> int:
    """Count .part files that can be resumed"""
    count = 0
    for directory in [config.relive_dir, config.releases_dir]:
        if directory.exists():
            count += len(list(directory.glob("*.part")))
    return count


def print_stats(config: Config):
    """Print download statistics for both directories"""
    print_separator()
    print(f"{Colors.BOLD}Statistics for {config.congress}{Colors.RESET}")

    media_extensions = ("*.mp4", "*.webm", "*.mp3", "*.opus")

    for name, directory in [("Relive", config.relive_dir), ("Releases", config.releases_dir)]:
        if directory.exists():
            files = []
            for ext in media_extensions:
                files.extend(directory.glob(ext))
            total_size = sum(f.stat().st_size for f in files)
            print(f"{Colors.CYAN}{name}:{Colors.RESET}")
            print(f"  Files: {Colors.BOLD}{len(files)}{Colors.RESET}")
            print(f"  Size:  {Colors.BOLD}{format_size(total_size)}{Colors.RESET}")
            print(f"  {Colors.DIM}Path:  {directory}{Colors.RESET}")
        else:
            print(f"{Colors.DIM}{name}: (directory not created yet){Colors.RESET}")

    print()


def parse_args() -> argparse.Namespace:
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(
        description="Download CCC congress media (relive streams and releases)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s -c 39c3                    Download 39c3 in HD (1080p) to ./39c3/
  %(prog)s -c 39c3 -q sd              Download in SD (576p, ~5x smaller)
  %(prog)s -c 39c3 -q opus            Download audio only (smallest)
  %(prog)s -c 38c3 -o ~/videos        Download 38c3 to ~/videos/38c3/
  %(prog)s -c 39c3 --once             Run once and exit
  %(prog)s -c 39c3 --releases-only    Skip relive streams
  %(prog)s -c 39c3 --no-clear         Keep the output of earlier checks on screen
  %(prog)s -c 39c3 --ntfy https://ntfy.sh/my-topic
                                      Push notification after each cycle with new files

ntfy access token (for protected servers): environment variable NTFY_TOKEN
or --ntfy-token-file FILE (keeps the token out of the process list).

Quality presets:
  hd       1080p MP4 (default, ~1-3 GB/talk)
  sd       576p MP4 (~200-400 MB/talk)
  webm     1080p WebM (~500 MB/talk)
  webm-sd  576p WebM (~100-200 MB/talk)
  mp3      MP3 audio (~30-50 MB/talk)
  opus     Opus audio (~15-30 MB/talk)

Note: Quality setting only applies to releases. Relive streams are always MP4.
        """
    )

    parser.add_argument(
        "-c", "--congress",
        required=True,
        metavar="ID",
        help="Congress identifier, e.g., 38c3, 39c3"
    )

    parser.add_argument(
        "-o", "--output-dir",
        type=Path,
        default=Path("."),
        metavar="DIR",
        help="Base output directory (default: current directory)"
    )

    parser.add_argument(
        "-q", "--quality",
        choices=["hd", "sd", "webm", "webm-sd", "mp3", "opus"],
        default="hd",
        help="Quality preset: hd (1080p MP4), sd (576p MP4), webm (1080p), webm-sd (576p), mp3, opus (default: hd)"
    )

    parser.add_argument(
        "-w", "--wait-time",
        type=int,
        default=120,
        metavar="SEC",
        help="Seconds between checks in loop mode (default: 120)"
    )

    parser.add_argument(
        "--once",
        action="store_true",
        help="Run once and exit (don't loop)"
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--releases-only",
        action="store_true",
        help="Only download releases (skip relive)"
    )
    mode_group.add_argument(
        "--relive-only",
        action="store_true",
        help="Only download relive streams (skip releases)"
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be downloaded without downloading"
    )

    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored output"
    )

    parser.add_argument(
        "--clean-partial",
        action="store_true",
        help="Remove all partial (.part) downloads and exit"
    )

    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Don't remove relive files when releases become available"
    )

    parser.add_argument(
        "--no-clear",
        action="store_true",
        help="Loop mode: don't clear the screen before each check"
    )

    parser.add_argument(
        "--ntfy",
        metavar="URL",
        default=os.environ.get("C3DL_NTFY_URL"),
        help="ntfy topic URL for push notifications on new downloads (env: C3DL_NTFY_URL)"
    )

    parser.add_argument(
        "--ntfy-token-file",
        type=Path,
        metavar="FILE",
        help="File containing the ntfy access token (default: env NTFY_TOKEN)"
    )

    parser.add_argument(
        "--ntfy-test",
        action="store_true",
        help="Send a test notification and exit"
    )

    parser.add_argument(
        "-r", "--retries",
        type=int,
        default=0,
        metavar="N",
        help="Number of retry attempts for failed downloads (default: 0)"
    )

    return parser.parse_args()


def run_download_cycle(config: Config, args: argparse.Namespace) -> int:
    """
    Run one download cycle.
    
    Returns total number of new downloads.
    """
    total = 0

    # Clean up duplicates at the start of each cycle
    if not args.no_cleanup:
        for name, directory in [("relive", config.relive_dir), ("releases", config.releases_dir)]:
            if directory.exists():
                cleaned = cleanup_directory_duplicates(directory)
                if cleaned:
                    print(f"{Colors.GREEN}Cleaned up {cleaned} duplicate(s) in {name}{Colors.RESET}")

    if not args.releases_only:
        print_separator()
        total += download_relive(config)

    if not args.relive_only:
        print_separator()
        total += download_releases(config, args.dry_run)
        
        # Clean up relive files that now have releases (unless disabled)
        if not args.no_cleanup:
            cleaned = cleanup_relive_duplicates(config)
            if cleaned:
                print(f"{Colors.GREEN}Cleaned up {cleaned} relive duplicate(s){Colors.RESET}")

    if not args.dry_run:
        notify_new_files(config)
    config.new_files = []
    return total


def print_header(config: Config):
    """Print the configuration header"""
    print(f"{Colors.BOLD}{Colors.CYAN}c3dl{Colors.RESET} - CCC Media Downloader")
    print(f"{Colors.BOLD}Congress:{Colors.RESET}   {config.congress}")
    print(f"{Colors.BOLD}Quality:{Colors.RESET}    {config.quality_description}")
    print(f"{Colors.BOLD}Output:{Colors.RESET}     {config.base_dir}")
    print(f"{Colors.DIM}Relive:     {config.relive_dir}{Colors.RESET}")
    print(f"{Colors.DIM}Releases:   {config.releases_dir}{Colors.RESET}")
    print(f"{Colors.DIM}API:        {config.releases_api_url}{Colors.RESET}")
    if config.ntfy_url:
        print(f"{Colors.DIM}ntfy:       {config.ntfy_url}{' (with token)' if config.ntfy_token else ''}{Colors.RESET}")
    print()


def clear_screen():
    """Clear the terminal (only when writing to a terminal)"""
    if sys.stdout.isatty():
        print("\033[H\033[2J\033[3J", end="", flush=True)


def main():
    args = parse_args()

    # Handle --no-color
    if args.no_color:
        Colors.disable()

    config = Config(
        congress=args.congress.lower(),
        base_dir=args.output_dir,
        quality=args.quality,
        wait_time=args.wait_time,
        retries=args.retries,
        ntfy_url=args.ntfy,
    )
    if args.ntfy:
        token = os.environ.get("NTFY_TOKEN")
        if args.ntfy_token_file:
            try:
                token = args.ntfy_token_file.expanduser().read_text().strip()
            except OSError as e:
                print(f"{Colors.RED}Error reading ntfy token file: {e}{Colors.RESET}")
                sys.exit(1)
        config.ntfy_token = token or None
    elif args.ntfy_test:
        print(f"{Colors.RED}Error: --ntfy-test needs --ntfy URL (or C3DL_NTFY_URL){Colors.RESET}")
        sys.exit(1)

    if args.ntfy_test:
        notify(config, f"{config.congress}: c3dl test", "Test notification from c3dl", "white_check_mark")
        print("Test notification sent (check your ntfy app).")
        return

    print_header(config)

    if args.dry_run:
        print(f"{Colors.YELLOW}DRY RUN - no files will be downloaded{Colors.RESET}")
        print()

    if args.relive_only:
        print(f"{Colors.YELLOW}Note: Quality setting is ignored for relive streams (only MP4 available){Colors.RESET}")
        print()

    # Use file lock to prevent multiple instances for same congress
    lock = FileLock(str(config.lock_file), timeout=1)

    try:
        lock.acquire()
    except TimeoutError:
        print(f"{Colors.RED}Error: Another instance is already downloading {config.congress}{Colors.RESET}")
        sys.exit(1)

    try:
        config.ensure_directories()
        
        # Handle --clean-partial
        if args.clean_partial:
            print(f"{Colors.YELLOW}Cleaning up partial downloads...{Colors.RESET}")
            cleaned = cleanup_partial_downloads(config)
            if cleaned:
                print(f"{Colors.GREEN}Removed {cleaned} partial download(s){Colors.RESET}")
            else:
                print(f"{Colors.DIM}No partial downloads found{Colors.RESET}")
            return
        
        # Show count of resumable downloads
        partial_count = count_partial_downloads(config)
        if partial_count:
            print(f"{Colors.CYAN}Found {partial_count} partial download(s) that can be resumed{Colors.RESET}")

        if args.once:
            # Single run mode
            run_download_cycle(config, args)
            print_stats(config)
        else:
            # Loop mode
            print(f"{Colors.DIM}Running in loop mode (Ctrl+C to stop){Colors.RESET}")

            while True:
                try:
                    if not args.no_clear and sys.stdout.isatty():
                        clear_screen()
                        print_header(config)
                    print(f"{Colors.DIM}Check started {time.strftime('%Y-%m-%d %H:%M:%S')} (loop mode, Ctrl+C to stop){Colors.RESET}")
                    run_download_cycle(config, args)
                    print_stats(config)

                    print(f"{Colors.DIM}Waiting {config.wait_time} seconds...{Colors.RESET}")
                    for remaining in range(config.wait_time, 0, -1):
                        print(f"\r{Colors.DIM}Next check in {remaining:4d}s (Ctrl+C to stop){Colors.RESET}", end="")
                        time.sleep(1)
                    print("\n")

                except KeyboardInterrupt:
                    print(f"\n\n{Colors.YELLOW}Shutting down...{Colors.RESET}")
                    break

    finally:
        lock.release()
        print(f"{Colors.GREEN}Done.{Colors.RESET}")


if __name__ == "__main__":
    main()
