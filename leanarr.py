#!/usr/bin/env python3
"""Leanarr - seed-aware library shrinker (by H0m3Lab).

Re-encodes old, inefficient video (H.264, MPEG-2, VC-1, Xvid...) in a Plex/Sonarr/Radarr
library to HEVC, but ONLY files no torrent still needs, and only when the result is
verified and clearly smaller.
  * fail-closed qBittorrent protection (checked before encoding AND right before replacing)
  * optional "release": stopped torrents that met their tracker's seeding rule are removed
    from qBittorrent (files kept) so their files become eligible
  * local CPU worker (libx265, night window, nice 19) and REMOTE workers (e.g. a PC with an
    NVIDIA GPU running leanarr_worker.py): they fetch a job over HTTP, encode, upload the
    result; this server does every check and the safe replacement itself
  * editable settings page (encoders, window, checks), report mode by default
  * optional audio step for MKVs: add a Dolby (E-AC-3 / AC-3) track made from the DTS track when no kept track is
    Dolby (for TVs/PCs that can't play DTS), and remove commentary / other-language tracks; same seeding protection,
    verify and safe replace (done during a shrink too, so a file is rewritten once)
  * optional 4K mode: 4K files above a bitrate floor (remux size) are re-encoded with x265 on this server, keeping
    HDR10 and Dolby Vision (dovi_tool), and kept only if their measured quality (VMAF) reaches the target

How it fits together
  main() starts everything in one process: the web server (status, settings, login, worker API), local_worker()
  (1080p/720p on this CPU), audio_worker() (audio step), uhd_worker() (4K on this CPU), and the scan loop itself.
  They share one table, `files` (one row per video), and hand out work through its status columns.
  Reads and writes: the database (LEANARR_DB, plus seed_rules.json next to it, read only), LEANARR_WORK_DIR
  (temporary results), and the library folders (a hidden .leanarr-*.part, then the finished file).
  Talks to: qBittorrent (which files are in use; can remove finished torrents), Sonarr and Radarr (rescan).
  Runs: ffmpeg, ffprobe, mkvmerge, vmaf and dovi_tool, most of them through `nice`.
  Not trusted: media files and their names and tags, everything a browser sends, and what remote workers upload.

Run:  python3 leanarr.py            (daemon: web UI + API + scanner + local worker)
      python3 leanarr.py --scan     (one scan, print the report, exit)
      python3 leanarr.py --once     (one scan + shrink everything eligible now with the local worker)
Environment variables give the defaults; the settings page overrides them (stored in the DB).
"""
import argparse, base64, datetime as dt, hashlib, hmac, html, ipaddress, json, math, os, re, secrets, shlex, shutil, sqlite3
import subprocess, threading, time
import urllib.error, urllib.parse, urllib.request, http.cookiejar, http.cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# --- Child processes: the only way this app starts another program ---
# Child processes (ffmpeg, ffprobe, mkvmerge, vmaf, dovi_tool) parse untrusted media files: they get only what they
# need to run, never the app's keys and passwords.
# Proven: tests/test_audit_20261209.py ChildEnvironment.test_children_never_get_the_keys and
# ChildEnvironment.test_every_child_process_goes_through_child_env.
CHILD_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "TZ", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "WINDIR",
                  "SYSTEMDRIVE", "PATHEXT", "COMSPEC", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "USERPROFILE",
                  "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES",
                  "NVIDIA_DRIVER_CAPABILITIES")


def child_env():
    return {k: v for k, v in os.environ.items() if k.upper() in CHILD_ENV_KEYS}


# No child runs for ever: a tool that hangs (a broken file, a share that went away) is killed and the job counts as failed.
# Longer steps (an x265 encode) pass their own limit. Proven: tests/test_fixes_097.py ChildLimitTest.
CHILD_LIMIT = 24 * 3600


def run_child(cmd, **kw):
    kw.setdefault("timeout", CHILD_LIMIT)
    return subprocess.run(cmd, env=child_env(), **kw)


def popen_child(cmd, **kw):
    return subprocess.Popen(cmd, env=child_env(), **kw)

VERSION = "0.9.7"


# --- Settings: environment (CONFIG) and the settings page (SETTINGS) ---
def env(name, default):
    return os.environ.get(name, default)


# fixed (deployment) settings: environment only
CONFIG = {
    "libraries": [p.strip() for p in env("LEANARR_LIBRARIES", "/media/tv,/media/movies").split(",") if p.strip()],
    "db": env("LEANARR_DB", "/config/leanarr.db"),
    "work_dir": env("LEANARR_WORK_DIR", "/work"),
    "nice": env("LEANARR_NICE", "19"),
    "scan_hours": float(env("LEANARR_SCAN_HOURS", "6")),
    "settle_minutes": int(env("LEANARR_SETTLE_MINUTES", "60")),
    "port": int(env("LEANARR_PORT", "8282")),
    "worker_token": env("LEANARR_WORKER_TOKEN", ""),
    "ui_password": env("LEANARR_UI_PASSWORD", ""),
    # extra host names the first login may be created under (IP addresses and localhost always work). Only checked
    # until the login exists, see Web.host_ok(); after that any name works, but every page needs the session cookie
    "allowed_hosts": [h.strip().lower() for h in env("LEANARR_ALLOWED_HOSTS", "").split(",") if h.strip()],
    # Windows workers install and update only from here (HTTPS), at the tag of this server's VERSION
    "worker_source": env("LEANARR_WORKER_SOURCE", "https://raw.githubusercontent.com/H0m3Lab/leanarr").rstrip("/"),
    # the https:// address workers use (an https reverse proxy in front of this server); without it the worker setup
    # page offers plain http, which sends the worker key and the videos across the network unencrypted
    "worker_url": env("LEANARR_WORKER_URL", "").rstrip("/"),
    # reverse proxies (exact IP addresses) whose X-Forwarded-Proto is believed; anyone else's is ignored
    # Proven: tests/test_audit_20261209.py ForwardedProto.test_forwarded_proto_only_from_a_trusted_proxy
    "trusted_proxies": {p.strip() for p in env("LEANARR_TRUSTED_PROXIES", "").split(",") if p.strip()},
    "qbit_url": env("QBIT_URL", "http://qbittorrent:8080").rstrip("/"),
    "qbit_user": env("QBIT_USER", ""),
    "qbit_password": env("QBIT_PASSWORD", ""),
    "sonarr_url": env("SONARR_URL", "").rstrip("/"),
    "sonarr_key": env("SONARR_API_KEY", ""),
    "radarr_url": env("RADARR_URL", "").rstrip("/"),
    "radarr_key": env("RADARR_API_KEY", ""),
}

# Editable settings: (default, kind, label, help). kind = a list of choices, "bool", "text", "int:low:high" or
# "float:low:high". save_settings() checks what the page sends; a default that comes from the environment is not
# checked here.
SETTINGS = {
    "mode": (env("LEANARR_MODE", "report"), ["report", "shrink"], "Mode",
             "report = only list what would be shrunk; shrink = really do it"),
    "window": (env("LEANARR_WINDOW", "01:00-09:00"), "text", "Local worker hours",
               "HH:MM-HH:MM (local time), 'always' or 'never'. The CPU worker on this server only runs inside it."),
    "remote_window": (env("LEANARR_REMOTE_WINDOW", "always"), "text", "Remote worker hours",
                      "When remote workers (GPU PC) may take jobs: HH:MM-HH:MM, 'always' or 'never'."),
    "local_worker": (env("LEANARR_LOCAL_WORKER", "true"), "bool", "Use this server's CPU",
                     "Encode with libx265 on this server (lowest priority) in the window above."),
    "x265_crf": (env("LEANARR_CRF", "22"), "int:0:51", "x265 quality (CRF)",
                 "Lower = better quality, bigger file. 22 = old Tdarr setting; 24-26 = smaller."),
    "x265_preset": (env("LEANARR_PRESET", "slow"),
                    ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"],
                    "x265 speed preset", "Slower = smaller at the same quality, much more CPU time."),
    "x265_extra": ("", "text", "x265 extra ffmpeg options", "Added after the x265 options, e.g. -tune grain"),
    "nvenc_cq": (env("LEANARR_NVENC_CQ", "24"), "int:0:51", "NVENC quality (CQ)",
                 "For GPU workers (NVIDIA). Lower = better quality, bigger file."),
    "nvenc_preset": (env("LEANARR_NVENC_PRESET", "p7"), ["p1", "p2", "p3", "p4", "p5", "p6", "p7"],
                     "NVENC preset", "p7 = slowest/best. Even p7 is many times faster than x265 on a CPU."),
    "nvenc_extra": ("-tune hq -rc vbr -b:v 0 -spatial-aq 1 -temporal-aq 1 -rc-lookahead 32 -bf 4 -b_ref_mode middle",
                    "text", "NVENC extra ffmpeg options", "Defaults suit RTX 20/30/40 cards."),
    "min_saving": (env("LEANARR_MIN_SAVING", "0.10"), "float:0:0.9", "Minimum saving",
                   "Keep a result only if at least this much smaller (0.10 = 10%)."),
    "min_share": (env("LEANARR_MIN_SHARE", "0.33"), "float:0:0.9", "Bitrate floor (share of the original)",
                  "1080p/720p: the new picture never goes below this share of the original's video bitrate (0.33 = a "
                  "third; 0 = off). A result under it is thrown away and the file is encoded again at a higher quality "
                  "(lower CQ/CRF); if even that can't reach the floor, the original stays."),
    "min_size_mb": (env("LEANARR_MIN_SIZE_MB", "200"), "int:0:100000", "Ignore files smaller than (MB)", ""),
    "skip_codecs": ("hevc,av1,vp9", "text", "Never re-encode these codecs", "Comma-separated ffprobe codec names."),
    "ignore_groups": (env("LEANARR_IGNORE_GROUPS", ""), "text", "Ignore these release groups",
                      "Comma-separated, e.g. GroupA,GroupB. A file whose name ends in -GroupA is never changed: no "
                      "shrink, no 4K encode, no audio step. Only the end of the file name counts. Capitals and a "
                      "trailing sign (GroupA+) make no difference."),
    "skip_hdr": ("true", "bool", "Skip HDR10 / HLG / Dolby Vision", "Re-encoding can lose HDR/DV metadata."),
    "qbit_protection": ("true", "bool", "Protect files used by torrents (qBittorrent check)",
                        "STRONGLY recommended. Off = files that are still seeding can be replaced, which breaks "
                        "those torrents (hit & runs on private trackers)."),
    "release_seeds": (env("LEANARR_RELEASE_SEEDS", "false"), "bool", "Release finished seeds",
                      "Remove stopped torrents that met their tracker's seeding rule from qBittorrent "
                      "(files kept), so their files can be shrunk. Runs on every scan, in report mode too "
                      "(it never touches files on disk)."),
    "lease_hours": ("12", "int:1:168", "Remote job timeout (hours)",
                    "A remote job that doesn't report back in time goes back into the queue."),
    "dolby_mode": (env("LEANARR_DOLBY_MODE", "off"), ["off", "report", "add"], "Dolby track for DTS-only files",
                   "Many TVs' built-in apps can't play DTS (silence, or the server has to transcode). 'add' writes a "
                   "Dolby track made from the DTS track as the first, default audio track; the DTS track(s) stay in "
                   "the file. Only MKV files with DTS and no Dolby (AC-3 / E-AC-3 / TrueHD) track, never a file a "
                   "torrent uses. Longest files first (movies before episodes). 'report' only counts them. "
                   "Independent of the shrink mode."),
    "dolby_codec": (env("LEANARR_DOLBY_CODEC", "eac3"), ["eac3", "ac3"], "Dolby track format",
                    "eac3 = Dolby Digital Plus, ac3 = Dolby Digital (oldest, plays on everything). Max 5.1 channels."),
    "dolby_bitrate": (env("LEANARR_DOLBY_BITRATE", "640k"), ["384k", "448k", "640k"], "Dolby track bitrate", ""),
    "dolby_window": (env("LEANARR_DOLBY_WINDOW", "always"), "text", "Audio track hours",
                     "HH:MM-HH:MM, 'always' or 'never'. When the audio step (Dolby track, removing tracks) may rewrite "
                     "files. Each file is rewritten once (disk-heavy, light on CPU)."),
    "audio_languages": (env("LEANARR_AUDIO_LANGUAGES", ""), "text", "Audio languages to keep",
                        "Comma-separated ISO 639-2 codes, e.g. eng. Other-language audio tracks are removed from MKV "
                        "files. A file with none of these languages keeps its original language (the default track's). "
                        "Tracks without a language tag always stay. Empty = keep every language."),
    "drop_commentary": (env("LEANARR_DROP_COMMENTARY", "false"), "bool", "Remove commentary tracks",
                        "Remove audio and subtitle tracks marked or titled as commentary from MKV files. A file is never "
                        "left without audio."),
    "uhd_mode": (env("LEANARR_UHD_MODE", "off"), ["off", "report", "shrink"], "4K mode",
                 "4K files are normally left alone (already HEVC). 'shrink' re-encodes 4K files above the bitrate "
                 "below with x265 (on this server and/or a 4K worker PC), keeping HDR10 / Dolby Vision, and keeps a "
                 "result only if its measured picture quality (VMAF) reaches the target. 'report' only lists them."),
    "uhd_local": (env("LEANARR_UHD_LOCAL", "true"), "bool", "4K: encode on this server too",
                  "Off = only 4K worker PCs (worker kind 'uhd') do the heavy part: test samples, quality measurement "
                  "and the encode. This server then only does the light steps (seeding checks, Dolby Vision data, "
                  "putting audio/subtitles back, the safe replace)."),
    "uhd_min_mbps": (env("LEANARR_UHD_MIN_MBPS", "30"), "int:5:200", "4K: only files above (Mbps)",
                     "Remux / Blu-ray size. Streaming rips (13-30 Mbps) are already compressed; a second pass "
                     "saves little and is where visible loss starts."),
    "uhd_vmaf": (env("LEANARR_UHD_VMAF", "95"), "float:80:100", "4K: minimum quality (VMAF 4K)",
                 "95 = no visible difference for most people on a TV. Checked on test samples before the encode "
                 "and again on the finished file; below it the original stays."),
    "uhd_min_share": (env("LEANARR_UHD_MIN_SHARE", "0.33"), "float:0:0.9", "4K: bitrate floor (share of the original)",
                      "The new picture never goes below this share of the original's video bitrate (0.33 = a third; "
                      "0 = off). When the quality target is met at a lower bitrate, Leanarr lowers the CRF until the "
                      "samples reach the floor; a finished file under it is not used and the original stays."),
    "uhd_crf_start": (env("LEANARR_UHD_CRF_START", "20"), "int:10:30", "4K: first x265 CRF to try",
                      "Leanarr tries this, then 2 lower (better) at a time down to the minimum, until the samples "
                      "reach the quality target."),
    "uhd_crf_min": (env("LEANARR_UHD_CRF_MIN", "14"), "int:8:30", "4K: lowest x265 CRF", ""),
    "uhd_preset": (env("LEANARR_UHD_PRESET", "slow"), ["medium", "slow", "slower"], "4K: x265 speed preset",
                   "slow on a 16-core CPU: roughly a day per movie."),
    "uhd_x265_params": (env("LEANARR_UHD_X265_PARAMS", "aq-mode=3:no-sao=1"), "text", "4K: extra x265 params",
                        "Colon-separated, added to -x265-params. aq-mode=3 helps dark scenes, no-sao keeps grain."),
    "uhd_min_saving": (env("LEANARR_UHD_MIN_SAVING", "0.25"), "float:0:0.9", "4K: minimum saving",
                       "Skip the full encode if the samples say it saves less than this (0.25 = 25%)."),
    "uhd_window": (env("LEANARR_UHD_WINDOW", "always"), "text", "4K encode hours",
                   "HH:MM-HH:MM, 'always' or 'never'. When a 4K encode may START (a running one finishes)."),
    "library_order": (env("LEANARR_LIBRARY_ORDER", ""), "text", "Library order",
                      "Finish these libraries first, in this order, comma-separated (e.g. /media/movies,/media/tv). "
                      "Inside a library, and when empty: biggest saving first."),
}
# --- Fixed limits ---
DOLBY_CODECS = ("ac3", "eac3", "truehd")
UHD_WIDTH = 3000
UHD_LEASE = 3 * 24 * 3600   # 4K worker jobs; every progress report extends it
UHD_MIN_WORKER = (0, 7, 1)  # first worker version that knows the bitrate floor
UHD_FLOOR_CRF = 4           # lowest CRF the bitrate floor may push a 4K encode to
FLOOR_MIN_Q = 10            # 1080p/720p: lowest CQ/CRF the bitrate floor may push an encode to
FLOOR_MAX_STEP = 4          # 1080p/720p: at most this many CQ/CRF steps lower per retry
FLOOR_STEP_GAIN = 1.12      # rough bitrate gain per CQ/CRF step lower (used to size the retry step)


# "0.7.1" -> (0, 7, 1). Anything unreadable becomes (0,), which counts as older than every real version.
def version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except ValueError:
        return (0,)


def next_uhd_crf(crf, scores, mbps, plan):
    """CRF search step for 4K samples: (chosen_crf, next_crf, why_not). The quality target is tried from crf_start
    down to crf_min in steps of 2; once it is met, a sample bitrate under the floor jumps the CRF down by the
    estimated amount (x265: about 6 CRF = twice the bitrate; at most 4 per step so it does not overshoot far),
    as far as UHD_FLOOR_CRF."""
    floor = plan.get("floor_mbps") or 0
    if min(scores) < plan["vmaf"]:
        nxt = crf - 2
        return None, (nxt if nxt >= min(plan["crf_min"], crf) else None), \
            f"quality target VMAF {plan['vmaf']:g} not reached even at CRF {crf}"
    if mbps >= floor:
        return crf, None, None
    nxt = max(UHD_FLOOR_CRF, crf - min(4, max(1, math.ceil(6 * math.log2(floor / max(mbps, 0.1))))))
    return None, (nxt if nxt < crf else None), \
        f"bitrate floor {floor:.0f} Mbps not reached even at CRF {crf} (~{mbps:.0f} Mbps)"
# --- File names, codecs and seeding rules ---
VMAF_MODEL = env("LEANARR_VMAF_MODEL", "/opt/vmaf/vmaf_4k_v0.6.1.json")
COMMENTARY = re.compile(r"(?i)comment")

