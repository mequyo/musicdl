import csv
import json
import os
import re
import subprocess
import tempfile
import shutil
import time
import glob
import sys
import threading
import signal
import warnings
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

import requests
from yt_dlp import YoutubeDL
from ytmusicapi import YTMusic

from mutagen.flac import FLAC, Picture
from mutagen.id3 import TIT2, TPE1, TALB, APIC, TDRC, TYER
from mutagen.mp3 import MP3


# ================= SILENCE EVERYTHING =================
warnings.filterwarnings("ignore")


# ================= CONFIG =================
MAX_WORKERS = 4
DURATION_TOLERANCE = 5
SEARCH_DELAY = 0.5
MAX_FILENAME_LENGTH = 150

SUCCESS = "success"
FAILED = "failed"
SKIPPED = "skipped"

thread_local = threading.local()

search_lock = threading.Lock()
ytmusic_init_lock = threading.Lock()

stop_event = threading.Event()


# ================= CLI =================
import argparse

parser = argparse.ArgumentParser()
parser.add_argument("-i", "--input", required=True)
parser.add_argument("-o", "--output", required=True)
parser.add_argument("--format", choices=["mp3", "flac"], default="mp3")
parser.add_argument(
    "--meta",
    nargs="+",
    choices=["title", "artist", "album", "date", "year", "img"],
    default=["title", "artist", "album", "date", "year", "img"],
    help="Metadata fields to embed (default: all)",
)
parser.add_argument(
    "--overwrite",
    action="store_true",
    default=False,
    help="Re-download files even if they already exist in the output folder",
)

args = parser.parse_args()

AUDIO_FORMAT = args.format
META_FIELDS = set(args.meta)
OVERWRITE = args.overwrite


# ================= SIGNAL =================
def handle_sigint(sig, frame):
    print("\n\n⛔ Stopping...")
    stop_event.set()

signal.signal(signal.SIGINT, handle_sigint)


# ================= DISPLAY =================
class Display:
    def __init__(self, total):
        self.total = total
        self.done = 0
        self.failed = 0
        self.skipped = 0
        self.speed = ""
        self.workers = {}
        self.lock = threading.Lock()
        self._last_lines = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def update_worker(self, tid, status, item=""):
        with self.lock:
            self.workers[tid] = {
                "status": status,
                "item": item,
            }

    def remove_worker(self, tid):
        with self.lock:
            self.workers.pop(tid, None)

    def increment(self, result, speed=""):
        with self.lock:
            self.done += 1
            if result == FAILED:
                self.failed += 1
            elif result == SKIPPED:
                self.skipped += 1
            if speed:
                self.speed = speed

    def _bar(self, width, pct):
        pct = max(0.0, min(1.0, float(pct)))
        filled = int(width * pct)
        return "=" * filled + " " * (width - filled)

    def _draw(self):
        with self.lock:
            lines = []
            speed_str = f" | Speed: {self.speed}" if self.speed else ""
            lines.append(
                f"({self.done}/{self.total}) | Failed: {self.failed} | Skipped: {self.skipped}{speed_str}"
            )

            active = [self.workers[k] for k in sorted(self.workers.keys())]
            for i in range(MAX_WORKERS):
                if i < len(active):
                    w = active[i]
                    status = w.get("status", "idle")
                    item = w.get("item", "")[:40]
                    line = f"W{i}: {status:<22} | {item}"
                else:
                    line = f"W{i}: {'idle':<22} |"
                lines.append(line.ljust(80))

        if self._last_lines > 0:
            sys.stdout.write(f"\033[{self._last_lines}F")

        output = "\n".join(lines) + "\n"
        sys.stdout.write(output)
        sys.stdout.flush()

        self._last_lines = len(lines)

    def _run(self):
        while not self._stop.wait(0.1):
            self._draw()
        self._draw()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2.0)


display = None


# ================= PREFLIGHT =================
def preflight_checks():
    if shutil.which("ffmpeg") is None:
        print("❌ ffmpeg not found")
        sys.exit(1)


# ================= HELPERS =================
def format_artists(raw: str):
    if not raw:
        return ""
    return ", ".join([a.strip() for a in raw.split(";")])


def get_ytmusic():
    if hasattr(thread_local, "ytmusic"):
        return thread_local.ytmusic

    with ytmusic_init_lock:
        if not hasattr(thread_local, "ytmusic"):
            thread_local.ytmusic = YTMusic()

    return thread_local.ytmusic


