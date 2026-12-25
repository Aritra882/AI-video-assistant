import os
import re
import tempfile
from urllib.parse import parse_qs, urlparse

import yt_dlp
from pydub import AudioSegment

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


def normalize_url(source: str) -> str:
    """Trim whitespace and prepend https:// for bare YouTube links."""
    s = (source or "").strip()
    if s.startswith(("www.youtube.com/", "youtube.com/", "m.youtube.com/", "youtu.be/")):
        return f"https://{s}"
    return s


def is_url(source: str) -> bool:
    s = normalize_url(source)
    return s.startswith("http://") or s.startswith("https://")


def is_youtube_url(source: str) -> bool:
    s = normalize_url(source)
    try:
        parsed = urlparse(s)
    except Exception:
        return False
    host = (parsed.netloc or "").lower()
    return any(
        host == domain or host.endswith(f".{domain}")
        for domain in ("youtube.com", "youtu.be", "youtube-nocookie.com")
    )


def extract_youtube_video_id(url: str) -> str | None:
    """Extract the 11-character YouTube video ID from standard URL formats."""
    s = normalize_url(url)
    parsed = urlparse(s)
    host = (parsed.netloc or "").lower()

    if host == "youtu.be" or host.endswith(".youtu.be"):
        video_id = parsed.path.lstrip("/").split("/")[0]
        return video_id if video_id else None

    if "youtube.com" in host or "youtube-nocookie.com" in host:
        if parsed.path == "/watch":
            qs = parse_qs(parsed.query)
            video_id = qs.get("v", [None])[0]
            if video_id:
                return video_id
        for prefix in ("/shorts/", "/embed/", "/live/", "/v/"):
            if parsed.path.startswith(prefix):
                video_id = parsed.path[len(prefix):].split("/")[0]
                if video_id:
                    return video_id

    match = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", s)
    return match.group(1) if match else None


def _resolve_cookie_file() -> tuple[str | None, bool]:
    """
    Resolve a Netscape cookies.txt path for yt-dlp.
    Checks, in order:
      1. YOUTUBE_COOKIES_FILE env var (existing path)
      2. ./cookies.txt in the working directory
      3. YOUTUBE_COOKIES env var (raw cookies.txt contents, e.g. from Streamlit Secrets)
    Returns (path, is_temp_file).
    """
    env_file = os.getenv("YOUTUBE_COOKIES_FILE")
    if env_file and os.path.isfile(env_file):
        return env_file, False

    if os.path.isfile("cookies.txt"):
        return "cookies.txt", False

    raw_cookies = os.getenv("YOUTUBE_COOKIES", "").strip()
    if raw_cookies:
        fd, temp_path = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw_cookies)
        return temp_path, True

    return None, False


def _resolve_proxy() -> str | None:
    """Return an optional proxy URL from YOUTUBE_PROXY env var."""
    proxy = os.getenv("YOUTUBE_PROXY", "").strip()
    return proxy or None


def download_youtube_audio(url: str) -> str:
    url = normalize_url(url)
    output_path = os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s")
    cookie_file, is_temp_cookie = _resolve_cookie_file()
    proxy = _resolve_proxy()

    base_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": output_path,
        "overwrites": True,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "wav",
                "preferredquality": "192",
            }
        ],
        "quiet": False,
        "no_warnings": False,
        "nocheckcertificate": True,
        "noplaylist": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }
    if cookie_file:
        base_opts["cookiefile"] = cookie_file
    if proxy:
        base_opts["proxy"] = proxy

    # Try default client first (best with modern yt-dlp + yt-dlp-ejs),
    # then fall back to alternate player clients and combined format.
    strategies = [
        (None, "bestaudio[ext=m4a]/bestaudio/best"),
        ({"youtube": {"player_client": ["android", "ios", "mweb"]}}, "bestaudio/best"),
        ({"youtube": {"player_client": ["web_safari", "web_embedded", "tv"]}}, "bestaudio/best"),
        (None, "best"),
    ]

    video_id_hint = extract_youtube_video_id(url)
    last_error = None
    try:
        for extractor_args, fmt in strategies:
            ydl_opts = dict(base_opts)
            ydl_opts["format"] = fmt
            if extractor_args:
                ydl_opts["extractor_args"] = extractor_args
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    base_name = os.path.splitext(ydl.prepare_filename(info))[0]
                    wav_path = f"{base_name}.wav"
                    if os.path.exists(wav_path) and os.path.getsize(wav_path) > 0:
                        return wav_path
                    video_id = info.get("id") or video_id_hint
                    if video_id:
                        id_wav = os.path.join(DOWNLOAD_DIR, f"{video_id}.wav")
                        if os.path.exists(id_wav) and os.path.getsize(id_wav) > 0:
                            return id_wav
                    raise FileNotFoundError(
                        f"Expected non-empty extracted WAV file not found: {wav_path}"
                    )
            except Exception as exc:
                last_error = exc
                print(f"yt-dlp attempt failed ({extractor_args or 'default'}, format={fmt}): {exc}")
                # Remove any 0-byte / partial files left behind before retrying
                if video_id_hint:
                    for name in os.listdir(DOWNLOAD_DIR):
                        if name.startswith(video_id_hint):
                            fp = os.path.join(DOWNLOAD_DIR, name)
                            if os.path.isfile(fp) and os.path.getsize(fp) == 0:
                                try:
                                    os.remove(fp)
                                except OSError:
                                    pass
    finally:
        if is_temp_cookie and cookie_file and os.path.exists(cookie_file):
            os.remove(cookie_file)

    raise RuntimeError(
        f"Failed to download YouTube audio via yt-dlp. Last error: {last_error}"
    )