VIDEO_EXT = re.compile(r"(?i)\.(mkv|mp4|m4v|avi|mov|wmv|mpg|mpeg|ts|m2ts|vob|flv|webm)$")
# Samples and bonus material are never touched.
SKIP_PATH = re.compile(r"(?i)(^|/)(sample|samples|extras|featurettes|behind the scenes|trailers|other)(/|$)"
                       r"|[ ._-]sample[ ._-]|/sample\.[^/]+$")
# Rough share of the size that HEVC saves per old codec. Only used to sort the queue and for the estimates on the page;
# the real saving is measured by verify().
EST_SAVING = {"h264": 0.45, "mpeg2video": 0.65, "vc1": 0.6, "mpeg4": 0.5, "msmpeg4v3": 0.55,
              "wmv3": 0.55, "mpeg1video": 0.6, "theora": 0.5}
H = 3600
# Seeding rules for "release finished seeds", one entry per tracker, read from seed_rules.json next to the
# database (see seed_rules.example.json). No file = no rules = Leanarr never releases a torrent.
#   {"MyTracker": {"hosts": ["tracker.example.org"], "ratio": 1.0, "single_hours": 48, "pack_hours": 144}}
# Read once at start. A broken seed_rules.json stops the app with an error instead of guessing a rule.
def load_seed_rules():
    path = env("LEANARR_SEED_RULES", os.path.join(os.path.dirname(CONFIG["db"]) or ".", "seed_rules.json"))
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    return {name: {"hosts": tuple(r["hosts"]), "ratio": float(r["ratio"]),
                   "single": float(r["single_hours"]) * H, "pack": float(r.get("pack_hours", r["single_hours"])) * H}
            for name, r in raw.items()}


SEED_RULES = load_seed_rules()
# Held while picking a job and marking it taken, so two workers never get the same file.
CLAIM_LOCK = threading.Lock()


# ------------------------------------------------------------------ db + settings
# One short-lived connection per use: several threads work at the same time and sqlite connections cannot be shared.
def db():
    c = sqlite3.connect(CONFIG["db"], timeout=60)
    c.row_factory = sqlite3.Row
    return c


# Creates missing tables and columns. Only ever adds, so an existing database keeps working after an update.
# files.status (the shrink):
#   candidate = waiting for a worker         working = a worker has it until lease_until
#   protected = a torrent uses it            done = replaced by a smaller file
#   skip = nothing to do                     kept = tried, the original is the better choice
#   too-small-gain = tried, saves too little failed = something went wrong (reason and error say what)
# files.audio_status (the audio step, separate): candidate, working, protected, done, skip, failed, and
#   wait = try again after the next scan.
def init_db():
    os.makedirs(os.path.dirname(CONFIG["db"]) or ".", exist_ok=True)
    with db() as c:
        c.executescript("""
        pragma journal_mode=wal;
        create table if not exists files (
            path text primary key, size integer, mtime real, probed_at real,
            vcodec text, width integer, height integer, pix_fmt text, hdr text,
            duration real, audio_n integer, sub_n integer,
            status text, reason text, est_saving integer,
            new_path text, new_size integer, done_at real, error text);
        create index if not exists files_status on files(status);
        create table if not exists events (id integer primary key, ts real, msg text);
        create table if not exists settings (key text primary key, value text);
        create table if not exists workers (name text primary key, kind text, version text, addr text,
                                            last_seen real, note text);
        -- web login (0.8.0): one row; the primary key makes "the first person to set it wins" atomic
        create table if not exists login (id integer primary key check (id = 1), user text not null,
                                          pw_hash text not null, session_key text not null, created_at real);
        """)
        cols = {r[1] for r in c.execute("pragma table_info(files)")}
        for col, typ in (("worker", "text"), ("lease_until", "real"), ("layout_ok", "integer"),
                         ("acodecs", "text"), ("audio_status", "text"), ("audio_reason", "text"),
                         ("atracks", "text"), ("dv_profile", "integer"), ("uhd", "integer"),
                         ("q_drop", "integer")):
            if col not in cols:
                c.execute(f"alter table files add column {col} {typ}")


# Current value of one editable setting: what the settings page saved, else the default from the environment.
def S(key):
    with db() as c:
        r = c.execute("select value from settings where key=?", (key,)).fetchone()
    return r["value"] if r else SETTINGS[key][0]


def S_bool(key):
    return str(S(key)).lower() in ("true", "1", "yes", "on")


# Stops a look-alike host name from getting another tracker's (shorter) seeding rule. (untested)
def host_match(host, rule_host):
    """True if host is rule_host or a sub-domain of it (never just a name that ends the same)."""
    host, rule_host = host.lower().rstrip("."), rule_host.lower().rstrip(".")
    return host == rule_host or host.endswith("." + rule_host)


# Encoder options the "extra options" settings may use. Each takes exactly one value. Anything else (inputs,
# outputs, filters, -attach, -dump_attachment, ...) is refused, so a setting can never read or write other files.
# Keep this list equal to EXTRA_OPTIONS in leanarr_worker.py (the worker checks again before it runs ffmpeg).
# (untested: only the x265 file options below have tests)
EXTRA_OPTIONS = {
    "-tune", "-rc", "-b:v", "-maxrate", "-minrate", "-bufsize", "-spatial-aq", "-temporal-aq", "-aq-strength",
    "-rc-lookahead", "-bf", "-b_ref_mode", "-refs", "-g", "-keyint_min", "-multipass", "-qmin", "-qmax",
    "-nonref_p", "-weighted_pred", "-profile:v", "-level", "-tier", "-x265-params",
}
# x265-params keys that name files; refused along with any value containing a path character
# Proven: tests/test_audit_20261209.py X265FileOptions.test_every_copy_refuses_file_options and
# test_both_copies_share_one_list
X265_FILE_KEYS = ("csv", "analysis", "qpfile", "zonefile", "scaling-list", "lambda-file", "recon", "dolby-vision-rpu",
                  "dhdr10-info", "film-grain", "aom-film-grain", "stats", "abr-ladder", "nalu-file")


def x265_key(item):
    """One x265-params entry's key the way x265 reads it: quotes and a leading '--' dropped, '_' = '-', any case,
    a 'no-' prefix removed (Claude audit 2026-12-09: '--csv=x', 'lambda_file=x', "'csv'=x" got past the plain match)."""
    key = item.split("=", 1)[0].strip().strip("'\"").lstrip("-").replace("_", "-").lower()
    return key[3:] if key.startswith("no-") else key


def x265_file_key(text):
    """True if any entry of a colon-separated x265 parameter list names an option that reads or writes a file, or the
    list contains quotes or backslashes (ffmpeg's option parser would rewrite it before x265 sees it).
    Each entry is parsed on its own (key[=value]); before 2026-12-09 a flag without '=' shifted the check past it."""
    text = text or ""
    return any(c in text for c in "'\"\\") or any(x265_key(i).startswith(X265_FILE_KEYS) for i in text.split(":"))


# Checked when the setting is saved, before use, and again by the worker.
def extra_problem(text):
    """None if the extra ffmpeg options are safe to use, else why not."""
    try:
        words = shlex.split(text or "")
    except ValueError:
        return "unbalanced quotes"
    if len(words) % 2:
        return "every option needs exactly one value"
    for opt, val in zip(words[::2], words[1::2]):
        if opt not in EXTRA_OPTIONS:
            return f"option {opt} is not allowed (allowed: {' '.join(sorted(EXTRA_OPTIONS))})"
        if val.startswith("-") and not re.fullmatch(r"-\d+(\.\d+)?", val):
            return f"{opt} needs a value"
        if any(ch in val for ch in "/\\\n\r\0"):
            return f"{opt}: value must not contain a path"
        if opt == "-x265-params" and x265_file_key(val):
            return "-x265-params: options that read or write files are not allowed"
    return None


def x265_params_problem(text):
    """None if a colon-separated x265 parameter list is safe to pass on, else why not (no files, no paths)."""
    text = text or ""
    if not re.fullmatch(r"[A-Za-z0-9=:,.()_+-]*", text):
        return "only letters, digits and = : , . ( ) _ + - are allowed"
    if x265_file_key(text):
        return "options that read or write files are not allowed"
    return None


def checked_extra(key):
    """The setting's text if it passes extra_problem(), else empty (sent to remote workers)."""
    return "" if extra_problem(S(key)) else (S(key) or "")


def safe_extra(text):
    """The extra options as an argument list, or none at all if they fail the check."""
    problem = extra_problem(text)
    if problem:
        log(f"extra encoder options ignored ({problem})")
        return []
    return shlex.split(text or "")


# Prints a line and stores it for "Recent activity" on the status page. A database problem never stops the caller.
def log(msg):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)
    try:
        with db() as c:
            c.execute("insert into events(ts, msg) values (?, ?)", (time.time(), msg))
    except Exception:
        pass


def gb(x):
    return f"{(x or 0) / 1e9:,.1f} GB"


# ------------------------------------------------------------------ probing + classification
# Facts about a media file as ffprobe reports them. Raises if the file cannot be read.
def ffprobe(path):
    out = run_child(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                         capture_output=True, text=True, timeout=300)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:300] or "ffprobe failed")
    return json.loads(out.stdout)


