"""
WebBook Audio Reader — v2
-------------------------
A small Flask app that:
  1. Takes a URL (or an uploaded book: PDF, EPUB, MOBI/AZW3, DOCX, TXT...)
  2. Routes it to the right reader — see sources.py:
       YouTube  -> captions via yt-dlp
       GitHub   -> README + docs via the public API
       RSS/Atom -> one chapter per entry
       anything else -> the "next page" crawler, with a Jina Reader rescue
         for pages the local extractors can't read
  3. Merges everything into a single book.txt
  4. Converts it into a single book.mp3 using edge-tts (chunked, merged by ffmpeg)
  5. Keeps the last finished book downloadable until the next one finishes

Intended for content you are authorized to access and convert for your own
personal use. Nothing here bypasses a login, paywall, or CAPTCHA.

Run with:
    python app.py
Then open http://127.0.0.1:5000
"""

import asyncio
from html import escape as html_escape
import contextlib
import glob
import os
import re
import shutil
import subprocess
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from flask import Flask, jsonify, request, send_from_directory, render_template

import sources
from sources import SourceError

try:
    import edge_tts
except ImportError:
    edge_tts = None


# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

MAX_PAGES_DEFAULT = 25
MAX_PAGES_HARD_CAP = 100          # absolute ceiling regardless of the request
# Multilingual voices switch language mid-sentence, so a Chinese, Korean or
# Hindi name - romanised or in its own script - is said the way its language
# says it, not spelled out by English rules.
VOICE_DEFAULT = "en-US-AvaMultilingualNeural"
OUTPUT_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
# A chunk is one edge-tts request. Measured 2026-10-09, 300-word requests:
# en-IN-Neerja streams at ~8x real time per request (412x with 10 at once),
# Multilingual voices at only 1-2.5x per request - but they scale with
# concurrency: Ava 9x at 10 at once, 31x at 30, 47x at 60. 30 is the knee.
# Small chunks keep a retry, a Stop and the last straggler cheap.
WORDS_PER_CHUNK = 400
MAX_CONCURRENT_TTS = 30            # how many edge-tts chunk requests run at once
# A 15-hour book is ~300 requests, so one blip is near-certain. Backoff
# 2, 4, 8, 16s rides out a throttle; a dropped chunk used to kill the job.
TTS_CHUNK_ATTEMPTS = 5
MAX_UPLOAD_SIZE_MB = 200           # cap on uploaded book size (PDFs with images are big)

# Video download (v2.5). On by default for local use. Set
# ALLOW_VIDEO_DOWNLOAD=0 on a public deployment: serving MP4s to anyone who
# finds the URL is bandwidth you pay for, and it's the kind of endpoint that
# gets a host account terminated.
ALLOW_VIDEO_DOWNLOAD = os.environ.get("ALLOW_VIDEO_DOWNLOAD", "1") != "0"

AVAILABLE_VOICES = [
    "en-US-AvaMultilingualNeural",
    "en-US-AndrewMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "en-US-BrianMultilingualNeural",
    "en-IN-NeerjaNeural",
    "en-IN-PrabhatNeural",
    "hi-IN-SwaraNeural",
    "hi-IN-MadhurNeural",
]

