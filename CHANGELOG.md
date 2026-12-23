# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.9.7] - 2026-12-23

### Fixed
- Changing the minimum file size now reaches files that are already known, both ways. Files that become big enough are read at the next scan.
- A video that could not be read once (a passing disk or network problem) is tried again at the next scan instead of being skipped for good.
- A file with a second name (hard link, common when downloads and library share a disk) is left alone and shown as protected.
  Shrinking it would use more space, and a torrent may be seeding it under a path Leanarr cannot see. Delete the other copy to
  free it; this also goes for files that "Release finished seeds" let go.
- Language settings accept 2- and 3-letter codes for the same language (`ja` and `jpn`, `es` and `spa`). Before, a mismatch could
  remove the audio tracks you wanted to keep.
- ffmpeg, mkvmerge and the other tools have a time limit, so one that hangs no longer blocks the queue for ever.
- A worker shows the server's own message when an upload is refused, instead of a JSON error.
- A worker cannot use the names `local` and `4K`, which belong to the server's own workers.
- The local x265 worker no longer repeats an encode at the same quality when the bitrate floor asks for more.
- On/off settings given as `1`, `yes` or `on` in the environment keep their value when the settings page is saved.

### Security
- Worker installer: its tests, which run as administrator, use a folder only administrators can write to.
- The image build checks the exact commit of vmaf and dovi_tool, not only the tag.

## [0.9.6] - 2026-12-22

### Fixed
- A file skipped because it was too new (or changed, or because scratch space was short) is decided again at the next scan.
  It used to stay skipped until the settings were saved.
- A library folder that is not mounted no longer wipes what Leanarr knows about its files (rejected and failed results).
- Working hours such as `20:00-24:00` are refused on the settings page; before, they silently stopped a worker.
- A job this server was encoding when it was restarted goes back in the queue at once instead of after 48 hours.
- Two workers holding the same job can no longer write the same upload file; the second one is refused.
- A copy that fails halfway (disk full) no longer leaves a hidden `.part` file in the library.
- A worker waits before asking for the next job after a failed one, so a full disk no longer makes it loop.
- Without seed rules, an unreachable qBittorrent no longer causes a full scan every 5 minutes.
- Container health check: follows `LEANARR_PORT` and also checks the database.