# The real picture track: cover art also counts as a video track in ffprobe, so it is left out.
def main_video(info):
    vids = [s for s in info.get("streams", []) if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")]
    return vids[0] if vids else None


# "Dolby Vision", "HDR10", "HLG" or "" (normal picture).
def hdr_kind(v):
    tags = (v.get("codec_tag_string") or "").lower()
    side = " ".join(str(sd.get("side_data_type", "")) for sd in v.get("side_data_list") or []).lower()
    if "dovi" in side or "dolby vision" in side or tags in ("dvh1", "dvhe", "dva1", "dvav"):
        return "Dolby Vision"
    if v.get("color_transfer") == "smpte2084":
        return "HDR10"
    if v.get("color_transfer") == "arib-std-b67":
        return "HLG"
    return ""


def group_list(text):
    """The 'ignore release groups' setting as lowercase names, without signs around them (-GroupA+ -> groupa)."""
    names = (re.sub(r"^[\W_]+|[\W_]+$", "", x).lower() for x in str(text).split(","))
    return [x for x in names if x]


# Proven: tests/test_ignore_groups.py IgnoreGroupsTest.test_name_matching.
def ignored_group(path):
    """The ignored release group this file name ends in (Movie.2020.1080p-GroupA+.mkv -> groupa), or None.
    Compared with the end of the name, not split at the last '-', because some group names contain a '-'."""
    groups = group_list(S("ignore_groups"))
    if not groups:
        return None
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    stem = re.sub(r"(\s*\[[^\]]*\])+$", "", stem)   # tags some sites add after the group: -GroupA[site]
    stem = re.sub(r"[\W_]+$", "", stem)
    return next((g for g in groups if stem.endswith("-" + g)), None)


# The order matters: facts that make a file unusable first, then 4K (its own rules), then codec and HDR.
# "Unusual stream layout" is skipped because the encoders replace the first video track, which would be the cover art.
# Changed "ignore release groups" settings reach the queue through here.
# Proven: tests/test_ignore_groups.py IgnoreGroupsTest.test_save_applies_to_queue_and_back.
def decide(f, size, path):
    """(status, reason, est_saving, uhd) from stored facts + current settings (a settings change needs no re-probe).
    f: vcodec, hdr, duration, layout_ok, width, dv_profile (a probe_fields() dict or a files row)."""
    group = ignored_group(path)
    if group:
        return "skip", f"release group {group} is ignored", 0, 0
    if size < int(S("min_size_mb")) * 1024 * 1024:   # here and not in scan(), so a changed setting reaches known files too
        return "skip", f"smaller than {S('min_size_mb')} MB", 0, 0
    vcodec, hdr, duration = f["vcodec"], f["hdr"], f["duration"]
    layout_ok = 1 if f["layout_ok"] is None else f["layout_ok"]
    if not vcodec:
        return "skip", "no video stream", 0, 0
    if not duration:
        return "skip", "unknown duration", 0, 0
    if not layout_ok:
        return "skip", "unusual stream layout (cover art before the video)", 0, 0
    if (f["width"] or 0) >= UHD_WIDTH:
        return decide_uhd(f, size)
    skip_codecs = {x.strip() for x in S("skip_codecs").split(",") if x.strip()}
    if vcodec in skip_codecs:
        return "skip", f"already {vcodec}", 0, 0
    if hdr and S_bool("skip_hdr"):
        return "skip", f"{hdr} (kept as is)", 0, 0
    return "candidate", f"{vcodec} -> hevc", int(size * EST_SAVING.get(vcodec, 0.4)), 0


def decide_uhd(f, size):
    """4K: only the 4K mode may re-encode, only above the bitrate floor, never Dolby Vision profile 5."""
    mbps = size * 8 / f["duration"] / 1e6
    if S("uhd_mode") == "off":
        return "skip", "4K (4K mode off)", 0, 0
    if mbps < int(S("uhd_min_mbps")):
        return "skip", f"4K below {S('uhd_min_mbps')} Mbps (kept as is)", 0, 0
    if f["dv_profile"] == 5:
        return "skip", "4K Dolby Vision profile 5 (kept as is)", 0, 0
    if f["hdr"] == "HLG":
        return "skip", "4K HLG (kept as is)", 0, 0
    est = int(size * max(0.0, 1 - 28 / mbps))   # finished 4K encodes land around 20-35 Mbps
    return "candidate", f"4K {mbps:.0f} Mbps {f['hdr'] or 'SDR'} -> x265 (quality-checked)", est, 1


# The ffprobe answer cut down to the columns of the files table.
def probe_fields(info):
    v = main_video(info)
    streams = info.get("streams", [])
    first_video = next((s for s in streams if s.get("codec_type") == "video"), None)
    try:
        duration = float((info.get("format") or {}).get("duration") or 0) or None
    except ValueError:
        duration = None
    return {"vcodec": v.get("codec_name") if v else None, "width": v.get("width") if v else None,
            "height": v.get("height") if v else None, "pix_fmt": v.get("pix_fmt") if v else None,
            "hdr": hdr_kind(v) if v else "", "duration": duration,
            "audio_n": sum(1 for s in streams if s.get("codec_type") == "audio"),
            "sub_n": sum(1 for s in streams if s.get("codec_type") == "subtitle"),
            "layout_ok": 1 if (v is not None and first_video is v) else 0,
            "acodecs": ",".join(s.get("codec_name") or "?" for s in streams if s.get("codec_type") == "audio"),
            "atracks": json.dumps(track_facts(streams)), "dv_profile": dv_profile(v) if v else None}


def dv_profile(v):
    for sd in v.get("side_data_list") or []:
        if "dv_profile" in sd:
            return int(sd["dv_profile"])
    return None


def track_facts(streams):
    """Audio + subtitle tracks in file order, with what the audio step needs (stored as JSON in 'atracks')."""
    out = []
    for s in streams:
        if s.get("codec_type") not in ("audio", "subtitle"):
            continue
        disp, tags = s.get("disposition") or {}, s.get("tags") or {}
        out.append({"t": s["codec_type"][0], "codec": s.get("codec_name") or "?",
                    "lang": (tags.get("language") or tags.get("LANGUAGE") or "und").lower(),
                    "ch": int(s.get("channels") or 0), "title": tags.get("title") or tags.get("TITLE") or "",
                    "comment": bool(disp.get("comment")), "default": bool(disp.get("default"))})
    return out


def is_commentary(t):
    return t["comment"] or bool(COMMENTARY.search(t["title"]))


# The same language has several codes: a file may say "jpn" while the setting says "ja". Both sides are brought to one code,
# because a language that is not recognised would have its tracks removed. For codes not listed here the start decides (af = afr).
# Proven: tests/test_fixes_097.py LanguageTest.
LANG_GROUPS = ("en eng", "ja jpn", "es spa", "de ger deu", "fr fre fra", "it ita", "pt por", "nl dut nld", "sv swe", "no nor nob nno nb nn",
               "da dan", "fi fin", "is ice isl", "pl pol", "cs cze ces", "sk slo slk", "hu hun", "ro rum ron", "bg bul", "el gre ell",
               "ru rus", "uk ukr", "tr tur", "ar ara", "he heb", "fa per fas", "hi hin", "ta tam", "te tel", "th tha", "vi vie",
               "id ind", "ms may msa", "ko kor", "zh chi zho", "hr hrv", "sr srp", "sl slv", "et est", "lv lav", "lt lit",
               "ca cat", "eu baq eus", "gl glg", "cy wel cym", "ga gle", "la lat", "bn ben", "ur urd", "ml mal", "mr mar", "kn kan", "pa pan",
               "gu guj", "af afr", "be bel", "kk kaz", "uz uzb", "az aze", "sw swa", "am amh", "ne nep", "si sin", "lo lao", "mn mon",
               "bs bos", "mt mlt", "hy arm hye", "ka geo kat", "mk mac mkd", "sq alb sqi", "km khm", "my bur mya", "tl tgl fil")
LANG_KEY = {code: g.split()[0] for g in LANG_GROUPS for code in g.split()}


def lang_in(lang, wanted):
    if lang in ("cmn", "yue") and wanted & {"zh", "chi", "zho"}:   # "Chinese" covers both; Mandarin and Cantonese are not each other
        return True
    if lang in ("zh", "chi", "zho") and "cmn" in wanted:
        return True
    if lang in LANG_KEY:
        return LANG_KEY[lang] in {LANG_KEY.get(w, w) for w in wanted}
    return any(lang == w or (min(len(lang), len(w)) == 2 and (w.startswith(lang) or lang.startswith(w))) for w in wanted if w not in LANG_KEY)


def audio_work_enabled():
    return S("dolby_mode") == "add" or S_bool("drop_commentary") or bool(S("audio_languages").strip())


# The rules of the audio step. A file never loses all its audio: if every track is commentary, or none has a wanted
# language, tracks are kept. (untested)
def audio_plan(path, tracks, allow_dolby):
    """What the audio step would change in one file: (plan, reason). plan is None when nothing changes.
    plan = {keep_a: audio indexes kept (in order), keep_s: subtitle indexes kept, dolby_src: audio index or None}"""
    group = ignored_group(path)
    if group:
        return None, f"release group {group} is ignored"
    if not path.lower().endswith(".mkv"):
        return None, "not MKV"
    auds = [t for t in tracks if t["t"] == "a"]
    subs = [t for t in tracks if t["t"] == "s"]
    if not auds:
        return None, "no audio track"
    drop_comm = S_bool("drop_commentary")
    keep = [i for i, t in enumerate(auds) if not (drop_comm and is_commentary(t))] or list(range(len(auds)))
    wanted = {x.strip().lower() for x in S("audio_languages").split(",") if x.strip()}
    if wanted:
        if any(auds[i]["lang"] != "und" and lang_in(auds[i]["lang"], wanted) for i in keep):
            keep = [i for i in keep if auds[i]["lang"] == "und" or lang_in(auds[i]["lang"], wanted)]
        else:   # none of the wanted languages: keep the original language (the default track's), unless unknown
            orig = auds[next((i for i in keep if auds[i]["default"]), keep[0])]["lang"]
            if orig != "und":
                keep = [i for i in keep if auds[i]["lang"] in (orig, "und")]
    keep_s = [j for j, t in enumerate(subs) if not (drop_comm and is_commentary(t))]
    dolby_src = None
    if allow_dolby:
        dts = [i for i in keep if auds[i]["codec"] == "dts"]
        if dts:
            src = next((i for i in dts if auds[i]["default"]), max(dts, key=lambda i: auds[i]["ch"]))
            need = min(auds[src]["ch"] or 6, 6)
            # a Dolby track with fewer channels (e.g. stereo next to 5.1 DTS) does not count as a replacement
            if not any(auds[i]["codec"] in DOLBY_CODECS and auds[i]["ch"] >= need for i in keep):
                dolby_src = src
    parts = []
    drop_a = [auds[i] for i in range(len(auds)) if i not in keep]
    if drop_a:
        n_c = sum(1 for t in drop_a if is_commentary(t))
        parts.append(f"remove {len(drop_a)} audio ({n_c} commentary, {len(drop_a) - n_c} other language)")
    if len(keep_s) < len(subs):
        parts.append(f"remove {len(subs) - len(keep_s)} commentary subtitle(s)")
    if dolby_src is not None:
        parts.append("add Dolby track from DTS")
    if not parts:
        return None, "nothing to change"
    return {"keep_a": keep, "keep_s": keep_s, "dolby_src": dolby_src}, "; ".join(parts)


# 'report' mode also counts as wanting a Dolby track here, so the page can count the files; current_plan() only adds one
# in 'add' mode.
def audio_decide(path, atracks):
    """(audio_status, reason) for the audio step, from stored facts."""
    if not atracks:
        return "skip", "audio tracks not read yet"
    plan, reason = audio_plan(path, json.loads(atracks), S("dolby_mode") != "off")
    return ("candidate" if plan else "skip"), reason


def audio_reclassify(c, rows):
    """Re-decide the audio step for stored rows (settings changed, or a wait/protected file is free again)."""
    for r in rows:
        st, reason = audio_decide(r["path"], r["atracks"])
        if st == "skip" and r["audio_status"] == "done":
            continue   # nothing more to do; keep the 'done' record
        c.execute("update files set audio_status=?, audio_reason=? where path=?", (st, reason, r["path"]))


def reclassify_all():
    """Apply changed settings to everything already probed (no re-probe needed)."""
    with db() as c:
        rows = c.execute("select path, size, vcodec, hdr, duration, layout_ok, width, dv_profile, reason from files "
                         "where status in ('candidate','skip') and vcodec is not null").fetchall()
        for r in rows:
            # decided by the scan, not by decide(): leave as they are
            if r["reason"] and r["reason"].startswith(("sample/extras", "probe failed", "4K: already re-encoded")):
                continue
            st, reason, est, uhd = decide(r, r["size"], r["path"])
            c.execute("update files set status=?, reason=?, est_saving=?, uhd=? where path=?", (st, reason, est, uhd, r["path"]))
        audio_reclassify(c, c.execute("select path, atracks, audio_status from files where atracks is not null "
                                      "and audio_status in ('candidate','skip','done')").fetchall())


# ------------------------------------------------------------------ qBittorrent
# Small client for the qBittorrent web API. Every problem raises, so callers can treat "don't know" as "in use".
# The Referer header is needed for qBittorrent's own cross-site check. Without QBIT_PASSWORD it does not sign in.
class Qbit:
    def __init__(self):
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.logged_in = False

    def _req(self, path, data=None, status=False):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        r = urllib.request.Request(CONFIG["qbit_url"] + path, data=body, headers={"Referer": CONFIG["qbit_url"]})
        with self.op.open(r, timeout=60) as resp:
            text = resp.read().decode("utf-8", "replace")
            return (resp.status, text) if status else text

    def login(self):
        if not self.logged_in and CONFIG["qbit_password"]:
            # qBittorrent <5: 200 "Ok."; 5.x: 204 with an empty body. "Fails." = wrong login.
            code, text = self._req("/api/v2/auth/login",
                                   {"username": CONFIG["qbit_user"], "password": CONFIG["qbit_password"]}, status=True)
            if code not in (200, 204) or text.strip() == "Fails.":
                raise RuntimeError(f"qBittorrent login failed (HTTP {code})")
        self.logged_in = True

    def get(self, path):
        self.login()
        return json.loads(self._req(path))

    def post(self, path, data):
        self.login()
        return self._req(path, data)


# The heart of the seeding protection: a torrent whose files cannot be listed is an error, not "no files". (untested)
def torrent_files():
    """Every file path any torrent uses. Raises on any problem (callers fail closed).
    Returns an empty set when the qBittorrent check is switched off in the settings."""
    if not S_bool("qbit_protection"):
        return set()
    qb = Qbit()
    paths = set()
    for t in qb.get("/api/v2/torrents/info"):
        save = t.get("save_path")
        if not save:
            raise RuntimeError(f"torrent without save path: {t.get('name')}")
        files = qb.get("/api/v2/torrents/files?hash=" + t["hash"])
        if not files:
            raise RuntimeError(f"torrent without file list: {t.get('name')}")
        for f in files:
            paths.add(os.path.normpath(os.path.join(save, f["name"])))
    return paths


# One question for every place that is about to touch a library file. A file with a second name (hard link) is left alone as
# well: a torrent may use it under a path that is not visible here, and replacing one name would use MORE space, not less.
# Proven: tests/test_fixes_097.py HardLinkTest.
HARD_LINKED = "hard-linked (another name for the same file exists; delete that one to free it)"


def in_use(path):
    """None if no torrent uses this file and it has no second name, else the reason. Raises like torrent_files()."""
    if os.path.normpath(path) in torrent_files():
        return "used by a torrent"
    try:
        return HARD_LINKED if os.stat(path).st_nlink > 1 else None
    except OSError as e:   # its own words: the callers report every other error as a qBittorrent problem
        return f"not readable ({e.strerror})"


# Removes finished torrents from qBittorrent so their files may be shrunk. Only torrents that are complete, stopped, and on
# a tracker with a rule in seed_rules.json, once the ratio or the seeding time is reached. The files on disk always stay
# (deleteFiles=false), so a library file that is hard-linked to the download stays protected until that copy is deleted. (untested) With "Release finished seeds" off it only logs what it would remove.
def release_finished_seeds():
    if not SEED_RULES:   # nothing to check, so an unreachable qBittorrent is no reason to scan again in 5 minutes
        return
    qb = Qbit()
    for t in qb.get("/api/v2/torrents/info"):
        if t.get("state") not in ("stoppedUP", "pausedUP") or t.get("progress", 0) < 1:
            continue
        hosts = [urllib.parse.urlparse(x["url"]).hostname or "" for x in qb.get("/api/v2/torrents/trackers?hash=" + t["hash"])
                 if not x["url"].startswith("**")]
        name, rule = next(((n, r) for n, r in SEED_RULES.items() if any(host_match(h, rh) for h in hosts for rh in r["hosts"])), (None, None))
        if not rule:
            continue
        videos = [f for f in qb.get("/api/v2/torrents/files?hash=" + t["hash"]) if VIDEO_EXT.search(f["name"])]
        need = rule["pack"] if len(videos) > 1 else rule["single"]
        if t.get("ratio", 0) >= rule["ratio"] or t.get("seeding_time", 0) >= need:
            if S_bool("release_seeds"):
                qb.post("/api/v2/torrents/delete", {"hashes": t["hash"], "deleteFiles": "false"})
                log(f"RELEASED (seeding rule met, files kept): [{name}] {t['name']}")
            else:
                log(f"would release (seeding rule met): [{name}] {t['name']}")


# ------------------------------------------------------------------ scan + report
# Results of precheck(), finalize() and uhd_encode() that say "not now" rather than "no": the next scan decides these files again.
# "file gone" too: a library that was not mounted for a while (a file that is really gone loses its row in the same scan).
TRY_AGAIN = ("skip: too new", "skip: changed", "skip: original changed", "skip: not enough scratch space", "skip: file gone")


# Walks the libraries and brings the files table up to date: probe new and changed files, decide what to do with them,
# mark everything a torrent uses as protected. It changes no media file. ffprobe only runs on new or changed files.
def scan():
    start, seen, probed = time.time(), 0, 0
    try:
        protected, qbit_ok = torrent_files(), True
    except Exception as e:
        protected, qbit_ok = set(), False
        log(f"qBittorrent not reachable ({e}): every file counts as protected this scan (fail-closed)")
    with db() as c:
        c.execute("update files set status='candidate', worker=null, lease_until=null "
                  "where status='working' and lease_until < ?", (time.time(),))
        audio_reclassify(c, c.execute("select path, atracks, audio_status from files where audio_status='wait'").fetchall())
        # skipped for a passing reason (too new, changed, no scratch space): decide again instead of never.
        # Proven: tests/test_fixes_096.py ScanTest.test_too_new_file_comes_back
        for r in c.execute("select * from files where status='skip' and vcodec is not null and "
                           + " or ".join(["reason like ?"] * len(TRY_AGAIN)).join("()"), [x + "%" for x in TRY_AGAIN]).fetchall():
            st, reason, est, uhd = decide(r, r["size"], r["path"])
            c.execute("update files set status=?, reason=?, est_saving=?, uhd=? where path=?", (st, reason, est, uhd, r["path"]))
        known = {r["path"]: (r["size"], r["mtime"], r["status"], r["atracks"], r["audio_status"], r["reason"] or "", r["vcodec"])
                 for r in c.execute("select path,size,mtime,status,atracks,audio_status,reason,vcodec from files")}
        # files Leanarr itself wrote: a finished 4K re-encode is still 4K above the floor and must not come back
        own = {r["new_path"]: r["new_size"] for r in c.execute(
            "select new_path, new_size from files where status='done' and new_path is not null")}
    min_bytes = int(S("min_size_mb")) * 1024 * 1024
    # on_disk = every video seen in this scan; rows without a file are dropped at the end
    on_disk = set()
    for lib in CONFIG["libraries"]:
        for root, dirs, names in os.walk(lib):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for n in names:
                if not VIDEO_EXT.search(n) or n.startswith(".leanarr-"):
                    continue
                p = os.path.join(root, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                on_disk.add(p)
                seen += 1
                prev = known.get(p)
                if prev and prev[2] == "done" and own.get(p) == st.st_size:
                    continue   # Leanarr's own finished file: keep the 'done' record (original size = the saving)
                # same size and time as last scan = unchanged; results of an earlier attempt then stay as they are
                same = prev and prev[0] == st.st_size and prev[1] == st.st_mtime
                # read again although unchanged: a file that could not be read last time (a passing disk or network problem),
                # and one skipped as too small that is big enough now. Proven: tests/test_fixes_097.py MinSizeTest, ProbeRetryTest
                if same and prev[2] == "skip" and (prev[5].startswith("probe failed") or (
                        prev[5].startswith("smaller than") and not prev[6] and st.st_size >= min_bytes)):
                    same = False
                if same and prev[2] in ("done", "failed", "too-small-gain", "kept", "working") and prev[3] is not None:
                    continue
                cols = None
                if SKIP_PATH.search("/" + os.path.relpath(p, lib)):
                    cols = {"status": "skip", "reason": "sample/extras", "audio_status": "skip", "audio_reason": "sample/extras"}
                elif not same:
                    try:
                        f = probe_fields(ffprobe(p))
                        probed += 1
                        status, reason, est, uhd = decide(f, st.st_size, p)
                        if uhd and own.get(p) == st.st_size:
                            status, reason, est, uhd = "skip", "4K: already re-encoded by Leanarr", 0, 0
                        a_st, a_reason = audio_decide(p, f["atracks"])
                        cols = {**f, "status": status, "reason": reason, "est_saving": est, "uhd": uhd, "q_drop": 0,
                                "audio_status": a_st, "audio_reason": a_reason}
                    except Exception as e:
                        cols = {"status": "skip", "reason": f"probe failed: {e}", "audio_status": "skip",
                                "audio_reason": f"probe failed: {e}"}
                elif prev[3] is None:
                    # known file from before the audio-track facts existed: read its tracks once
                    try:
                        f = probe_fields(ffprobe(p))
                        probed += 1
                        a_st, a_reason = audio_decide(p, f["atracks"])
                        cols = {"acodecs": f["acodecs"], "atracks": f["atracks"], "audio_n": f["audio_n"],
                                "sub_n": f["sub_n"], "duration": f["duration"]}
                        if not (a_st == "skip" and prev[4] == "done"):   # keep an earlier 'done' record
                            cols.update(audio_status=a_st, audio_reason=a_reason)
                    except Exception as e:
                        cols = {"acodecs": "", "atracks": "[]", "audio_status": "skip", "audio_reason": f"probe failed: {e}"}
                with db() as c:
                    if cols is not None:
                        cols.update(size=st.st_size, mtime=st.st_mtime, probed_at=time.time())
                        c.execute(f"insert into files(path,{','.join(cols)}) values (?{',?' * len(cols)}) "
                                  f"on conflict(path) do update set {','.join(k + '=excluded.' + k for k in cols)}",
                                  (p, *cols.values()))
                    row = c.execute("select status from files where path=?", (p,)).fetchone()
                    # Seeding protection, both ways: queued files a torrent uses become protected, and protected files that are free
                    # again are decided anew. Without an answer from qBittorrent everything stays protected.
                    why = ("qBittorrent unreachable" if not qbit_ok else "used by a torrent" if os.path.normpath(p) in protected
                           else HARD_LINKED if st.st_nlink > 1 else None)
                    if row and row["status"] in ("candidate", "protected"):
                        if why:
                            c.execute("update files set status='protected', reason=? where path=?",
                                      (why, p))
                        elif row["status"] == "protected":
                            r = c.execute("select * from files where path=?", (p,)).fetchone()
                            s2, reason2, est2, uhd2 = decide(r, r["size"], r["path"])
                            c.execute("update files set status=?, reason=?, est_saving=?, uhd=? where path=?",
                                      (s2, reason2, est2, uhd2, p))
                    arow = c.execute("select path, atracks, audio_status from files where path=?", (p,)).fetchone()
                    if arow and arow["audio_status"] in ("candidate", "protected"):
                        if why:
                            c.execute("update files set audio_status='protected', audio_reason=? where path=?",
                                      (why, p))
                        elif arow["audio_status"] == "protected":
                            audio_reclassify(c, [arow])
    with db() as c:
        # Files that are gone lose their row; 'done' rows stay, they hold the space saved. A library without a single video is
        # taken for "not mounted", not "all deleted": its rows stay, with what was already tried and rejected.
        # Proven: tests/test_fixes_096.py ScanTest.test_missing_library_keeps_its_rows
        roots = [os.path.join(lib.rstrip("/"), "") for lib in CONFIG["libraries"]]
        empty = [lib for lib in roots if not any(p.startswith(lib) for p in on_disk)]
        for lib in empty:
            if any(p.startswith(lib) for p in known):
                log(f"no videos found in {lib} (not mounted?): its records are kept")
        for p in set(known) - on_disk:
            if p.startswith(tuple(empty)):
                continue
            c.execute("delete from files where path=? and status!='done'", (p,))
    log(f"scan: {seen} video files, {probed} newly probed, {time.time() - start:.0f} s")


# Everything the status page and /report.json show, straight from the database.
def report_data():
    with db() as c:
        by_status = [dict(r) for r in c.execute(
            "select status, count(*) n, sum(size) bytes, sum(est_saving) est, "
            "sum(case when new_size then size-new_size end) saved from files group by status order by n desc")]
        reasons = [dict(r) for r in c.execute(
            "select status, reason, count(*) n, sum(size) bytes from files group by status, reason order by n desc limit 40")]
        per_lib = []
        for lib in CONFIG["libraries"]:
            r = c.execute("select count(*) n, sum(size) bytes, sum(est_saving) est from files "
                          "where status='candidate' and path like ?", (lib.rstrip('/') + '/%',)).fetchone()
            per_lib.append({"library": lib, **dict(r)})
        top = [dict(r) for r in c.execute(
            "select path, size, vcodec, height, est_saving from files where status='candidate' order by est_saving desc limit 50")]
        working = [dict(r) for r in c.execute("select path, worker, lease_until from files where status='working'")]
        done = [dict(r) for r in c.execute(
            "select new_path, size, new_size, done_at, worker from files where status='done' order by done_at desc limit 15")]
        events = [dict(r) for r in c.execute("select ts, msg from events order by id desc limit 40")]
        workers = [dict(r) for r in c.execute("select * from workers order by last_seen desc")]
        dolby = [dict(r) for r in c.execute(
            "select audio_status status, count(*) n, sum(size) bytes from files where audio_status is not null "
            "and audio_status!='skip' group by audio_status order by n desc")]
        dolby_recent = [dict(r) for r in c.execute(
            "select path, audio_status, audio_reason from files where audio_status in ('done','failed','working') "
            "order by case audio_status when 'working' then 0 else 1 end, mtime desc limit 15")]
    return {"by_status": by_status, "reasons": reasons, "per_lib": per_lib, "top": top,
            "working": working, "done": done, "events": events, "workers": workers,
            "dolby": dolby, "dolby_recent": dolby_recent}


def print_report():
    d = report_data()
    print(f"\nLeanarr report (mode: {S('mode')})")
    for s in d["by_status"]:
        extra = f", est. saving {gb(s['est'])}" if s["status"] == "candidate" else (f", saved {gb(s['saved'])}" if s["saved"] else "")
        print(f"  {s['status']:<14} {s['n']:6} files  {gb(s['bytes'])}{extra}")
    for l in d["per_lib"]:
        print(f"  {l['library']:<16} {l['n'] or 0:6} candidates  {gb(l['bytes'])}  est. saving {gb(l['est'])}")


# ------------------------------------------------------------------ encoding helpers (shared idea with leanarr_worker.py)
# True if the current local time is inside "HH:MM-HH:MM" (may run past midnight).
# Hours that make no sense (24:00, a typo in the environment) count as "never": raising here would end a worker thread.
# Proven: tests/test_fixes_096.py WindowTest.
def in_window(spec):
    w = (spec or "").strip().lower()
    if w in ("always", "", "*"):
        return True
    if w in ("never", "none", "off"):
        return False
    if not window_valid(w):
        return False
    a, b = w.split("-")
    now = dt.datetime.now().time()
    ta, tb = dt.time.fromisoformat(a.strip()), dt.time.fromisoformat(b.strip())
    return ta <= now < tb if ta < tb else (now >= ta or now < tb)


def window_valid(w):
    try:
        a, b = w.split("-")
        dt.time.fromisoformat(a.strip()), dt.time.fromisoformat(b.strip())
        return True
    except ValueError:
        return False


def stream_args(info, ten_bit):
    """Map everything except data streams, copy audio/subs/attachments, MP4 text subs -> SRT."""
    args = ["-map", "0", "-map", "-0:d", "-c", "copy"]
    subs = [s for s in info["streams"] if s.get("codec_type") == "subtitle"]
    for i, s in enumerate(subs):
        if s.get("codec_name") == "mov_text":
            args += [f"-c:s:{i}", "srt"]
    return args


# The local 1080p/720p encode. Runs under `nice`, so everything else on the server goes first.
def x265_cmd(src, dst, row, info):
    ten = "10" in (row["pix_fmt"] or "")
    return (["nice", "-n", CONFIG["nice"], "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", src]
            + stream_args(info, ten)
            + ["-c:v:0", "libx265", "-preset", S("x265_preset"), "-crf", str(file_q("x265_crf", row)),
               "-x265-params", "log-level=error", "-pix_fmt", "yuv420p10le" if ten else "yuv420p"]
            + safe_extra(S("x265_extra")) + ["-max_muxing_queue_size", "4096", dst])


# None if the result may replace the original, else why not: HEVC picture, same length, same number of audio and subtitle
# tracks, and clearly smaller. "too-small-gain" is not a failure, the file just isn't worth it. (untested)
def verify(row, out_path):
    info = ffprobe(out_path)
    v = main_video(info)
    if not v or v.get("codec_name") != "hevc":
        return "output has no HEVC video"
    dur = float((info.get("format") or {}).get("duration") or 0)
    if abs(dur - (row["duration"] or 0)) > max(1.0, 0.002 * (row["duration"] or 0)):
        return f"length differs ({dur:.1f}s vs {row['duration']:.1f}s)"
    a = sum(1 for s in info["streams"] if s.get("codec_type") == "audio")
    s = sum(1 for s in info["streams"] if s.get("codec_type") == "subtitle")
    if a != row["audio_n"] or s != row["sub_n"]:
        return f"tracks differ (audio {a}/{row['audio_n']}, subtitles {s}/{row['sub_n']})"
    new = os.path.getsize(out_path)
    if new > row["size"] * (1 - float(S("min_saving"))):
        return f"too-small-gain: {new / row['size']:.0%} of the original"
    return None


# Tells Sonarr or Radarr that a file changed, so their size and codec facts stay right. Problems are only logged: the file
# is already in place.
def arr_rescan(path):
    for kind, url, key, listp, cmd, idk in (
            ("sonarr", CONFIG["sonarr_url"], CONFIG["sonarr_key"], "/api/v3/series", "RescanSeries", "seriesId"),
            ("radarr", CONFIG["radarr_url"], CONFIG["radarr_key"], "/api/v3/movie", "RescanMovie", "movieId")):
        if not url or not key:
            continue
        try:
            items = json.load(urllib.request.urlopen(urllib.request.Request(url + listp, headers={"X-Api-Key": key}), timeout=60))
            for it in items:
                if path.startswith((it.get("path") or "").rstrip("/") + "/"):
                    body = json.dumps({"name": cmd, idk: it["id"]}).encode()
                    urllib.request.urlopen(urllib.request.Request(url + "/api/v3/command", data=body,
                                           headers={"X-Api-Key": key, "Content-Type": "application/json"}), timeout=60)
                    log(f"  {kind}: {cmd} {it.get('title')}")
                    return
        except Exception as e:
            log(f"  {kind} rescan failed: {e}")


# ------------------------------------------------------------------ bitrate floor (1080p/720p)
# Proven: tests/test_floor.py FloorTest.test_quality_never_below_minimum and test_floor_off.
def file_q(key, row):
    """The CQ/CRF setting for this file: the setting, minus the steps the bitrate floor added (never below FLOOR_MIN_Q)."""
    base = int(S(key))
    if float(S("min_share")) <= 0:   # floor turned off: earlier retries don't change the quality either
        return base
    return max(min(base, FLOOR_MIN_Q), base - int(row["q_drop"] or 0))


def video_bytes(path):
    """Exact size of the main video stream, summed from its packets."""
    p = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=size", "-of", "csv=p=0", path],
            timeout=1800)
    return sum(int(x) for x in p.stdout.split() if x.strip().isdigit())


# Proven: tests/test_floor.py FloorTest.test_below_floor_asks_for_lower_cq, test_unmeasurable_result_keeps_original.
def floor_check(row, out_path, who=""):
    """None if the encoded video keeps at least min_share of the original's video bitrate. Else (steps, text):
    how many CQ/CRF steps lower the next try should be (0 = can't go lower: keep the original), and why.
    Both video streams are measured from their packets (exact, independent of audio/subtitles/container)."""
    share = float(S("min_share"))
    if share <= 0:
        return None
    new_video = video_bytes(out_path)
    if new_video <= 0:
        return 0, "could not measure the new video"
    orig_video = video_bytes(row["path"])
    if orig_video <= 0 or new_video >= share * orig_video:
        return None
    got = new_video / orig_video
    want = math.ceil(math.log(share / got) / math.log(FLOOR_STEP_GAIN))
    drop = int(row["q_drop"] or 0)
    # file_q() clamps each encoder at FLOOR_MIN_Q; this server's own worker uses x265, for a remote one it isn't known here
    base = int(S("x265_crf")) if who == "local" else max(int(S("nvenc_cq")), int(S("x265_crf")))
    room = max(0, base - drop - FLOOR_MIN_Q)
    steps = min(max(1, want), FLOOR_MAX_STEP, room)
    return steps, f"video {got:.0%} of the original's bitrate, floor {share:.0%}"


# ------------------------------------------------------------------ job steps (used by local + remote workers)
# Runs right before a job starts, because the last scan can be hours old. The file must be unchanged, not brand new (it may
# still be copied or imported) and not used by a torrent; if qBittorrent does not answer it counts as used. (untested)
# Ignored groups are proven: tests/test_ignore_groups.py IgnoreGroupsTest.test_requeued_job_is_not_started.
def precheck(row):
    """None if the file may be encoded now, else the reason not to."""
    group = ignored_group(row["path"])   # again here: a requeued job skips decide()
    if group:
        return f"skip: release group {group} is ignored"
    try:
        st = os.stat(row["path"])
    except OSError:
        return "skip: file gone"
    if st.st_size != row["size"] or st.st_mtime != row["mtime"]:
        return "skip: changed since scan"
    if time.time() - st.st_mtime < CONFIG["settle_minutes"] * 60:
        return "skip: too new (settling)"
    try:
        why = in_use(row["path"])
        if why:
            return f"protected: {why}"
    except Exception as e:
        return f"protected: qBittorrent check failed ({e})"
    return None


# Proven: tests/test_audit_20261209.py NoClobberPublish.test_new_file_with_the_target_name_is_never_overwritten and
# NoClobberPublish.test_same_name_still_replaces_the_original.
def publish(part, final, overwrite):
    """Move the finished .part to its library name. overwrite=True replaces the original (same name). Otherwise
    (e.g. .mp4 -> .mkv) a file that took that name in the meantime (a Sonarr upgrade, a new download) is never
    overwritten: a hard link fails if the name exists, atomically. Returns an error text, or None."""
    if overwrite:
        os.replace(part, final)
        return None
    try:
        os.link(part, final)
    except FileExistsError:
        os.remove(part)
        return f"failed: {os.path.basename(final)} appeared during the copy (left untouched)"
    except OSError:   # file system without hard links: check as late as possible
        if os.path.lexists(final):
            os.remove(part)
            return f"failed: {os.path.basename(final)} appeared during the copy (left untouched)"
        os.rename(part, final)
        return None
    os.remove(part)
    return None


# The last step of every shrink, local or remote. The seeding check, the "original unchanged" check and the ignored
# groups run twice: before the copy into the library (cheap way out) and right before the replace (the copy takes minutes).
def finalize(row, tmp, t0, who):
    """Verify the encoded file `tmp`, check protection again, replace the original safely. `who` = the worker's name.
    Returns a result text (see record_result). `tmp` is always removed. The original is only replaced or removed at
    the very end, after every check has passed."""
    src, part = row["path"], None
    try:
        group = ignored_group(src)   # the group was added to the list while this job ran
        if group:
            return f"skip: release group {group} is ignored"
        # 1. is the result good enough
        problem = verify(row, tmp)
        if problem:
            return problem if problem.startswith("too-small-gain") else f"failed: verify: {problem}"
        floor = None if row["uhd"] else floor_check(row, tmp, who)
        if floor:
            steps, why = floor
            if not steps:
                return f"kept: {why} even at the highest quality allowed (original stays)"
            os.remove(tmp)   # before the requeue: the next attempt may upload to the same name
            with db() as c:   # only if this worker still holds the job (a lease that ran out may have been re-claimed)
                # Proven: tests/test_floor.py FloorTest.test_late_result_never_requeues_a_reclaimed_job
                n = c.execute("update files set status='candidate', q_drop=coalesce(q_drop,0)+?, worker=null, "
                              "lease_until=null where path=? and status='working' and coalesce(worker,'')=?",
                              (steps, src, who)).rowcount
            if not n:
                return "retry: result not used (the job was handed to another worker meanwhile)"
            return f"retry: {why}; queued again {steps} steps higher quality"
        try:
            why = in_use(src)
            if why:
                return f"protected: became {why} during the encode"
        except Exception as e:
            return f"protected: qBittorrent check failed before replace ({e})"
        if os.stat(src).st_mtime != row["mtime"]:
            return "skip: original changed during the encode"
        # 2. write it next to the original under a hidden name, so the last step is a rename on the same disk
        final = os.path.splitext(src)[0] + ".mkv"
        if final != src and os.path.exists(final):
            return f"failed: {os.path.basename(final)} already exists"
        part = os.path.join(os.path.dirname(src), ".leanarr-" + os.path.basename(final) + ".part")
        # the file gets rewritten anyway: do the audio step (Dolby track, unwanted tracks) on the way into the library
        audio_note, plan = "", None
        if audio_work_enabled():
            try:
                tinfo = ffprobe(tmp)
                plan, reason, auds = current_plan(final, tinfo)
                if plan:
                    p = run_child(tidy_cmd(tmp, part, plan, auds), capture_output=True, text=True)
                    problem = f"ffmpeg: {p.stderr.strip()[-200:]}" if p.returncode != 0 else tidy_verify(tinfo, part, plan, auds)
                    if problem:
                        log(f"  audio step skipped during shrink ({problem}); the audio worker retries later")
                        plan = None
                    else:
                        audio_note = f" + audio: {reason}"
            except Exception as e:
                log(f"  audio step skipped during shrink ({e}); the audio worker retries later")
                plan = None
        if not plan:
            shutil.copyfile(tmp, part)
            if os.path.getsize(part) != os.path.getsize(tmp):
                os.remove(part)
                return "failed: copy to library incomplete"
        # 3. last checks. Ignored groups are proven: tests/test_ignore_groups.py IgnoreGroupsTest.test_running_job_does_not_replace
        # the copy above takes minutes: check seeding and the original once more, right before the replace
        try:
            why = in_use(src)
            if why:
                os.remove(part)
                return f"protected: became {why} during the copy"
        except Exception as e:
            os.remove(part)
            return f"protected: qBittorrent check failed before replace ({e})"
        if os.stat(src).st_mtime != row["mtime"]:
            os.remove(part)
            return "skip: original changed during the copy"
        group = ignored_group(src)
        if group:
            os.remove(part)
            return f"skip: release group {group} is ignored"
        # 4. replace, record, tell Sonarr/Radarr
        problem = publish(part, final, overwrite=(final == src))
        if problem:
            return problem
        if final != src:
            os.remove(src)
        new_size = os.path.getsize(final)
        with db() as c:
            c.execute("update files set status='done', reason=?, new_path=?, new_size=?, done_at=?, worker=?, lease_until=null "
                      "where path=?", (f"{row['vcodec']} -> hevc, {new_size / row['size']:.0%} of original",
                                       final, new_size, time.time(), who, src))
        log(f"DONE [{who}] {os.path.basename(final)}: {gb(row['size'])} -> {gb(new_size)} "
            f"(saved {gb(row['size'] - new_size)}, {(time.time() - t0) / 60:.0f} min){audio_note}")
        arr_rescan(final)
        return "done"
    finally:
        for x in (tmp, part):   # .part still there = the copy failed (e.g. disk full); never leave it in the library
            if x and os.path.exists(x):
                os.remove(x)


# Stores a result text in the files table. The first word decides the status:
# "done" (finalize() already stored it), "retry: " (already back in the queue), "protected", "too-small-gain", "kept", "skip",
# anything else = failed. Only 'candidate' files are tried again. Protected files and "not now" skips (TRY_AGAIN) come back
# through the scan, other skipped ones when settings are saved (reclassify_all), and failed, kept and too-small-gain ones only when the file itself changes.
def record_result(row, result, who):
    if result == "done":
        return
    if result.startswith("retry: "):   # bitrate floor: finalize() already put the file back in the queue
        log(f"BELOW FLOOR [{who}]: {row['path']}: {result[7:]}")
        return
    status = ("protected" if result.startswith("protected") else "too-small-gain" if result.startswith("too-small-gain")
              else "kept" if result.startswith("kept") else "skip" if result.startswith("skip") else "failed")
    with db() as c:
        c.execute("update files set status=?, reason=?, error=?, worker=?, lease_until=null where path=?",
                  (status, result[:300], result[:300] if status == "failed" else None, who, row["path"]))
    log(f"{status.upper()} [{who}]: {row['path']}: {result}")


def library_order():
    """The 'Library order' setting as a list of library folders (only ones in LEANARR_LIBRARIES)."""
    libs = {l.rstrip("/") for l in CONFIG["libraries"]}
    return [x.strip().rstrip("/") for x in str(S("library_order")).split(",") if x.strip().rstrip("/") in libs]


# Proven: tests/test_queue.py QueueOrderTest.test_movies_first and test_4k_queue_unchanged.
# A file the audio step is rewriting is never handed out.
def next_candidate(uhd=0):
    """Best next shrink job: libraries in 'Library order' first, then biggest saving. 4K jobs (uhd=1) only go to the
    4K worker on this server, never to the others."""
    order = library_order()
    rank = "".join(f"when substr(path, 1, {len(lib) + 1}) = ? then {i} " for i, lib in enumerate(order))
    rank_sql = f"case {rank}else {len(order)} end, " if order else ""
    with db() as c:
        return c.execute("select rowid as id, * from files where status='candidate' and coalesce(audio_status,'')!='working' "
                         f"and coalesce(uhd,0)=? order by {rank_sql}est_saving desc limit 1",
                         (uhd, *[lib + "/" for lib in order])).fetchone()


# Shrinks 1080p/720p files on this server, one at a time, forever (once=True: until the queue is empty).
def local_worker(once=False):
    if not once:   # a job that was running when Leanarr stopped goes back into the queue (--once may run beside the server)
        with db() as c:
            c.execute("update files set status='candidate', worker=null, lease_until=null where status='working' and worker='local'")
    while True:
        ok = S("mode") == "shrink" and S_bool("local_worker") and (once or in_window(S("window")))
        if not ok:
            if once:
                return
            time.sleep(60)
            continue
        with CLAIM_LOCK:
            row = next_candidate()
            if row:
                with db() as c:
                    c.execute("update files set status='working', worker='local', lease_until=? where path=?",
                              (time.time() + 48 * H, row["path"]))
        if not row:
            if once:
                return
            time.sleep(600)
            continue
        try:
            why = precheck(row)
            if why:
                result = why
            else:
                os.makedirs(CONFIG["work_dir"], exist_ok=True)
                tmp = os.path.join(CONFIG["work_dir"], f"local-{row['id']}.mkv")
                log(f"ENCODE [local x265 crf {file_q('x265_crf', row)} {S('x265_preset')}] {row['path']} ({gb(row['size'])})")
                t0 = time.time()
                p = run_child(x265_cmd(row["path"], tmp, row, ffprobe(row["path"])), capture_output=True, text=True,
                              timeout=48 * H)   # as long as the job's lease
                result = (f"failed: ffmpeg: {p.stderr.strip()[-300:]}" if p.returncode != 0 else finalize(row, tmp, t0, "local"))
                if os.path.exists(tmp):
                    os.remove(tmp)
        except Exception as e:
            result = f"failed: {e}"
            left = os.path.join(CONFIG["work_dir"], f"local-{row['id']}.mkv")   # a half encode (time limit, disk full)
            if os.path.exists(left):
                os.remove(left)
        record_result(row, result, "local")


# ------------------------------------------------------------------ audio step (Dolby track, unwanted tracks)
def tidy_cmd(src, dst, plan, auds):
    """ffmpeg command for one audio-step plan: optional new Dolby track first (made from the chosen DTS track),
    then the kept audio tracks, video, kept subtitles, attachments and chapters, all copied unchanged."""
    codec = S("dolby_codec")
    cmd = ["nice", "-n", CONFIG["nice"], "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", src,
           "-map", "0:v?"]
    d = plan["dolby_src"]
    if d is not None:
        cmd += ["-map", f"0:a:{d}"]
    for i in plan["keep_a"]:
        cmd += ["-map", f"0:a:{i}"]
    for j in plan["keep_s"]:
        cmd += ["-map", f"0:s:{j}"]
    cmd += ["-map", "0:t?", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy"]
    n_out = len(plan["keep_a"]) + (d is not None)
    if d is not None:
        ch = min(auds[d]["ch"] or 6, 6)
        name = {"eac3": "Dolby Digital Plus", "ac3": "Dolby Digital"}[codec]
        layout = "5.1" if ch >= 6 else f"{ch}.0" if ch > 2 else "2.0"
        cmd += ["-c:a:0", codec, "-b:a:0", S("dolby_bitrate"), "-ac:a:0", str(ch), "-ar:a:0", "48000",
                "-metadata:s:a:0", f"title={name} {layout} (from DTS)", "-metadata:s:a:0", f"language={auds[d]['lang']}"]
        default_out = 0
    else:   # keep the original default track as default, else the first kept one
        default_out = next((k for k, i in enumerate(plan["keep_a"]) if auds[i]["default"]), 0)
    for k in range(n_out):
        cmd += [f"-disposition:a:{k}", "default" if k == default_out else "0"]
    return cmd + ["-max_muxing_queue_size", "4096", "-f", "matroska", dst]


def tidy_verify(src_info, out_path, plan, auds):
    """None if the rewritten file has exactly the planned tracks, the same length and a decodable Dolby track."""
    info = ffprobe(out_path)
    codec = S("dolby_codec")
    count = lambda i, k: sum(1 for s in i["streams"] if s.get("codec_type") == k)  # noqa: E731
    want = ([codec] if plan["dolby_src"] is not None else []) + [auds[i]["codec"] for i in plan["keep_a"]]
    got = [s.get("codec_name") for s in info["streams"] if s.get("codec_type") == "audio"]
    if got != want:
        return f"audio tracks wrong ({','.join(got)} vs {','.join(want)})"
    if count(info, "subtitle") != len(plan["keep_s"]):
        return f"subtitle tracks wrong ({count(info, 'subtitle')} vs {len(plan['keep_s'])})"
    for k in ("video", "attachment"):
        if count(info, k) != count(src_info, k):
            return f"{k} tracks differ ({count(info, k)} vs {count(src_info, k)})"
    d_src = float((src_info.get("format") or {}).get("duration") or 0)
    d_out = float((info.get("format") or {}).get("duration") or 0)
    if abs(d_out - d_src) > max(2.0, 0.002 * d_src):
        return f"length differs ({d_out:.1f}s vs {d_src:.1f}s)"
    if plan["dolby_src"] is not None:
        # decode 30 s of the new track from the middle; only errors of that decoder count
        # (the null muxer and the video decoder print harmless warnings for many Blu-ray files)
        p = run_child(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-ss", str(int(d_out / 2)), "-t", "30",
                            "-i", out_path, "-map", "0:a:0", "-vn", "-sn", "-dn", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=600)
        bad = [x for x in p.stderr.splitlines() if x.startswith(f"[{codec} @") or "Error while decoding" in x]
        if p.returncode != 0 or bad:
            return f"decode test failed: {(bad or p.stderr.splitlines() or ['?'])[0][:200]}"
    return None


def current_plan(path, info):
    """The audio-step plan for a file as it is now on disk (Dolby only when the Dolby mode is 'add')."""
    tracks = track_facts(info["streams"])
    plan, reason = audio_plan(path, tracks, S("dolby_mode") == "add")
    return plan, reason, [t for t in tracks if t["t"] == "a"]


def tidy_file(row):
    """One file: write the new MKV next to the original, verify, re-check seeding, replace. Returns a result text.
    An unfinished .part is always removed."""
    src = row["path"]
    why = precheck(row)
    if why:
        return why
    info = ffprobe(src)
    plan, reason, auds = current_plan(src, info)
    if not plan:
        return f"skip: {reason}"
    part = os.path.join(os.path.dirname(src), ".leanarr-" + os.path.basename(src) + ".part")
    try:
        log(f"AUDIO [{reason}] {src} ({gb(row['size'])})")
        t0 = time.time()
        p = run_child(tidy_cmd(src, part, plan, auds), capture_output=True, text=True)
        if p.returncode != 0:
            return f"failed: ffmpeg: {p.stderr.strip()[-300:]}"
        problem = tidy_verify(info, part, plan, auds)
        if problem:
            return f"failed: verify: {problem}"
        try:
            why = in_use(src)
            if why:
                return f"protected: became {why} meanwhile"
        except Exception as e:
            return f"protected: qBittorrent check failed before replace ({e})"
        st = os.stat(src)
        if st.st_mtime != row["mtime"] or st.st_size != row["size"]:
            return "skip: original changed meanwhile"
        group = ignored_group(src)
        if group:
            return f"skip: release group {group} is ignored"
        shutil.copymode(src, part)
        os.replace(part, src)
        new = os.stat(src)
        f = probe_fields(ffprobe(src))
        with db() as c:
            c.execute("update files set size=?, mtime=?, acodecs=?, atracks=?, audio_n=?, sub_n=?, audio_status='done', "
                      "audio_reason=? where path=?", (new.st_size, new.st_mtime, f["acodecs"], f["atracks"],
                                                      f["audio_n"], f["sub_n"], reason.replace("remove", "removed")
                                                      .replace("add Dolby", "added Dolby"), src))
        log(f"AUDIO DONE {os.path.basename(src)} ({(time.time() - t0) / 60:.0f} min)")
        arr_rescan(src)
        return "done"
    finally:
        if os.path.exists(part):
            os.remove(part)


# Runs the audio step on one file at a time, forever.
def audio_worker():
    with db() as c:   # a job that was running when Leanarr stopped goes back into the queue
        c.execute("update files set audio_status='candidate' where audio_status='working'")
    while True:
        if not audio_work_enabled() or not in_window(S("dolby_window")):
            time.sleep(60)
            continue
        with CLAIM_LOCK:
            with db() as c:
                # longest first = movies before TV episodes; never a file a shrink job is working on
                row = c.execute("select rowid as id, * from files where audio_status='candidate' and status!='working' "
                                "order by duration desc limit 1").fetchone()
                if row:
                    c.execute("update files set audio_status='working' where path=?", (row["path"],))
        if not row:
            time.sleep(600)
            continue
        try:
            result = tidy_file(row)
        except Exception as e:
            result = f"failed: {e}"
        if result != "done":
            # 'wait' = try again after the next scan (still settling / changed); scan() puts it back in the queue
            status = ("protected" if result.startswith("protected")
                      else "wait" if result.startswith(("skip: too new", "skip: changed", "skip: original changed"))
                      else "skip" if result.startswith("skip") else "failed")
            with db() as c:
                c.execute("update files set audio_status=?, audio_reason=? where path=?", (status, result[:300], row["path"]))
            log(f"AUDIO {status.upper()}: {row['path']}: {result}")


# ------------------------------------------------------------------ 4K mode (x265 on this server, quality-checked)
# --- Small helpers ---
def run(cmd, timeout=CHILD_LIMIT):
    """Run a command, raise with the end of its error output if it fails."""
    p = run_child(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        name = cmd[3] if cmd[0] == "nice" else cmd[0]
        raise RuntimeError(f"{os.path.basename(name)}: {(p.stderr or p.stdout).strip()[-300:]}")
    return p


# "24000/1001" or "24" -> a number. ffprobe writes frame rates and HDR values as fractions.
def frac(x):
    n, d = str(x).split("/") if "/" in str(x) else (x, 1)
    return float(n) / float(d)


def uhd_x265_params(path, v):
    """x265 params that keep the source's colour signalling and HDR10 static metadata."""
    params = []
    for key, val in (("colorprim", v.get("color_primaries")), ("transfer", v.get("color_transfer")),
                     ("colormatrix", v.get("color_space"))):
        if val and val != "unknown":
            params.append(f"{key}={val}")
    if v.get("color_range") == "pc":
        params.append("range=full")
    if v.get("color_transfer") == "smpte2084":
        params += ["hdr10=1", "hdr10-opt=1", "repeat-headers=1"]
        out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1", "-show_frames",
                   "-of", "json", path], timeout=300).stdout
        frame = (json.loads(out).get("frames") or [{}])[0]
        for sd in frame.get("side_data_list") or []:
            try:
                if sd.get("side_data_type") == "Mastering display metadata":
                    c = lambda k: round(frac(sd[k]) * 50000)  # noqa: E731  (x265 units: 0.00002)
                    lum = lambda k: round(frac(sd[k]) * 10000)  # noqa: E731  (x265 units: 0.0001 cd/m2)
                    params.append(f"master-display=G({c('green_x')},{c('green_y')})B({c('blue_x')},{c('blue_y')})"
                                  f"R({c('red_x')},{c('red_y')})WP({c('white_point_x')},{c('white_point_y')})"
                                  f"L({lum('max_luminance')},{lum('min_luminance')})")
                elif sd.get("side_data_type") == "Content light level metadata":
                    params.append(f"max-cll={int(sd['max_content'])},{int(sd['max_average'])}")
            except (KeyError, ValueError, ZeroDivisionError):
                pass
    # checked on save and again here (a value set through the environment or an older version skipped the check)
    extra_text = S("uhd_x265_params") or ""
    if x265_params_problem(extra_text):
        log(f"4K extra x265 params ignored: {x265_params_problem(extra_text)}")
        extra_text = ""
    extra = [x for x in extra_text.split(":") if x.strip()]
    return ":".join(params + extra + ["log-level=error"])


def uhd_video_args(crf, plan):
    # -dolbyvision 0: ffmpeg 7+ would copy the source's Dolby Vision data into the encode by itself; uhd_assemble()
    # adds it with dovi_tool (converted, frame-checked), so the encode must be plain HDR10
    return ["-c:v:0", "libx265", "-preset", plan["preset"], "-crf", str(crf), "-x265-params", plan["x265_params"],
            "-dolbyvision", "0", "-pix_fmt", "yuv420p10le", "-fps_mode", "passthrough"]


# Two ffmpeg processes decode the original and the encode into named pipes and vmaf reads both: hours of raw 4K picture
# never have to be stored.
def vmaf_score(src, t, length, dist, dist_t, work, tag):
    """VMAF (4K model) of `dist` against the source over [t, t+length]: (mean, min, frames)."""
    d = os.path.join(work, f"vmaf-{tag}")
    os.makedirs(d, exist_ok=True)
    ref_f, dis_f, out = os.path.join(d, "ref.y4m"), os.path.join(d, "dis.y4m"), os.path.join(d, "vmaf.json")
    for f in (ref_f, dis_f, out):
        if os.path.exists(f):
            os.remove(f)
    os.mkfifo(ref_f)
    os.mkfifo(dis_f)
    dec = lambda inp, ss, fifo: popen_child(  # noqa: E731
        ["nice", "-n", CONFIG["nice"], "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{ss:.3f}", "-i", inp,
         "-t", f"{length:.3f}", "-map", "0:v:0", "-pix_fmt", "yuv420p10le", "-fps_mode", "passthrough",
         "-strict", "-1", "-f", "yuv4mpegpipe",
         "-y", fifo], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    pr, pd = dec(src, t, ref_f), dec(dist, dist_t, dis_f)
    try:
        run(["nice", "-n", CONFIG["nice"], "vmaf", "-r", ref_f, "-d", dis_f, "--model", f"path={VMAF_MODEL}",
             "--threads", str(os.cpu_count() or 4), "--json", "-o", out, "-q"], timeout=3 * H)
    finally:
        for p in (pr, pd):
            try:
                p.wait(timeout=60)
            except subprocess.TimeoutExpired:
                p.kill()
    res = json.load(open(out))
    pooled = res["pooled_metrics"]["vmaf"]
    shutil.rmtree(d, ignore_errors=True)
    if pooled["mean"] < 70:   # no real encode at these settings scores this low: the frames did not line up
        raise RuntimeError(f"VMAF {pooled['mean']:.0f} at {t:.0f} s: frames misaligned, measurement not usable")
    return pooled["mean"], pooled["min"], len(res.get("frames") or [])


# Start times (seconds) of the test clips, kept inside the film.
def sample_points(duration, fractions, length):
    return [max(0.0, min(duration - length - 1, duration * f)) for f in fractions]


def non_video_bytes(info, duration):
    """Bytes of everything but the main video, from the mkvmerge BPS tags (0 if unknown)."""
    total = 0
    for s in info["streams"]:
        if s is main_video(info):
            continue
        bps = (s.get("tags") or {}).get("BPS") or (s.get("tags") or {}).get("BPS-eng") or s.get("bit_rate")
        try:
            total += int(bps) * duration / 8
        except (TypeError, ValueError):
            pass
    return int(total)


def uhd_pick_crf(src, jid, plan, work):
    """Encode test samples, step the CRF down until every sample reaches the VMAF target.
    Returns (crf, est_video_bytes, scores) or (None, reason, scores)."""
    target, length, crf, last = plan["vmaf"], plan["length"], plan["crf_start"], []
    while crf is not None and crf >= UHD_FLOOR_CRF:
        scores, size = [], 0
        for i, t in enumerate(plan["samples"]):
            out = os.path.join(work, f"uhd-{jid}-sample{i}.mkv")
            run(["nice", "-n", CONFIG["nice"], "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", f"{t:.3f}",
                 "-i", src, "-t", f"{length:.3f}", "-map", "0:v:0", "-an", "-sn", "-dn"]
                + uhd_video_args(crf, plan) + ["-f", "matroska", out], timeout=12 * H)
            size += os.path.getsize(out)
            mean, low, frames = vmaf_score(src, t, length, out, 0.0, work, f"{jid}-s{i}")
            os.remove(out)
            if frames < length * 20:   # < 20 fps worth of frames compared = misaligned / short read
                raise RuntimeError(f"VMAF compared only {frames} frames of a {length:.0f} s sample")
            scores.append(round(mean, 2))
        mbps = size * 8 / (len(plan["samples"]) * length) / 1e6
        last = scores
        log(f"  4K test CRF {crf}: VMAF {min(scores)}-{max(scores)} (target {target:g}), video ~{mbps:.0f} Mbps"
            f" (floor {plan.get('floor_mbps') or 0:.0f})")
        chosen, crf, why = next_uhd_crf(crf, scores, mbps, plan)
        if chosen is not None:
            return chosen, int(mbps * 1e6 / 8 * plan["duration"]), scores
        if crf is None:
            return None, why, last
    return None, f"quality target VMAF {target:g} not reached even at CRF {plan['crf_min']}", last


def uhd_prepare(row):
    """Checks + the encode settings for one 4K file (the same for this server and a 4K worker PC).
    Returns (plan, None) or (None, reason)."""
    why = precheck(row)
    if why:
        return None, why
    info = ffprobe(row["path"])
    f = probe_fields(info)
    if f["dv_profile"] == 5:
        return None, "skip: Dolby Vision profile 5 (kept as is)"
    dur = row["duration"]
    length = min(15.0, dur / 20)
    v = main_video(info)
    nonvideo = non_video_bytes(info, dur)
    try:
        fps = frac(v.get("avg_frame_rate") or v.get("r_frame_rate") or "24000/1001")
    except (ValueError, ZeroDivisionError):
        fps = 23.976
    return {"x265_params": uhd_x265_params(row["path"], v), "preset": S("uhd_preset"), "fps": fps,
            "crf_start": int(S("uhd_crf_start")), "crf_min": int(S("uhd_crf_min")), "vmaf": float(S("uhd_vmaf")),
            "min_saving": float(S("uhd_min_saving")), "length": length, "duration": dur, "size": row["size"],
            "samples": sample_points(dur, (0.2, 0.4, 0.6, 0.8), length),
            "checks": sample_points(dur, (0.3, 0.5, 0.7), length),
            "nonvideo": nonvideo, "floor_mbps": uhd_floor_mbps(row["size"], nonvideo, dur),
            "hdr": f["hdr"], "dv_profile": f["dv_profile"]}, None


def uhd_floor_mbps(size, nonvideo, duration):
    """Lowest allowed video bitrate of a 4K result: uhd_min_share x the original's video bitrate."""
    return round(max(0, size - nonvideo) * 8 / max(duration, 1) / 1e6 * float(S("uhd_min_share")), 2)


# (untested)
def uhd_floor_problem(row, video):
    """Server-side guard (does not trust the worker): the encoded picture must not be under the bitrate floor
    (10% slack: the samples only estimate the whole film). Returns a 'kept: ...' reason or None."""
    info = ffprobe(row["path"])
    dur = row["duration"] or float(info["format"].get("duration") or 0)
    floor = uhd_floor_mbps(row["size"], non_video_bytes(info, dur), dur)
    mbps = os.path.getsize(video) * 8 / max(dur, 1) / 1e6
    if mbps < floor * 0.9:
        return f"kept: new picture {mbps:.1f} Mbps is under the bitrate floor {floor:.1f} Mbps"
    return None


def uhd_desc(plan):
    return f"{plan['hdr'] or 'SDR'}{' P' + str(plan['dv_profile']) if plan['dv_profile'] else ''}"


# Fails rather than hand over a file that lost its HDR or Dolby Vision data; the original then stays. (untested)
def uhd_assemble(row, video, work):
    """Light server part after the encode: the encoded picture (`video`, a video-only MKV) + Dolby Vision data
    (taken from the original) + every other track of the original -> one MKV. Returns (path, None) or (None, reason)."""
    src = row["path"]
    info = ffprobe(src)
    v = main_video(info)
    dvp = dv_profile(v)
    tmp = os.path.join(work, f"uhd-{row['id']}.mkv")
    hevc, hevc_dv, rpu = tmp + ".hevc", tmp + ".dv.hevc", tmp + ".rpu"
    tags = v.get("tags") or {}
    mk = ["nice", "-n", CONFIG["nice"], "mkvmerge", "-q", "-o", tmp, "--language", f"0:{tags.get('language') or 'und'}"]
    if tags.get("title"):
        mk += ["--track-name", f"0:{tags['title']}"]
    try:
        if dvp:
            # Dolby Vision: take the RPU (profile 7 -> 8.1), put it into the new stream, frame counts must match
            ext = popen_child(["nice", "-n", CONFIG["nice"], "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
                                    "-i", src, "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-"],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                dv = run_child(["nice", "-n", CONFIG["nice"], "dovi_tool"] + (["-m", "2"] if dvp == 7 else [])
                               + ["extract-rpu", "-", "-o", rpu], stdin=ext.stdout, capture_output=True, text=True)
            finally:   # also when dovi_tool ran into its time limit: ffmpeg would wait on the full pipe for ever
                ext.stdout.close()
                try:
                    ext.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    ext.kill()
                    ext.wait()
            if dv.returncode != 0 or not os.path.exists(rpu):
                return None, f"failed: dovi_tool extract-rpu: {(dv.stderr or dv.stdout).strip()[-200:]}"
            run(["nice", "-n", CONFIG["nice"], "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", video,
                 "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", hevc])
            run(["nice", "-n", CONFIG["nice"], "dovi_tool", "inject-rpu", "-i", hevc, "--rpu-in", rpu, "-o", hevc_dv])
            os.remove(hevc)
            n_rpu = re.search(r"Frames:\s*(\d+)", run(["dovi_tool", "info", "-i", rpu, "--summary"]).stdout)
            n_vid = run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries",
                         "stream=nb_read_packets", "-of", "csv=p=0", hevc_dv], timeout=3 * H).stdout.strip()
            if not n_rpu or int(n_rpu.group(1)) != int(n_vid or 0):
                return None, f"failed: Dolby Vision frame count differs (RPU {n_rpu.group(1) if n_rpu else '?'}, video {n_vid})"
            mk += ["--default-duration", f"0:{v.get('r_frame_rate') or '24000/1001'}p", hevc_dv]
        else:
            mk += [video]
        p = run_child(mk + ["--no-video", src], capture_output=True, text=True)
        if p.returncode not in (0, 1):   # 1 = warnings only
            return None, f"failed: mkvmerge: {(p.stdout + p.stderr).strip()[-200:]}"
        ov = main_video(ffprobe(tmp))
        if ov.get("color_transfer") != v.get("color_transfer"):
            return None, f"failed: HDR signalling lost ({ov.get('color_transfer')} vs {v.get('color_transfer')})"
        if dvp and dv_profile(ov) != 8:
            return None, f"failed: Dolby Vision lost (output profile {dv_profile(ov)})"
        return tmp, None
    finally:
        for x in (hevc, hevc_dv, rpu):
            if os.path.exists(x):
                os.remove(x)


def uhd_encode(row):
    """One 4K file on this server: pick the CRF on samples, encode, check quality again, assemble, safe replace.
    Returns a result text (see record_result). The encoded picture and the assembled file are always removed; after an
    error a test sample can stay in the work folder (the next try of the same file overwrites it)."""
    src = row["path"]
    plan, why = uhd_prepare(row)
    if why:
        return why
    work = CONFIG["work_dir"]
    os.makedirs(work, exist_ok=True)
    video, tmp = os.path.join(work, f"uhd-{row['id']}.video.mkv"), None
    t0 = time.time()
    try:
        log(f"4K START [x265 {plan['preset']}] {src} ({gb(row['size'])}, {uhd_desc(plan)})")
        crf, est, scores = uhd_pick_crf(src, row["id"], plan, work)
        if crf is None:
            return f"kept: {est} (samples {scores})"
        if est + plan["nonvideo"] > row["size"] * (1 - plan["min_saving"]):
            return f"too-small-gain: samples say {(est + plan['nonvideo']) / row['size']:.0%} of the original at CRF {crf}"
        free = shutil.disk_usage(work).free
        if free < 3 * (est + plan["nonvideo"]) + 20e9:
            return f"skip: not enough scratch space ({gb(free)} free)"
        log(f"4K ENCODE CRF {crf} (samples VMAF {scores}, expect ~{gb(est + plan['nonvideo'])}): {src}")
        run(["nice", "-n", CONFIG["nice"], "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", src,
             "-map", "0:v:0"] + uhd_video_args(crf, plan) + ["-f", "matroska", video], timeout=14 * 24 * H)
        # quality check of the finished picture, at points the samples did not cover
        final = []
        for i, t in enumerate(plan["checks"]):
            mean, low, frames = vmaf_score(src, t, plan["length"], video, t, work, f"{row['id']}-f{i}")
            if frames < plan["length"] * 20:
                return f"failed: final VMAF compared only {frames} frames"
            final.append(round(mean, 2))
        if min(final) < plan["vmaf"] - 1:
            return f"kept: finished file scored VMAF {final} (target {plan['vmaf']:g})"
        why = uhd_floor_problem(row, video)
        if why:
            return why
        tmp, why = uhd_assemble(row, video, work)
        if why:
            return why
        log(f"4K CHECKED VMAF {final}, {gb(os.path.getsize(tmp))}: {src}")
        return finalize(row, tmp, t0, "4K")
    finally:
        for x in (video, tmp):
            if x and os.path.exists(x):
                os.remove(x)


def uhd_finish_remote(row, video, who, vmaf_note):
    """A 4K worker PC uploaded the encoded picture (already quality-checked there): assemble + safe replace here."""
    t0 = time.time()
    tmp = None
    try:
        why = uhd_floor_problem(row, video)
        if why:
            return why
        tmp, why = uhd_assemble(row, video, CONFIG["work_dir"])
        if why:
            return why
        log(f"4K CHECKED [{who}] VMAF {vmaf_note}, {gb(os.path.getsize(tmp))}: {row['path']}")
        return finalize(row, tmp, t0, who)
    finally:
        for x in (video, tmp):
            if x and os.path.exists(x):
                os.remove(x)


# 4K jobs on this server, one at a time, forever. A lease of 14 days: one film can take more than a day.
def uhd_worker():
    with db() as c:   # a 4K job that was running when Leanarr stopped goes back into the queue
        c.execute("update files set status='candidate', worker=null, lease_until=null where status='working' and worker='4K'")
    while True:
        if S("uhd_mode") != "shrink" or not S_bool("uhd_local") or not in_window(S("uhd_window")):
            time.sleep(60)
            continue
        with CLAIM_LOCK:
            row = next_candidate(uhd=1)
            if row:
                with db() as c:
                    c.execute("update files set status='working', worker='4K', lease_until=? where path=?",
                              (time.time() + 14 * 24 * H, row["path"]))
        if not row:
            time.sleep(600)
            continue
        try:
            result = uhd_encode(row)
        except Exception as e:
            result = f"failed: {e}"
        record_result(row, result, "4K")


# Files that fail the checks get their result stored and the next one is tried, at most 25 per request.
def claim_uhd(worker_name):
    """Give a 4K worker PC the next 4K job with its encode settings, or None."""
    if S("uhd_mode") != "shrink":
        return None, "4K mode is not 'shrink'"
    if not in_window(S("uhd_window")) or not in_window(S("remote_window")):
        return None, "outside the 4K / remote worker hours"
    with CLAIM_LOCK:
        for _ in range(25):
            row = next_candidate(uhd=1)
            if not row:
                return None, "no 4K candidates"
            try:
                plan, why = uhd_prepare(row)
            except Exception as e:
                plan, why = None, f"failed: {e}"
            if why:
                record_result(row, why, worker_name)
                continue
            with db() as c:   # long jobs: the worker's progress reports keep extending this
                c.execute("update files set status='working', worker=?, lease_until=? where path=?",
                          (worker_name, time.time() + UHD_LEASE, row["path"]))
            log(f"4K CLAIMED by {worker_name} [x265 {plan['preset']}]: {row['path']} ({gb(row['size'])}, {uhd_desc(plan)})")
            return {"id": row["id"], "name": os.path.basename(row["path"]), "size": row["size"],
                    "duration": row["duration"], "kind": "uhd", "uhd": plan}, None
    return None, "nothing eligible right now"


# ------------------------------------------------------------------ remote worker API
# Remembers a worker for the "Workers" list on the status page.
def worker_seen(name, kind, version, addr, note):
    with db() as c:
        c.execute("insert into workers(name, kind, version, addr, last_seen, note) values (?,?,?,?,?,?) "
                  "on conflict(name) do update set kind=excluded.kind, version=excluded.version, addr=excluded.addr, "
                  "last_seen=excluded.last_seen, note=excluded.note", (name, kind, version, addr, time.time(), note))


def claim(worker_name, kind, version=""):
    """Give a remote worker the next job (after the pre-checks), or None."""
    if worker_name in ("local", "4K"):   # the server's own two workers use these names: their running jobs would be taken over
        return None, f"the worker name {worker_name!r} is taken by the server itself; start the worker with another --name"
    # a worker only asks when it has nothing running -> anything still 'working' for it was lost
    # (outage, reboot, crash): put it back in the queue instead of waiting for the lease to run out
    with db() as c:
        lost = [r["path"] for r in c.execute("select path from files where status='working' and worker=?", (worker_name,))]
        if lost:
            c.execute("update files set status='candidate', worker=null, lease_until=null where status='working' and worker=?",
                      (worker_name,))
    for p in lost:
        log(f"REQUEUED (lost job, {worker_name} asked for new work): {p}")
    if kind == "uhd":   # 4K worker PC: only 4K jobs, never the normal shrink queue
        if version_tuple(version) < UHD_MIN_WORKER:   # older 4K workers ignore the bitrate floor
            return None, f"4K worker {version or '?'} is too old (needs {'.'.join(map(str, UHD_MIN_WORKER))}+; restart it to update)"
        return claim_uhd(worker_name)
    if S("mode") != "shrink":
        return None, "report mode"
    if not in_window(S("remote_window")):
        return None, "outside the remote worker hours"
    with CLAIM_LOCK:
        for _ in range(25):
            row = next_candidate()
            if not row:
                return None, "no candidates"
            why = precheck(row)
            if why:
                record_result(row, why, worker_name)
                continue
            with db() as c:
                c.execute("update files set status='working', worker=?, lease_until=? where path=?",
                          (worker_name, time.time() + int(S("lease_hours")) * H, row["path"]))
            info = ffprobe(row["path"])
            subs = [s.get("codec_name") for s in info["streams"] if s.get("codec_type") == "subtitle"]
            job = {"id": row["id"], "name": os.path.basename(row["path"]), "size": row["size"],
                   "duration": row["duration"], "pix_fmt": row["pix_fmt"], "subtitle_codecs": subs, "kind": kind,
                   "nvenc": {"cq": file_q("nvenc_cq", row), "preset": S("nvenc_preset"), "extra": checked_extra("nvenc_extra")},
                   "x265": {"crf": file_q("x265_crf", row), "preset": S("x265_preset"), "extra": checked_extra("x265_extra")}}
            again = f", again {row['q_drop']} steps higher quality (bitrate floor)" if row["q_drop"] else ""
            log(f"CLAIMED by {worker_name} ({kind}): {row['path']} ({gb(row['size'])}){again}")
            return job, None
    return None, "nothing eligible right now"


# The file behind a job number, only while that job is running. So the worker API can only read or replace files that were
# handed out, never a file the caller names. (untested)
def job_row(job_id):
    with db() as c:
        return c.execute("select rowid as id, * from files where rowid=? and status='working'", (job_id,)).fetchone()


# ------------------------------------------------------------------ web UI + API
CSS = """:root{--bg:#f6f7f9;--fg:#1d2433;--card:#fff;--mut:#667085;--acc:#0e7c66;--line:#e4e7ec;--warn:#b42318}
@media (prefers-color-scheme:dark){:root{--bg:#12151c;--fg:#e6e9ef;--card:#1b2029;--mut:#98a2b3;--acc:#3fc9a7;--line:#2a3140;--warn:#f97066}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}main{max-width:1100px;margin:auto;padding:16px}
a{color:var(--acc)}h1{margin:.2em 0}h1 small{color:var(--mut);font-size:.5em}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}.big{font-size:1.6em;font-weight:700;color:var(--acc)}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:10px;overflow:hidden;margin:8px 0 20px}
td,th{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{color:var(--mut);font-weight:600}
.mut{color:var(--mut)}.wrap{word-break:break-all}.scroll{overflow-x:auto}.warn{background:var(--warn);color:#fff;padding:10px;border-radius:8px;margin:10px 0}
form .row{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin:8px 0}
h1 .logo{display:inline-block;vertical-align:-7px;margin-right:10px;border-radius:8px}.login{max-width:360px;margin:40px auto}.login input{width:100%;box-sizing:border-box;margin:4px 0 10px}
.signout{display:inline}.signout button{background:none;color:var(--acc);padding:0;font:inherit;text-decoration:underline}
input[type=text],input[type=password],select{width:100%;max-width:520px;padding:6px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
button{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:10px 18px;font-size:15px;cursor:pointer}"""


# App logo (0.9.5): served at /logo.svg and /apple-touch-icon.png without a login, so the sign-in page shows it.
LOGO_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512" role="img" aria-label="Leanarr logo"><defs><linearGradient id="gALeanarr512" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#1d2a23"/><stop offset="1" stop-color="#0f1713"/></linearGradient></defs><rect width="512" height="512" rx="112" fill="url(#gALeanarr512)"/><rect x="14" y="14" width="484" height="484" rx="104" fill="none" stroke="#19c3a6" stroke-opacity=".45" stroke-width="6"/><rect x="176" y="196" width="160" height="120" rx="18" fill="none" stroke="#fff" stroke-width="26"/><path d="M238 228 L284 256 L238 284 Z" fill="#19c3a6"/><g fill="none" stroke="#19c3a6" stroke-width="26" stroke-linecap="round" stroke-linejoin="round"><path d="M104 124 L152 172 M116 172 H152 V136"/><path d="M408 124 L360 172 M396 172 H360 V136"/><path d="M104 388 L152 340 M116 340 H152 V376"/><path d="M408 388 L360 340 M396 340 H360 V376"/></g></svg>'.encode()
TOUCH_ICON_PNG = base64.b64decode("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")
LOGO_IMG = "<img src='/logo.svg' alt='' width='36' height='36' class='logo'>"


# The common page frame. title and body go in as they are: callers escape every value first.
def page(title, body, nav=True):
    links = ""
    if nav:
        links = (" · <a href='/'>status</a> · <a href='/settings'>settings</a> · "
                 "<a href='/worker-setup'>add a GPU worker</a> · <a href='/report.json'>report.json</a>")
        if not CONFIG["ui_password"] and get_login():
            links += " · <form class='signout' method='post' action='/logout'><button>sign out</button></form>"
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{title}</title>"
            f"<link rel='icon' type='image/svg+xml' href='/logo.svg'><link rel='apple-touch-icon' href='/apple-touch-icon.png'><style>{CSS}</style></head><body><main>{body}"
            f"<p class='mut'>Leanarr {VERSION} by H0m3Lab{links}</p></main></body></html>")


