import ast, modal, subprocess, pathlib, time, os, re, math, shutil, json, threading, sys
from concurrent.futures import ThreadPoolExecutor

app = modal.App("encode-batch")
vol = modal.Volume.from_name("videos")
image = modal.Image.debian_slim().apt_install("ffmpeg", "curl").pip_install("gdown")

EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv", ".webm", ".mpeg", ".mpg"}
SAVE_LOCK = threading.Lock()      # parallel downloads must not pick the same file name
DATA = pathlib.Path(os.environ.get("MODAL_DATA_ROOT", "/data"))    # where the Volume is mounted
MIN_BYTES = 1_000_000                                               # a smaller download is an error page, not a video


# ---------------------------------------------------------------- plain helpers
def natkey(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(s))]

def write_status(data, stem, msg):
    d = data / "status_batch"; d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{stem}.tmp"
    tmp.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {msg}")
    os.replace(tmp, d / f"{stem}.txt")

def beat(data, kind="running"):
    """Heartbeat: Colab reads it to know whether the container is alive (so 'add to queue' joins it instead of starting a second one)."""
    d = data / "status_batch"; d.mkdir(parents=True, exist_ok=True)
    tmp = d / "._heartbeat.tmp"
    tmp.write_text(f"{time.time():.0f} | {kind}")
    os.replace(tmp, d / "_heartbeat.txt")

def plog(data, msg):
    """One timestamped line to the console AND to logs_batch/_pipeline.log (downloaded by cell 7b)."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {msg}"
    print(line, flush=True)
    try:
        d = data / "logs_batch"; d.mkdir(parents=True, exist_ok=True)
        with open(d / "_pipeline.log", "a") as fh: fh.write(line + "\n")
    except OSError: pass

def log_ffmpeg_text(logf, text, stats_every=30):
    """Write ffmpeg's stderr text to a log file: every normal line, and the stats lines (frame=...) only every few seconds' worth."""
    n = 0
    with open(logf, "a") as fh:
        for p in re.split(r"[\r\n]", text):
            p = p.strip()
            if not p: continue
            if p.startswith("frame="):
                n += 1
                if n % 60 != 1: continue
            fh.write(p + "\n")

def fetch_file(item, data, commit=lambda: None):
    """Download into /in. The download runs on the container's own disk and is copied to the Volume at the end."""
    name, url = item["name"], item.get("url", "")
    stem = pathlib.Path(name).stem
    dst = data / "in" / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.stat().st_size >= MIN_BYTES:
        return {"file": name, "name": name, "stem": stem, "status": "already on the volume", "mb": round(dst.stat().st_size / 1e6)}
    if not url:
        raise RuntimeError("not in /in and no link given")
    tdir = pathlib.Path("/tmp") / f"dl_{os.getpid()}_{threading.get_ident()}"; tdir.mkdir(parents=True, exist_ok=True)
    part, headers, errf = tdir / "video.part", tdir / "headers.txt", tdir / "err.txt"
    m = re.search(r"(?:/d/|[?&]id=)([-\w]{20,})", url)
    if "google.com" in url and m:
        fid = m.group(1)
        tries = [["gdown", f"https://drive.google.com/uc?id={fid}", "-O", str(part)],
                 ["curl", "-L", "--fail", "-sS", "-D", str(headers), "-o", str(part),
                  f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"]]
    else:
        tries = [["curl", "-L", "--fail", "-sS", "-D", str(headers), "-o", str(part), url]]
    err, t0 = "", time.time()
    for cmd in tries:
        part.unlink(missing_ok=True); headers.unlink(missing_ok=True)
        try:
            with open(errf, "w") as ef:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef)
                last = 0.0
                while proc.poll() is None:
                    time.sleep(3)
                    if time.time() - last > 30:
                        last = time.time()
                        mb = part.stat().st_size / 1e6 if part.exists() else 0
                        write_status(data, stem, f"downloading | {mb:.0f} MB"); commit()
            if proc.returncode != 0:
                raise RuntimeError((errf.read_text(errors="replace") or f"exit {proc.returncode}")[-250:])
            if not part.exists() or part.stat().st_size < MIN_BYTES:
                raise RuntimeError("download is too small; check link and sharing permissions")
            actual = name
            if item.get("auto_name"):                       # no name known yet: ask the response headers, then the URL
                raw = headers.read_text(errors="replace") if headers.exists() else ""
                cds = re.findall(r"(?im)^content-disposition:\s*(.+)$", raw)
                remote = ""
                if cds:
                    from urllib.parse import unquote
                    ms = re.search(r"filename\*\s*=\s*(?:UTF-8'')?([^;]+)", cds[-1], re.I)
                    mp = re.search(r'filename\s*=\s*"?([^";]+)', cds[-1], re.I)
                    if ms: remote = unquote(ms.group(1).strip().strip('"'))
                    elif mp: remote = mp.group(1).strip()
                if not remote:
                    from urllib.parse import urlsplit, unquote
                    remote = unquote(pathlib.PurePosixPath(urlsplit(url).path).name)
                remote = pathlib.Path(remote).name.strip()
                if remote and pathlib.Path(remote).suffix.lower() in EXTS:
                    actual = re.sub(r"[\\/]", "_", remote)
            with SAVE_LOCK:
                final_dst = data / "in" / actual
                if final_dst.exists() and final_dst != dst:
                    final_dst = final_dst.with_name(f"{final_dst.stem}_{int(time.time() * 1000)}{final_dst.suffix}")
                vpart = final_dst.with_name(final_dst.name + ".part")
                shutil.copyfile(part, vpart); vpart.rename(final_dst)
            return {"file": final_dst.name, "name": final_dst.name, "stem": final_dst.stem, "status": "downloaded",
                    "mb": round(final_dst.stat().st_size / 1e6), "seconds": round(time.time() - t0)}
        except Exception as e:
            err = str(e)[-250:]
        finally:
            part.unlink(missing_ok=True)
    shutil.rmtree(tdir, ignore_errors=True)
    raise RuntimeError("download failed: " + err)

def duration(p):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(p)]).decode().strip())