os.makedirs(OUTPUT_FOLDER, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_SIZE_MB * 1024 * 1024
# /collect posts a whole page as a form field; Flask's default cap is 500 KB.
app.config["MAX_FORM_MEMORY_SIZE"] = 20 * 1024 * 1024

# ----------------------------------------------------------------------------
# Global job state
# ----------------------------------------------------------------------------
# Single-job-at-a-time model, matching the "simple, one page, no database" spec.
# All state lives in memory and is reset every time a new job starts.

job_lock = threading.Lock()
job_state = {
    "running": False,
    "status": "idle",          # idle | collecting | writing | generating_audio
                               # | merging_audio | done | error
    "message": "",
    "source": None,            # web | youtube | github | rss | upload
    "pages_done": 0,
    "max_pages": MAX_PAGES_DEFAULT,
    "page_log": [],            # {"page", "url", "title", "words", "ok", "note"}
    "txt_ready": False,
    "mp3_ready": False,
    "video_ready": False,
    "error": None,
    "audio_chunks_done": 0,
    "audio_chunks_total": 0,
    "video_percent": 0,
    "cancel_requested": False,
    "warning": None,           # job finished, but not the way you asked
    "download_base": None,     # e.g. "That Time an American 300-332"
}

# Rough percent-of-total weighting per stage, used only to drive the UI
# progress bar - not an exact time estimate, just a "is it moving" signal.
STAGE_PERCENT_RANGE = {
    "idle": (0, 0),
    "collecting": (0, 40),
    "writing": (40, 45),
    "generating_audio": (45, 90),
    "merging_audio": (90, 98),
    "downloading_video": (0, 98),
    "done": (100, 100),
    "error": (0, 0),
    "stopped": (0, 0),
}


def compute_percent(state):
    status = state.get("status", "idle")
    start, end = STAGE_PERCENT_RANGE.get(status, (0, 0))
    if status == "done":
        return 100
    if status == "collecting":
        total = max(state.get("max_pages") or 1, 1)
        done = min(state.get("pages_done", 0), total)
        frac = done / total
    elif status == "generating_audio":
        total = max(state.get("audio_chunks_total") or 1, 1)
        done = min(state.get("audio_chunks_done", 0), total)
        frac = done / total
    elif status == "downloading_video":
        frac = min(state.get("video_percent", 0), 100) / 100
    else:
        frac = 0
    return round(start + (end - start) * frac)


def reset_job_state(max_pages, source=None):
    with job_lock:
        job_state.update({
            "running": True,
            "status": "collecting",
            "message": "Starting...",
            "source": source,
            "pages_done": 0,
            "max_pages": max_pages,
            "page_log": [],
            "txt_ready": False,
            "mp3_ready": False,
            "video_ready": False,
            "error": None,
            "audio_chunks_done": 0,
            "audio_chunks_total": 0,
            "video_percent": 0,
            "cancel_requested": False,
            "warning": None,
            "download_base": None,
        })
    # One job at a time, so a module-level hook in sources is enough.
    sources.set_cancel_check(lambda: job_state["cancel_requested"])


def update_state(**kwargs):
    with job_lock:
        job_state.update(kwargs)


def append_page_log(entry):
    with job_lock:
        job_state["page_log"].append(entry)
        job_state["pages_done"] = len(job_state["page_log"])


def get_state_snapshot():
    with job_lock:
        snapshot = dict(job_state)
    snapshot["percent"] = compute_percent(snapshot)
    return snapshot


# ----------------------------------------------------------------------------
# Merging chapters into book.txt
# ----------------------------------------------------------------------------

def build_book_text(chapters):
    """chapters: list of dicts {page, url, title, text}"""
    parts = []
    for ch in chapters:
        parts.append("=" * 40)
        parts.append(f"PAGE {ch['page']}: {ch.get('title') or ''}".rstrip(": "))
        parts.append(ch["url"])
        parts.append("=" * 40)
        parts.append("")
        parts.append(ch["text"])
        parts.append("")
    return "\n".join(parts).strip() + "\n"


def build_download_base(chapters, book_title):
    """"Book Title 300-332" when the range is meaningful, else just the title."""
    if len(chapters) <= 1:
        return sources.sanitize_filename(book_title)
    nums = [c["chapter_num"] for c in chapters if c.get("chapter_num") is not None]
    if nums:
        span = f"{min(nums)}-{max(nums)}"
    else:
        span = f"{chapters[0]['page']}-{chapters[-1]['page']}"
    return sources.sanitize_filename(f"{book_title} {span}")


# ----------------------------------------------------------------------------
# Audio generation
# ----------------------------------------------------------------------------

_SENTENCE_END_RE = re.compile(r'[.!?]["\')\]]?$')


def _sentence_aware_end(words, words_per_chunk):
    """Cut at a nearby sentence end, or at the requested word count."""
    end = min(words_per_chunk, len(words))
    lookback = max(1, words_per_chunk // 7)
    for j in range(end, max(end - lookback, 1), -1):
        if _SENTENCE_END_RE.search(words[j - 1]):
            return j
    return end


def split_into_word_chunks(text, words_per_chunk=WORDS_PER_CHUNK):
    """
    Split into chunks of roughly words_per_chunk, preferring a sentence end.

    Every chunk boundary is a join in the finished mp3, so landing one in the
    middle of a sentence is audible. Smaller chunks mean more boundaries, so
    the cut looks back over the last 15% of the chunk for a word that ends a
    sentence and cuts there instead. Falls back to the hard word count when
    there's no sentence end in reach.
    """
    words = text.split()
    chunks = []
    i = 0
    while i < len(words):
        end = min(i + words_per_chunk, len(words))
        if end < len(words):
            end = i + _sentence_aware_end(words[i:end], words_per_chunk)
        chunk = " ".join(words[i:end])
        if chunk.strip():
            chunks.append(chunk)
        i = end
    return chunks


class StreamingWordChunker:
    """Emit complete sentence-aware chunks while retaining the final tail."""

    def __init__(self, words_per_chunk=WORDS_PER_CHUNK):
        self.words_per_chunk = words_per_chunk
        self.words = []

    def add_text(self, text):
        self.words.extend((text or "").split())
        chunks = []
        while len(self.words) >= self.words_per_chunk:
            end = _sentence_aware_end(self.words, self.words_per_chunk)
            chunks.append(" ".join(self.words[:end]))
            del self.words[:end]
        return chunks

    def flush(self):
        if not self.words:
            return []
        chunk = " ".join(self.words)
        self.words.clear()
        return [chunk]


async def _tts_chunk_to_file(text, out_path, voice, rate):
    # A single dropped connection used to take the whole job down after every
    # other chunk had already been generated. Observed for real - a transient
    # DNS failure to speech.platform.bing.com.
    for attempt in range(1, TTS_CHUNK_ATTEMPTS + 1):
        try:
            communicate = edge_tts.Communicate(text, voice=voice, rate=rate)
            # aclosing: a Stop mid-stream must close edge-tts's websocket
            # before asyncio.run closes the loop, or aiohttp logs a traceback.
            async with contextlib.aclosing(communicate.stream()) as packets:
                with open(out_path, "wb") as f:
                    async for packet in packets:
                        # Per packet, not per chunk: a Multilingual-voice chunk
                        # streams for minutes; Stop took 350s waiting on them.
                        sources.check_cancelled()
                        if packet["type"] == "audio":
                            f.write(packet["data"])
            return
        except sources.JobCancelled:
            raise
        except Exception:
            if attempt == TTS_CHUNK_ATTEMPTS:
                raise
            await asyncio.sleep(2 ** attempt)


def _tts_chunk_sync(text, out_path, voice, rate):
    asyncio.run(_tts_chunk_to_file(text, out_path, voice, rate))


class StreamingAudioBuilder:
    """Turn arriving text into numbered audio parts with bounded concurrency."""

    def __init__(self, out_folder, voice, rate, progress_cb=None,
                 max_concurrent=MAX_CONCURRENT_TTS,
                 words_per_chunk=WORDS_PER_CHUNK, tts_fn=None):
        if tts_fn is None and edge_tts is None:
            raise RuntimeError("edge-tts is not installed. Run: pip install edge-tts")
        self.out_folder = out_folder
        self.voice = voice
        self.rate = rate
        self.progress_cb = progress_cb
        self.tts_fn = tts_fn or _tts_chunk_sync
        self.chunker = StreamingWordChunker(words_per_chunk)
        self.executor = ThreadPoolExecutor(max_workers=max_concurrent)
        self.futures = []
        self.part_paths = []
        self.completed = 0
        self.first_error = None
        self.lock = threading.Lock()
        self.closed = False
        self.shutdown_complete = False

    def _record_completion(self, future):
        with self.lock:
            if future.cancelled():
                return
            error = future.exception()
            if error is not None:
                if self.first_error is None:
                    self.first_error = error
            else:
                self.completed += 1
            done = self.completed
            total = len(self.futures)
        if self.progress_cb:
            self.progress_cb(done, total)

    def _raise_if_failed(self):
        with self.lock:
            error = self.first_error
        if error is not None:
            raise error

    def _run_tts(self, text, path):
        sources.check_cancelled()
        self.tts_fn(text, path, self.voice, self.rate)

    def _submit(self, text):
        if not re.search(r"\w", text):
            return                  # "* * *" alone: edge-tts answers NoAudioReceived
        index = len(self.part_paths) + 1
        path = os.path.join(self.out_folder, f"part{index}.mp3")
        self.part_paths.append(path)
        future = self.executor.submit(self._run_tts, text, path)
        self.futures.append(future)
        future.add_done_callback(self._record_completion)

    def add_text(self, text):
        if self.closed:
            raise RuntimeError("Cannot add text after audio input is finished.")
        self._raise_if_failed()
        for chunk in self.chunker.add_text(text):
            self._submit(chunk)

    def finish(self, on_wait_start=None):
        if not self.closed:
            self._raise_if_failed()
            for chunk in self.chunker.flush():
                self._submit(chunk)
            self.closed = True

        if not self.futures:
            self._shutdown(cancel_futures=False)
            raise RuntimeError("No text available to convert to audio.")

        if on_wait_start:
            with self.lock:
                on_wait_start(self.completed, len(self.futures))

        self._shutdown(cancel_futures=False)
        try:
            for future in self.futures:
                future.result()
            self._raise_if_failed()
            sources.check_cancelled()
        except Exception:
            self.cleanup()
            raise
        return list(self.part_paths)

    def _shutdown(self, cancel_futures):
        if self.shutdown_complete:
            return
        self.executor.shutdown(wait=True, cancel_futures=cancel_futures)
        self.shutdown_complete = True

    def cleanup(self):
        for path in self.part_paths:
            try:
                os.remove(path)
            except OSError:
                pass

    def abort(self):
        self.closed = True
        self._shutdown(cancel_futures=True)
        self.cleanup()


STREAMING_TTS_FACTORY = StreamingAudioBuilder


def _merge_via_ffmpeg_concat(part_paths, final_path):
    """
    Fast path: ffmpeg's concat demuxer with stream copy (-c copy).
    Stitches the mp3 parts together WITHOUT decoding/re-encoding, so it
    finishes in seconds even for a 15-hour audiobook, and writes the header
    players need to seek in a file that long.
    """
    list_path = final_path + ".concat_list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for p in part_paths:
            # Use forward slashes and escape single quotes - required by
            # ffmpeg's concat demuxer file format, including on Windows.
            normalized = os.path.abspath(p).replace("\\", "/")
            escaped = normalized.replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")

    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
             "-i", list_path, "-c", "copy", final_path],
            capture_output=True, text=True, timeout=1800,
        )
    finally:
        try:
            os.remove(list_path)
        except OSError:
            pass

    if result.returncode != 0 or not os.path.exists(final_path):
        raise RuntimeError(f"ffmpeg concat failed: {result.stderr[-500:]}")