# --- Pages ---
# They only read. File names, worker names, reasons and log lines come from outside and go through html.escape. (untested)
def status_page():
    d = report_data()
    st = {s["status"]: s for s in d["by_status"]}
    cand, done = st.get("candidate", {}), st.get("done", {})
    warn = ("<div class='warn'>qBittorrent protection is OFF: files that are still seeding can be replaced "
            "(that breaks those torrents).</div>" if not S_bool("qbit_protection") else "")
    cards = "".join(f"<div class='card'><div class='mut'>{k}</div><div class='big'>{v}</div></div>" for k, v in [
        ("Candidates", f"{cand.get('n', 0):,}"), ("Estimated saving", gb(cand.get("est"))),
        ("Shrunk", f"{done.get('n', 0):,}"), ("Space saved", gb(done.get("saved"))),
        ("Protected (seeding)", f"{st.get('protected', {}).get('n', 0):,}"), ("Working", f"{st.get('working', {}).get('n', 0):,}")])
    esc = html.escape
    libs = "".join(f"<tr><td>{esc(l['library'])}</td><td>{l['n'] or 0:,}</td><td>{gb(l['bytes'])}</td><td>{gb(l['est'])}</td></tr>" for l in d["per_lib"])
    working = "".join(f"<tr><td class='wrap'>{esc(w['path'])}</td><td>{esc(w['worker'] or '')}</td></tr>" for w in d["working"]) or "<tr><td class='mut'>nothing right now</td></tr>"
    doneh = "".join(f"<tr><td class='wrap'>{esc(x['new_path'] or '')}</td><td>{gb(x['size'])} → {gb(x['new_size'])}</td><td>{esc(x['worker'] or '')}</td></tr>" for x in d["done"]) or "<tr><td class='mut'>none yet</td></tr>"
    reasons = "".join(f"<tr><td>{r['status']}</td><td>{esc(r['reason'] or '')}</td><td>{r['n']:,}</td><td>{gb(r['bytes'])}</td></tr>" for r in d["reasons"] if r["status"] != "candidate")
    top = "".join(f"<tr><td class='wrap'>{esc(t['path'])}</td><td>{t['vcodec']} {t['height'] or ''}p</td><td>{gb(t['size'])}</td><td>{gb(t['est_saving'])}</td></tr>" for t in d["top"][:25])
    events = "".join(f"<tr><td class='mut'>{dt.datetime.fromtimestamp(e['ts']):%m-%d %H:%M}</td><td class='wrap'>{esc(e['msg'])}</td></tr>" for e in d["events"])
    def ago(ts):
        s = int(time.time() - (ts or 0))
        return f"{s // 60} min ago" if s < 3600 else f"{s // 3600} h ago"
    wk = "".join(f"<tr><td><b>{esc(w['name'])}</b></td><td>{esc(w['kind'] or '')}</td><td>{esc(w['addr'] or '')}</td>"
                 f"<td>{'🟢 ' if time.time() - (w['last_seen'] or 0) < 900 else '⚪ '}{ago(w['last_seen'])}</td>"
                 f"<td class='mut'>{esc(w['note'] or '')}</td></tr>" for w in d["workers"]) \
        or "<tr><td class='mut'>no remote worker has checked in yet</td></tr>"
    ds = {x["status"]: x["n"] for x in d["dolby"]}
    dolby = ""
    if S("dolby_mode") != "off" or audio_work_enabled():
        dcards = "".join(f"<div class='card'><div class='mut'>{k}</div><div class='big'>{v:,}</div></div>" for k, v in [
            ("To do", ds.get("candidate", 0) + ds.get("wait", 0) + ds.get("working", 0)),
            ("Done", ds.get("done", 0)), ("Waiting (seeding)", ds.get("protected", 0)),
            ("Failed", ds.get("failed", 0))])
        drows = "".join(f"<tr><td>{esc(x['audio_status'])}</td><td class='wrap'>{esc(x['path'])}</td>"
                        f"<td class='mut'>{esc(x['audio_reason'] or '')}</td></tr>" for x in d["dolby_recent"]) \
            or "<tr><td class='mut'>nothing yet</td></tr>"
        dolby = (f"<h2>Audio tracks <small class='mut'>(Dolby {S('dolby_mode')} {S('dolby_codec')} {S('dolby_bitrate')}, "
                 f"languages {esc(S('audio_languages') or 'all')}, commentary "
                 f"{'removed' if S_bool('drop_commentary') else 'kept'}, hours {esc(S('dolby_window'))})</small></h2>"
                 f"<div class='cards'>{dcards}</div>"
                 f"<div class='scroll'><table>{drows}</table></div>")
    body = (f"<h1>{LOGO_IMG}Leanarr <small>mode <b>{S('mode')}</b> · local CPU {'on' if S_bool('local_worker') else 'off'} "
            f"({S('window')}) · remote workers {'on' if CONFIG['worker_token'] else 'off'} ({S('remote_window')}) "
            f"· 4K <b>{S('uhd_mode')}</b> ({'this server + ' if S_bool('uhd_local') else ''}4K workers, "
            f"{esc(S('uhd_window'))}, VMAF ≥ {S('uhd_vmaf')})</small></h1>{warn}"
            f"<div class='cards'>{cards}</div>{dolby}"
            f"<h2>Workers</h2><div class='scroll'><table>{wk}</table></div>"
            f"<h2>Working on</h2><div class='scroll'><table>{working}</table></div>"
            f"<h2>Recently shrunk</h2><div class='scroll'><table>{doneh}</table></div>"
            f"<h2>Candidates per library</h2><div class='scroll'><table><tr><th>Library</th><th>Files</th><th>Size</th><th>Est. saving</th></tr>{libs}</table></div>"
            f"<h2>Why files are skipped</h2><div class='scroll'><table><tr><th>Status</th><th>Reason</th><th>Files</th><th>Size</th></tr>{reasons}</table></div>"
            f"<h2>Biggest candidates</h2><div class='scroll'><table><tr><th>File</th><th>Codec</th><th>Size</th><th>Est. saving</th></tr>{top}</table></div>"
            f"<h2>Recent activity</h2><div class='scroll'><table>{events}</table></div>")
    return page("Leanarr", body)