def sanitize(name):
    name = re.sub(r'[\\/*?:"<>|]', "", name)
    return name[:MAX_FILENAME_LENGTH]


def parse_duration(d):
    if not d:
        return None
    p = list(map(int, d.split(":")))
    if len(p) == 2:
        return p[0] * 60 + p[1]
    if len(p) == 3:
        return p[0] * 3600 + p[1] * 60 + p[2]
    return None


# ================= COVER =================
def get_best_cover(thumbnails):
    if not thumbnails:
        return None
    best = max(thumbnails, key=lambda t: t.get("width", 0) or 0)
    url = best.get("url")
    if not url:
        return None
    return re.sub(r"=w\d+-h\d+", "=w1200-h1200", url)


def fetch_cover(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=10)
        if r.status_code == 200:
            return r.content
    except Exception:
        pass
    return None


# ================= SEARCH =================
def search(title, artist, target=None):
    ytm = get_ytmusic()

    with search_lock:
        time.sleep(SEARCH_DELAY)
        results = ytm.search(f"{artist} - {title}", filter="songs")

    best = None

    for r in results:
        if r.get("resultType") != "song":
            continue

        score = 0

        dur = parse_duration(r.get("duration"))
        if dur and target:
            diff = abs(dur - target)
            score += 5 if diff <= DURATION_TOLERANCE else -diff / 5

        artists = [a["name"].lower() for a in r.get("artists", [])]
        if any(artist.lower() in a for a in artists):
            score += 2

        if r.get("videoType") == "MUSIC_VIDEO_TYPE_ATV":
            score += 3

        if not best or score > best[0]:
            best = (score, r)

    return best[1] if best else None


# ================= DOWNLOAD (FULL SILENT yt-dlp) =================
def download(video_id, tmp, hook=None):
    url = f"https://www.youtube.com/watch?v={video_id}"

    for attempt in range(2):
        try:
            ydl_opts = {
                "format": "bestaudio/best",
                "outtmpl": os.path.join(tmp, "audio.%(ext)s"),
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "logger": None,
                "logtostderr": False,
                "verbose": False,
            }
            if hook:
                ydl_opts["progress_hooks"] = [hook]

            with YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            files = glob.glob(os.path.join(tmp, "audio.*"))
            if files:
                return files[0]

        except Exception as e:
            err_msg = str(e).lower()
            if "429" in err_msg or "many request" in err_msg or "a bot" in err_msg:
                print(f"\n🛑 CRITICAL: YouTube blocked us! (Rate Limit/Bot Challenge)")
                stop_event.set()
                return None
            time.sleep(5 * (attempt + 1))

    return None


# ================= CONVERT =================
def convert(inp, out):
    cmd = ["ffmpeg", "-y", "-i", inp, "-vn"]

    if AUDIO_FORMAT == "flac":
        cmd += ["-c:a", "flac"]
    else:
        cmd += ["-b:a", "320k"]

    cmd.append(out)

    r = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60
    )

    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed")