def encode_core(src, cfg, data, commit=lambda: None):
    f = pathlib.Path(src); stem = f.stem
    out = data / "out_batch"; out.mkdir(parents=True, exist_ok=True)
    logs = data / "logs_batch"; logs.mkdir(parents=True, exist_ok=True)
    dst = out / f"{stem}.mkv"
    if dst.exists(): return {"file": f.name, "status": "skipped"}
    tmp = pathlib.Path("/tmp") / f"{stem}.mkv"                      # encode on the container's own disk, copy to the Volume at the end
    cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "info", "-stats", "-i", str(src), "-c:v", "libx265"]
    if cfg.get("preset"): cmd += ["-preset", cfg["preset"]]
    cmd += ["-map", "0", "-crf", str(cfg["crf"])]
    if cfg.get("english_only"):
        drop = non_english_audio(src)
        for i in drop: cmd += ["-map", f"-0:{i}"]
        plog(data, f"AUDIO {f.name} | " + (f"dropping {len(drop)} non-English track(s)" if drop else "nothing dropped"))
    if cfg.get("maxrate"): cmd += ["-maxrate", cfg["maxrate"], "-bufsize", cfg["bufsize"]]
    cmd += ["-scodec", "copy", "-vf", f"scale={cfg['scale']}", "-threads", str(cfg.get("threads", 8)), str(tmp)]
    logf = logs / f"{stem}.log"                                     # the FULL ffmpeg output of this video
    logf.write_text(f"# {time.strftime('%Y-%m-%d %H:%M:%S')} | CRF {cfg['crf']}\n# {' '.join(cmd)}\n")
    plog(data, f"ENCODE START {f.name} | CRF {cfg['crf']}")
    write_status(data, stem, f"encoding | starting (CRF {cfg['crf']})"); commit()
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    last, tail, buf, posted, logged = "", [], "", 0.0, 0.0
    def handle(p):
        nonlocal last, logged
        p = p.strip()
        if not p: return
        tail.append(p)
        with open(logf, "a") as fh:
            if p.startswith("frame="):
                last = p
                if time.time() - logged > 30: logged = time.time(); fh.write(p + "\n")
            else: fh.write(p + "\n")
    while True:
        chunk = os.read(proc.stderr.fileno(), 4096)
        if not chunk: break
        buf += chunk.decode("utf-8", "replace")
        parts = re.split(r"[\r\n]", buf); buf = parts.pop()
        for p in parts: handle(p)
        del tail[:-30]
        if last and time.time() - posted > 30:
            posted = time.time(); write_status(data, stem, f"encoding | {last}"); commit()
    handle(buf)
    rc = proc.wait()
    secs = round(time.time() - t0)
    with open(logf, "a") as fh:
        if last: fh.write(last + "\n")
        fh.write(f"# ffmpeg exit {rc} after {secs} s\n")
    kbps = None
    if rc == 0:
        part = out / f"{stem}.part.mkv"
        shutil.copyfile(tmp, part); part.rename(dst)
        try: kbps = dst.stat().st_size * 8 / 1000 / duration(tmp)
        except Exception: pass
        tmp.unlink(missing_ok=True)
        status = "done"; write_status(data, stem, "done" + (f" | {kbps:.0f} kb/s avg (whole file) | CRF {cfg['crf']}" if kbps else ""))
        plog(data, f"ENCODED {f.name} | CRF {cfg['crf']} | {dst.stat().st_size / 1e6:.0f} MB" + (f" | {kbps:.0f} kb/s avg" if kbps else "") + f" | took {secs / 60:.1f} min")
    else:
        tmp.unlink(missing_ok=True)
        status = "FAILED: " + " | ".join(tail[-3:])[-250:]; write_status(data, stem, status)
        plog(data, f"ENCODE FAILED {f.name} | {status}")
    commit()
    return {"file": f.name, "status": status, "seconds": secs, "out_mb": round(dst.stat().st_size / 1e6) if dst.exists() else 0}