# One form row per entry in SETTINGS. A checkbox sends nothing when it is off, so a hidden 'false' goes with it.
def settings_page(msg=""):
    rows = []
    for key, (default, kind, label, help_) in SETTINGS.items():
        val = S(key)
        if isinstance(kind, list):
            ctl = f"<select name='{key}'>" + "".join(f"<option{' selected' if o == val else ''}>{o}</option>" for o in kind) + "</select>"
        elif kind == "bool":
            ctl = (f"<input type='hidden' name='{key}' value='false'><label><input type='checkbox' name='{key}' value='true'"
                   f"{' checked' if S_bool(key) else ''}> on</label>")
        else:
            ctl = f"<input type='text' name='{key}' value='{html.escape(str(val))}'>"
        warn = " style='border-color:var(--warn)'" if key == "qbit_protection" else ""
        rows.append(f"<div class='row'{warn}><b>{html.escape(label)}</b><br>{ctl}<div class='mut'>{html.escape(help_)}</div></div>")
    note = f"<div class='card'>{html.escape(msg)}</div>" if msg else ""
    worker = "<p>Add a PC with an NVIDIA card as a helper: <a href='/worker-setup'>step-by-step instructions</a>.</p>"
    return page("Leanarr settings", f"<h1>Settings</h1>{note}<form method='post' action='/settings'>{''.join(rows)}"
                                     f"<p><button type='submit'>Save</button></p></form>{worker}")


