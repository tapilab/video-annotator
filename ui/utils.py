"""
utils.py - Shared helpers for the VANTAGE-AI Streamlit UI

Video ingestion (downloading, transcribing, embedding, and indexing) is
handled by the Azure Functions backend (StageMedia, TranscribeHttp,
EmbedAndIndex) - this file only holds what the UI itself still needs
directly: looking up and displaying already-processed videos, and
tracking uploads that are still being processed.
"""

import os
import requests
import streamlit as st
import json
import re
import hashlib
import random
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional, Dict, Any, Tuple, List
from pathlib import Path
from dotenv import load_dotenv
from azure.storage.blob import BlobServiceClient
from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

load_dotenv()

__all__ = [
    "SEARCH_FN_URL",
    "SEARCH_ENDPOINT", "SEARCH_ADMIN_KEY", "SEARCH_INDEX_NAME",
    "AZURE_STORAGE_ACCOUNT", "AZURE_STORAGE_KEY", "PENDING_CONTAINER",
    "ms_to_ts", "ms_to_seconds", "detect_url_type", "format_timestamp", "elapsed_since",
    "get_stored_videos", "get_label_counts", "get_segments_with_label", "filter_videos", "delete_video_by_id",
    "generate_video_id", "get_box_audio_url", "fetch_box_audio_bytes",
    "build_video_link", "get_pending_uploads", "save_pending_uploads", "load_refinement_reviews", "save_refinement_reviews",
]

# =============================================================================
# CONFIGURATION
# =============================================================================
SEARCH_FN_URL = os.environ.get("SEARCH_FN_URL", "")

SEARCH_ENDPOINT = os.environ.get("SEARCH_ENDPOINT")
SEARCH_ADMIN_KEY = os.environ.get("SEARCH_ADMIN_KEY")
SEARCH_INDEX_NAME = os.environ.get("SEARCH_INDEX_NAME", "segments")

AZURE_STORAGE_ACCOUNT = os.environ.get("AZURE_STORAGE_ACCOUNT", "storagevideoannotator")
AZURE_STORAGE_KEY = os.environ.get("AZURE_STORAGE_KEY", "")
PENDING_CONTAINER = os.environ.get("PENDING_CONTAINER", "uploads")
LABELS_CONTAINER = os.environ.get("LABELS_CONTAINER", "labels")

# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================