def sample_core(src, crf, cfg, samp, logfile=None):
    """Encode a sample (clip seconds every step seconds, at most maxs seconds) at one CRF and measure its video bitrate."""
    clip, step0, maxs = float(samp["clip"]), float(samp["step"]), float(samp["maxs"])
    total = duration(src)
    n_max = max(1, int(maxs // clip))
    step = max(step0, total / n_max)
    starts, pos = [], 0.0
    while pos + 1 < total and len(starts) < n_max:
        starts.append(pos); pos += step
    out = pathlib.Path("/tmp") / f"sample_{os.getpid()}_{crf:g}.mkv"
    cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "info", "-stats"]
    for t in starts: cmd += ["-ss", f"{t:.1f}", "-t", f"{clip:g}", "-i", str(src)]
    n = len(starts)
    graph = "".join(f"[{i}:v:0]" for i in range(n)) + f"concat=n={n}:v=1:a=0[c];[c]scale={cfg['scale']}[v]"
    cmd += ["-filter_complex", graph, "-map", "[v]", "-an", "-c:v", "libx265"]
    if cfg.get("preset"): cmd += ["-preset", cfg["preset"]]
    cmd += ["-crf", f"{crf:g}"]
    if samp.get("use_cap") and cfg.get("maxrate"): cmd += ["-maxrate", cfg["maxrate"], "-bufsize", cfg["bufsize"]]
    cmd += ["-threads", str(cfg.get("threads", 8)), str(out)]
    t0 = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True)
    if logfile:
        with open(logfile, "a") as fh: fh.write(f"# sample CRF {crf:g}: {' '.join(cmd)}\n")
        log_ffmpeg_text(logfile, r.stderr)
    if r.returncode != 0: raise RuntimeError("ffmpeg: " + r.stderr[-300:])
    secs = time.time() - t0
    dur = duration(out)
    kbps = out.stat().st_size * 8 / 1000 / dur
    out.unlink(missing_ok=True)
    return {"crf": crf, "kbps": kbps, "secs": secs, "dur": dur, "total": total, "clips": n, "step": step}