# With an https LEANARR_WORKER_URL the command uses that address; without it the page warns about plain http.
# Proven: tests/test_audit_20261209.py SetupPage.test_https_worker_url_used_and_plain_http_needs_allow_http.
def worker_setup_page(host):
    """Step-by-step page to open on the GPU PC: one command to copy into an admin terminal."""
    plain_http = not CONFIG["worker_url"].startswith("https://")
    # the address goes into a PowerShell command: only what a host name and port can hold
    host = re.sub(r"[^A-Za-z0-9.:\[\]_-]", "", host)
    server = f"http://{host}" if plain_http else CONFIG["worker_url"]
    if not CONFIG["worker_token"]:
        return page("Add a GPU worker", "<h1>Add a GPU worker</h1><div class='warn'>Remote workers are off: "
                    "set LEANARR_WORKER_TOKEN on the server first.</div>")
    # the token guards the whole worker API: only show it when the page itself is behind a login
    behind_login = bool(CONFIG["ui_password"] or get_login())
    token = CONFIG["worker_token"] if behind_login else "PASTE-LEANARR_WORKER_TOKEN-HERE"
    if not CONFIG["worker_source"].startswith("https://"):
        return page("Add a GPU worker", "<h1>Add a GPU worker</h1><div class='warn'>LEANARR_WORKER_SOURCE must be an "
                    "https:// address (workers only install and update over HTTPS).</div>")
    # the installer comes from the release on GitHub (HTTPS), never from this plain-HTTP server
    src = CONFIG["worker_source"]
    cmd = ("[Net.ServicePointManager]::SecurityProtocol = 'Tls12'; "
           f"$s = Invoke-RestMethod {src}/v{VERSION}/Setup-LeanarrWorker.ps1; "
           f"& ([scriptblock]::Create($s)) -Server '{server}' -Token '{token}'"
           + ("" if src == "https://raw.githubusercontent.com/H0m3Lab/leanarr" else f" -Source '{src}'")
           + (" -AllowHttp" if plain_http else ""))
    cmd_uhd = cmd + " -Kind uhd"
    token_note = "" if behind_login else (
        "<div class='warn'>The worker key is not shown because this page has no login. "
        "Replace PASTE-LEANARR_WORKER_TOKEN-HERE with LEANARR_WORKER_TOKEN from the server's .env file.</div>")
    if plain_http:
        token_note += ("<div class='warn'>Workers would use plain http: the worker key and the videos cross the network "
                       "unencrypted (the command says -AllowHttp). Put an https reverse proxy in front of this server "
                       "and set LEANARR_WORKER_URL to its https:// address.</div>")
    esc = html.escape
    body = f"""<h1>Add a GPU worker</h1>{token_note}
<p>Do this <b>on the PC with the NVIDIA graphics card</b>. It takes about 5 minutes and needs the internet once
(it downloads Python and ffmpeg). Afterwards the PC helps shrink videos in the background; nothing else changes on it.</p>
<div class='row card'><b>1. Open an administrator terminal</b><br>
Right-click the <b>Start</b> button → <b>Terminal (Admin)</b> (on older Windows 10: <b>Windows PowerShell (Admin)</b>) →
click <b>Yes</b> when Windows asks.</div>
<div class='row card'><b>2. Copy this command</b><br>
<textarea id='cmd' readonly rows='4' style='width:100%;font:13px monospace;margin:6px 0'>{esc(cmd)}</textarea>
<button onclick="navigator.clipboard.writeText(document.getElementById('cmd').value).then(()=>this.textContent='Copied!')">Copy</button>
<span class='mut'>(or select all the text and press Ctrl+C)</span></div>
<div class='row card'><b>3. Paste it into the terminal and press Enter</b><br>
Right-click in the terminal window (or Ctrl+V), then <b>Enter</b>. Wait until it says
<b style='color:var(--acc)'>Leanarr Worker installed and started.</b> Then close the window.</div>
<div class='row card'><b>4. Check it here</b><br>The worker shows up on the <a href='/'>status page</a> once it gets its
first job (only in <b>shrink</b> mode and inside the "Remote worker hours" on the <a href='/settings'>settings page</a>).
Its log on that PC: <code>C:\\LeanarrWorker\\logs\\worker.log</code>.</div>
<div class='row card'><b>4K worker (optional, any fast CPU, no graphics card needed)</b><br>
Takes the 4K mode's heavy work (quality tests, x265 encode, quality check) off this server. Same steps, this command
(it can run next to a GPU worker on the same PC: own task "Leanarr 4K Worker", log <code>C:\\LeanarrWorker\\logs\\worker-4k.log</code>).
Needs about twice the size of the biggest 4K movie free on C:.
<textarea id='cmd4k' readonly rows='4' style='width:100%;font:13px monospace;margin:6px 0'>{esc(cmd_uhd)}</textarea>
<button onclick="navigator.clipboard.writeText(document.getElementById('cmd4k').value).then(()=>this.textContent='Copied!')">Copy</button>
Then turn off "4K: encode on this server too" on the <a href='/settings'>settings page</a> if this server should not encode 4K itself.</div>
<details class='row card'><summary><b>What the command does / how to remove it</b></summary>
<p>It downloads <code>Setup-LeanarrWorker.ps1</code> of this Leanarr version from GitHub (HTTPS) and runs it: checks the
NVIDIA driver, installs Python 3.12 (winget), downloads ffmpeg (gyan.dev, checksum verified) and the worker (same GitHub
release), does a 2-second GPU test, and creates the background task <b>Leanarr Worker</b> (starts with Windows, no
login needed) in <code>C:\\LeanarrWorker</code>. The task runs as the low-rights Windows account LOCAL SERVICE, not as
an administrator, and can only write to its own program, work and log folders. When this server is updated, the worker
fetches the matching release from GitHub at its next start; it never runs code sent by this server.
The PC only downloads one video at a time from this server, encodes it on the GPU and sends it back. It never
touches the media library.</p>
<p>Remove (admin terminal): <code>Unregister-ScheduledTask -TaskName "Leanarr Worker" -Confirm:$false;
Remove-Item C:\\LeanarrWorker -Recurse -Force</code></p></details>
<p class='mut'>The command contains this server's worker key; it's only shown on your home network.</p>"""
    return page("Add a GPU worker", body)