### Security
- The example compose file runs the container read-only, without extra privileges and with capped logs. Add the same
  lines to your own compose file: `read_only` (needs the `tmpfs` line too), `cap_drop`, `security_opt`, `logging`.
  `cap_drop` needs `user:` set to the owner of your media (a root container without capabilities cannot write other users' files).
- Every answer carries a content security policy, `nosniff` and a referrer policy; a refused upload or form closes the connection.
- `LEANARR_UI_PASSWORD`: parallel guesses can no longer pass the attempt limit.
- The database is made readable by its owner only (a line in the log when that is not possible).

### Docs
- Plain-English code comments, section by section (no code changes).

## [0.9.5] - 2026-12-16

### Added
- App logo: browser tab icon, iPhone home-screen icon, and the logo beside the name on the status and sign-in pages (served without a login). Workers are unchanged apart from the version number.

## [0.9.4] - 2026-12-12

### Added
- "Ignore these release groups" setting (`LEANARR_IGNORE_GROUPS`, also on `/settings`): a file whose name ends in one
  of these groups is never changed, neither the picture (1080p/720p and 4K) nor the audio tracks. It applies at once
  to files already in the queue, and a job that is running when a group is added does not replace its file.

## [0.9.3] - 2026-12-09

### Fixed
- 0.9.2 left the Windows installer's `$InstallerVersion` at 0.9.1, so the installer served by a 0.9.2 server did
  not match it. 0.9.3 has the same changes as 0.9.2 with all three version constants equal; use 0.9.3, not 0.9.2.

## [0.9.2] - 2026-12-09

### Security
- The older `LEANARR_UI_PASSWORD` (basic auth) login had no attempt limit. Wrong passwords now count toward the
  same limit as the sign-in page (then 429 for 15 minutes); the right password is never counted.
- The x265 file-option check compared each key as written; x265 also accepts `--csv`, `lambda_file` and quoted
  keys. Keys are now read the way x265 reads them, and quotes or backslashes in x265 params are refused.

## [0.9.1] - 2026-12-09

### Security
- The file-option check on x265 parameters (4K setting, `-x265-params` in extra options, and the worker's own check)
  looked at every second word after splitting on `:` and `=`, so a flag without a value (`no-sao:csv=out.csv`) hid
  the next option. Each entry is now checked on its own, and `stats`, `abr-ladder` and `nalu-file` are refused too.
- ffmpeg, ffprobe, mkvmerge, vmaf and dovi_tool (which read untrusted media files) no longer inherit the app's keys
  and passwords: server and worker start them with a minimal environment.

## [0.9.0] - 2026-12-09

### Added
- **Bitrate floor for 1080p/720p** (`LEANARR_MIN_SHARE`, default `0.33`, 0 = off; also on `/settings`), the same rule
  4K has had since 0.7.1: the new video never keeps less than a third of the original's video bitrate. Both video
  streams are measured from their packets. A result under the floor is not used: the file goes back in the queue and
  is encoded again with a lower CQ/CRF (up to 4 steps per try, sized from how far it fell short, never below 10). When
  even that can't reach the floor, or the result is then too big to save `LEANARR_MIN_SAVING`, the original stays.
  New column `q_drop` (additive). Workers need no update: the server sends the lower CQ/CRF in the job.

## [0.8.2] - 2026-12-09

### Security
Found by Codebrief's weekly AI audit (Codex); each one was proven by a test that failed before the fix.
- **Workers can use HTTPS:** the worker sent its key and the videos over plain HTTP (and an `https://` address silently
  became `http://` on port 80). It now speaks HTTPS with certificate checks and refuses plain `http://` unless started
  with `--allow-http` (the installer: `-AllowHttp`). Put an HTTPS reverse proxy in front of Leanarr and set the new
  `LEANARR_WORKER_URL`; the worker setup page then gives an HTTPS command (without it, the command says `-AllowHttp`
  and the page warns). **Upgrade:** workers that point at an `http://` address stop after updating to 0.8.2; run the
  `/worker-setup` command again on each worker PC.
- A shrunk file that gets a new name (e.g. `.mp4` -> `.mkv`) could overwrite a file that took that name during the
  minutes-long copy (a Sonarr upgrade or new download, possibly seeding). It is now placed with a hard link that fails
  when the name exists (on file systems without hard links: checked again right before the rename); the original then
  stays and the job fails with a clear reason.
- The worker key was on the worker's command line (readable by other programs on the PC). The runner now passes it in
  the environment (`LEANARR_WORKER_TOKEN`); `--token` still works.
- `X-Forwarded-Proto` was believed from anyone (it decides the cookie's `Secure` flag), and the form origin check
  ignored the scheme. Both now use the new `LEANARR_TRUSTED_PROXIES` (exact proxy IP addresses): **behind an HTTPS
  reverse proxy, list it there**, or saving forms through the proxy is refused.

## [0.8.1] - 2026-12-08

### Added
- "Library order" setting (`LEANARR_LIBRARY_ORDER`): finish whole libraries first, in the order given (e.g.
  `/media/movies,/media/tv` = all movies, then TV). Inside a library, and when empty (default), the biggest saving
  still goes first. Only folders in `LEANARR_LIBRARIES` are accepted. The 4K queue is not affected.

## [0.8.0] - 2026-12-08

### Added
- Built-in login. Without `LEANARR_UI_PASSWORD`, the first person to open Leanarr creates the admin login (user name +
  password, at least 12 characters); everyone after that gets a sign-in page. The password is stored only as a
  PBKDF2-SHA256 hash (600,000 rounds); a signed cookie (HttpOnly, SameSite=Strict, Secure behind an https proxy) keeps
  you signed in for 30 days; *sign out* ends every signed-in browser. 10 failed sign-ins per address lock it for 15
  minutes. `leanarr.py --reset-login` removes the login so the next visitor creates a new one.
- `/worker-setup` now shows the worker key behind the built-in login too.
- First unit tests (`tests/test_login.py`, standard library) and a CI step that runs them.

### Changed
- Until the login exists, the setup page answers only under an IP address, `localhost` or `LEANARR_ALLOWED_HOSTS`
  (the old no-password guard against DNS rebinding).
- `LEANARR_UI_PASSWORD` still works and wins over the built-in login (older setups); its check now compares bytes,
  so a password with non-ASCII characters works.
- Web requests time out after 120 s of silence; a form over 64 KB is refused (413) instead of being cut off.

### Security
- Review by Codex before release: the sign-in limit is checked and counted in one step, so parallel attempts cannot
  pass it; a form cut off at the size cap could have saved a wrong setting, so it is refused now. Accepted: behind a
  reverse proxy all clients share its address, so ten wrong guesses lock the proxy name for 15 minutes (IP access
  still works).
- Workers and the Windows installer are 0.8.0 (no changes besides the version).

## [0.7.4] - 2026-12-08

### Security
Found by Codebrief's weekly AI audit; each one was proven against the code first.
- The 4K "extra x265 params" setting was saved without any check, so it could add x265 options that write files
  (`csv=`, `analysis-save=`, ...) on the server and on 4K workers. It is now checked on save and again before use
  (only letters, digits and `= : , . ( ) _ + -`, no file options); a bad value is ignored and logged.
- Workers trusted the job the server sent. Because the server speaks plain HTTP, a forged answer could pick the
  job id (which goes into file names, e.g. `..\..pp\...`), the extension, the preset or the 4K x265 params. Workers
  now refuse a job unless its id is a plain number, the extension a plain one, presets plain words, quality values
  numbers and the 4K x265 params pass the same check as the server's.
- Windows workers accepted an update to ANY version the server named, including older releases with known holes.
  The runner now only moves to a newer version, and the installer refuses a server older than itself.
- The installer could run an ffmpeg.exe planted before the first install: `C:\LeanarrWorker` inherits C:'s rights
  (any signed-in user may create and change it) and an existing ffmpeg was reused. A folder that was not locked down
  by an earlier run now has its ffmpeg builds, worker program and runners deleted and downloaded fresh. The lock-down
  itself now replaces the folder's permission list whole (0.7.3 kept extra entries someone had added).
  **Upgrade:** run the `/worker-setup` command again on each Windows worker after updating the server.

## [0.7.3] - 2026-12-08

### Fixed
- Windows worker installer: the 0.7.2 installer left every file under the install folder with an empty permission
  list (`icacls /inheritance:r ... /T`), so the LOCAL SERVICE task could not read its runner, Python program or
  ffmpeg and stopped at once (task result 1, no log), and a second run failed because even administrators could not
  run ffmpeg. Now only the top folder holds explicit rights and everything below inherits them; leftovers of an older
  SYSTEM install are taken over first; the installer repairs a broken install before its checks and refuses to
  finish if LOCAL SERVICE still cannot read the runner, the worker program or ffmpeg.
  **Upgrade:** a worker installed with 0.7.2: run the `/worker-setup` command again (it repairs the folder).

## [0.7.2] - 2026-12-08

### Security
- Windows workers ran as SYSTEM and re-downloaded their program from the Leanarr server over plain HTTP at every
  start, so anyone on the network who could answer in the server's place could run code with full control of the
  worker PC. Now:
  - the installer and the worker program come only from the GitHub release matching the server's version
    (HTTPS). The server only reports its version (new `GET /version`); an answer that is not a plain version
    number is ignored, and a download is used only if it carries that version;
  - the scheduled task runs as LOCAL SERVICE instead of SYSTEM. It can write only to `app\` (its program),
    `work*\` and `logs\`; ffmpeg and the runner holding the key are read-only for it;
  - logs moved to `C:\LeanarrWorker\logs\`.
  **Upgrade:** after updating the server, run the `/worker-setup` command again on each Windows worker
  (it replaces the old task in place).

### Added
- `LEANARR_WORKER_SOURCE`: install/update source for Windows workers (HTTPS only; default: this repository).

## [0.7.1] - 2026-12-08

### Added
- 4K bitrate floor `LEANARR_UHD_MIN_SHARE` (default `0.33`): a 4K result never goes below this share of the
  original's video bitrate. VMAF alone let remuxes drop to about 1/8 of their bitrate (e.g. 80 -> 10 Mbps), which
  is where banding and lost grain show on a large screen even when VMAF says 98. When the quality target is met
  under the floor, the CRF search keeps lowering the CRF (estimated step, at most 4 per round, down to CRF 4); if
  the floor is still not reached the original stays (`kept`). The server checks the finished picture against the
  floor again itself, so it never relies on the worker.
- 4K jobs only go to workers 0.7.1 or newer (older ones don't know the floor); restart an old worker to update it.

## [0.7.0] - 2026-12-08

### Security
- `/worker-setup` showed the worker key to anyone who could open the page, and `POST /settings` worked without any
  check, so anyone on the network could take worker jobs or switch off the seeding protection. New
  `LEANARR_UI_PASSWORD` puts the whole web UI (status page, settings, worker setup, `report.json`) behind a login;
  without it the worker key is no longer shown, and the UI only answers under an IP address, `localhost` or a name
  in the new `LEANARR_ALLOWED_HOSTS` (blocks DNS rebinding). Settings changes must come from Leanarr's own page.
- The "extra options" settings could carry any ffmpeg option (other inputs, outputs, attachments), which a remote
  worker would run. They now accept only an allowlist of encoder options with one value each and nothing that names
  a file; the worker checks again before running ffmpeg.
- The worker key is compared in constant time.

### Fixed
- The seeding check before a replace ran before the (minutes long) copy into the library; it now runs again right
  before the original is replaced.
- A seed rule for `tracker.example.com` also matched `evil-tracker.example.com`; host names now match exactly or
  as a sub-domain.
- Finished shrinks disappeared from the totals: the next library scan saw the new (smaller) file, judged it again
  ("already hevc") and overwrote its 'done' record with the original size. The scan now keeps the record of a file
  Leanarr wrote itself.

## [0.6.0] - 2026-11-27

### Added
- 4K worker PCs (worker kind `uhd`, `Setup-LeanarrWorker.ps1 -Kind uhd`): a PC with a fast CPU does the 4K mode's
  heavy work (test samples, x265 encode, VMAF checks with ffmpeg's libvmaf) and uploads only the new picture. The
  server keeps the light steps: seeding checks, the Dolby Vision data (taken from the original and put into the new
  stream), adding audio/subtitles/chapters back with mkvmerge, verify and the safe replace. It can run next to a GPU
  worker on the same PC (own task, work folder, log and name `<PC>-4K`), keeps the PC awake during a job, runs at
  below-normal priority and reports progress and speed (fps, hours left) to the status page.
- `uhd_local` (default true): off = 4K encodes only on 4K worker PCs, never on the server.

### Changed
- 4K files are now always assembled with mkvmerge (encoded picture + every other track of the original), with or
  without Dolby Vision.

### Fixed
- 4K: ffmpeg 7+ copied the source's Dolby Vision data into the x265 encode by itself, so Dolby Vision files could end
  up with two sets of it. Encodes now run with `-dolbyvision 0`; the data is only added by dovi_tool (converted and
  frame-checked).
- When qBittorrent answered slowly, a worker gave up waiting for its job and asked again; the server still handed
  out each job, so one worker ended up holding many jobs at once. A job the worker never received now goes straight
  back into the queue.
- A 4K file Leanarr had already re-encoded was offered again on the next scan (it is still 4K above the bitrate
  floor). The scan now recognises its own finished files ("4K: already re-encoded by Leanarr").

## [0.5.0] - 2026-11-26

### Added
- 4K mode (`uhd_mode`: off / report / shrink, default off). 4K files above `uhd_min_mbps` (default 30, i.e.
  remux / Blu-ray size) are re-encoded with x265 on the server's CPU, never by remote GPU workers. Quality
  first: test samples are encoded from `uhd_crf_start` down to `uhd_crf_min` until every sample reaches the
  VMAF 4K target (`uhd_vmaf`, default 95); after the full encode three other points are measured again. Below
  target, or a saving under `uhd_min_saving`, the original stays. HDR10 signalling and static metadata are
  carried over; Dolby Vision via dovi_tool (profile 7 → 8.1, profile 8 as is; profile 5 and HLG are skipped),
  frame counts of picture and Dolby Vision data must match. Own hours (`uhd_window`).
- The image now builds Netflix vmaf (v3.2.1) and dovi_tool (2.3.4) from their sources and adds mkvmerge.

### Changed
- Base image Debian 13 (trixie): ffmpeg 7.1 instead of 5.1.

## [0.4.0] - 2026-11-26

### Added
- Remove unwanted audio tracks from MKVs: `drop_commentary` (audio + subtitle tracks marked or titled as
  commentary) and `audio_languages` (e.g. `eng`: other-language audio is removed; a file with none of these
  languages keeps its original language; untagged tracks always stay; a file is never left without audio).
  Both off by default.
- The audio step runs during a shrink too, while the encoded file is copied into the library, so a shrunk
  file is not rewritten a second time.
- The scan stores per-track facts (codec, language, channels, title, commentary/default flags); files scanned
  by an older version are read once more.

### Fixed
- The Dolby track was skipped when the only Dolby track was a stereo commentary. It is now added unless a
  kept (non-commentary, wanted-language) Dolby track has at least the DTS track's channels (max 5.1).
- `sample.mkv` files directly in a movie folder were not treated as samples.

## [0.3.0] - 2026-11-25

### Added
- Dolby track for DTS-only files (`dolby_mode`: off / report / add, default off). MKVs whose audio is DTS with
  no AC-3/E-AC-3/TrueHD track get a Dolby track (E-AC-3 or AC-3, up to 5.1, default 640k) made from the DTS
  track, as the first and default audio track; everything else is copied unchanged. Same seeding protection
  (fail-closed, re-checked right before the replace), verification (track counts, length, decode test of the
  new track) and safe replace as shrinking. Longest files first (movies before episodes). Own time window
  (`dolby_window`), own section on the status page and in `/report.json`. Independent of the shrink mode.
- The scan now records each file's audio codecs; files scanned by an older version are read once more.

## [0.2.1] - 2026-11-21

### Changed
- Releasing finished seeds (`release_seeds`) no longer requires shrink mode: it runs on every scan,
  in report mode too. It only removes the torrent from qBittorrent; files on disk are never touched.

## [0.2.0] - 2026-11-19

First public release.

### Added
- Library scan with cached `ffprobe` results; candidates are old codecs only (HDR10, HLG, Dolby Vision,
  HEVC/AV1/VP9, samples, extras, and small files are skipped).
- Fail-closed seed protection through qBittorrent (4.x and 5.x), re-checked right before replacement.
- Optional release of finished seeds based on per-tracker rules in `seed_rules.json`.
- x265 encoding at low priority inside a time window; streams, chapters, and attachments copied.
- Verification before replacement (codec, duration, track counts, minimum saving) and safe
  copy-then-rename replacement, followed by a Sonarr/Radarr rescan.
- Report mode (default), status page, `/report.json`, and a Settings page.
- Remote workers (NVENC or x265) with a one-line Windows installer.
- Docker image, example Compose file, `.env.example`, MIT license.
- Project docs (CLAUDE.md, this changelog) and CI (lint, Docker build, secret scan).

[Unreleased]: https://github.com/H0m3Lab/leanarr/compare/v0.9.7...HEAD
[0.9.7]: https://github.com/H0m3Lab/leanarr/compare/v0.9.6...v0.9.7
[0.9.6]: https://github.com/H0m3Lab/leanarr/compare/v0.9.5...v0.9.6
[0.7.2]: https://github.com/H0m3Lab/leanarr/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/H0m3Lab/leanarr/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/H0m3Lab/leanarr/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/H0m3Lab/leanarr/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/H0m3Lab/leanarr/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/H0m3Lab/leanarr/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/H0m3Lab/leanarr/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/H0m3Lab/leanarr/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/H0m3Lab/leanarr/releases/tag/v0.2.0
