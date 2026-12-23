#!/usr/bin/env python3
"""Leanarr remote worker (by H0m3Lab) - encode jobs on another machine, e.g. a PC with an NVIDIA GPU.

The worker never touches the library. It:
  1. asks the Leanarr server for a job      (POST /api/worker/claim)
  2. downloads the source file over HTTP     (GET  /api/worker/source/<id>)
  3. encodes it locally (NVENC on the GPU, or libx265 on the CPU)
  4. uploads the result                      (PUT  /api/worker/result/<id>)
The server then verifies it and, only if everything checks out, swaps it into the library
(all seeding/torrent protection stays on the server).

    LEANARR_WORKER_TOKEN=TOKEN python leanarr_worker.py --server https://YOUR-LEANARR-HOST --kind nvenc
Options: --name (default: computer name), --work-dir, --ffmpeg/--ffprobe (paths),
         --once (one job, then exit), --poll (seconds between empty polls, default 300).
Reads and writes: only its own work folder (source, result and samples of the current job) and the --log-file.
Runs: ffmpeg. Started by hand or, on Windows, by the scheduled task that Setup-LeanarrWorker.ps1 creates.
Not trusted: the server's answers (every job is checked before use, see job_problem) and the video files.
Only the Python standard library + ffmpeg are needed (Windows: an ffmpeg build with NVENC,
e.g. the gyan.dev "full" build).
"""
import argparse, http.client, json, math, os, platform, re, shlex, shutil, ssl, subprocess, sys, tempfile, time, urllib.parse


# --- Child processes ---
# ffmpeg parses untrusted media files: it gets only what it needs to run, never the worker key.
# Proven: tests/test_audit_20261209.py ChildEnvironment.test_children_never_get_the_keys and
# test_every_child_process_goes_through_child_env.
CHILD_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "TZ", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "WINDIR",
                  "SYSTEMDRIVE", "PATHEXT", "COMSPEC", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "USERPROFILE",
                  "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES",
                  "NVIDIA_DRIVER_CAPABILITIES")


def child_env():
    return {k: v for k, v in os.environ.items() if k.upper() in CHILD_ENV_KEYS}


# A tool that hangs is killed and the job fails, instead of blocking this worker for ever.
def run_child(cmd, **kw):
    kw.setdefault("timeout", 7 * 24 * 3600)   # = the longest lease the server allows
    return subprocess.run(cmd, env=child_env(), **kw)


def popen_child(cmd, **kw):
    return subprocess.Popen(cmd, env=child_env(), **kw)

VERSION = "0.9.7"


# --- Log and server connection ---
# Set by --log-file; None = only print.
LOG_FILE = None


# Prints and, with --log-file, also writes to the file. A full or locked disk never stops a job.
def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    if LOG_FILE:
        try:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 5 * 1024 * 1024:
                os.replace(LOG_FILE, LOG_FILE + ".old")
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