# Checks and stores the posted settings one by one: a bad value is skipped and named in the answer, the good ones are saved.
# Then every known file is decided again with the new settings. Returns the text shown on the page.
def save_settings(form):
    errors = []
    with db() as c:
        for key, (default, kind, label, _) in SETTINGS.items():
            vals = form.get(key)
            if vals is None:
                continue
            v = vals[-1].strip()  # checkbox: hidden 'false' + checked 'true' -> last wins
            if isinstance(kind, list) and v not in kind:
                errors.append(f"{label}: must be one of {', '.join(kind)}"); continue
            if kind.__class__ is str and kind.startswith(("int:", "float:")):
                typ, lo, hi = kind.split(":")
                try:
                    num = (int if typ == "int" else float)(v)
                    if not float(lo) <= num <= float(hi):
                        raise ValueError
                except ValueError:
                    errors.append(f"{label}: must be a number between {lo} and {hi}"); continue
            if key in ("window", "remote_window", "dolby_window", "uhd_window") and v.lower() not in ("always", "never", "none", "off")                     and not (re.fullmatch(r"\d\d:\d\d-\d\d:\d\d", v) and window_valid(v)):
                errors.append(f"{label}: use HH:MM-HH:MM (00:00 to 23:59), 'always' or 'never'"); continue
            if key == "library_order":
                libs = {l.rstrip("/") for l in CONFIG["libraries"]}
                parts = [x.strip().rstrip("/") for x in v.split(",") if x.strip()]
                bad = [x for x in parts if x not in libs]
                if bad:
                    errors.append(f"{label}: not a library: {', '.join(bad)} (libraries: {', '.join(sorted(libs))})"); continue
                v = ",".join(parts)
            if key == "ignore_groups":
                parts = [x.strip() for x in v.split(",") if x.strip()]
                bad = [x for x in parts if not group_list(x) or re.search(r"[\s/\\]", x)]
                if bad:
                    errors.append(f"{label}: not a group name: {', '.join(bad)} (separate names with commas)"); continue
                v = ",".join(parts)
            if key == "audio_languages":
                v = ",".join(x.strip().lower() for x in v.split(",") if x.strip())
                if v and not re.fullmatch(r"[a-z]{2,3}(,[a-z]{2,3})*", v):
                    errors.append(f"{label}: use language codes like eng or eng,jpn"); continue
            if key.endswith("_extra"):
                problem = extra_problem(v)
                if problem:
                    errors.append(f"{label}: {problem}"); continue
            if key == "uhd_x265_params":
                problem = x265_params_problem(v)
                if problem:
                    errors.append(f"{label}: {problem}"); continue
            c.execute("insert into settings(key,value) values(?,?) on conflict(key) do update set value=excluded.value", (key, v))
    reclassify_all()
    log("settings saved" + (f" (with errors: {'; '.join(errors)})" if errors else ""))
    return "Saved." if not errors else "Saved, except: " + "; ".join(errors)


# ------------------------------------------------------------------ web login
# 0.8.0: with no LEANARR_UI_PASSWORD, the first person to open the page creates the admin login (user + password);
# everyone after that gets a sign-in page. The password is kept only as a PBKDF2 hash; a signed cookie keeps you
# signed in (30 days). `leanarr.py --reset-login` clears it, so the next visitor creates a new one. Outside the login on
# purpose: /health (monitoring), /version + /download/* (workers, nothing secret) and /api/worker/* (worker token).

PBKDF2_ITER = 600_000
SESSION_DAYS = 30
COOKIE = "leanarr_session"
USER_RE = re.compile(r"[A-Za-z0-9._@-]{1,64}")
MIN_PW = 12
FAILS = {}  # client address -> (sign-in attempts, time of the first one)
FAILS_LOCK = threading.Lock()
MAX_FAILS, FAIL_WINDOW = 10, 900


# Slow on purpose (PBKDF2), with a random salt. Proven: tests/test_login.py LoginTest.test_password_is_hashed.
def hash_pw(pw, salt=None, iterations=PBKDF2_ITER):
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def check_pw(pw, stored):
    try:
        algo, iterations, salt, _ = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        return hmac.compare_digest(hash_pw(pw, bytes.fromhex(salt), int(iterations)), stored)
    except ValueError:
        return False


def get_login():
    """(user, pw_hash, session_key) or None while nobody has set up the login yet."""
    with db() as c:
        r = c.execute("select user, pw_hash, session_key from login where id = 1").fetchone()
    return tuple(r) if r else None


# Proven: tests/test_login.py LoginTest.test_first_one_wins.
def create_login(user, pw):
    """Save the first login and return its session key, or None if someone already set one (first one wins)."""
    key = secrets.token_hex(32)
    try:
        with db() as c:
            c.execute("insert into login values (1, ?, ?, ?, ?)", (user, hash_pw(pw), key, time.time()))
        return key
    except sqlite3.IntegrityError:
        return None


# Proven: tests/test_login.py LoginTest.test_sign_out_ends_every_session.
def end_all_sessions():
    """New session key: every signed-in browser (and any copied cookie) has to sign in again."""
    with db() as c:
        c.execute("update login set session_key = ? where id = 1", (secrets.token_hex(32),))


def reset_login():
    with db() as c:
        c.execute("delete from login")


