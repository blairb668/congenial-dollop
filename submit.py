#!/usr/bin/env python3
"""Fetch links.txt from a URL, send it to encode.py on Modal and exit. Replaces notebook cells 5b/5c/5d."""
import hashlib, io, json, os, pathlib, re, subprocess, sys, time
import urllib.parse, urllib.request
import modal


def env(name, default):
    """Environment variable first, then the Buildkite settings form, then the default."""
    if name in os.environ:
        return os.environ[name]
    if os.environ.get("BUILDKITE"):
        key = name.lower().replace("_", "-")
        r = subprocess.run(["buildkite-agent", "meta-data", "get", key, "--default", default],
                           capture_output=True, text=True, check=True)
        return r.stdout.strip()
    return default


def flag(name, default):
    return env(name, str(default)).strip().lower() in ("1", "true", "yes")


def optional(name, default):
    """'none' in the form means: leave this setting off."""
    v = env(name, default).strip()
    return "" if v.lower() == "none" else v


# Your cell 5b settings. Change them in the build's settings form, or with an environment variable.
LINKS_URL = env("LINKS_URL", "")
TAGS = optional("TAGS", "")
LIMIT = env("LIMIT", "0")
SKIP_TEST = flag("SKIP_TEST", False)
TARGET_KBPS = env("TARGET_KBPS", "1180")
CRF = env("CRF", "20")
MAXRATE = optional("MAXRATE", "1180k")
BUFSIZE = optional("BUFSIZE", "2400k")
SCALE = env("SCALE", "1280:720")
PRESET = optional("PRESET", "")
TEST_CRFS = env("TEST_CRFS", "19,22,25")
ENCODED_DATES = flag("ENCODED_DATES", True)
PREFER_SERVER_NAME = flag("PREFER_SERVER_NAME", True)
QUEUE_GRACE = env("QUEUE_GRACE", "120")
ENGLISH_AUDIO_ONLY = flag("ENGLISH_AUDIO_ONLY", False)

EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv", ".webm", ".mpeg", ".mpg"}
CALL_FILE = "status_batch/_call.id"        # id of the latest run, so we can ask Modal if it is alive
vol = modal.Volume.from_name("videos", create_if_missing=True)


def natkey(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(s))]


def clean(n):
    n = urllib.parse.unquote(n).strip().strip("\"'")
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", n).strip(" .")


def from_fragment(url):
    f = clean(urllib.parse.urlparse(url).fragment)
    return f if pathlib.Path(f).suffix.lower() in EXTS else ""


def looks_like_links(text):
    return not text.lstrip().startswith("<") and re.search(r"https?://", text) is not None


def is_script(text):
    return re.search(r"(?m)^(import|from)\s+\w+", text) is not None


def usable(text):
    return looks_like_links(text) or (not text.lstrip().startswith("<") and is_script(text))