def ms_to_ts(ms: int) -> str:
    s = max(0, int(ms // 1000))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def ms_to_seconds(ms: int) -> int:
    return max(0, int(ms // 1000))


def format_timestamp(value: str) -> str:
    """
    Turn a stored ISO timestamp (e.g. '2026-08-24T12:34:56.789Z') into
    something a person can actually read at a glance, e.g.
    'Aug 24, 2026, 12:34 PM UTC'. Returns the value unchanged if it isn't
    a parseable timestamp (covers 'unknown' and similar placeholders).
    """
    if not value or not isinstance(value, str):
        return value or "unknown"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.strftime("%b %d, %Y, %I:%M %p UTC")
    except ValueError:
        return value


def elapsed_since(value: str) -> str:
    """
    Turn a stored ISO timestamp into how long ago that was, e.g. '12 min ago'
    or '2 hr 5 min ago' - lets someone spot a pending upload that's been
    stuck for an unusually long time. Returns 'unknown' if it isn't a
    parseable timestamp.
    """
    if not value or not isinstance(value, str):
        return "unknown"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return "unknown"
    seconds = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} hr {minutes} min ago" if minutes else f"{hours} hr ago"
    days = hours // 24
    return f"{days} day{'s' if days != 1 else ''} ago"


def detect_url_type(url: str) -> str:
    """Classify a URL into: 'youtube', 'box', 'direct', or 'unknown'."""
    if not url:
        return "unknown"
    url_lower = str(url).lower().strip()

    youtube_patterns = [
        r'(?:https?:\/\/)?(?:www\.)?(?:youtube\.com|youtu\.be)',
        r'youtube\.com\/watch\?v=',
        r'youtu\.be\/',
        r'youtube\.com\/shorts\/'
    ]
    for pattern in youtube_patterns:
        if re.search(pattern, url_lower):
            return "youtube"

    if "box.com" in url_lower or "boxcloud.com" in url_lower:
        return "box"

    media_extensions = ['.mp4', '.m4a', '.mp3', '.wav', '.mov', '.avi', '.mkv', '.webm']
    if any(url_lower.endswith(ext) for ext in media_extensions):
        return "direct"
    cloud_patterns = ['drive.google.com', 'dropbox.com', 'onedrive']
    if any(pattern in url_lower for pattern in cloud_patterns):
        return "direct"

    return "unknown"


# =============================================================================
# VIDEO RETRIEVAL AND DELETION
# =============================================================================

def get_stored_videos(
    video_id: str = None, source_type: str = None, limit: int = 1000
) -> List[Dict]:
    if not SEARCH_ENDPOINT or not SEARCH_ADMIN_KEY:
        return []
    url = (
        f"{SEARCH_ENDPOINT}/indexes/{SEARCH_INDEX_NAME}"
        f"/docs/search?api-version=2024-07-01"
    )
    headers = {"api-key": SEARCH_ADMIN_KEY, "Content-Type": "application/json"}
    filters = []
    if video_id and isinstance(video_id, str) and video_id.strip():
        escaped_id = video_id.replace("'", "''")
        filters.append(f"video_id eq '{escaped_id}'")
    if source_type and isinstance(source_type, str) and source_type != "All":
        escaped_type = source_type.replace("'", "''")
        filters.append(f"source_type eq '{escaped_type}'")
    filter_query = " and ".join(filters) if filters else None
    all_videos = {}
    skip = 0
    batch_size = 1000
    try:
        while True:
            payload = {
                "search": "*",
                "select": "video_id,video_name,source_url,source_type,processed_at",
                "top": batch_size,
                "skip": skip,
                "count": True,
                "orderby": "processed_at desc",
            }
            if filter_query:
                payload["filter"] = filter_query
            r = requests.post(url, headers=headers, json=payload, timeout=30)
            r.raise_for_status()
            data = r.json()
            docs = data.get("value", [])
            if not docs:
                break
            for doc in docs:
                vid = doc.get('video_id')
                if vid and vid not in all_videos:
                    source_url = doc.get('source_url')
                    if source_url and isinstance(source_url, str):
                        source_url = source_url.strip()
                    else:
                        source_url = ''
                    all_videos[vid] = {
                        'video_id':     vid,
                        'video_name':   doc.get('video_name') or '',
                        'source_type':  doc.get('source_type') or 'unknown',
                        'source_url':   source_url,
                        'processed_at': doc.get('processed_at', 'unknown'),
                    }
            skip += len(docs)
            if len(docs) < batch_size:
                break
        return list(all_videos.values())[:limit]
    except Exception as e:
        print(f"get_stored_videos failed: {e}")
        st.error("Couldn't retrieve videos right now — the search service didn't respond. Please try again in a moment.")
        return []


def get_label_counts() -> Dict[str, int]:
    """Return {label name: number of segments with that label} from the index."""
    if not SEARCH_ENDPOINT or not SEARCH_ADMIN_KEY:
        return {}
    url = f"{SEARCH_ENDPOINT}/indexes/{SEARCH_INDEX_NAME}/docs/search?api-version=2024-07-01"
    headers = {"api-key": SEARCH_ADMIN_KEY, "Content-Type": "application/json"}
    payload = {"search": "*", "top": 0, "facets": ["pred_labels,count:1000"]}
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        r.raise_for_status()
        facets = r.json().get("@search.facets", {}).get("pred_labels", [])
        return {f["value"]: f["count"] for f in facets}
    except Exception as e:
        print(f"get_label_counts failed: {e}")
        return {}


def _ai_applied(doc: Dict, label: str) -> bool:
    try:
        details = json.loads(doc.get("pred_label_details") or "[]")
    except ValueError:
        return False
    return any(isinstance(d, dict) and d.get("name") == label and d.get("applied") for d in details)


def get_segments_with_label(label: str, limit: int = 2000, ai_only: bool = False) -> List[Dict]:
    """Draw candidates from random windows in up to 20 randomly selected videos."""
    if not SEARCH_ENDPOINT or not SEARCH_ADMIN_KEY or limit <= 0:
        return []
    url = f"{SEARCH_ENDPOINT}/indexes/{SEARCH_INDEX_NAME}/docs/search?api-version=2024-07-01"
    headers = {"api-key": SEARCH_ADMIN_KEY, "Content-Type": "application/json"}
    escaped = label.replace("'", "''")
    label_filter = f"pred_labels/any(l: l eq '{escaped}') and video_id ne null"
    r = requests.post(url, headers=headers, json={"search": "*", "filter": label_filter,
                      "top": 0, "facets": ["video_id,count:0"]}, timeout=30)
    r.raise_for_status()
    videos = r.json().get("@search.facets", {}).get("video_id", [])
    videos = random.sample(videos, min(20, len(videos), limit))
    if not videos:
        return []
    per_video = min(1000, limit // len(videos))

    def fetch(video):
        video_id = video["value"].replace("'", "''")
        top = min(per_video, video["count"])
        payload = {
            "search": "*",
            "filter": f"{label_filter} and video_id eq '{video_id}'",
            "select": "segment_key,text,video_id,pred_label_details",
            "orderby": "segment_id asc",
            "top": top,
            "skip": random.randint(0, min(100000, max(0, video["count"] - top))),
        }
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        r.raise_for_status()
        docs = r.json().get("value", [])
        if ai_only:
            # The visible label list also includes labels people added by hand
            docs = [d for d in docs if _ai_applied(d, label)]
        return [{"segment_key": d["segment_key"], "text": d.get("text") or "", "video_id": d["video_id"]}
                for d in docs]

    with ThreadPoolExecutor(max_workers=5) as pool:
        return [segment for batch in pool.map(fetch, videos) for segment in batch]


def filter_videos(videos: List[Dict], text: str) -> List[Dict]:
    """Keep videos whose ID or name contains text, ignoring case."""
    needle = (text or "").strip().casefold()
    if not needle:
        return videos
    return [
        v for v in videos
        if needle in (v.get("video_id") or "").casefold()
        or needle in (v.get("video_name") or "").casefold()
    ]


def delete_video_by_id(video_id: str) -> bool:
    if not SEARCH_ENDPOINT or not SEARCH_ADMIN_KEY:
        return False
    if not video_id or not isinstance(video_id, str):
        return False
    key_field = "segment_key"
    search_url = (
        f"{SEARCH_ENDPOINT}/indexes/{SEARCH_INDEX_NAME}"
        f"/docs/search?api-version=2024-07-01"
    )
    headers    = {"api-key": SEARCH_ADMIN_KEY, "Content-Type": "application/json"}
    escaped_id = video_id.replace("'", "''")
    payload = {
        "search": "*",
        "filter": f"video_id eq '{escaped_id}'",
        "select": f"{key_field},video_id",
        "top": 1000,
    }
    try:
        r = requests.post(search_url, headers=headers, json=payload, timeout=30)
        r.raise_for_status()
        docs = r.json().get("value", [])
        if not docs:
            return False
        delete_docs = []
        for doc in docs:
            doc_key = doc.get(key_field)
            if doc_key:
                delete_docs.append({"@search.action": "delete", key_field: doc_key})
        if not delete_docs:
            return False
        delete_url = (
            f"{SEARCH_ENDPOINT}/indexes/{SEARCH_INDEX_NAME}"
            f"/docs/index?api-version=2024-07-01"
        )
        r = requests.post(
            delete_url, headers=headers,
            json={"value": delete_docs}, timeout=60
        )
        r.raise_for_status()
        return True
    except Exception as e:
        print(f"delete_video_by_id failed for {video_id}: {e}")
        st.error("Delete failed — the search service didn't respond. Please try again in a moment.")
        return False


# =============================================================================
# PENDING UPLOAD TRACKING
#
# Written by the Upload page when a video is submitted, read (and cleared
# entry-by-entry) by the Manage Videos page when it checks on progress.
# This is what replaced the old "watch a progress bar" behavior.
# =============================================================================

def get_pending_uploads() -> Tuple[Dict[str, Any], Optional[str]]:
    """Read the jobs and the version of pending.json they came from."""
    if not AZURE_STORAGE_KEY:
        raise RuntimeError("Storage is not configured")
    service = BlobServiceClient(
        account_url=f"https://{AZURE_STORAGE_ACCOUNT}.blob.core.windows.net",
        credential=AZURE_STORAGE_KEY,
    )
    bc = service.get_blob_client(container=PENDING_CONTAINER, blob="pending.json")
    try:
        download = bc.download_blob()
    except ResourceNotFoundError:
        return {}, None
    jobs = json.loads(download.readall())
    if not isinstance(jobs, dict):
        raise ValueError("Invalid pending uploads file")
    return jobs, download.properties.etag


def save_pending_uploads(original: Dict, updated: Dict, etag: Optional[str]) -> None:
    """On conflict, apply only our changes to the latest pending jobs."""
    if updated == original:
        return
    service = BlobServiceClient(
        account_url=f"https://{AZURE_STORAGE_ACCOUNT}.blob.core.windows.net",
        credential=AZURE_STORAGE_KEY,
    )
    bc = service.get_blob_client(container=PENDING_CONTAINER, blob="pending.json")
    additions = {vid: job for vid, job in updated.items() if original.get(vid) != job}
    removals = original.keys() - updated.keys()
    current = original
    for attempt in range(5):
        merged = current.copy()
        for vid in removals:
            if current.get(vid) == original[vid]:
                del merged[vid]
        for vid, job in additions.items():
            if vid in current and current[vid] != original.get(vid) and current[vid] != job:
                raise ValueError("A newer job is already pending for this video")
            merged[vid] = job
        if merged == current:
            return
        if etag is None:
            try:
                service.get_container_client(PENDING_CONTAINER).create_container()
            except ResourceExistsError:
                pass
        condition = {"etag": etag, "match_condition": MatchConditions.IfNotModified} if etag else {}
        try:
            bc.upload_blob(json.dumps(merged, ensure_ascii=False), overwrite=bool(condition), **condition)
            return
        except (ResourceExistsError, ResourceModifiedError):
            if attempt == 4:
                raise
            current, etag = get_pending_uploads()


def save_refinement_reviews(records: List[Dict]) -> None:
    """Append blind-review answers to labels/refinement_reviews.json."""
    service = BlobServiceClient(
        account_url=f"https://{AZURE_STORAGE_ACCOUNT}.blob.core.windows.net",
        credential=AZURE_STORAGE_KEY,
    )
    bc = service.get_blob_client(container=LABELS_CONTAINER, blob="refinement_reviews.json")
    for attempt in range(5):
        try:
            download = bc.download_blob()
            existing = json.loads(download.readall())
            condition = {"etag": download.properties.etag, "match_condition": MatchConditions.IfNotModified}
        except ResourceNotFoundError:
            existing, condition = [], {}
        try:
            bc.upload_blob(json.dumps(existing + records, ensure_ascii=False), overwrite=bool(condition), **condition)
            return
        except (ResourceExistsError, ResourceModifiedError):
            if attempt == 4:
                raise


def load_refinement_reviews() -> List[Dict]:
    """Return every saved blind-review answer, or [] if none are saved yet."""
    service = BlobServiceClient(
        account_url=f"https://{AZURE_STORAGE_ACCOUNT}.blob.core.windows.net",
        credential=AZURE_STORAGE_KEY,
    )
    bc = service.get_blob_client(container=LABELS_CONTAINER, blob="refinement_reviews.json")
    try:
        return json.loads(bc.download_blob().readall())
    except ResourceNotFoundError:
        return []


# =============================================================================
# VIDEO ID GENERATION
# =============================================================================

def generate_video_id(filename: str, file_bytes: Optional[bytes] = None) -> str:
    clean_name = Path(filename).stem
    clean_name = re.sub(r'[^\w\s-]', '', clean_name)
    clean_name = re.sub(r'[-\s]+', '_', clean_name)
    # The stem alone cannot distinguish different URLs or same-named files.
    digest = hashlib.md5(filename.strip().encode())
    if file_bytes is not None:
        digest.update(b"\0")
        digest.update(file_bytes)
    hash_suffix = digest.hexdigest()[:8]
    return f"vid_{clean_name[:50]}_{hash_suffix}"


# =============================================================================
# VIDEO LINK GENERATION
# =============================================================================

def get_box_audio_url(box_url: str) -> Tuple[Optional[str], bool]:
    """
    Convert a Box viewer URL to a direct audio URL suitable for fetching bytes.
    Returns (audio_url, is_embeddable).
    """
    from urllib.parse import urlparse, parse_qs

    if not box_url or "box.com" not in box_url.lower():
        return None, False

    try:
        parsed = urlparse(box_url.strip())
        qs     = parse_qs(parsed.query)
        base   = f"{parsed.scheme}://{parsed.netloc}"

        file_id_match = re.search(r'/file/(\d+)', parsed.path)
        shared_token  = qs.get('s', [None])[0]
        s_path_match  = re.match(r'/s/([^/?#]+)', parsed.path)

        if s_path_match:
            s_token = s_path_match.group(1)
            return f"{base}/s/{s_token}?dl=1", True

        if file_id_match and shared_token:
            file_id = file_id_match.group(1)
            url = (
                f"{base}/index.php"
                f"?rm=box_download_shared_file"
                f"&file_id=f_{file_id}"
                f"&shared_name={shared_token}"
            )
            return url, True

        if '/shared/static/' in box_url.lower():
            return box_url.strip(), True

    except Exception:
        pass

    return None, False


def fetch_box_audio_bytes(box_url: str) -> Optional[bytes]:
    """
    Fetch audio bytes from any Box shared URL for use in st.audio().

    Handles three URL patterns:
      - /s/{token}              shared links  → append ?dl=1
      - /file/{id}?s={token}   viewer links  → index.php then /content
      - /shared/static/{hash}  direct links  → use as-is
    Returns None if all attempts fail or return HTML.
    """
    from urllib.parse import urlparse, parse_qs

    if not box_url:
        return None

    try:
        parsed = urlparse(box_url.strip())
        qs     = parse_qs(parsed.query)
        base   = f"{parsed.scheme}://{parsed.netloc}"

        file_id_match = re.search(r'/file/(\d+)', parsed.path)
        shared_token  = qs.get('s', [None])[0]
        s_path_match  = re.match(r'/s/([^/?#]+)', parsed.path)

        candidates = []

        if s_path_match:
            s_token = s_path_match.group(1)
            candidates.append(f"{base}/s/{s_token}?dl=1")
            candidates.append(f"{base}/shared/static/{s_token}")

        elif file_id_match and shared_token:
            file_id = file_id_match.group(1)
            candidates.append(
                f"{base}/index.php"
                f"?rm=box_download_shared_file"
                f"&file_id=f_{file_id}"
                f"&shared_name={shared_token}"
            )
            candidates.append(f"{base}/file/{file_id}/content?s={shared_token}")

        elif '/shared/static/' in box_url.lower():
            candidates.append(box_url.strip())

        else:
            candidates.append(box_url.strip())

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        }

        for url in candidates:
            try:
                resp = requests.get(
                    url, headers=headers,
                    timeout=60, allow_redirects=True
                )
                ct = resp.headers.get("Content-Type", "")
                if resp.status_code == 200 and "text/html" not in ct:
                    return resp.content
            except Exception:
                continue

    except Exception:
        pass

    return None


def build_video_link(
    video_id: str, start_ms: int,
    source_url: Optional[str] = None,
    source_type: Optional[str] = None
) -> Tuple[str, str, bool]:
    """
    Build a playable video link with time marker where supported.
    Returns (url, link_type_description, supports_time_marker).
    """
    start_sec = ms_to_seconds(start_ms)

    actual_source = None
    if source_url and isinstance(source_url, str):
        actual_source = source_url.strip() or None

    if not actual_source:
        return ("#", "No source URL stored", False)

    source_lower = actual_source.lower()

    # YouTube
    if "youtube.com" in source_lower or "youtu.be" in source_lower:
        base = re.sub(r'[?&](t|start)=\d+s?', '', actual_source)
        sep  = "&" if "?" in base else "?"
        return (f"{base}{sep}t={start_sec}s", "YouTube", True)

    # Box
    if "box.com" in source_lower or "boxcloud.com" in source_lower:
        if "/shared/static/" in source_lower:
            return (actual_source, "Box (download)", False)
        return (actual_source, "Box viewer", False)

    # Vimeo
    if "vimeo.com" in source_lower:
        base = actual_source.split("#")[0].split("?")[0]
        return (f"{base}#t={start_sec}s", "Vimeo", True)

    # Internal SAS / blob storage
    if (
        "blob.core.windows.net" in source_lower
        or "sig=" in actual_source
        or actual_source.startswith("uploaded_file://")
    ):
        return ("#", "Internal storage (no public link)", False)

    # Generic direct URL
    return (actual_source, "Direct", False)