def fetch_youtube_transcript(url: str, language: str = "english") -> str:
    """
    Fetch captions directly from YouTube via youtube-transcript-api.
    Used as a fast, reliable fallback when yt-dlp audio download is blocked
    (e.g. YouTube bot checks on Streamlit Cloud / datacenter IPs).
    """
    from youtube_transcript_api import YouTubeTranscriptApi

    video_id = extract_youtube_video_id(url)
    if not video_id:
        raise ValueError(f"Could not extract a valid YouTube video ID from URL: {url}")

    proxy = _resolve_proxy()
    if proxy:
        try:
            from youtube_transcript_api.proxies import GenericProxyConfig

            api = YouTubeTranscriptApi(
                proxy_config=GenericProxyConfig(http_url=proxy, https_url=proxy)
            )
        except Exception:
            api = YouTubeTranscriptApi()
    else:
        api = YouTubeTranscriptApi()

    if hasattr(api, "list"):
        transcript_list = api.list(video_id)
    else:
        transcript_list = YouTubeTranscriptApi.list_transcripts(video_id)

    lang_lower = (language or "english").lower()
    if lang_lower == "hinglish":
        preferred = ["hi", "en-IN", "en", "en-US", "en-GB"]
    else:
        preferred = ["en", "en-US", "en-GB", "en-IN", "hi"]

    selected = None
    try:
        selected = transcript_list.find_transcript(preferred)
    except Exception:
        for t in transcript_list:
            selected = t
            break

    if selected is None:
        raise RuntimeError("No transcripts/captions are available for this YouTube video.")

    if not selected.language_code.lower().startswith("en") and getattr(
        selected, "is_translatable", False
    ):
        try:
            selected = selected.translate("en")
        except Exception as exc:
            print(f"Caption translation to English failed, using original ({selected.language_code}): {exc}")

    segments = selected.fetch()
    parts = []
    for seg in segments:
        if isinstance(seg, dict):
            text = seg.get("text", "")
        else:
            text = getattr(seg, "text", "")
        text = text.strip()
        if text:
            parts.append(text)

    transcript = " ".join(parts).strip()
    if not transcript:
        raise RuntimeError("Fetched YouTube transcript was empty.")
    return transcript


def convert_to_wav(input_path: str) -> str:
    """Convert any audio/video file to WAV format using pydub."""
    output_path = os.path.splitext(input_path)[0] + "_converted.wav"
    audio = AudioSegment.from_file(input_path)
    audio = audio.set_channels(1).set_frame_rate(16000)  # 16kHz
    audio.export(output_path, format="wav")
    return output_path


def chunk_audio(wav_path: str, chunk_minutes: int = 10) -> list:
    audio = AudioSegment.from_wav(wav_path)
    chunk_ms = chunk_minutes * 60 * 1000

    chunks = []

    for i, start in enumerate(range(0, len(audio), chunk_ms)):
        chunk = audio[start : start + chunk_ms]
        chunk_path = f"{wav_path}_chunk_{i}.wav"
        chunk.export(chunk_path, format="wav")

        chunks.append(chunk_path)

    return chunks


def process_input(source: str) -> list:
    normalized = normalize_url(source)
    if is_url(normalized):
        print("Detected YouTube URL. Downloading audio...")
        wav_path = download_youtube_audio(normalized)
    else:
        print("Detected local file. Converting to WAV...")
        wav_path = convert_to_wav(normalized)

    print("Chunking audio...")
    chunks = chunk_audio(wav_path)
    print(f"Audio ready — {len(chunks)} chunk(s) created.")
    return chunks