# The cookie value: user, end time and a signature. Nothing is stored on the server, so only a new session key ends a
# session early.
def make_session(user, key, days=SESSION_DAYS):
    msg = f"{user}|{int(time.time()) + days * 86400}"
    sig = hmac.new(bytes.fromhex(key), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{msg}|{sig}".encode()).decode()


# Proven: tests/test_login.py LoginTest.test_session_helpers.
def session_ok(value, login):
    """True if the cookie was signed with the current login's key, is for its user and has not expired."""
    if not value or not login:
        return False
    try:
        user, exp, sig = base64.urlsafe_b64decode(value.encode()).decode().rsplit("|", 2)
        want = hmac.new(bytes.fromhex(login[2]), f"{user}|{exp}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, want) and user == login[0] and int(exp) > time.time()
    except (ValueError, UnicodeDecodeError):
        return False


# Slows down password guessing.
# Proven: tests/test_login.py LoginTest.test_attempt_limit and test_attempt_limit_is_atomic.
def take_attempt(addr):
    """Check the limit and count this sign-in attempt in one step (under the lock, before the password check), so
    parallel attempts cannot pass the limit. False = over the limit. A successful sign-in clears the count; a right
    LEANARR_UI_PASSWORD only takes back its own attempt.
    Behind a reverse proxy every client shares the proxy's address, so ten wrong guesses lock everyone out for
    15 minutes (accepted: open Leanarr by IP address meanwhile)."""
    with FAILS_LOCK:
        n, first = FAILS.get(addr, (0, 0))
        if time.time() - first > FAIL_WINDOW:
            n, first = 0, time.time()
        if n >= MAX_FAILS:
            return False
        FAILS[addr] = (n + 1, first)
        return True


def setup_page(msg=""):
    err = f"<div class='warn'>{html.escape(msg)}</div>" if msg else ""
    return page("Leanarr: create admin login", (
        "<div class='login'><h1>" + LOGO_IMG + "Welcome to Leanarr</h1>"
        "<p>No login is set up yet. Choose the admin user name and password for this page. "
        "<b>The first person to do this sets it.</b></p>" + err +
        "<form method='post' action='/setup'>"
        "<label>User name<input type='text' name='user' autocomplete='username' required maxlength='64'></label>"
        f"<label>Password (at least {MIN_PW} characters)"
        "<input type='password' name='pw' autocomplete='new-password' required></label>"
        "<label>Password again<input type='password' name='pw2' autocomplete='new-password' required></label>"
        "<button>Create login</button></form></div>"), nav=False)


def login_page(msg=""):
    err = f"<div class='warn'>{html.escape(msg)}</div>" if msg else ""
    return page("Leanarr: sign in", (
        "<div class='login'><h1>" + LOGO_IMG + "Leanarr</h1>" + err +
        "<form method='post' action='/login'>"
        "<label>User name<input type='text' name='user' autocomplete='username' required></label>"
        "<label>Password<input type='password' name='pw' autocomplete='current-password' required></label>"
        "<button>Sign in</button></form></div>"), nav=False)


UPLOADS, UPLOADS_LOCK = set(), threading.Lock()   # job numbers whose result is being received or checked right now


# --- Web server: every request comes through here ---
# Who may call what:
#   /setup, /login, /logout              anyone (first login, sign in; sign out needs a valid session to do anything)
#   /, /settings, /worker-setup, /report.json   signed-in browser (ui_ok); saving settings also needs same_origin
#   /logo.svg, /apple-touch-icon.png, /health, /version, /download/*   anyone, nothing secret in them
#   /api/worker/*                        the worker token (authed)
# Proven: tests/test_login.py LoginTest.test_open_routes_stay_open, test_first_run_sends_everyone_to_setup and
# test_session_cookie_and_flags.
# What a page may load: its own inline style and script (the Copy buttons), the logo, nothing from elsewhere.
CSP = ("default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; form-action 'self'; "
       "base-uri 'none'; frame-ancestors 'none'")


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # a client that stops sending mid-request cannot hold a thread forever (long enough for a slow worker upload)
    timeout = 120

    # Python's own line per request is switched off; what matters goes through log().
    def log_message(self, *a):
        pass

    def handle_one_request(self):
        self.body_read = False   # one handler object serves every request on a connection
        super().handle_one_request()

    # "Go on, send the body" (curl asks for it) is not the answer yet: no extra headers, the connection stays open.
    def handle_expect_100(self):
        self.send_response_only(100)
        super().end_headers()
        return True

    # Every answer passes here. An answer sent before the request's body was read closes the connection, so the unread rest
    # is never taken for the next request. Proven: tests/test_fixes_096.py WebTest.test_unread_body_is_not_the_next_request
    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "same-origin")
        if self.command in ("POST", "PUT") and not self.body_read:
            self.close_connection = True
            self.send_header("Connection", "close")
        super().end_headers()

    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    # Worker API: the token in X-Leanarr-Token, compared in constant time. No LEANARR_WORKER_TOKEN set = the API is closed.
    # Without the token: 403. Proven: tests/test_login.py LoginTest.test_open_routes_stay_open.
    def authed(self):
        tok = CONFIG["worker_token"]
        if not tok or not hmac.compare_digest(self.headers.get("X-Leanarr-Token", "").encode(), tok.encode()):
            self.send(403, "worker token missing or wrong")
            return False
        return True

    # Used only while no login exists yet. Proven: tests/test_login.py LoginTest.test_setup_refuses_unknown_host_name.
    def host_ok(self):
        """Answer only under an IP address or a known name, so a DNS-rebinding web page (its own name pointing
        at this server) can neither use the page nor claim the first login."""
        host = (urllib.parse.urlsplit("//" + (self.headers.get("Host") or "")).hostname or "").lower()
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            pass
        if host == "localhost" or host in CONFIG["allowed_hosts"]:
            return True
        self.send(403, f"unknown host name {host!r}: open Leanarr by IP address, or add the name to "
                       "LEANARR_ALLOWED_HOSTS")
        return False

    def redirect(self, where, cookie=None):
        self.send_response(303)
        self.send_header("Location", where)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def cookie(self):
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return ""
        return jar[COOKIE].value if COOKIE in jar else ""

    def scheme(self):
        """https only when a trusted reverse proxy (LEANARR_TRUSTED_PROXIES) says so; this server itself speaks http."""
        if self.client_address[0] in CONFIG["trusted_proxies"] and \
                self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            return "https"
        return "http"

    # HttpOnly: scripts cannot read it. SameSite=Strict: other sites cannot use it.
    # Proven: tests/test_login.py LoginTest.test_session_cookie_and_flags.
    def session_cookie(self, value, max_age):
        # Secure when the page came through a trusted https reverse proxy (the browser then never sends it over http)
        secure = "; Secure" if self.scheme() == "https" else ""
        return f"{COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

    # Proven: tests/test_login.py LoginTest.test_oversized_form_refused.
    def read_form(self):
        """The posted form, or None after answering 411 (no fixed length) or 413 (not 0-64 KB) and closing the
        connection: a cut-off form could save a wrong value."""
        if self.headers.get("Transfer-Encoding"):
            self.send(411, "send the form with a Content-Length")
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= 64 * 1024:
            self.send(413)
            return None
        self.body_read = True
        return urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)

    def ui_ok(self):
        """Web UI pages: LEANARR_UI_PASSWORD (browser login, older setups) if set, else the built-in login."""
        pw = CONFIG["ui_password"]
        if not pw:
            login = get_login()
            if login is None:  # first start: send everyone to "create admin login"
                if self.host_ok():
                    self.redirect("/setup")
                return False
            if session_ok(self.cookie(), login):
                return True
            self.redirect("/login")
            return False
        # LEANARR_UI_PASSWORD (older setups): the browser sends the header with every request, so only wrong
        # passwords are counted, with the same limit as /login (2026-12-09 Claude audit).
        # Proven: tests LoginTest.test_basic_auth_attempt_limit.
        got = self.headers.get("Authorization", "")
        if got.startswith("Basic "):
            addr = self.client_address[0]
            if not take_attempt(addr):   # counted before the check, so parallel guesses cannot pass the limit
                body = b"Too many failed sign-ins. Wait 15 minutes."
                self.send_response(429)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return False
            try:
                if hmac.compare_digest(base64.b64decode(got[6:]).decode("utf-8", "replace").split(":", 1)[-1]
                                       .encode(), pw.encode()):
                    with FAILS_LOCK:   # the right password is not an attempt: take it back
                        n, first = FAILS.get(addr, (1, 0))
                        FAILS[addr] = (max(0, n - 1), first)
                    return True
            except ValueError:
                pass
            log(f"web sign-in failed from {addr}")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Leanarr"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    # GET /setup and /login: shows whichever of the two fits the current state.
    def login_get(self):
        if CONFIG["ui_password"]:
            return self.redirect("/")
        login = get_login()
        if self.path == "/setup" and login:
            return self.redirect("/login")
        if self.path == "/login" and not login:
            return self.redirect("/setup")
        if self.path == "/setup":
            return self.send(200, setup_page(), "text/html; charset=utf-8") if self.host_ok() else None
        return self.send(200, login_page(), "text/html; charset=utf-8")

    # POST /setup, /login and /logout. Sign-out changes the session key, so it ends the session on every device.
    def login_post(self):
        if CONFIG["ui_password"]:
            return self.redirect("/")
        if not self.same_origin():
            return self.send(403, "cross-site request refused")
        form = self.read_form()
        if form is None:
            return
        field = lambda k: (form.get(k) or [""])[0]  # noqa: E731
        html_page = "text/html; charset=utf-8"
        if self.path == "/logout":
            if session_ok(self.cookie(), get_login()):  # only a signed-in browser may sign everyone out
                end_all_sessions()
            return self.redirect("/login", self.session_cookie("", 0))
        if self.path == "/setup":
            if not self.host_ok():
                return
            if get_login():
                return self.redirect("/login")
            user, pw = field("user").strip(), field("pw")
            if not USER_RE.fullmatch(user):
                return self.send(200, setup_page("User name: 1-64 letters, digits, dot, dash, underscore or @."), html_page)
            if len(pw) < MIN_PW:
                return self.send(200, setup_page(f"The password needs at least {MIN_PW} characters."), html_page)
            if pw != field("pw2"):
                return self.send(200, setup_page("The two passwords are different."), html_page)
            key = create_login(user, pw)
            if not key:
                return self.redirect("/login")  # someone else was a moment faster
            log(f"web login created for user {user}")
            return self.redirect("/", self.session_cookie(make_session(user, key), SESSION_DAYS * 86400))
        # /login
        login = get_login()
        if not login:
            return self.redirect("/setup")
        addr = self.client_address[0]
        if not take_attempt(addr):
            return self.send(429, login_page("Too many failed sign-ins. Wait 15 minutes."), html_page)
        user, pw = field("user").strip(), field("pw")
        # both parts are always checked (&, not and), so the answer time does not tell whether the user name exists
        if hmac.compare_digest(user.encode(), login[0].encode()) & check_pw(pw, login[1]):
            with FAILS_LOCK:
                FAILS.pop(addr, None)
            return self.redirect("/", self.session_cookie(make_session(login[0], login[2]), SESSION_DAYS * 86400))
        log(f"web sign-in failed from {addr}")
        return self.send(200, login_page("Wrong user name or password."), html_page)

    def same_origin(self):
        """Refuse form posts that come from another site (or say nothing about where they come from).
        Proven: tests/test_audit_20261209.py ForwardedProto.test_origin_must_match_the_scheme and
        tests/test_login.py LoginTest.test_settings_post_needs_login_and_same_origin."""
        src = self.headers.get("Origin") or self.headers.get("Referer") or ""
        u = urllib.parse.urlsplit(src)
        return bool(src) and u.netloc == self.headers.get("Host", "") and u.scheme == self.scheme()

    # Body of a worker request. Only called after authed(), so the size is not limited.
    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.body_read = not self.headers.get("Transfer-Encoding")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if self.path in ("/setup", "/login"):
            return self.login_get()
        if self.path in ("/logo.svg", "/apple-touch-icon.png"):
            svg = self.path == "/logo.svg"
            return self.send(200, LOGO_SVG if svg else TOUCH_ICON_PNG, "image/svg+xml" if svg else "image/png",
                             {"Cache-Control": "public, max-age=86400"})
        if self.path in ("/", "/index.html", "/settings", "/worker-setup") or self.path.startswith("/report.json"):
            if not self.ui_ok():
                return
        if self.path in ("/", "/index.html"):
            return self.send(200, status_page(), "text/html; charset=utf-8")
        if self.path == "/settings":
            return self.send(200, settings_page(), "text/html; charset=utf-8")
        if self.path == "/worker-setup":
            return self.send(200, worker_setup_page(self.headers.get("Host") or f"localhost:{CONFIG['port']}"),
                             "text/html; charset=utf-8")
        if self.path.startswith("/report.json"):
            return self.send(200, json.dumps(report_data(), default=str), "application/json")
        if self.path == "/health":
            try:
                with db() as c:
                    c.execute("select count(*) from settings").fetchone()
            except sqlite3.Error as e:
                print(f"health: database: {e}", flush=True)
                return self.send(503, "database problem")
            return self.send(200, "ok")
        if self.path == "/version":   # workers update to this release from worker_source (HTTPS), never from here
            return self.send(200, VERSION)
        if self.path in ("/download/leanarr_worker.py", "/download/Setup-LeanarrWorker.ps1"):
            # Copies of the worker program and installer, for setting up a worker by hand. The Windows installer and its
            # updates do not use these: they come from worker_source over HTTPS. The two names are fixed, so the
            # address can never name another file.
            name = self.path.rsplit("/", 1)[1]
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), "rb") as f:
                ctype = "text/x-python" if name.endswith(".py") else "application/octet-stream"
                self.send_response(200)
                body = f.read()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f"attachment; filename={name}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        m = re.fullmatch(r"/api/worker/source/(\d+)", self.path)
        if m and self.authed():
            row = job_row(int(m.group(1)))
            if not row:
                return self.send(404, "no such job")
            # GET /api/worker/source/<id>: the original file of a running job
            size = os.path.getsize(row["path"])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(row["path"], "rb") as f:
                shutil.copyfileobj(f, self.wfile, 4 * 1024 * 1024)
            return
        if not m:
            self.send(404, "not found")

    def do_POST(self):
        if self.path in ("/setup", "/login", "/logout"):
            return self.login_post()
        if self.path == "/settings":
            if not self.ui_ok():
                return
            if not self.same_origin():
                return self.send(403, "cross-site request refused")
            form = self.read_form()
            if form is None:
                return
            return self.send(200, settings_page(save_settings(form)), "text/html; charset=utf-8")
        if not self.authed():
            return
        # POST /api/worker/claim: the next job as JSON, or 204 when there is none
        if self.path == "/api/worker/claim":
            body = self.read_json()
            name, kind = str(body.get("name") or "remote")[:40], str(body.get("kind") or "nvenc")
            job, why = claim(name, kind, str(body.get("version") or ""))
            worker_seen(name, kind, str(body.get("version") or "")[:20], self.client_address[0],
                        f"job: {job['name']}" if job else f"idle ({why})")
            if not job:
                return self.send(204)
            try:
                return self.send(200, json.dumps(job), "application/json")
            except OSError:   # the worker gave up waiting (e.g. qBittorrent was slow): it never got this job
                with db() as c:
                    c.execute("update files set status='candidate', worker=null, lease_until=null "
                              "where rowid=? and status='working'", (job["id"],))
                log(f"REQUEUED (worker {name} hung up before it got the job): {job['name']}")
        # POST /api/worker/fail/<id>: the worker gave up. Transfer problems go back in the queue, the rest is a failure.
        m = re.fullmatch(r"/api/worker/fail/(\d+)", self.path)
        if m:
            body = self.read_json()
            row = job_row(int(m.group(1)))
            if row and row["id"] in UPLOADS:   # another worker's result of this job is being checked: that one decides
                return self.send(200, "ok")
            if row:
                err = str(body.get("error"))[:250]
                if re.search(r"(?i)download incomplete|timed out|connection|reset by peer|server not reachable"
                             r"|not enough space on the worker", err):
                    # transfer problem (e.g. Leanarr restarted mid-download): not the file's fault -> back in the queue
                    with db() as c:
                        c.execute("update files set status='candidate', worker=null, lease_until=null where path=?", (row["path"],))
                    log(f"REQUEUED (transfer problem, {row['worker']}): {row['path']}: {err}")
                else:
                    record_result(row, "failed: worker: " + err, row["worker"] or "remote")
            return self.send(200, "ok")
        m = re.fullmatch(r"/api/worker/progress/(\d+)", self.path)
        if m:   # long 4K jobs: progress note for the status page, optional log line, lease extended
            body = self.read_json()
            row = job_row(int(m.group(1)))
            if not row:
                return self.send(404, "no such job")
            with db() as c:
                c.execute("update files set lease_until=max(coalesce(lease_until,0), ?) where path=?",
                          (time.time() + UHD_LEASE, row["path"]))
                if body.get("note"):
                    c.execute("update workers set note=?, last_seen=? where name=?",
                              (str(body["note"])[:200], time.time(), row["worker"]))
            if body.get("log"):
                log(f"  [{row['worker']}] {str(body['log'])[:300]}")
            return self.send(200, "ok")
        m = re.fullmatch(r"/api/worker/report/(\d+)", self.path)
        if m:   # a 4K worker decided not to encode (quality target not reached / too small a saving)
            body = self.read_json()
            row = job_row(int(m.group(1)))
            if not row:
                return self.send(404, "no such job")
            res = str(body.get("result") or "")[:300]
            if not res.startswith(("kept: ", "too-small-gain: ")):
                res = "failed: worker: " + res
            record_result(row, res, row["worker"] or "remote")
            return self.send(200, "ok")
        self.send(404, "not found")

    # PUT /api/worker/result/<id>: the worker's encoded file. The answer comes after all checks and the replace, which can take
    # minutes. The upload is matched by job number only, so a late one counts as the current holder's; the checks in finalize()
    # are the same for everyone. One upload per job at a time: two workers can hold the same job when a time limit ran out, and
    # both would write the same file. Proven: tests/test_fixes_096.py WebTest.test_second_upload_of_a_job_is_refused
    def do_PUT(self):
        m = re.fullmatch(r"/api/worker/result/(\d+)", self.path)
        if not m or not self.authed():
            return self.send(404, "not found") if not m else None
        row = job_row(int(m.group(1)))
        if not row:
            return self.send(404, "no such job (expired or already handled)")
        with UPLOADS_LOCK:
            if row["id"] in UPLOADS:
                return self.send(409, "another upload of this job is running")
            UPLOADS.add(row["id"])
        try:
            self.take_result(row)
        finally:
            with UPLOADS_LOCK:
                UPLOADS.discard(row["id"])

    # The part of the upload after the checks above: receive, verify, replace, answer.
    def take_result(self, row):
        os.makedirs(CONFIG["work_dir"], exist_ok=True)
        tmp = os.path.join(CONFIG["work_dir"], f"remote-{row['id']}{'.video' if row['uhd'] else ''}.mkv")
        left = int(self.headers.get("Content-Length") or 0)
        with open(tmp, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(left, 4 * 1024 * 1024))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        self.body_read = not left
        if left:
            os.remove(tmp)
            record_result(row, "failed: upload incomplete", row["worker"] or "remote")
            return self.send(400, json.dumps({"result": "upload incomplete"}), "application/json")
        who = row["worker"] or "remote"
        try:
            if row["uhd"]:
                result = uhd_finish_remote(row, tmp, who, str(self.headers.get("X-Leanarr-Vmaf") or "?")[:80])
            else:
                result = finalize(row, tmp, row["lease_until"] - int(S("lease_hours")) * H, who)
        except Exception as e:
            result = f"failed: {e}"
            if os.path.exists(tmp):
                os.remove(tmp)
        record_result(row, result, who)
        self.send(200, json.dumps({"result": result}), "application/json")


# ------------------------------------------------------------------ main
# Starts the background threads and then scans every LEANARR_SCAN_HOURS (after an error: again in 5 minutes).
# --scan, --once and --reset-login do one thing and exit.
def main():
    ap = argparse.ArgumentParser(description="Leanarr - seed-aware library shrinker")
    ap.add_argument("--scan", action="store_true", help="scan once, print the report, exit")
    ap.add_argument("--once", action="store_true", help="scan once and shrink everything eligible now (local worker)")
    ap.add_argument("--reset-login", action="store_true",
                    help="remove the web login; the next person to open the page creates a new one")
    a = ap.parse_args()
    init_db()
    try:   # it holds the password hash and the key that signs sessions; -wal and -shm hold parts of the same data
        for name in (CONFIG["db"], CONFIG["db"] + "-wal", CONFIG["db"] + "-shm"):
            if os.path.exists(name):
                os.chmod(name, 0o600)
    except OSError as e:   # another owner, or a share without file modes: never a reason not to start
        log(f"could not make the database private ({e}); let the container's user own it")
    if a.reset_login:
        reset_login()
        print("Web login removed. The next person to open the page creates a new one.")
        return
    reclassify_all()   # settings changed in the environment since the last start
    log(f"Leanarr {VERSION} starting: mode={S('mode')} libraries={CONFIG['libraries']} local={S('local_worker')} "
        f"window={S('window')} remote={'on' if CONFIG['worker_token'] else 'off'} qbit_protection={S('qbit_protection')}")
    for key in ("window", "remote_window", "dolby_window", "uhd_window"):
        w = (S(key) or "").strip().lower()
        if w not in ("always", "", "*", "never", "none", "off") and not window_valid(w):
            log(f"{SETTINGS[key][2]}: {w!r} is not a valid time range, so it counts as 'never' (use 00:00 to 23:59)")
    if a.scan or a.once:
        scan()
        if a.once:
            local_worker(once=True)
        print_report()
        return
    srv = ThreadingHTTPServer(("0.0.0.0", CONFIG["port"]), Web)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=local_worker, daemon=True).start()
    threading.Thread(target=audio_worker, daemon=True).start()
    threading.Thread(target=uhd_worker, daemon=True).start()
    while True:
        ok = True
        try:
            release_finished_seeds()
        except Exception as e:
            ok = False
            log(f"release check error: {e}")
        try:
            scan()
        except Exception as e:
            ok = False
            log(f"scan error: {e}")
        # after a reboot the other containers may not be up yet: retry in 5 min instead of waiting hours
        time.sleep(CONFIG["scan_hours"] * 3600 if ok else 300)


if __name__ == "__main__":
    main()