def _merge_via_byte_concat(part_paths, final_path):
    """
    Fallback when ffmpeg is missing or fails. edge-tts returns bare CBR mp3
    frames (no ID3 header), so the parts simply join end to end - no decode,
    so a 15-hour book doesn't need the ~2.6 GB of RAM pydub would take.
    """
    with open(final_path, "wb") as out:
        for p in part_paths:
            with open(p, "rb") as f:
                shutil.copyfileobj(f, out)


def merge_parts(part_paths, final_path):
    try:
        _merge_via_ffmpeg_concat(part_paths, final_path)
    except Exception:
        traceback.print_exc()
        print("ffmpeg concat failed, joining the mp3 parts byte for byte...")
        _merge_via_byte_concat(part_paths, final_path)


def done_folder():
    return os.path.join(OUTPUT_FOLDER, "done")


def publish_book(name):
    """
    Swap the finished book in for the previous one. Until this moment the
    previous book stays downloadable, and it lives on disk, so it survives a
    page reload and a server restart.
    """
    done = done_folder()
    os.makedirs(done, exist_ok=True)
    for f in ("book.mp3", "book.txt"):
        os.replace(os.path.join(OUTPUT_FOLDER, f), os.path.join(done, f))
    with open(os.path.join(done, "name.txt"), "w", encoding="utf-8") as fh:
        fh.write(name or "book")