def interp(pts, target):
    """CRF for the target bitrate. Bitrate falls roughly exponentially with CRF, so interpolate on ln(kbps)."""
    pts = sorted(pts)
    lt = math.log(target)
    pair, extrap = None, False
    for a, b in zip(pts, pts[1:]):
        if a[1] >= target >= b[1]: pair = (a, b); break
    if pair is None:
        extrap = True
        pair = (pts[0], pts[1]) if target > pts[0][1] else (pts[-2], pts[-1])
    (c1, k1), (c2, k2) = pair
    l1, l2 = math.log(k1), math.log(k2)
    if l1 == l2: return c1, extrap
    return min(40.0, max(10.0, c1 + (lt - l1) * (c2 - c1) / (l2 - l1))), extrap

def dates_core(files, data, encoded_dates):
    out = data / "out_batch"
    dates_file = out / f"modified_dates_{time.strftime('%Y%m%d_%H%M%S')}.txt"
    n = 0
    with open(dates_file, "w", encoding="utf-8") as df:
        for src in files:
            f = pathlib.Path(src); dst = out / f"{f.stem}.mkv"
            if not dst.exists(): continue
            mtime = (dst if encoded_dates else f).stat().st_mtime
            df.write(f"{dst.name}\t{mtime}\n"); n += 1
    return f"{dates_file.name} ({n} entries)"

def series_group(name):
    """Detect S01E02 and 1x02 episode naming and return the normalized show title."""
    stem = pathlib.Path(name).stem
    m = re.match(r"^(.*?)[ ._-]*S\d{1,2}E\d{1,3}\b", stem, re.I)
    if not m: m = re.match(r"^(.*?)[ ._-]*\d{1,2}x\d{1,3}\b", stem, re.I)
    if not m: return None
    return re.sub(r"[^a-z0-9]+", " ", m.group(1).lower()).strip() or None

def run_crf_test(name, cfg, opts, data, logfile):
    """Encode samples of one video at a few CRFs, interpolate the CRF that hits the target, verify it, refine."""
    target = float(opts["target_kbps"])
    crfs = [float(x) for x in str(opts["test_crfs"]).replace(",", " ").split()]
    samp = {"clip": opts["clip"], "step": opts["step"], "maxs": opts["maxs"], "use_cap": opts.get("test_use_cap", False)}
    src = str(data / "in" / name)
    res = [sample_core(src, crf, cfg, samp, logfile) for crf in crfs]
    pts = [(r["crf"], r["kbps"]) for r in res]
    r0 = res[0]
    rows = [f"Video: {name}", f"Length {r0['total'] / 60:.0f} min | sample {r0['clips']} clip(s) x {samp['clip']:g}s (every {r0['step']:.0f}s)",
            f"Target: {target:g} kb/s (video stream only, audio is re-encoded separately)", ""]
    for r in sorted(res, key=lambda r: r["crf"]):
        rows.append(f"CRF {r['crf']:g}: {r['kbps']:.0f} kb/s | sample took {r['secs'] / 60:.1f} min | est. full encode {r['secs'] * r['total'] / r['dur'] / 60:.0f} min")
    est, extrap = interp(pts, target); est = round(est, 1)
    rows += ["", f"Estimated CRF for {target:g} kb/s: {est:g}" + ("  (EXTRAPOLATED: widen the test CRFs around it)" if extrap else "")]
    v = sample_core(src, est, cfg, samp, logfile)
    rows.append(f"Verify CRF {est:g}: {v['kbps']:.0f} kb/s ({(v['kbps'] - target) / target * 100:+.1f}% vs target)")
    pts.append((est, v["kbps"]))
    final, _ = interp(pts, target); final = round(final, 1)
    rows += [f"Refined CRF after verify: {final:g}", f"RECOMMENDED_CRF={final:g}"]
    return final, "\n".join(rows)


SCRIPT_LOCK = threading.Lock()

