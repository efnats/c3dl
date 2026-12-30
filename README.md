# c3dl

CCC Media Downloader - Downloads relive streams and finalized releases from Chaos Communication Congress events.

## Installation

```bash
# Clone or download
git clone https://github.com/efnats/c3dl.git
cd c3dl

# Install dependencies
pip install -r requirements.txt

# Make executable (optional)
chmod +x c3dl.py
```

### System-wide installation (optional)

```bash
sudo cp c3dl.py /usr/local/bin/c3dl
sudo chmod +x /usr/local/bin/c3dl
```

## Usage

```bash
# Download 39c3 in HD (1080p) to ./39c3/
./c3dl.py -c 39c3

# Different quality presets
./c3dl.py -c 39c3 -q sd          # 576p (smaller files)
./c3dl.py -c 39c3 -q webm        # 1080p WebM
./c3dl.py -c 39c3 -q mp3         # Audio only
./c3dl.py -c 39c3 -q opus        # Audio only (smallest)

# Custom output directory
./c3dl.py -c 39c3 -o ~/Videos

# Run once and exit (no loop)
./c3dl.py -c 39c3 --once

# Only releases or only relive streams
./c3dl.py -c 39c3 --releases-only
./c3dl.py -c 39c3 --relive-only

# Longer wait time between checks (5 minutes)
./c3dl.py -c 39c3 -w 300

# Push notification via ntfy when new files arrive
./c3dl.py -c 39c3 --ntfy https://ntfy.sh/my-c3dl-topic
```

## Options

| Option | Description |
|--------|-------------|
| `-c, --congress ID` | Congress identifier (required), e.g., 38c3, 39c3 |
| `-o, --output-dir DIR` | Base output directory (default: current directory) |
| `-q, --quality PRESET` | Quality preset (default: hd) |
| `-w, --wait-time SEC` | Seconds between checks (default: `120`) |
| `-r, --retries N` | Number of retry attempts for failed downloads (default: `0`) |
| `--once` | Run once and exit |
| `--releases-only` | Only download finalized releases |
| `--relive-only` | Only download relive streams |
| `--dry-run` | Show what would be downloaded |
| `--no-color` | Disable colored output |
| `--no-cleanup` | Disable automatic cleanup (relives, duplicates) |
| `--clean-partial` | Remove all partial downloads and exit |
| `--no-clear` | Loop mode: keep earlier output instead of clearing the screen before each check |
| `--ntfy URL` | ntfy topic URL for push notifications on new downloads (env: `C3DL_NTFY_URL`) |
| `--ntfy-token-file FILE` | File with the ntfy access token for protected servers (default: env `NTFY_TOKEN`) |
| `--ntfy-test` | Send a test notification and exit |

## Quality Presets

| Preset | Format | Resolution | Size per Talk |
|--------|--------|------------|---------------|
| `hd` | MP4 | 1080p | ~1-3 GB |
| `sd` | MP4 | 576p | ~200-400 MB |
| `webm` | WebM | 1080p | ~500 MB |
| `webm-sd` | WebM | 576p | ~100-200 MB |
| `mp3` | MP3 | Audio | ~30-50 MB |
| `opus` | Opus | Audio | ~15-30 MB |

## Output Structure

```
{output-dir}/
└── {congress}/
    ├── relive/      # Live recordings (available during/shortly after congress)
    │   ├── Talk_Title_1.mp4
    │   └── Talk_Title_2.mp4
    └── releases/    # Finalized releases (post-processed, higher quality)
        ├── talk_title_1.mp4
        └── talk_title_2.mp4
```

## Push notifications (ntfy)

c3dl can notify you via [ntfy](https://ntfy.sh) when new talks have been downloaded. After every cycle that downloaded something, it sends **one** summary notification (e.g. `39c3: 3 new files (release, relive)`) listing up to 20 talk titles. Cycles without new files stay silent, and a failed notification only prints a warning, downloads continue.

```bash
# Public ntfy.sh topic (pick a hard-to-guess name)
./c3dl.py -c 39c3 --ntfy https://ntfy.sh/my-c3dl-topic

# Self-hosted server with access control: keep the token in a file
echo "tk_..." > ~/.config/c3dl/ntfy-token && chmod 600 ~/.config/c3dl/ntfy-token
./c3dl.py -c 39c3 --ntfy https://ntfy.example.org/c3dl --ntfy-token-file ~/.config/c3dl/ntfy-token

# Check the setup (works while another instance is running)
./c3dl.py -c 39c3 --ntfy https://ntfy.example.org/c3dl --ntfy-token-file ~/.config/c3dl/ntfy-token --ntfy-test
```

The token can also be passed via the environment variable `NTFY_TOKEN`. It is deliberately not accepted as a command-line argument, so it does not show up in the process list or shell history.

## Running as systemd service

Create `/etc/systemd/system/c3dl.service`:

```ini
[Unit]
Description=c3dl - CCC Media Downloader
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=media
ExecStart=/usr/local/bin/c3dl -c 39c3 -o /srv/media/ccc
Restart=on-failure
RestartSec=60

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now c3dl
sudo journalctl -fu c3dl
```

## Notes

- **Releases** are fetched from the media.ccc.de API (`api.media.ccc.de/public/conferences/{congress}`). Per talk c3dl picks the **multi-language master** (one file with all audio tracks: original plus translations) if one exists, otherwise the file in the **original language**. Single-language translations are never downloaded; if only those are published so far, the talk is skipped until the original or the master appears.
- Which version was downloaded is remembered in `{congress}/.c3dl-releases.json`. When a better version shows up later (e.g. the master after the original), the file is replaced. The old file is moved to `{congress}/.replaced/`, never deleted.
- Files from earlier runs without that state are checked with `ffprobe` (audio track languages, optional); without ffprobe they are kept as they are.
- **Relive streams** are fetched from `streaming.media.ccc.de/{congress}/relive`
- Relive streams are available during and shortly after the congress (faster, but only MP4)
- Releases are post-processed and uploaded over the following weeks/months (multiple quality options)
- **Smart deduplication**: Relive downloads are skipped if a release already exists (fuzzy title matching)
- **Auto-cleanup**: Relive files are automatically removed when their release becomes available
- **Duplicate detection**: Duplicates are detected and removed at the start of each cycle (keeps the longer/more complete filename)
- **Smart renaming**: If a title changes upstream, existing files are renamed instead of re-downloaded
- Quality setting (`-q`) only applies to releases, not relive streams
- The script uses file locking to prevent multiple instances for the same congress
- **Resume support**: Interrupted downloads are saved as `.part` files and automatically resumed
- **Retry support**: Use `-r N` to retry failed downloads N times with exponential backoff
- File sizes are verified against the feed – incomplete files are re-downloaded automatically
- Colors are disabled automatically when output is piped (or use `--no-color`)
- In loop mode the screen is cleared before every check, including the first (only on a terminal); use `--no-clear` to keep the history
- Use `--clean-partial` to remove all `.part` files and start fresh
- Use `--no-cleanup` to disable automatic cleanup of relives and duplicates
- **Notifications**: Use `--ntfy URL` to get one push notification per cycle with the newly downloaded talks (not sent in `--dry-run` mode)

## License

MIT