def last_book():
    """Name of the last finished book, or None if there isn't one."""
    try:
        with open(os.path.join(done_folder(), "name.txt"), encoding="utf-8") as f:
            return f.read().strip() or "book"
    except OSError:
        return None


def parse_pronunciations(raw):
    """
    "Xiaoming = Shyow-ming", one per line -> a function that respells text.

    edge-tts rejects custom SSML, so a phoneme lexicon is impossible; a
    respelling the voice reads correctly is the lever that is left. Whole
    words, case-sensitive, longest first so "Li Wei" beats "Li".
    """
    pairs = {}
    for line in (raw or "").splitlines():
        word, sep, say = line.partition("=")
        if sep and word.strip() and say.strip():
            pairs[word.strip()] = say.strip()
    if not pairs:
        return lambda text: text
    alternatives = "|".join(map(re.escape, sorted(pairs, key=len, reverse=True)))
    pattern = re.compile(rf"(?<!\w)({alternatives})(?!\w)")
    return lambda text: pattern.sub(lambda m: pairs[m.group(1)], text)


# ----------------------------------------------------------------------------
# Orchestration
# ----------------------------------------------------------------------------

def _write_and_narrate(chapters, book_title, audio_builder):
    """Shared tail of every job: book.txt, then book.mp3, then publish both."""
    download_base = build_download_base(chapters, book_title)
    update_state(download_base=download_base)
    update_state(status="writing", message="Merging into book.txt...")

    txt_path = os.path.join(OUTPUT_FOLDER, "book.txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(build_book_text(chapters))
    update_state(txt_ready=True)

    update_state(status="generating_audio",
                 message="Generating audio (this can take a while)...")

    def wait_start(done, total):
        update_state(audio_chunks_done=done, audio_chunks_total=total,
                     message=f"Generating audio: chunk {done}/{total}")

    part_paths = audio_builder.finish(on_wait_start=wait_start)
    update_state(status="merging_audio",
                 message=f"Merging {len(part_paths)} audio chunks into book.mp3...")
    final_path = os.path.join(OUTPUT_FOLDER, "book.mp3")
    try:
        merge_parts(part_paths, final_path)
        publish_book(download_base)
    except Exception:
        try:
            os.remove(final_path)
        except OSError:
            pass
        raise
    finally:
        audio_builder.cleanup()

    update_state(status="done", running=False, mp3_ready=True,
                 message="Done. book.txt and book.mp3 are ready.")


def run_pipeline(start_url, max_pages, voice, rate, source_name, say=None):
    """Run the reader picked in /start, then narrate whatever it returns."""
    audio_builder = None
    try:
        handler = sources.HANDLERS[source_name]
        label = sources.SOURCE_LABELS.get(source_name, source_name)
        update_state(source=source_name, message=f"Reading {label}...")

        def audio_progress(done, total):
            kwargs = {"audio_chunks_done": done, "audio_chunks_total": total}
            with job_lock:
                if job_state["status"] == "generating_audio":
                    kwargs["message"] = f"Generating audio: chunk {done}/{total}"
            update_state(**kwargs)

        audio_builder = STREAMING_TTS_FACTORY(
            OUTPUT_FOLDER, voice, rate, progress_cb=audio_progress)

        def on_status(msg):
            update_state(message=msg)

        def on_chapter(chapter):
            audio_builder.add_text((say or str)(chapter["text"]))

        result = handler(start_url, max_pages, on_status, append_page_log,
                         on_chapter)
        if result.get("warning"):
            update_state(warning=result["warning"])
        _write_and_narrate(result["chapters"], result["book_title"],
                           audio_builder)

    except sources.JobCancelled:
        if audio_builder is not None:
            audio_builder.abort()
        update_state(status="stopped", running=False,
                     message="Stopped. Anything already finished is still "
                             "downloadable below.")
    except SourceError as e:
        if audio_builder is not None:
            audio_builder.abort()
        update_state(status="error", running=False, message=str(e), error=str(e))
    except Exception as e:
        if audio_builder is not None:
            audio_builder.abort()
        traceback.print_exc()
        update_state(status="error", running=False,
                     message=f"Unexpected error: {e}", error=str(e))
    finally:
        sources.set_cancel_check(None)


def run_video_job(url):
    """Download one YouTube video as MP4. No text, no narration."""
    try:
        update_state(status="downloading_video", source="video",
                     message="Starting video download...")

        def on_status(msg):
            update_state(message=msg)

        def on_percent(pct):
            update_state(video_percent=pct)

        title = sources.download_video(url, OUTPUT_FOLDER, on_status, on_percent)

        append_page_log({"page": 1, "url": url, "title": title, "words": 0,
                         "ok": True, "note": "MP4 downloaded"})
        update_state(status="done", running=False, video_ready=True,
                     video_percent=100,
                     download_base=sources.sanitize_filename(title),
                     message="Done. video.mp4 is ready.")

    except sources.JobCancelled:
        update_state(status="stopped", running=False,
                     message="Stopped. Anything already finished is still "
                             "downloadable below.")
    except SourceError as e:
        update_state(status="error", running=False, message=str(e), error=str(e))
    except Exception as e:
        traceback.print_exc()
        update_state(status="error", running=False,
                     message=f"Unexpected error: {e}", error=str(e))
    finally:
        sources.set_cancel_check(None)


def run_pipeline_from_file(path, source_name, voice, rate, say=None,
                           sections=None):
    """Uploaded book file (or bookmarklet-collected sections) — skips
    fetching entirely, same narration tail."""
    audio_builder = None
    try:
        update_state(source="upload", message=f"Reading {source_name}...")
        if sections is None:
            try:
                sections = sources.read_book_file(path)
            finally:
                try:
                    os.remove(path)  # up to MAX_UPLOAD_SIZE_MB; text is in memory now
                except OSError:
                    pass
        update_state(max_pages=len(sections))

        def audio_progress(done, total):
            kwargs = {"audio_chunks_done": done, "audio_chunks_total": total}
            with job_lock:
                if job_state["status"] == "generating_audio":
                    kwargs["message"] = f"Generating audio: chunk {done}/{total}"
            update_state(**kwargs)

        audio_builder = STREAMING_TTS_FACTORY(
            OUTPUT_FOLDER, voice, rate, progress_cb=audio_progress)

        def on_chapter(chapter):
            audio_builder.add_text((say or str)(chapter["text"]))

        result = sources.emit_sections(sections, source_name,
                                       append_page_log, on_chapter)
        _write_and_narrate(result["chapters"], result["book_title"],
                           audio_builder)
    except sources.JobCancelled:
        if audio_builder is not None:
            audio_builder.abort()
        update_state(status="stopped", running=False,
                     message="Stopped. Anything already finished is still "
                             "downloadable below.")
    except SourceError as e:
        if audio_builder is not None:
            audio_builder.abort()
        update_state(status="error", running=False, message=str(e), error=str(e))
    except Exception as e:
        if audio_builder is not None:
            audio_builder.abort()
        traceback.print_exc()
        update_state(status="error", running=False,
                     message=f"Unexpected error: {e}", error=str(e))
    finally:
        sources.set_cancel_check(None)


# ----------------------------------------------------------------------------
# Request helpers
# ----------------------------------------------------------------------------

def parse_rate(speed):
    """0.5-2.0 multiplier -> the "+15%" / "-20%" string edge-tts expects."""
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        speed = 1.0
    speed = max(0.5, min(speed, 2.0))
    pct = int(round((speed - 1.0) * 100))
    return f"{'+' if pct >= 0 else ''}{pct}%"


def clear_output_folder():
    """Clear the last job's working files. done/ - the last finished book - stays."""
    for f in glob.glob(os.path.join(OUTPUT_FOLDER, "*")):
        if os.path.isfile(f):
            try:
                os.remove(f)
            except OSError:
                pass


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html", voices=AVAILABLE_VOICES,
                           max_pages_default=MAX_PAGES_DEFAULT,
                           max_pages_hard_cap=MAX_PAGES_HARD_CAP,
                           max_upload_size_mb=MAX_UPLOAD_SIZE_MB,
                           book_extensions=",".join(sources.BOOK_EXTENSIONS),
                           allow_video=ALLOW_VIDEO_DOWNLOAD,
                           max_video_mb=sources.MAX_VIDEO_MB)