def use_modal_paths(code, work):
    """Ignore the script's Kaggle / Colab saving settings: every save goes to `work` on Modal."""
    ours = {"LOCAL_DIR": str(work) + "/", "CREDS_FILE": str(work / "ftp_creds.txt"), "FOLDERS": {}}
    class Paths(ast.NodeTransformer):
        def visit_Constant(self, node):
            if isinstance(node.value, str):
                m = re.match(r"^/(kaggle/working|content(/drive/(MyDrive|Shareddrives))?)(?=/|$)", node.value)
                if m: return ast.Constant(str(work) + node.value[m.end():])
            return node
    tree = Paths().visit(ast.parse(code))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in ours: node.value = ast.parse(repr(ours[t.id]), mode="eval").body
    return ast.unparse(ast.fix_missing_locations(tree))

def run_script(item, data, commit=lambda: None):
    """Run a download script, then move every video it saved into /in. Returns one queue item per video."""
    with SCRIPT_LOCK:
        work = pathlib.Path("/tmp/script_dl") / item["stem"]; work.mkdir(parents=True, exist_ok=True)
        path = pathlib.Path("/tmp") / item["name"]; path.write_text(use_modal_paths(item["script"], work))
        logf = data / "logs_batch" / f"{item['stem']}.log"; logf.parent.mkdir(parents=True, exist_ok=True)
        with open(logf, "a") as lf:
            proc = subprocess.Popen([sys.executable, "-u", str(path)], cwd=str(work), stdout=lf, stderr=subprocess.STDOUT)
            last = 0.0
            while proc.poll() is None:
                time.sleep(2)
                if time.time() - last > 30:
                    last = time.time()
                    mb = sum(p.stat().st_size for p in work.rglob("*") if p.is_file()) / 1e6
                    write_status(data, item["stem"], f"script downloading | {mb:.0f} MB"); commit()
        if proc.returncode != 0:
            raise RuntimeError("script failed: " + logf.read_text(errors="replace")[-250:])
        found = sorted((p for p in work.rglob("*") if p.is_file() and p.suffix.lower() in EXTS),
                       key=lambda p: natkey(p.name))
        if not found: raise RuntimeError("the script saved no video files")
        (data / "in").mkdir(parents=True, exist_ok=True)
        out = []
        for p in found:
            dst = data / "in" / p.name; part = dst.with_name(dst.name + ".part")
            shutil.copy2(p, part); part.replace(dst); p.unlink()
            out.append({"name": dst.name, "stem": dst.stem, "url": "", "downloaded": True})
        return out


def non_english_audio(src):
    """Stream numbers of the audio tracks to drop. Nothing is dropped if no track is marked English."""
    info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                      "stream=index:stream_tags=language,title", "-of", "json", str(src)]))
    drop, english = [], 0
    for st in info.get("streams", []):
        tags = st.get("tags", {}); lang = tags.get("language", "").lower()
        if lang.split("-")[0] in ("eng", "en", "english") or (lang in ("", "und") and "english" in tags.get("title", "").lower()):
            english += 1
        else:
            drop.append(st["index"])
    return drop if english else []


