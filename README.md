<p align="center"><img src="docs/logo.svg" alt="Leanarr logo" width="120"></p>

# Leanarr

**Seed-aware library shrinker for Plex / Sonarr / Radarr setups.** By H0m3Lab.

Leanarr re-encodes old, inefficient video (H.264, MPEG-2, VC-1, Xvid, …) to HEVC to win back disk space.
It's built for libraries where **torrents seed straight from the library folders**. Changing a file a torrent
still needs breaks the torrent (and can earn you a hit & run on private trackers), so Leanarr
**never touches a file any torrent in qBittorrent still uses.**

## What it does

1. **Scans** your libraries and reads every video with `ffprobe` (results are cached, so rescans are quick).
2. **Picks candidates:** old codecs only. Files already HEVC/AV1/VP9, every HDR10 / HLG / Dolby Vision file,
   samples, extras and small files are left alone.
3. **Protects seeding files (fail-closed):** it asks qBittorrent for every file of every torrent. If qBittorrent
   can't be reached, *everything* counts as protected. The check runs again right before a file is replaced.
4. **Optionally releases finished seeds:** a stopped torrent that met its tracker's seeding rule is removed from
   qBittorrent (files kept), so its files become eligible. This runs on every scan, in report mode too.
5. **Encodes** with ffmpeg/libx265 (default CRF 22, preset slow) at the lowest CPU priority, only inside a time
   window. Audio, subtitles, chapters and attachments are copied as they are; MP4 text subtitles become SRT.
6. **Verifies** before replacing: HEVC video, same length (±1 s), same number of audio and subtitle tracks, and
   at least `LEANARR_MIN_SAVING` smaller. Anything else and the original stays. The new video must also keep at least
   `LEANARR_MIN_SHARE` (a third) of the original's video bitrate; a result under it is thrown away and the file is
   encoded again at a higher quality (lower CQ/CRF, down to 10). If that can't reach the floor, the original stays.
7. **Replaces safely:** the new file is copied next to the original as a hidden `.part`, then renamed over it
   (MP4/AVI become `.mkv`). Sonarr/Radarr get a rescan for that show/movie.
8. **Report mode (default)** shrinks nothing and shows what it *would* shrink and the estimated saving. The seed
   release (step 4), the Dolby/audio steps and 4K mode have their own switches: once switched on, they really make
   their changes, in report mode too.

### Dolby track for DTS-only files (optional)

Many TVs' built-in apps (and some players) can't play DTS: you get silence, or the server has to transcode.
With `LEANARR_DOLBY_MODE=add`, Leanarr gives every **MKV whose audio is DTS with no Dolby track** a Dolby
track made from the DTS track: E-AC-3 (Dolby Digital Plus) or AC-3, up to 5.1, as the **first, default**
audio track. The DTS track(s), video, subtitles, chapters and attachments are copied unchanged. It is a
separate job from shrinking (works in report mode too) with the same rules: never a file a torrent uses,
verified before the original is replaced (one more audio track, same video/subtitle tracks, same length, a
decode test of the new track), written next to the original as a hidden `.part` and renamed over it.
Longest files go first, so movies are done before TV episodes. `report` only counts the files.
A Dolby track counts only if it is kept (not a commentary, a wanted language) and has at least the DTS
track's channels (max 5.1), so a stereo commentary in AC-3 no longer stops the new track.

### 4K mode (optional)

4K files are already HEVC, so the normal shrink leaves them alone. With `LEANARR_UHD_MODE=shrink`, 4K files
above `LEANARR_UHD_MIN_MBPS` (default 30 Mbps, remux / Blu-ray size; streaming rips stay as they are) are
re-encoded with x265 on the server's own CPU or on a 4K worker PC (remote GPU workers never get them), quality first:

1. Four short test samples are encoded at `LEANARR_UHD_CRF_START` (20); the CRF goes down 2 at a time to
   `LEANARR_UHD_CRF_MIN` (14) until every sample reaches the VMAF 4K target `LEANARR_UHD_VMAF` (95 = no visible
   difference for most people). The samples must also stay at or above the bitrate floor
   `LEANARR_UHD_MIN_SHARE` (a third of the original's video bitrate); under it the CRF goes lower still. Not reached, or less than `LEANARR_UHD_MIN_SAVING` (25%) expected: nothing is encoded.
2. Full encode. HDR10 colour signalling and mastering metadata are carried over. Dolby Vision: the RPU is taken
   with dovi_tool (profile 7 converted to 8.1), put back into the new stream and muxed with mkvmerge; picture and
   RPU frame counts must match. Dolby Vision profile 5 and HLG files are skipped.
3. Three other points of the finished file are measured again (VMAF ≥ target − 1), HDR / Dolby Vision must still
   be there, then the usual verify, seeding re-check and safe replace. Audio, subtitles and chapters are copied.

Slow by design: several days per movie on an older 16-core server CPU with `slow`. A **4K worker PC** can take the
heavy part instead: on the PC with a fast CPU, run the 4K command from `/worker-setup` (`-Kind uhd`; installs an ffmpeg
build with libx265 + libvmaf and checks it). The PC then runs the samples, the encode and the quality checks and uploads
only the new picture; the server adds the Dolby Vision data and the other tracks back and does the usual checks and
safe replace. Set `LEANARR_UHD_LOCAL=false` to keep the server out of 4K encoding completely.

### Removing commentary and other-language tracks (optional)

`LEANARR_DROP_COMMENTARY=true` removes audio and subtitle tracks marked or titled as commentary.
`LEANARR_AUDIO_LANGUAGES=eng` removes audio in other languages; a file with no English audio keeps its
original language (the default track's), tracks without a language tag always stay, and a file is never
left without audio. This is the same audio step as the Dolby track (one rewrite per file, same checks), and
it is also done while a shrunk file is copied into the library.

Status page: `http://<host>:8282` (also `/report.json`).

## Settings (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `LEANARR_MODE` | `report` | `report` (list only) or `shrink` |
| `LEANARR_LIBRARIES` | `/media/tv,/media/movies` | folders to scan |
| `LEANARR_WINDOW` | `01:00-09:00` | when shrinking may run (`always` = any time) |
| `LEANARR_CRF` / `LEANARR_PRESET` | `22` / `slow` | x265 quality / speed |
| `LEANARR_MIN_SAVING` | `0.10` | keep the result only if at least 10% smaller |
| `LEANARR_MIN_SHARE` | `0.33` | 1080p/720p: the new video never goes below this share of the original's video bitrate; under it the file is encoded again at higher quality (0 = off) |
| `LEANARR_MIN_SIZE_MB` | `200` | ignore smaller files |
| `LEANARR_RELEASE_SEEDS` | `false` | remove torrents that met their seeding rule (files kept) |
| `LEANARR_DOLBY_MODE` | `off` | Dolby track for DTS-only MKVs: `off`, `report` (count only) or `add` |
| `LEANARR_DOLBY_CODEC` / `LEANARR_DOLBY_BITRATE` | `eac3` / `640k` | `eac3` (Dolby Digital Plus) or `ac3` (Dolby Digital); `384k`, `448k` or `640k` |
| `LEANARR_DOLBY_WINDOW` | `always` | when the audio step may run (`HH:MM-HH:MM`, `always`, `never`) |
| `LEANARR_DROP_COMMENTARY` | `false` | remove commentary audio + subtitle tracks from MKVs |
| `LEANARR_AUDIO_LANGUAGES` | (empty) | audio languages to keep, e.g. `eng`; empty = keep all |
| `LEANARR_UHD_MODE` | `off` | 4K mode: `off`, `report` or `shrink` |
| `LEANARR_UHD_MIN_MBPS` / `LEANARR_UHD_VMAF` | `30` / `95` | 4K bitrate floor / VMAF 4K quality target |
| `LEANARR_UHD_MIN_SHARE` | `0.33` | 4K: the new picture never goes below this share of the original's video bitrate (0 = off) |
| `LEANARR_UHD_CRF_START` / `LEANARR_UHD_CRF_MIN` / `LEANARR_UHD_PRESET` | `20` / `14` / `slow` | 4K x265 CRF search range and preset |
| `LEANARR_UHD_X265_PARAMS` | `aq-mode=3:no-sao=1` | extra x265 params for 4K |
| `LEANARR_UHD_MIN_SAVING` / `LEANARR_UHD_WINDOW` | `0.25` / `always` | 4K minimum saving / when a 4K encode may start |
| `LEANARR_IGNORE_GROUPS` | | release groups whose files are never changed (no shrink, 4K or audio step), e.g. `GroupA,GroupB`; matches names ending in `-GroupA` |
| `LEANARR_LIBRARY_ORDER` | | finish these libraries first, in order, e.g. `/media/movies,/media/tv`; empty = biggest saving first |
| `LEANARR_UHD_LOCAL` | `true` | 4K encodes on this server too; `false` = only on 4K worker PCs |
| `QBIT_URL`, `QBIT_USER`, `QBIT_PASSWORD` | | qBittorrent WebUI (4.x and 5.x) |
| `SONARR_URL`, `SONARR_API_KEY`, `RADARR_URL`, `RADARR_API_KEY` | | for the rescan after a replacement |
| `LEANARR_DB`, `LEANARR_WORK_DIR`, `LEANARR_PORT` | `/config/leanarr.db`, `/work`, `8282` | storage / port |
| `LEANARR_UI_PASSWORD` | | optional, for older setups: a browser password (any user name) instead of the built-in login. Leave empty to use the built-in login |
| `LEANARR_ALLOWED_HOSTS` | | extra host names the first-run "create admin login" page may be opened under (IP addresses and `localhost` always work) |
| `LEANARR_WORKER_URL` | | the `https://` address workers use (an HTTPS reverse proxy in front of Leanarr); without it the worker setup page offers plain http (`-AllowHttp`) and warns |
| `LEANARR_TRUSTED_PROXIES` | | IP addresses of your reverse proxies (comma-separated); only their `X-Forwarded-Proto` is believed. Required behind an HTTPS proxy |
| `LEANARR_WORKER_SOURCE` | `https://raw.githubusercontent.com/H0m3Lab/leanarr` | where Windows workers install and update from (HTTPS only), at the tag `v<this server's version>`; change only for a fork |

**Seeding rules** (used only when releasing seeds) live in `seed_rules.json` next to the database
(`/config/seed_rules.json`, or set `LEANARR_SEED_RULES` to another path). One entry per tracker: the tracker
host names, the ratio that counts as done, and the seeding time for single episodes and for season packs.
A torrent counts as finished when it reaches the ratio **or** the time. Copy `seed_rules.example.json` and use
**your trackers' actual rules** (check each site's wiki; private trackers punish hit & runs).
Without the file, Leanarr never releases anything.

**Paths must match:** mount the media at the same path qBittorrent, Sonarr and Radarr use (e.g. `/media`).
Otherwise the torrent protection can't recognise the files.

Most of these can also be changed live on the **Settings** page (`/settings`), stored in the database.
The "extra options" settings accept only encoder tuning options (`-tune`, `-rc`, `-b:v`, `-x265-params`, ...), each
with one value; anything that names a file is refused, on the server and again on each worker.

**Login:** the first time anyone opens Leanarr, it asks to **create the admin login** (user name + password,
at least 12 characters). **The first person to do this sets it**, so open Leanarr and create it right after the first
start. Everyone after that gets a sign-in page. The password is stored only as a PBKDF2 hash; you stay signed in for
30 days, and *sign out* signs out every browser. Forgot it? `docker exec leanarr python3 /app/leanarr.py --reset-login`
(or the path of your install) removes it, and the next visitor creates a new one. Ten wrong sign-ins from one address lock
sign-in for 15 minutes (behind a reverse proxy that is every client of the proxy: open Leanarr by IP meanwhile).
`/health`, `/version`, `/download/*`
and the worker API (`/api/worker/*`, worker token) stay outside the login on purpose.

**Security:** never expose port 8282 to the internet: the worker API is plain HTTP. If you put Leanarr behind an
https reverse proxy, pass `X-Forwarded-Proto` so the login cookie is marked Secure.

## Remote workers (optional)

Other PCs can encode for Leanarr, e.g. one with an NVIDIA GPU (NVENC) or spare CPU cores. A worker asks
Leanarr for a job over HTTP, downloads the source, encodes, and uploads the result. Leanarr itself still does
every safety step: the seeding check, the verification and the replacement. Set `LEANARR_WORKER_TOKEN`, open
`/worker-setup` on the status page, and run the one-line installer it shows in an administrator PowerShell
on the Windows PC (it installs Python + ffmpeg, tests NVENC and creates a scheduled task). The task runs as the
low-rights account LOCAL SERVICE, not as an administrator. The installer and the worker program come from the GitHub
release matching the server's version (HTTPS); the Leanarr server only tells a worker which version to fetch, so
someone on the network cannot feed a worker code. To upgrade an older worker (SYSTEM task, updates from the
server), run the installer command again. Any other OS:
`LEANARR_WORKER_TOKEN=<token> python3 leanarr_worker.py --server https://<leanarr-host> --kind nvenc|x265`
(the token in the environment, not as `--token`: command-line arguments are visible to every user in `ps`;
a plain `http://` server address also needs `--allow-http`).

## Install

```bash
git clone https://github.com/H0m3Lab/leanarr.git && cd leanarr
cp docker-compose.example.yml docker-compose.yml   # adjust the paths
cp .env.example .env && chmod 600 .env             # qBittorrent password, Sonarr/Radarr keys
docker compose up -d --build
```

Start in `report` mode, check the status page, and switch to `shrink` once you trust what it picks.

## Commands

```
python3 leanarr.py            # daemon: status page + scanner + night-time worker
python3 leanarr.py --scan     # one scan, print the report, exit
python3 leanarr.py --once     # one scan + shrink everything eligible now (ignores the window)
```

## Troubleshooting

- **Nothing gets shrunk:** check that `LEANARR_MODE` is `shrink` (the default `report` changes nothing)
  and that the current time is inside `LEANARR_WINDOW`.
- **Every file shows as protected:** Leanarr can't reach qBittorrent, so it fails closed. Check
  `QBIT_URL`, `QBIT_USER`, and `QBIT_PASSWORD`.
- **Seeding files are not recognised as protected:** the media paths inside Leanarr must be the same as
  in qBittorrent, Sonarr, and Radarr (e.g. all `/media/...`).
- **A file was skipped after encoding:** verification failed or the saving was below
  `LEANARR_MIN_SAVING`; the original stays. The status page shows the reason.
- **The Dolby track job does nothing:** `LEANARR_DOLBY_MODE` must be `add`, the time inside
  `LEANARR_DOLBY_WINDOW`, and the file an MKV with DTS and no AC-3/E-AC-3/TrueHD track that no torrent uses.
  Files that are still seeding wait ("Waiting (seeding)") and are done once their torrent is released.
- Logs: the status page event list, or `docker compose logs leanarr`.

## Roadmap

- Per-library settings, pause/resume from the status page

## Releases and contributing

Versions and changes: [Releases](https://github.com/H0m3Lab/leanarr/releases) and [CHANGELOG.md](CHANGELOG.md).
Developer and AI-agent guide: [CLAUDE.md](CLAUDE.md). Bug reports and ideas are welcome as issues; see the
[contribution guide](https://github.com/H0m3Lab/.github/blob/main/CONTRIBUTING.md). Report security
problems privately through the **Security** tab.

License: MIT · Status: early. Back up your library before letting any tool rewrite it.