@app.route("/health")
def health():
    """
    Is this instance configured the way it was meant to be?

    Environment variables are invisible over HTTP, so "I set JINA_API_KEY"
    and "this process has JINA_API_KEY" were impossible to tell apart - the
    classic version being a variable set on the wrong service, or set without
    the restart that loads it. Reports booleans only; the key's value never
    leaves the process.
    """
    return jsonify({
        "ok": True,
        # Which build is actually serving. Render sets this; without it there
        # is no way to tell a deployed fix from a fix that was never deployed.
        "commit": os.environ.get("RENDER_GIT_COMMIT", "")[:7] or "unknown",
        "jina_key": bool(sources.JINA_API_KEY),
        "github_token": bool(os.environ.get("GITHUB_TOKEN", "").strip()),
        "video_download_enabled": ALLOW_VIDEO_DOWNLOAD,
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "edge_tts": edge_tts is not None,
        "pymupdf": sources.pymupdf is not None,
        "job_running": job_state["running"],
    })


@app.route("/detect")
def detect():
    """What would we do with this URL? Drives the live hint under the URL box."""
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify({"source": None, "label": None})
    name = sources.route(url)
    return jsonify({"source": name, "label": sources.SOURCE_LABELS.get(name)})


@app.route("/start", methods=["POST"])
def start():
    data = request.get_json(force=True, silent=True) or {}
    start_url = (data.get("url") or "").strip()

    if job_state["running"]:
        return jsonify({"ok": False, "error": "A job is already running."}), 409

    try:
        max_pages = int(data.get("max_pages", MAX_PAGES_DEFAULT))
    except (TypeError, ValueError):
        max_pages = MAX_PAGES_DEFAULT
    max_pages = max(1, min(max_pages, MAX_PAGES_HARD_CAP))

    voice = data.get("voice") or VOICE_DEFAULT
    rate = parse_rate(data.get("speed", 1.0))
    say = parse_pronunciations(data.get("pronunciations"))

    source_name, err = sources.resolve_source(start_url)
    if err:
        return jsonify({"ok": False, "error": err}), 400

    clear_output_folder()
    reset_job_state(max_pages, source=source_name)

    threading.Thread(target=run_pipeline,
                     args=(start_url, max_pages, voice, rate, source_name, say),
                     daemon=True).start()

    return jsonify({"ok": True, "source": source_name,
                    "label": sources.SOURCE_LABELS.get(source_name)})