def browser_download(url):
    """For download pages built with JavaScript: open the page and press its Download button."""
    subprocess.run([sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"], check=True)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        page.goto(url, wait_until="networkidle", timeout=60000)
        with page.expect_download(timeout=60000) as info:
            page.get_by_text(re.compile("download", re.I)).and_(page.locator("a, button")).first.click()
        text = pathlib.Path(info.value.path()).read_text(encoding="utf-8-sig")
        browser.close()
    return text


def fetch_links_text():
    if not LINKS_URL:
        sys.exit("No links URL given.")
    req = urllib.request.Request(LINKS_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        text = resp.read().decode("utf-8-sig", "replace")
    if not usable(text):                                   # a download page: try its download link first
        hrefs = re.findall(r"""href=["']([^"']+)["']""", text)
        pick = [h for h in hrefs if ".txt" in h.lower() or "download" in h.lower()]
        if pick:
            req = urllib.request.Request(urllib.parse.urljoin(LINKS_URL, pick[0]), headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode("utf-8-sig", "replace")
    if not usable(text):
        text = browser_download(LINKS_URL)
    if not usable(text):
        sys.exit("That URL did not give a list of links. Use a direct link to the .txt file.")
    return text


def read_links(text):
    """Name on one line and link on the next, 'Name | link', or a bare link. # = comment."""
    out, pending = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("http://", "https://")):
            out.append({"name": pending or from_fragment(line), "url": line})
            pending = ""
            continue
        name, sep, url = (x.strip() for x in line.partition("|"))
        if sep and url.startswith(("http://", "https://")):
            out.append({"name": name, "url": url})
            pending = ""
        else:
            if pending:
                print(f"SKIPPED (name without a link): {pending[:60]}")
            pending = line
    if pending:
        print(f"SKIPPED (name without a link): {pending[:60]}")
    return out


def server_filename(url):
    """Content-Disposition, else the redirected URL's file name, else #name in the link."""
    for method, extra in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        try:
            req = urllib.request.Request(url, method=method, headers={"User-Agent": "Mozilla/5.0", **extra})
            with urllib.request.urlopen(req, timeout=20) as resp:
                cd = resp.headers.get("Content-Disposition", "") or ""
                m = (re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", cd, re.I)
                     or re.search(r'filename\s*=\s*"([^"]+)"', cd, re.I)
                     or re.search(r"filename\s*=\s*([^;]+)", cd, re.I))
                if m and clean(m.group(1)):
                    return clean(m.group(1))
                last = clean(pathlib.PurePosixPath(urllib.parse.urlparse(resp.geturl()).path).name)
                if pathlib.Path(last).suffix.lower() in EXTS:
                    return last
                break
        except Exception:
            continue
    return from_fragment(url)


def finalize_names(items, taken=()):
    out, seen = [], set(taken)
    for r in items:
        fname, url, srv = r.get("name") or "", r.get("url", ""), ""
        if url and (PREFER_SERVER_NAME or not fname):
            srv = server_filename(url)
        nm = (srv or fname) if PREFER_SERVER_NAME else (fname or srv)
        auto = not nm
        # Fallback is tied to the link, so two different builds never collide on video_001.
        nm = re.sub(r"[\\/]", "_", nm or "video_" + hashlib.sha1(url.encode()).hexdigest()[:8])
        if pathlib.Path(nm).suffix.lower() not in EXTS:
            nm += ".mp4"
        stem, suf = pathlib.Path(nm).stem, pathlib.Path(nm).suffix
        base, n = stem, 1
        while stem in seen:
            n += 1
            stem = f"{base}_{n}"
        seen.add(stem)
        out.append({"name": stem + suf, "stem": stem, "url": url, "auto_name": auto})
    return out


def volume_items(tags):
    names = (pathlib.Path(e.path).name for e in vol.listdir("in"))
    found = [{"name": n, "url": ""} for n in names
             if pathlib.Path(n).suffix.lower() in EXTS and any(t in n for t in tags)]
    return sorted(found, key=lambda r: natkey(r["name"]))


def put_bytes(data, remote):
    with vol.batch_upload(force=True) as batch:
        batch.put_file(io.BytesIO(data), remote)


def is_running():
    """Ask Modal about the last run. A timeout with no result means it is still going."""
    try:
        call_id = b"".join(vol.read_file(CALL_FILE)).decode().strip()
        modal.FunctionCall.from_id(call_id).get(timeout=0)
    except Exception as e:
        return "Timeout" in type(e).__name__
    return False


def check_script(text):
    """Stop here, with the bad lines shown, rather than failing later on Modal."""
    try:
        compile(text, "script", "exec")
    except SyntaxError as e:
        lines = text.splitlines()
        for n in range(max(1, (e.lineno or 1) - 2), min(len(lines), (e.lineno or 1) + 2) + 1):
            print(f"{n:>4}: {lines[n - 1][:200]!r}")
        sys.exit(f"The script at the links URL is broken at line {e.lineno}: {e.msg}. Nothing was started.")


def main():
    text = fetch_links_text() if LINKS_URL else ""
    if is_script(text):                                    # a download script: it runs on Modal, not here
        check_script(text)
        stem = "script_" + hashlib.sha1(text.encode()).hexdigest()[:8]
        links = [{"name": stem + ".py", "stem": stem, "url": "", "script": text}]
    else:
        links = finalize_names(read_links(text))
    tags = [t.strip() for t in TAGS.split(",") if t.strip()]
    extra = finalize_names(volume_items(tags), taken={r["stem"] for r in links}) if tags else []
    items = links + extra
    if not items:
        sys.exit("Nothing to do: no links and no tagged files.")
    for r in items:
        print("  +", r["name"])

    if is_running():
        put_bytes(json.dumps(items).encode(), f"/queue/q_{time.time_ns()}.json")
        print(f"A run is already active: added {len(items)} video(s) to its queue.")
        return

    cfg = {"crf": CRF, "preset": PRESET, "maxrate": MAXRATE, "bufsize": BUFSIZE, "scale": SCALE,
           "threads": 8, "english_only": ENGLISH_AUDIO_ONLY}
    opts = {"limit": int(LIMIT), "skip_test": SKIP_TEST, "target_kbps": int(TARGET_KBPS), "test_crfs": TEST_CRFS,
            "clip": 10, "step": 60, "maxs": 240, "grace": int(QUEUE_GRACE), "encoded_dates": ENCODED_DATES,
            "fresh": True}
    subprocess.run([sys.executable, "-m", "modal", "deploy", "encode.py"], check=True)
    call = modal.Function.from_name("encode-batch", "pipeline").spawn(items, cfg, opts)
    put_bytes(call.object_id.encode(), "/" + CALL_FILE)
    print(f"Started on Modal: {call.object_id}")

if __name__ == "__main__":
    main()