# ---------------------------------------------------------------- the ONE Modal container
@app.function(image=image, cpu=8, memory=8192, volumes={"/data": vol}, timeout=24 * 3600)
def pipeline(items: list, cfg: dict, opts: dict):
    """Queue worker: download every queued video first, then for each in order: CRF (test once per series / per movie) -> encode.
    Videos added from Colab while it runs (Volume folder /queue) join the end of the queue; nothing already running is touched."""
    from collections import deque
    data = DATA
    vol.reload()
    out_dir = data / "out_batch"; out_dir.mkdir(parents=True, exist_ok=True)
    (data / "logs_batch").mkdir(parents=True, exist_ok=True)
    if opts.get("fresh", True):                          # new batch: forget the old progress lines and the old queue
        for p in (data / "status_batch").glob("*.txt") if (data / "status_batch").exists() else []:
            if p.name != "_heartbeat.txt": p.unlink(missing_ok=True)
        for p in (data / "logs_batch").glob("*"): p.unlink(missing_ok=True)      # logs of the previous batch (cell 7b saves them)
        for d in ("queue", "queue_done"):
            if (data / d).exists(): shutil.rmtree(data / d, ignore_errors=True)
        (data / "series_crf.json").unlink(missing_ok=True)
    commit_lock, names_lock = threading.Lock(), threading.Lock()
    def commit():
        with commit_lock:
            beat(data, "running"); vol.commit()
    def load(p, default):
        try: return json.loads(p.read_text())
        except Exception: return default
    crf_for = load(data / "crf_by_video.json", {})
    series_crf = load(data / "series_crf.json", {})
    url_names = load(data / "url_name_map.json", {})
    cfg = dict(cfg); grace = int(opts.get("grace", 120)); skip_test = bool(opts.get("skip_test")); target = opts.get("target_kbps")
    seen, todo, processed, done, bad = set(), deque(), [], [], []

    def add_items(new, limit=0):
        fresh = []
        for it in new:
            it = dict(it)
            if it.get("auto_name") and it.get("url") in url_names:
                it["name"] = url_names[it["url"]]; it["stem"] = pathlib.Path(it["name"]).stem
            if it["name"] in seen: continue
            seen.add(it["name"])
            if (out_dir / f"{it['stem']}.mkv").exists(): continue      # already encoded
            fresh.append(it)
        if limit: fresh = fresh[:limit]
        for it in fresh:
            todo.append(it); write_status(data, it["stem"], "queued | waiting its turn")
        return len(fresh)

    def poll_queue():
        vol.commit()
        try: vol.reload()
        except Exception as e:
            plog(data, f"volume reload skipped: {str(e)[:100]}"); return 0
        qd, n = data / "queue", 0
        for p in sorted(qd.glob("*.json")) if qd.exists() else []:
            try: new = json.loads(p.read_text())
            except Exception: continue                                # still being written: next time
            n += add_items(new)
            (data / "queue_done").mkdir(exist_ok=True); p.rename(data / "queue_done" / p.name)
            plog(data, f"QUEUE | {len(new)} video(s) added: " + ", ".join(i["name"] for i in new)[:300])
        if n: commit()
        return n

    plog(data, f"PIPELINE START | {len(items)} video(s) | CRF {cfg['crf']} | " + (f"test target {target} kb/s" if not skip_test and target else "no CRF test"))
    n0 = add_items(items, int(opts.get("limit", 0)))
    plog(data, f"{len(items)} video(s) in list, {len(items) - n0} already encoded / skipped, {n0} to process")
    commit()

    def choose_crf(it):
        name, stem = it["name"], it["stem"]
        if skip_test or not target:
            return str(crf_for.get(name, cfg["crf"]))
        show = series_group(name); key = f"SERIES: {show}" if show else None
        if key and key in series_crf:
            plog(data, f"CRF {series_crf[key]} reused for {name} (same series: {show})"); return str(series_crf[key])
        label = key or f"MOVIE: {name}"
        write_status(data, stem, f"testing CRF | {label}"); commit()
        logfile = data / "logs_batch" / f"{stem}_crftest.log"; logfile.write_text("")
        plog(data, f"CRF TEST START | {label}")
        try:
            picked, report = run_crf_test(name, cfg, opts, data, logfile)
            plog(data, f"CRF TEST DONE | {label} -> CRF {picked:g}")
        except Exception as e:
            picked = str(cfg["crf"]); report = f"TEST FAILED: {str(e)[-300:]}\nUsing fallback CRF {picked}"
            plog(data, f"CRF TEST FAILED | {label} | using CRF {picked} | {str(e)[-200:]}")
        (out_dir / f"crf_test_{stem}.txt").write_text(f"{label}\n{report}")
        if key: series_crf[key] = picked; (data / "series_crf.json").write_text(json.dumps(series_crf, indent=2))
        return str(picked)

    def download(it):
        """Returns the list of videos that are now ready (a script can give several)."""
        err = ""
        for attempt in range(3):
            try:
                write_status(data, it["stem"], "downloading"); commit()
                if it.get("script"):
                    got = [g for g in run_script(it, data, commit) if not (out_dir / f"{g['stem']}.mkv").exists()]
                    for g in got: write_status(data, g["stem"], "downloaded, waiting to encode")
                    write_status(data, it["stem"], f"done | script gave {len(got)} video(s) to encode"); commit()
                    return got
                res = fetch_file(it, data, commit)
                break
            except Exception as e:
                err = str(e)[-250:]; plog(data, f"DOWNLOAD FAILED (try {attempt + 1}/3) {it['name']} | {err}")
                if attempt < 2: time.sleep(30)
        else:
            write_status(data, it["stem"], "FAILED " + err); bad.append(it["name"]); commit(); return []
        it["name"], it["stem"] = res.get("name", it["name"]), res.get("stem", it["stem"])
        if it.get("auto_name") and it.get("url"):
            with names_lock:
                url_names[it["url"]] = it["name"]; (data / "url_name_map.json").write_text(json.dumps(url_names, indent=2))
        it["downloaded"] = True
        plog(data, f"DOWNLOAD {res['status']} | {it['name']} | {res.get('mb', '?')} MB")
        write_status(data, it["stem"], f"downloaded {res.get('mb', '?')} MB, waiting to encode"); commit()
        return [it]

    def download_all():
        """Fetch everything still missing before the next encode starts. Failed links leave the queue."""
        if all(it.get("downloaded") for it in todo): return
        with ThreadPoolExecutor(max_workers=4) as pool:
            ready = list(pool.map(lambda it: [it] if it.get("downloaded") else download(it), list(todo)))
        todo.clear(); todo.extend(it for group in ready for it in group)
        plog(data, f"DOWNLOADS DONE | {len(todo)} video(s) ready to encode")

    def process(it):
        try:
            crf = choose_crf(it); crf_for[it["name"]] = crf
            (data / "crf_by_video.json").write_text(json.dumps(crf_for, indent=2))
            per_file = dict(cfg); per_file["crf"] = crf
            r = encode_core(str(data / "in" / it["name"]), per_file, data, commit=commit)
            (done if r["status"] in ("done", "skipped") else bad).append(it["name"]); processed.append(str(data / "in" / it["name"]))
        except Exception as e:
            bad.append(it["name"]); write_status(data, it["stem"], "FAILED " + str(e)[-250:]); plog(data, f"ERROR {it['name']} | {str(e)[-250:]}")
        commit()

    idle_since = None
    while True:
        poll_queue()
        if not todo:
            idle_since = idle_since or time.time()
            if time.time() - idle_since > grace: break           # nothing new for `grace` seconds: finish
            commit(); time.sleep(20); continue
        idle_since = None
        download_all()
        if todo: process(todo.popleft())
    dates = dates_core(processed, data, bool(opts.get("encoded_dates", True))) if processed else "none"
    summary = "\n".join([f"{len(done)} video(s) encoded in this run", f"encode/download failed ({len(bad)}): " + ", ".join(bad) if bad else "no failures",
                         f"CRF assignments: {len(crf_for)} video(s); see crf_by_video.json", f"dates file: {dates}"])
    write_status(data, "_summary", summary.replace("\n", " || "))
    plog(data, "PIPELINE FINISHED | " + summary.replace("\n", " | "))
    beat(data, "finished"); vol.commit()
    return summary

@app.local_entrypoint()
def main(jobfile: str, crf: str = "20", preset: str = "", maxrate: str = "", bufsize: str = "", scale: str = "1280:720",
         skip_test: bool = False, target_kbps: int = 1180, test_crfs: str = "19,22,25",
         clip: int = 10, step: int = 60, maxs: int = 240, limit: int = 0, grace: int = 120,
         encoded_dates: bool = True, fresh: bool = True, english_only: bool = False):
    job = json.loads(pathlib.Path(jobfile).read_text())
    items = job["items"]
    print(f"{len(items)} video(s) in {jobfile}")
    if not items: print("Nothing to do."); return
    cfg = {"crf": crf, "preset": preset, "maxrate": maxrate, "bufsize": bufsize, "scale": scale, "threads": 8, "english_only": english_only}
    opts = {"limit": limit, "skip_test": skip_test, "target_kbps": target_kbps, "test_crfs": test_crfs,
            "clip": clip, "step": step, "maxs": maxs, "grace": grace, "encoded_dates": encoded_dates, "fresh": fresh}
    call = pipeline.spawn(items, cfg, opts)        # fire and forget: needs `modal run --detach`
    print(f"started detached: {call.object_id}")