@app.route("/start_from_file", methods=["POST"])
def start_from_file():
    if job_state["running"]:
        return jsonify({"ok": False, "error": "A job is already running."}), 409

    uploaded = request.files.get("file")
    if uploaded is None or uploaded.filename == "":
        return jsonify({"ok": False, "error": "No file was uploaded."}), 400

    filename = uploaded.filename
    ext = os.path.splitext(filename)[1].lower()
    if ext not in sources.BOOK_EXTENSIONS:
        return jsonify({"ok": False, "error":
                        f"Unsupported file type {ext or '(none)'}. Supported: "
                        + " ".join(sources.BOOK_EXTENSIONS)}), 400

    voice = request.form.get("voice") or VOICE_DEFAULT
    rate = parse_rate(request.form.get("speed", 1.0))
    say = parse_pronunciations(request.form.get("pronunciations"))

    clear_output_folder()
    # Saved to disk, not read into memory: books run to hundreds of MB.
    path = os.path.join(OUTPUT_FOLDER, "upload" + ext)
    try:
        uploaded.save(path)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Could not read the file: {e}"}), 400
    if os.path.getsize(path) == 0:
        os.remove(path)
        return jsonify({"ok": False, "error": "The uploaded file is empty."}), 400

    reset_job_state(max_pages=1, source="upload")

    threading.Thread(target=run_pipeline_from_file,
                     args=(path, filename, voice, rate, say),
                     daemon=True).start()

    return jsonify({"ok": True})