# Proven: tests/test_audit_20261209.py WorkerTransport.test_plain_http_refused_unless_allowed and
# test_https_is_used_and_certificate_checked.
class Server:
    """The Leanarr server. https:// is checked against the system's trusted certificates. Plain http:// sends the
    worker key and the videos readable by anyone on the network, so it needs allow_http (--allow-http) unless the
    server is this machine."""

    def __init__(self, url, token, allow_http=False):
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"server must be an http:// or https:// address, not {url!r}")
        loopback = u.hostname in ("localhost", "127.0.0.1", "::1")
        if u.scheme == "http" and not (allow_http or loopback):
            raise ValueError("refusing plain http:// (the worker key and videos would cross the network unencrypted): "
                             "use the server's https:// address, or add --allow-http to accept that risk")
        self.https = u.scheme == "https"
        self.host, self.port = u.hostname, u.port or (443 if self.https else 80)
        self.token = token
        self.ssl = ssl.create_default_context() if self.https else None

    def conn(self, timeout=60):
        if self.https:
            return http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=self.ssl)
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    # One small JSON request. Returns (HTTP status, answer); an HTTP error raises.
    def call(self, method, path, body=None, timeout=60):
        c = self.conn(timeout)
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"X-Leanarr-Token": self.token, "Content-Type": "application/json"})
        r = c.getresponse()
        text = r.read()
        c.close()
        if r.status >= 400:
            raise RuntimeError(f"{method} {path}: HTTP {r.status} {text[:200]!r}")
        try:
            return r.status, (json.loads(text) if text else None)
        except ValueError:   # plain-text answers ("ok") from the progress/report/fail endpoints
            return r.status, text.decode(errors="replace")

    # Saves the job's source file to `dest`. A cut-off transfer raises, so half a film is never encoded.
    def download(self, job_id, dest):
        c = self.conn(timeout=600)
        c.request("GET", f"/api/worker/source/{job_id}", headers={"X-Leanarr-Token": self.token})
        r = c.getresponse()
        if r.status != 200:
            raise RuntimeError(f"download: HTTP {r.status}")
        expected = int(r.getheader("Content-Length") or 0)
        got = 0
        with open(dest, "wb") as f:
            while True:
                chunk = r.read(4 * 1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
        c.close()
        if expected and got != expected:
            raise RuntimeError(f"download incomplete ({got} of {expected} bytes)")

    # Sends the result and returns the server's verdict. An HTTP error is returned, not raised.
    def upload(self, job_id, path, timeout=3600, headers=None):
        size = os.path.getsize(path)
        c = self.conn(timeout=timeout)  # the server verifies + copies into the library before answering
        c.putrequest("PUT", f"/api/worker/result/{job_id}")
        c.putheader("X-Leanarr-Token", self.token)
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        c.putheader("Content-Type", "application/octet-stream")
        c.putheader("Content-Length", str(size))
        c.endheaders()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(4 * 1024 * 1024)
                if not chunk:
                    break
                c.send(chunk)
        r = c.getresponse()
        text = r.read()
        c.close()
        try:
            return r.status, (json.loads(text) if text else {})
        except ValueError:   # a plain-text refusal (404, 409) or a proxy's error page: report it as it is
            return r.status, {"result": text[:200].decode(errors="replace")}


# --- Checks on what the server sends ---
# Encoder options the "extra options" settings may use. Each takes exactly one value. Anything else (inputs,
# outputs, filters, -attach, -dump_attachment, ...) is refused, so a setting can never read or write other files.
# Copy of the server's list in leanarr.py: checked again here so a wrong or forged server answer cannot add other
# ffmpeg options. (untested: only the x265 file options below have tests)
EXTRA_OPTIONS = {
    "-tune", "-rc", "-b:v", "-maxrate", "-minrate", "-bufsize", "-spatial-aq", "-temporal-aq", "-aq-strength",
    "-rc-lookahead", "-bf", "-b_ref_mode", "-refs", "-g", "-keyint_min", "-multipass", "-qmin", "-qmax",
    "-nonref_p", "-weighted_pred", "-profile:v", "-level", "-tier", "-x265-params",
}
# x265-params keys that name files; refused along with any value containing a path character
# Proven: tests/test_audit_20261209.py X265FileOptions.test_every_copy_refuses_file_options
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


def job_problem(job):
    """None if a job from the server is safe to run, else why not. The connection may be plain HTTP, so a forged
    answer must not be able to name files (the job id and the name's extension go into paths) or add encoder options.
    (untested, apart from the x265 file options)"""
    if not isinstance(job, dict) or not re.fullmatch(r"\d{1,12}", str(job.get("id", ""))):
        return "job id is not a number"
    if not isinstance(job.get("name"), str) or not isinstance(job.get("size"), (int, float)):
        return "job name or size missing"
    word = r"[A-Za-z0-9]{1,12}"   # presets: a plain word, never an option
    try:
        if job.get("kind") == "uhd":
            plan = job["uhd"]
            if not re.fullmatch(word, str(plan["preset"])):
                return "unsafe 4K preset"
            problem = x265_params_problem(plan["x265_params"])
            if problem:
                return f"unsafe 4K x265 params ({problem})"
            for k in ("crf_start", "crf_min", "vmaf", "min_saving", "length", "duration", "size", "nonvideo"):
                float(plan[k])
            [float(t) for t in plan["samples"]] + [float(t) for t in plan["checks"]]
        else:
            for k, q in (("nvenc", "cq"), ("x265", "crf")):
                s = job.get(k)
                if s is not None and (not re.fullmatch(word, str(s["preset"])) or not re.fullmatch(r"\d{1,2}(\.\d+)?", str(s[q]))):
                    return f"unsafe {k} preset or quality"
    except (KeyError, TypeError, ValueError):
        return "job plan incomplete"
    return None


# The name comes from the server and the extension goes into a local path. (untested)
def safe_ext(name):
    """The file's extension if it is a plain one (.mkv, .mp4, ...), else .mkv."""
    ext = os.path.splitext(name)[1]
    return ext if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", ext) else ".mkv"


# The extra options as a list. Unlike the server (which drops bad ones), the worker refuses the whole job.
def worker_extra(text):
    problem = extra_problem(text)
    if problem:
        raise RuntimeError(f"server sent unsafe extra encoder options ({problem})")
    return shlex.split(text or "")


# The ffmpeg command for a 1080p/720p job: first video track re-encoded, everything else copied.
def build_cmd(ffmpeg, src, dst, job, kind):
    ten = "10" in (job.get("pix_fmt") or "")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if kind == "nvenc":
        cmd += ["-hwaccel", "cuda"]  # decode on the GPU too, keeps the PC's CPU free
    cmd += ["-i", src, "-map", "0", "-map", "-0:d", "-c", "copy"]
    for i, codec in enumerate(job.get("subtitle_codecs") or []):
        if codec == "mov_text":
            cmd += [f"-c:s:{i}", "srt"]  # MP4 text subtitles can't go into MKV as-is
    if kind == "nvenc":
        s = job["nvenc"]
        cmd += ["-c:v:0", "hevc_nvenc", "-preset", s["preset"], "-cq", str(s["cq"]),
                "-pix_fmt", "p010le" if ten else "yuv420p", "-profile:v", "main10" if ten else "main"]
        cmd += worker_extra(s.get("extra"))
    else:
        s = job["x265"]
        cmd += ["-c:v:0", "libx265", "-preset", s["preset"], "-crf", str(s["crf"]), "-x265-params", "log-level=error",
                "-pix_fmt", "yuv420p10le" if ten else "yuv420p"]
        cmd += worker_extra(s.get("extra"))
    return cmd + ["-max_muxing_queue_size", "4096", dst]


# One 1080p/720p job: download, encode, upload. A problem is reported to the server, which decides whether to try again.
# Both local files are always removed.
def run_job(srv, job, args):
    jid = job["id"]
    failed = False
    ext = safe_ext(job["name"])
    src = os.path.join(args.work_dir, f"leanarr-src-{jid}{ext}")
    out = os.path.join(args.work_dir, f"leanarr-out-{jid}.mkv")
    try:
        log(f"job {jid}: {job['name']} ({job['size'] / 1e9:.1f} GB) - downloading")
        t0 = time.time()
        srv.download(jid, src)
        log(f"job {jid}: downloaded in {time.time() - t0:.0f} s - encoding ({args.kind})")
        t1 = time.time()
        p = run_child(build_cmd(args.ffmpeg, src, out, job, args.kind), capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError("ffmpeg: " + p.stderr.strip()[-400:])
        mins = (time.time() - t1) / 60
        log(f"job {jid}: encoded in {mins:.1f} min, {os.path.getsize(out) / 1e9:.2f} GB - uploading")
        status, res = srv.upload(jid, out)
        log(f"job {jid}: server says: {res.get('result') if isinstance(res, dict) else res} (HTTP {status})")
    except Exception as e:
        log(f"job {jid}: FAILED: {e}")
        try:
            srv.call("POST", f"/api/worker/fail/{jid}", {"error": str(e)[:250]})
        except Exception:
            pass
        failed = True
    finally:
        for f in (src, out):
            try:
                os.remove(f)
            except OSError:
                pass
    if failed:   # e.g. disk full: do not grab the next job at once. Waits after the cleanup, so the space is free meanwhile
        time.sleep(args.poll)


# ------------------------------------------------------------------ 4K worker (--kind uhd): x265 + VMAF on this PC
VMAF_MODEL = "vmaf_4k_v0.6.1"


def low_priority():
    """Popen arguments: below-normal priority, so the PC stays usable."""
    if os.name == "nt":
        return {"creationflags": 0x00004000}   # BELOW_NORMAL_PRIORITY_CLASS
    return {"preexec_fn": lambda: os.nice(15)}


def keep_awake(on):
    """Windows: don't let the PC go to sleep while a job runs (a 4K encode takes many hours)."""
    if os.name == "nt":
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


# Runs ffmpeg at low priority; raises with the end of its error output if it fails.
def ff(args, cmd, timeout=12 * 3600, cwd=None):   # test clips only: seconds to an hour
    p = run_child([args.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error"] + cmd, capture_output=True,
                       text=True, timeout=timeout, cwd=cwd, **low_priority())
    if p.returncode != 0:
        raise RuntimeError("ffmpeg: " + p.stderr.strip()[-400:])
    return p


FLOOR_CRF = 4   # same as UHD_FLOOR_CRF in leanarr.py


def next_crf(crf, scores, mbps, plan):
    """Same CRF search step as next_uhd_crf() in leanarr.py: (chosen_crf, next_crf, why_not)."""
    floor = plan.get("floor_mbps") or 0
    if min(scores) < plan["vmaf"]:
        nxt = crf - 2
        return None, (nxt if nxt >= min(plan["crf_min"], crf) else None), \
            f"quality target VMAF {plan['vmaf']:g} not reached even at CRF {crf}"
    if mbps >= floor:
        return crf, None, None
    nxt = max(FLOOR_CRF, crf - min(4, max(1, math.ceil(6 * math.log2(floor / max(mbps, 0.1))))))
    return None, (nxt if nxt < crf else None), \
        f"bitrate floor {floor:.0f} Mbps not reached even at CRF {crf} (~{mbps:.0f} Mbps)"


def x265_args(crf, plan):
    # -dolbyvision 0: ffmpeg 7+ would copy the source's Dolby Vision data into the encode by itself; the server adds
    # it afterwards with dovi_tool, so the picture we upload must be plain HDR10
    return ["-c:v:0", "libx265", "-preset", plan["preset"], "-crf", str(crf), "-x265-params", plan["x265_params"],
            "-dolbyvision", "0", "-pix_fmt", "yuv420p10le", "-fps_mode", "passthrough"]


def vmaf(args, src, t, length, dist, dist_t, tag):
    """VMAF (4K model) of `dist` against the source over [t, t+length], with ffmpeg's libvmaf: (mean, min, frames)."""
    name = f"vmaf-{tag}.json"   # relative to the work dir: Windows paths can't go into a filter string as-is
    # pair frames by their number, not their timestamps: Matroska rounds timestamps to the millisecond, so a sample
    # starting at 0 and the source starting at e.g. 12.137 s round differently and libvmaf would pair neighbours
    graph = ("[0:v]format=yuv420p10le,setpts=N/(24*TB)[d];[1:v]format=yuv420p10le,setpts=N/(24*TB)[r];"
             f"[d][r]libvmaf=model=version={VMAF_MODEL}:n_threads={os.cpu_count() or 4}:log_fmt=json:log_path={name}"
             ":shortest=1")
    # the reference runs 1 s longer and the distorted clip decides the end (cuts at the end can differ by a frame)
    ff(args, ["-ss", f"{dist_t:.3f}", "-t", f"{length:.3f}", "-i", dist, "-ss", f"{t:.3f}", "-t", f"{length + 1:.3f}", "-i", src,
              "-lavfi", graph, "-f", "null", "-"], timeout=6 * 3600, cwd=args.work_dir)
    path = os.path.join(args.work_dir, name)
    with open(path) as f:
        res = json.load(f)
    os.remove(path)
    pooled = res["pooled_metrics"]["vmaf"]
    if pooled["mean"] < 70:   # no real encode at these settings scores this low: the frames did not line up
        raise RuntimeError(f"VMAF {pooled['mean']:.0f} at {t:.0f} s: frames misaligned, measurement not usable")
    return pooled["mean"], pooled["min"], len(res.get("frames") or [])


# Stops the program at start if this ffmpeg cannot do the 4K job, instead of failing hours into one.
def check_uhd_tools(args):
    enc = run_child([args.ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    flt = run_child([args.ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    if "libx265" not in enc or "libvmaf" not in flt:
        sys.exit("this ffmpeg has no libx265 encoder or libvmaf filter (the 4K worker needs both)")
    os.makedirs(args.work_dir, exist_ok=True)
    test = os.path.join(args.work_dir, "vmaf-selftest.mkv")
    ff(args, ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24", "-t", "1"]
       + x265_args(20, {"preset": "ultrafast", "x265_params": "log-level=error"}) + [test])
    mean, _, frames = vmaf(args, test, 0, 1, test, 0, "selftest")
    os.remove(test)
    log(f"4K tools OK: libx265 + libvmaf ({VMAF_MODEL}), self-test VMAF {mean:.1f} over {frames} frames")


# One 4K job, the same steps as uhd_encode() on the server: free space, download, find the CRF on samples, encode, check the
# finished file, upload. "kept" and "too-small-gain" are reported without an upload. Local files are always removed.
def run_uhd(srv, job, args):
    jid, plan = job["id"], job["uhd"]
    failed = False
    src = os.path.join(args.work_dir, f"leanarr-src-{jid}{safe_ext(job['name'])}")
    out = os.path.join(args.work_dir, f"leanarr-out-{jid}.mkv")
    samples = [os.path.join(args.work_dir, f"leanarr-sample-{jid}-{i}.mkv") for i in range(len(plan["samples"]))]

    # Progress for the status page (note) and the server's log (line). Also extends the job's time limit on the server.
    # If the server does not answer, the encode simply goes on.
    def tell(note=None, line=None):
        if line:
            log(f"job {jid}: {line}")
        try:
            srv.call("POST", f"/api/worker/progress/{jid}", {"note": note, "log": line})
        except Exception:
            pass

    keep_awake(True)
    try:
        # room for the source, the result and the samples, plus 20 GB so the PC itself does not run full
        free = shutil.disk_usage(args.work_dir).free
        if free < job["size"] * 1.8 + 20e9:
            raise RuntimeError(f"not enough space on the worker ({free / 1e9:.0f} GB free in {args.work_dir}, "
                               f"needs ~{(job['size'] * 1.8 + 20e9) / 1e9:.0f} GB)")
        tell(f"4K: downloading {job['name']}", f"{job['name']} ({job['size'] / 1e9:.1f} GB) - downloading")
        t0 = time.time()
        srv.download(jid, src)
        tell(None, f"downloaded in {time.time() - t0:.0f} s, testing quality (CRF {plan['crf_start']} down to {plan['crf_min']})")
        length, crf, chosen, scores, why = plan["length"], plan["crf_start"], None, [], None
        while crf is not None and crf >= FLOOR_CRF:
            scores, size = [], 0
            for i, t in enumerate(plan["samples"]):
                tell(f"4K: test CRF {crf}, sample {i + 1} of {len(plan['samples'])}")
                ff(args, ["-ss", f"{t:.3f}", "-i", src, "-t", f"{length:.3f}", "-map", "0:v:0", "-an", "-sn", "-dn"]
                   + x265_args(crf, plan) + ["-f", "matroska", samples[i]], timeout=12 * 3600)
                size += os.path.getsize(samples[i])
                mean, low, frames = vmaf(args, src, t, length, samples[i], 0.0, f"{jid}-s{i}")
                os.remove(samples[i])
                if frames < length * 20:
                    raise RuntimeError(f"VMAF compared only {frames} frames of a {length:.0f} s sample")
                scores.append(round(mean, 2))
            mbps = size * 8 / (len(plan["samples"]) * length) / 1e6
            tell(None, f"4K test CRF {crf}: VMAF {min(scores)}-{max(scores)} (target {plan['vmaf']:g}), video ~{mbps:.0f} Mbps"
                       f" (floor {plan.get('floor_mbps') or 0:.0f})")
            chosen, crf, why = next_crf(crf, scores, mbps, plan)
            if chosen is not None:
                est = int(mbps * 1e6 / 8 * plan["duration"])
                break
        if chosen is None:
            why = why or f"quality target VMAF {plan['vmaf']:g} not reached even at CRF {plan['crf_min']}"
            srv.call("POST", f"/api/worker/report/{jid}", {"result": f"kept: {why} (samples {scores})"})
            log(f"job {jid}: kept ({why})")
            return
        # stop before the long encode if the samples already show too small a saving
        whole = est + plan["nonvideo"]
        if whole > plan["size"] * (1 - plan["min_saving"]):
            srv.call("POST", f"/api/worker/report/{jid}", {"result": f"too-small-gain: samples say "
                                                                     f"{whole / plan['size']:.0%} of the original at CRF {chosen}"})
            log(f"job {jid}: too small a saving at CRF {chosen}")
            return
        tell(None, f"4K ENCODE CRF {chosen} (samples VMAF {scores}, expect ~{whole / 1e9:.1f} GB)")
        # the encode itself; ffmpeg's progress lines become a note every 5 minutes and a log line every 3 hours
        total = max(1, int(plan["duration"] * plan.get("fps", 23.976)))
        t1, last_note, last_line = time.time(), 0, 0
        with open(out + ".err", "w") as err:
            p = popen_child([args.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-nostats", "-progress", "pipe:1",
                                  "-i", src, "-map", "0:v:0"] + x265_args(chosen, plan) + ["-f", "matroska", out],
                                 stdout=subprocess.PIPE, stderr=err, text=True, **low_priority())
            for line in p.stdout:
                if not line.startswith("frame="):
                    continue
                frame = int(line.split("=", 1)[1] or 0)
                el = time.time() - t1
                if frame and time.time() - last_note > 300:
                    fps = frame / el
                    pct = 100 * frame / total
                    left = (total - frame) / fps / 3600 if fps else 0
                    note = f"4K encode {pct:.1f}% at {fps:.2f} fps, ~{left:.1f} h left (CRF {chosen})"
                    tell(note, note if time.time() - last_line > 3 * 3600 else None)
                    last_line = time.time() if time.time() - last_line > 3 * 3600 else last_line
                    last_note = time.time()
            p.wait()
        if p.returncode != 0:
            raise RuntimeError("ffmpeg: " + open(out + ".err").read().strip()[-400:])
        hours = (time.time() - t1) / 3600
        tell(None, f"encoded in {hours:.1f} h ({total / (hours * 3600):.2f} fps average), "
                   f"{os.path.getsize(out) / 1e9:.1f} GB video - checking quality")
        final = []
        # measure the finished file at other places than the samples; 1 point of slack below the target
        for i, t in enumerate(plan["checks"]):
            tell(f"4K: final check {i + 1} of {len(plan['checks'])}")
            mean, low, frames = vmaf(args, src, t, length, out, t, f"{jid}-f{i}")
            if frames < length * 20:
                raise RuntimeError(f"final VMAF compared only {frames} frames")
            final.append(round(mean, 2))
        if min(final) < plan["vmaf"] - 1:
            srv.call("POST", f"/api/worker/report/{jid}", {"result": f"kept: finished file scored VMAF {final} "
                                                                     f"(target {plan['vmaf']:g})"})
            log(f"job {jid}: kept (finished file VMAF {final})")
            return
        tell("4K: uploading", f"final VMAF {final} - uploading")
        os.remove(src)   # free the space before the upload
        status, res = srv.upload(jid, out, timeout=6 * 3600, headers={"X-Leanarr-Vmaf": str(final)})
        log(f"job {jid}: server says: {res.get('result') if isinstance(res, dict) else res} (HTTP {status})")
    except Exception as e:
        log(f"job {jid}: FAILED: {e}")
        try:
            srv.call("POST", f"/api/worker/fail/{jid}", {"error": str(e)[:250]})
        except Exception:
            pass
        failed = True
    finally:
        keep_awake(False)
        for f in [src, out, out + ".err"] + samples:
            try:
                os.remove(f)
            except OSError:
                pass
    if failed:   # e.g. disk full: do not grab the next job at once. Waits after the cleanup, so the space is free meanwhile
        time.sleep(args.poll)


# Checks the tools, then asks for jobs forever. After a finished job it asks again at once; it waits
# (--poll) after a failed job, and when there was no job, the server was not reachable or the job was refused.
# The key may come from the environment. Proven: tests/test_audit_20261209.py WorkerTransport.test_token_not_needed_on_the_command_line.
def main():
    ap = argparse.ArgumentParser(description="Leanarr remote worker")
    ap.add_argument("--server", required=True, help="e.g. https://leanarr.example.lan (behind an https reverse proxy)")
    ap.add_argument("--token", help="worker key; better: environment variable LEANARR_WORKER_TOKEN "
                                    "(a command line can be read by other programs on the PC)")
    ap.add_argument("--allow-http", action="store_true",
                    help="accept a plain http:// server (key and videos travel unencrypted)")
    ap.add_argument("--kind", choices=["nvenc", "x265", "uhd"], default="nvenc",
                    help="uhd = 4K worker: x265 + VMAF quality checks (needs ffmpeg with libx265 + libvmaf)")
    ap.add_argument("--name", default=platform.node() or "worker")
    ap.add_argument("--work-dir", default=os.path.join(tempfile.gettempdir(), "leanarr-worker"))
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--poll", type=int, default=300)
    ap.add_argument("--log-file", help="also append the log to this file (rotates at 5 MB)")
    ap.add_argument("--selftest", action="store_true", help="check the tools (encoder, VMAF) and exit")
    args = ap.parse_args()
    global LOG_FILE
    LOG_FILE = args.log_file
    os.makedirs(args.work_dir, exist_ok=True)
    token = os.environ.get("LEANARR_WORKER_TOKEN") or args.token
    if not token:
        sys.exit("no worker key: set LEANARR_WORKER_TOKEN (or --token)")
    try:
        srv = Server(args.server, token, allow_http=args.allow_http)
    except ValueError as e:
        sys.exit(str(e))
    log(f"Leanarr worker {VERSION} '{args.name}' ({args.kind}) -> {args.server}, work dir {args.work_dir}")
    if args.kind == "nvenc":
        enc = run_child([args.ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
        if "hevc_nvenc" not in enc:
            sys.exit("this ffmpeg has no hevc_nvenc encoder (install an ffmpeg build with NVIDIA support)")
    if args.kind == "uhd":
        check_uhd_tools(args)
    if args.selftest:
        return
    while True:
        try:
            status, job = srv.call("POST", "/api/worker/claim", {"name": args.name, "kind": args.kind, "version": VERSION})
        except Exception as e:
            log(f"server not reachable: {e}")
            status, job = 0, None
        if status == 200 and job:
            # never trust the answer blindly: see job_problem()
            problem = job_problem(job)
            if problem:   # never run it; report only an id that is a plain number
                log(f"refused a job from the server: {problem}")
                if re.fullmatch(r"\d{1,12}", str(job.get("id", "") if isinstance(job, dict) else "")):
                    try:
                        srv.call("POST", f"/api/worker/fail/{job['id']}", {"error": f"worker refused the job: {problem}"})
                    except Exception:
                        pass
                time.sleep(args.poll)
                continue
            (run_uhd if job.get("kind") == "uhd" else run_job)(srv, job, args)
            if args.once:
                return
            continue
        if args.once:
            log("no job available")
            return
        time.sleep(args.poll)


if __name__ == "__main__":
    main()