# ================= WORKER =================
def process(row, outdir):
    if stop_event.is_set():
        return SKIPPED

    title = row.get("Track Name")
    artist = format_artists(row.get("Artist Name(s)"))
    release_date = row.get("Release Date")
    year = row.get("Year")

    dur = int(row.get("Duration (ms)", 0)) // 1000 if row.get("Duration (ms)") else None

    if not title or not artist:
        return SKIPPED

    display_name = f"{artist} - {title}"
    tid = threading.get_ident()

    if display:
        display.update_worker(tid, "searching YT Music", display_name)

    tmp = tempfile.mkdtemp()

    try:
        match = search(title, artist, dur)
        if not match:
            return FAILED

        video_id = match["videoId"]
        short_id = video_id[:8]

        safe = sanitize(f"{artist} - {title}")
        out_file = os.path.join(outdir, f"{safe} [{short_id}].{AUDIO_FORMAT}")

        # Final safety check in case two workers target the same file
        if not OVERWRITE and os.path.exists(out_file):
            return SKIPPED

        last_speed = ""

        def ytdlp_hook(d):
            nonlocal last_speed
            if d["status"] == "downloading":
                speed = d.get("speed")
                if speed:
                    last_speed = f"{speed / 1024 / 1024:.1f}MB/s"
                if display:
                    display.update_worker(tid, "downloading audio", display_name)
            elif d["status"] == "finished":
                if display:
                    display.update_worker(tid, "converting audio", display_name)

        if display:
            display.update_worker(tid, "downloading audio", display_name)

        audio = download(video_id, tmp, ytdlp_hook)
        if not audio:
            return FAILED

        if display:
            display.update_worker(tid, "converting audio", display_name)

        final_tmp = os.path.join(tmp, f"out.{AUDIO_FORMAT}")
        convert(audio, final_tmp)

        try:
            shutil.move(final_tmp, out_file)
        except OSError:
            shutil.copy2(final_tmp, out_file)
            os.remove(final_tmp)

        if display:
            display.update_worker(tid, "fetching cover art", display_name)

        album = match.get("album", {}).get("name", "Unknown")
        cover_url = get_best_cover(match.get("thumbnails"))
        img = fetch_cover(cover_url) if "img" in META_FIELDS else None

        if display:
            display.update_worker(tid, "writing metadata", display_name)

        if AUDIO_FORMAT == "flac":
            audio = FLAC(out_file)
            if "title" in META_FIELDS: audio["title"] = title
            if "artist" in META_FIELDS: audio["artist"] = artist
            if "album" in META_FIELDS: audio["album"] = album
            if "date" in META_FIELDS and release_date: audio["date"] = release_date
            if "year" in META_FIELDS and year: audio["year"] = year
            if "img" in META_FIELDS and img:
                pic = Picture()
                pic.data = img
                pic.type = 3
                pic.mime = "image/jpeg"
                audio.add_picture(pic)
            audio.save()

        else:
            audio = MP3(out_file)
            if audio.tags is None: audio.add_tags()
            if "title" in META_FIELDS: audio.tags["TIT2"] = TIT2(encoding=3, text=title)
            if "artist" in META_FIELDS: audio.tags["TPE1"] = TPE1(encoding=3, text=artist)
            if "album" in META_FIELDS: audio.tags["TALB"] = TALB(encoding=3, text=album)
            if "date" in META_FIELDS and release_date: audio.tags["TDRC"] = TDRC(encoding=3, text=release_date)
            if "year" in META_FIELDS and year: audio.tags["TYER"] = TYER(encoding=3, text=year)
            if "img" in META_FIELDS and img:
                audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=img))
            audio.save()

        return SUCCESS, last_speed

    except Exception:
        return FAILED, ""

    finally:
        if display:
            display.remove_worker(tid)
        shutil.rmtree(tmp, ignore_errors=True)


# ================= MAIN =================
def run(input_csv, output_dir):
    global display
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    print("🔍 Reading CSV and checking local files...")
    
    with open(input_csv, encoding="utf-8") as f:
        all_rows = list(csv.DictReader(f))

    # Pre-filter existing files
    # Note: Because the final filename includes a [video_id], we check for 
    # partial matches "Artist - Title [" to be efficient.
    existing_files = set(os.listdir(output_dir))
    to_process = []
    skipped_count = 0

    if OVERWRITE:
        to_process = all_rows
    else:
        for r in all_rows:
            title = r.get("Track Name")
            artist = format_artists(r.get("Artist Name(s)"))
            if not title or not artist:
                continue
            
            # This is the string we expect at the start of the filename
            prefix = sanitize(f"{artist} - {title}")
            
            # Check if any file in the folder starts with this prefix
            exists = any(f.startswith(prefix) and f.endswith(AUDIO_FORMAT) for f in existing_files)
            
            if exists:
                skipped_count += 1
            else:
                to_process.append(r)

    total_to_download = len(to_process)
    print(f"✅ Found {len(all_rows)} rows: {skipped_count} already exist, {total_to_download} to download.")

    if total_to_download == 0:
        print("Nothing to do. Exiting.")
        return

    display = Display(total_to_download)
    display.start()

    try:
        with ThreadPoolExecutor(MAX_WORKERS) as ex:
            futures = [ex.submit(process, r, output_dir) for r in to_process]

            while futures and not stop_event.is_set():
                done, futures = wait(futures, timeout=0.5, return_when=FIRST_COMPLETED)

                for f in done:
                    try:
                        result = f.result()
                        if isinstance(result, tuple):
                            status, speed = result
                        else:
                            status, speed = result, ""
                    except Exception:
                        status, speed = FAILED, ""

                    display.increment(status, speed)

    except KeyboardInterrupt:
        stop_event.set()

    finally:
        display.stop()
        print(f"\n\nDONE. (Downloaded: {display.done - display.failed}, Failed: {display.failed}, Skipped: {skipped_count})")


# ================= ENTRY =================
if __name__ == "__main__":
    preflight_checks()
    run(args.input, args.output)