# Bookmarklet: the user's own browser posts the page it is showing, so sites
# that refuse server fetches still work. Nothing here fetches anything.
collected = []          # [(title, text)], in memory; lost on restart


@app.route("/collect", methods=["POST"])
def collect():
    html = request.form.get("html") or ""
    url = request.form.get("url") or "page"
    title, text = sources.extract_article(html, url, allow_jina=False)
    if not text.strip():
        msg = "No readable text found on that page."
    elif sources.looks_like_challenge_text(text, title):
        msg = ("That is the site's security check, not the chapter. Wait for "
               "the chapter to open, then tap the bookmark again.")
    else:
        collected.append((title or url, text))
        msg = f"Added chapter {len(collected)}: {title or url}"
    return (f"<meta name=viewport content='width=device-width'>"
            f"<body style='font:18px sans-serif;padding:20px'>"
            f"<p>{html_escape(msg)}</p><p>You can close this tab.</p>"
            f"<script>setTimeout(()=>window.close(),1500)</script>")


@app.route("/collected", methods=["GET", "DELETE"])
def collected_list():
    if request.method == "DELETE":
        collected.clear()
    return jsonify({"titles": [t for t, _ in collected]})


@app.route("/start_collected", methods=["POST"])
def start_collected():
    if job_state["running"]:
        return jsonify({"ok": False, "error": "A job is already running."}), 409
    if not collected:
        return jsonify({"ok": False, "error": "No pages collected yet."}), 400
    data = request.get_json(force=True, silent=True) or {}
    voice = data.get("voice") or VOICE_DEFAULT
    rate = parse_rate(data.get("speed", 1.0))
    say = parse_pronunciations(data.get("pronunciations"))
    sections = list(collected)
    collected.clear()
    clear_output_folder()
    reset_job_state(max_pages=len(sections), source="upload")
    threading.Thread(target=run_pipeline_from_file,
                     args=(None, "Collected pages", voice, rate, say, sections),
                     daemon=True).start()
    return jsonify({"ok": True})


@app.route("/start_video", methods=["POST"])
def start_video():
    if not ALLOW_VIDEO_DOWNLOAD:
        return jsonify({"ok": False,
                        "error": "Video download is disabled on this server."}), 403

    if job_state["running"]:
        return jsonify({"ok": False, "error": "A job is already running."}), 409

    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()

    source_name, err = sources.resolve_source(url)
    if err:
        return jsonify({"ok": False, "error": err}), 400

    if source_name != "youtube":
        return jsonify({"ok": False,
                        "error": "Video download only supports YouTube links."}), 400

    clear_output_folder()
    reset_job_state(max_pages=1, source="video")

    threading.Thread(target=run_video_job, args=(url,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/stop", methods=["POST"])
def stop():
    """
    Ask the running job to stop. Cooperative: the flag is checked at loop
    boundaries (between pages, between audio chunks) and kills yt-dlp
    outright, so a stop lands within seconds rather than instantly.
    """
    if not job_state["running"]:
        return jsonify({"ok": False, "error": "No job is running."}), 409
    update_state(cancel_requested=True, message="Stopping...")
    return jsonify({"ok": True})


@app.route("/progress")
def progress():
    snapshot = get_state_snapshot()
    snapshot["last_book"] = last_book()
    return jsonify(snapshot)


@app.route("/download/<kind>")
def download(kind):
    if kind in ("txt", "mp3"):
        # The last finished book, until the next one finishes.
        name = last_book()
        if name is None:
            return jsonify({"ok": False, "error": "No finished book yet"}), 404
        return send_from_directory(done_folder(), f"book.{kind}",
                                   as_attachment=True,
                                   download_name=f"{name}.{kind}")
    if kind == "job_txt":
        # Text of the running, stopped or failed job - not published yet.
        filename = "book.txt"
    elif kind == "video":
        if not ALLOW_VIDEO_DOWNLOAD:
            return jsonify({"ok": False,
                            "error": "Video download is disabled."}), 403
        filename = "video.mp4"
    else:
        return jsonify({"ok": False, "error": "Unknown file type"}), 404

    path = os.path.join(OUTPUT_FOLDER, filename)
    if not os.path.exists(path):
        return jsonify({"ok": False, "error": "File not ready yet"}), 404

    base = job_state.get("download_base")
    ext = "mp4" if kind == "video" else "txt"
    download_name = f"{base}.{ext}" if base else filename
    return send_from_directory(OUTPUT_FOLDER, filename, as_attachment=True,
                               download_name=download_name)


@app.errorhandler(413)
def handle_file_too_large(e):
    return jsonify({
        "ok": False,
        "error": f"File is too large. Max upload size is {MAX_UPLOAD_SIZE_MB} MB.",
    }), 413


if __name__ == "__main__":
    missing = []
    if sources.trafilatura is None:
        missing.append("trafilatura")
    if edge_tts is None:
        missing.append("edge-tts")
    if sources.pymupdf is None:
        missing.append("pymupdf (needed for PDF/EPUB/MOBI uploads)")
    if sources.feedparser is None:
        missing.append("feedparser (needed for RSS/Atom feeds)")
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        missing.append("yt-dlp (needed for YouTube captions AND MP4 download)")
    if sources.sync_playwright is None:
        missing.append("playwright (optional - Jina Reader covers JS pages)")
    if missing:
        print("NOTE: some optional/required packages are not installed:")
        for m in missing:
            print(f"  - {m}")
        print(f"Install into THIS interpreter: {sys.executable} -m pip "
              "install -r requirements.txt")
        print("If using playwright, also run: playwright install chromium")
        print()

    app.run(debug=True, host="127.0.0.1", port=5000)
