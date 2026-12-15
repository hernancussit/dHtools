import os
import sys
import time
import re
import shutil
import threading
import subprocess
import requests
import zipfile
import yt_dlp
from urllib.parse import urlparse, parse_qs, urlencode

from core.config import (
    COOKIES_FILE, DOWNLOAD_DIR, COBALT_URL,
    AUTO_UPDATE_INTERVAL_HOURS, CLEANUP_CHECK_INTERVAL_MINUTES,
    CLEANUP_AFTER_HOURS, PLAYER_CLIENTS_ENV
)
import core.state
from core.state import (
    JOBS, JOBS_LOCK, BATCH_JOBS, BATCH_LOCK,
    QUEUE_LIST, QUEUE_LOCK, ACTIVE_WORKER_JOB, ACTIVE_WORKER_JOBS
)
from core.utils import (
    cookies_opts, player_client_opts, format_speed,
    record_download_meta, save_queue_state,
    get_disk_status, format_bytes, safe_filename,
    is_audio_quality, normalize_audio_params, format_seconds,
    get_residential_proxy_config, get_download_proxy_config,
    has_cobalt_youtube_cookies, has_cobalt_instagram_cookies,
    get_batch_concurrent_limit
)
from core.plugin_manager import plugin_manager

QUALITY_FORMAT_MAP = {
    "best": "bestvideo+bestaudio/best",
    "2160p": "bestvideo[height<=2160]+bestaudio/best[height<=2160]/best",
    "1440p": "bestvideo[height<=1440]+bestaudio/best[height<=1440]/best",
    "1080p": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
    "720p": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
    "480p": "bestvideo[height<=480]+bestaudio/best[height<=480]/best",
    "360p": "bestvideo[height<=360]+bestaudio/best[height<=360]/best",
}

COBALT_QUALITY_MAP = {
    "best": "max",
    "2160p": "2160",
    "1440p": "1440",
    "1080p": "1080",
    "720p": "720",
    "480p": "480",
}

CONTENT_TYPE_EXT = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

COBALT_AUDIO_BITRATES = {
    "audio_128": "128",
    "audio_192": "256",
    "audio_256": "256",
    "audio_320": "320",
}

COBALT_NATIVE_PLATFORMS = {
    "TikTok", "Twitter / X", "Twitter", "Reddit", "Pinterest", "SoundCloud",
    "Vimeo", "Facebook", "Dailymotion", "Twitch", "Bilibili", "Snapchat", "Tumblr"
}

COBALT_ERROR_TRANSLATIONS = {
    "error.api.youtube.login": "Requiere inicio de sesión (YouTube exige cookies válidas para esta dirección IP).",
    "error.api.youtube.no_session_tokens": "No se pudieron obtener tokens de sesión de YouTube en Cobalt.",
    "error.api.youtube.age_restricted": "El video tiene restricción de edad (+18) y requiere cookies de usuario.",
    "error.api.content.private": "El contenido es privado o no está disponible públicamente.",
    "error.api.content.not_found": "El contenido no existe o la publicación fue eliminada de la plataforma.",
    "error.api.rate_limit": "Se alcanzó el límite de peticiones de la API de Cobalt. Reintentá en unos momentos.",
    "error.api.media.too_large": "El medio supera el tamaño máximo procesable por Cobalt.",
    "error.api.media.empty": "Cobalt no pudo extraer ningún flujo de audio o video válido.",
    "error.api.link.invalid": "El enlace no es soportado o tiene un formato no reconocido por Cobalt.",
    "error.api.link.unsupported": "La plataforma o tipo de enlace no está soportado por Cobalt.",
    "error.api.auth.required": "La instancia de Cobalt requiere clave API o autenticación.",
    "error.api.service.unavailable": "El servicio de procesamiento de Cobalt está temporalmente no disponible.",
    "error.api.youtube.playback_ratelimit": "Límite temporal de reproducción de YouTube alcanzado en Cobalt.",
}


def get_ytdlp_version():
    try:
        return yt_dlp.version.__version__
    except Exception:
        return "desconocida"


def run_pip_update():
    return subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", "--pre", "yt-dlp[default]"],
        capture_output=True, text=True, timeout=180,
    )


def restart_process_soon(delay=1.5):
    def _restart():
        time.sleep(delay)
        os._exit(0)
    threading.Thread(target=_restart, daemon=True).start()


def auto_update_loop():
    while True:
        time.sleep(max(AUTO_UPDATE_INTERVAL_HOURS, 1) * 3600)
        try:
            result = run_pip_update()
            if result.returncode == 0 and "Successfully installed" in (result.stdout or ""):
                restart_process_soon(delay=0)
        except Exception:
            pass


def sync_to_cloud(filepath: str, filename: str, job_info: dict = None, user_cloud_cfg: dict = None):
    try:
        from core.cloud_sync import execute_cloud_sync
        execute_cloud_sync(filepath, filename, job_info=job_info, user_cloud_cfg=user_cloud_cfg)
    except Exception as e:
        print(f"[CloudSync Execution Error] {e}")


def purge_downloads(force_all=False):
    cleaned_count = 0
    reclaimed_bytes = 0
    with JOBS_LOCK:
        active_ids = {
            jid for jid, j in JOBS.items()
            if j.get("status") in ("queued", "downloading", "processing")
        }
        stale_ids = [
            jid for jid, j in JOBS.items()
            if force_all or j.get("status") in ("finished", "error")
        ]

    for jid in stale_ids:
        with JOBS_LOCK:
            job = JOBS.pop(jid, None)
        if job and job.get("filepath") and os.path.exists(job["filepath"]):
            try:
                size = os.path.getsize(job["filepath"])
                os.remove(job["filepath"])
                reclaimed_bytes += size
                cleaned_count += 1
            except OSError:
                pass

    if os.path.exists(DOWNLOAD_DIR):
        for entry in os.listdir(DOWNLOAD_DIR):
            if entry == ".gitkeep":
                continue
            entry_path = os.path.join(DOWNLOAD_DIR, entry)
            job_id_guess = entry.split("_", 1)[0].replace(".zip", "")
            if job_id_guess in active_ids and not force_all:
                continue
            try:
                if os.path.isdir(entry_path):
                    for root, _, files in os.walk(entry_path):
                        for f in files:
                            reclaimed_bytes += os.path.getsize(os.path.join(root, f))
                    shutil.rmtree(entry_path, ignore_errors=True)
                    cleaned_count += 1
                else:
                    size = os.path.getsize(entry_path)
                    os.remove(entry_path)
                    reclaimed_bytes += size
                    cleaned_count += 1
            except OSError:
                pass

        try:
            from core.utils import load_downloads_meta, save_downloads_meta
            meta = load_downloads_meta()
            if meta:
                existing_entries = set(os.listdir(DOWNLOAD_DIR)) if os.path.exists(DOWNLOAD_DIR) else set()
                updated = False
                for jid in list(meta.keys()):
                    has_file = any(e.startswith(jid) for e in existing_entries)
                    if not has_file and not meta[jid].get("cloud_offloaded"):
                        meta.pop(jid, None)
                        updated = True
                if updated:
                    save_downloads_meta(meta)
        except Exception:
            pass

    return {
        "cleaned_count": cleaned_count,
        "reclaimed_bytes": reclaimed_bytes,
        "reclaimed_formatted": format_bytes(reclaimed_bytes),
    }


def cleanup_loop():
    while True:
        time.sleep(max(CLEANUP_CHECK_INTERVAL_MINUTES, 1) * 60)
        try:
            # 1. Emergency disk auto-purge
            disk_info = get_disk_status()
            if disk_info.get("is_emergency"):
                purge_downloads(force_all=False)

            # 2. Regular TTL cleanup
            if CLEANUP_AFTER_HOURS > 0:
                cutoff = time.time() - (CLEANUP_AFTER_HOURS * 3600)
                with JOBS_LOCK:
                    active_ids = {
                        jid for jid, j in JOBS.items()
                        if j.get("status") in ("queued", "downloading", "processing")
                    }
                    stale_ids = [
                        jid for jid, j in JOBS.items()
                        if j.get("status") in ("finished", "error")
                        and j.get("finished_at", 0) < cutoff
                    ]

                for jid in stale_ids:
                    with JOBS_LOCK:
                        job = JOBS.pop(jid, None)
                    if job and job.get("filepath") and os.path.exists(job["filepath"]):
                        try:
                            os.remove(job["filepath"])
                        except OSError:
                            pass

                for entry in os.listdir(DOWNLOAD_DIR):
                    if entry == ".gitkeep":
                        continue
                    entry_path = os.path.join(DOWNLOAD_DIR, entry)
                    job_id_guess = entry.split("_", 1)[0].replace(".zip", "")
                    if job_id_guess in active_ids:
                        continue
                    try:
                        mtime = os.path.getmtime(entry_path)
                    except OSError:
                        continue
                    # Purge corrupt 0-byte orphan files
                    if os.path.isfile(entry_path):
                        try:
                            if os.path.getsize(entry_path) == 0:
                                os.remove(entry_path)
                                continue
                        except OSError:
                            pass

                    if mtime < cutoff:
                        if os.path.isdir(entry_path):
                            shutil.rmtree(entry_path, ignore_errors=True)
                        else:
                            os.remove(entry_path)

                # Reconcile downloads_meta.json with physical disk files
                try:
                    from core.utils import load_downloads_meta, save_downloads_meta
                    meta = load_downloads_meta()
                    if meta and os.path.exists(DOWNLOAD_DIR):
                        existing_entries = set(os.listdir(DOWNLOAD_DIR))
                        updated = False
                        for jid in list(meta.keys()):
                            has_file = any(
                                e.startswith(jid) and os.path.isfile(os.path.join(DOWNLOAD_DIR, e)) and os.path.getsize(os.path.join(DOWNLOAD_DIR, e)) > 0
                                for e in existing_entries
                            )
                            is_cloud_offloaded = meta[jid].get("cloud_offloaded", False)
                            if not has_file and not is_cloud_offloaded:
                                meta.pop(jid, None)
                                updated = True
                        if updated:
                            save_downloads_meta(meta)
                except Exception:
                    pass

            # 3. In-memory RAM optimization and garbage collection
            try:
                from core.utils import optimize_memory
                optimize_memory()
            except Exception:
                pass
        except Exception:
            pass


def is_permanent_error(err_str: str) -> bool:
    err_lower = str(err_str).lower()
    return any(p in err_lower for p in [
        "playlist does not exist",
        "copyright",
        "account has been terminated",
        "drm protection",
    ])


def format_friendly_error(err_str: str) -> str:
    err = str(err_str)
    err_lower = err.lower()
    if "confirm you’re not a bot" in err_lower or "not a bot" in err_lower or "sign in to confirm" in err_lower:
        if "no longer valid" in err_lower or "rotated" in err_lower:
            return "YouTube requiere verificación de cuenta y las cookies guardadas en el servidor expiraron. Por favor actualizá cookies.txt en el panel de Admin."
        return "YouTube bloqueó la petición solicitando verificar que no eres un robot. Por favor subí o actualizá cookies.txt en el panel de Administración."
    if "no longer valid" in err_lower or "rotated" in err_lower:
        return "Las cookies de YouTube en el servidor expiraron o fueron rotadas por seguridad. Por favor actualizá cookies.txt en Administración."
    if "confirm your age" in err_lower or "age-restricted" in err_lower:
        return "Este video tiene restricción de edad de YouTube. Requiere una sesión activa con cookies válidas en Administración."
    if "this video is private" in err_lower or "private video" in err_lower:
        return "El video es privado o requiere permisos especiales de acceso en YouTube."
    if "there is no video in this post" in err_lower:
        return "La publicación de Instagram no contiene flujo de video (es una foto o galería de imágenes estáticas)."
    if "redirected to the login page" in err_lower or "rate-limit for accessing posts anonymously" in err_lower:
        return "Instagram bloqueó el acceso anónimo y requiere inicio de sesión. Podés configurar cookies de Instagram en el archivo cookies.txt desde Administración."
    if "instagram sent an empty media response" in err_lower or "this content is only available for registered users" in err_lower:
        return "Instagram requiere inicio de sesión para acceder a este contenido (post privado o restringido). Subí cookies de Instagram en Administración."
    if "no se generó ningún archivo" in err_lower:
        return "No se pudo generar el archivo. Los servidores de streaming denegaron o limitaron las fuentes de video."
    return err


class _PlaylistClientRetry(Exception):
    """Señala internamente que el cliente actual falló en serie al iniciar una playlist y debe rotarse."""


def extract_with_fallback(url, ydl_opts_base, download, job_id: str = None, proxy_url: str = None):
    """Prueba combinaciones de clientes y credenciales en orden optimizado:
    Para YouTube y playlists de YouTube / YouTube Music:
    1) default (PO Token + Deno + clientes adaptativos de yt-dlp) sin cookies, luego con cookies.
    2) Para pistas individuales de music.youtube.com, web_music + web + mweb como respaldo temprano.
    3) web, mweb, web_embedded.
    4) tv_downgraded, tv.
    Para otras plataformas:
    Usa cookies de inmediato si están configuradas.
    """
    is_yt = detect_platform(url) == "YouTube"
    has_cookies = bool(os.path.isfile(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0)

    def _add_pair(lst, clients):
        lst.append((clients, False))
        if has_cookies:
            lst.append((clients, True))

    candidates = []
    if is_yt:
        is_music_url = "music.youtube.com" in url.lower()
        is_playlist = (
            "playlist?list=" in url.lower()
            or "&list=" in url.lower()
            or "list=" in url.lower()
            or "/browse/vl" in url.lower()
            or (ydl_opts_base.get("noplaylist") is False)
        )

        if PLAYER_CLIENTS_ENV and PLAYER_CLIENTS_ENV != "default":
            env_clients = [c.strip() for c in PLAYER_CLIENTS_ENV.split(",") if c.strip()]
            _add_pair(candidates, env_clients)
            _add_pair(candidates, ["default"])
        else:
            # yt-dlp's adaptive default (android_vr/tv/web+POT) prevents SABR and web_music PO-Token stalls on playlists
            _add_pair(candidates, ["default"])
            if is_music_url and not is_playlist:
                _add_pair(candidates, ["web_music", "web", "mweb"])
            _add_pair(candidates, ["web", "mweb", "web_embedded"])

        _add_pair(candidates, ["tv_downgraded", "tv"])

        # Only consider web_music for non-playlist, non-music URLs as a late fallback
        if not is_playlist and not is_music_url:
            _add_pair(candidates, ["web_music", "web"])
    else:
        candidates.append((["default"], has_cookies))

    if not proxy_url:
        p_cfg = get_download_proxy_config()
        if p_cfg.get("mode") == "always" and p_cfg.get("url"):
            proxy_url = p_cfg["url"]

    last_exc = None
    attempt_num = 0
    total_candidates = len(candidates)
    for clients, use_ck in candidates:
        attempt_num += 1
        if job_id:
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return None
            client_name = clients[0] if clients else "default"
            auth_str = "con cookies" if (use_ck and has_cookies) else "sin cookies"
            if attempt_num == 1:
                append_job_log(job_id, f"[*] Negociando transmisión ({client_name}, {auth_str})...")
            else:
                append_job_log(job_id, f"[*] Probando cliente alternativo [{attempt_num}/{total_candidates}]: {client_name} ({auth_str})...")

        opts = dict(ydl_opts_base)
        if "socket_timeout" not in opts:
            opts["socket_timeout"] = 15
        if "retries" not in opts:
            opts["retries"] = 3
        if "fragment_retries" not in opts:
            opts["fragment_retries"] = 5
        if "extractor_retries" not in opts:
            opts["extractor_retries"] = 3

        logger_obj = opts.get("logger")
        if logger_obj and hasattr(logger_obj, "reset_for_next_candidate"):
            logger_obj.reset_for_next_candidate()

        if proxy_url:
            opts["proxy"] = proxy_url
        if use_ck and has_cookies:
            opts["cookiefile"] = COOKIES_FILE
        else:
            opts.pop("cookiefile", None)

        opts["extractor_args"] = player_client_opts(clients, for_download=download)["extractor_args"]
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                res = ydl.extract_info(url, download=download)
                if not res:
                    raise yt_dlp.utils.DownloadError("El cliente no pudo extraer el video o no devolvió datos.")

                # If this is a download execution, verify that at least one output file was actually generated!
                # When all items in a playlist are skipped (e.g. format unavailable / Video unavailable with ignoreerrors=True),
                # yt-dlp returns an info_dict but job_dir contains 0 files.
                if job_id and download:
                    job_dir = os.path.join(DOWNLOAD_DIR, job_id)
                    if os.path.isdir(job_dir):
                        produced = [
                            f for f in os.listdir(job_dir)
                            if not f.endswith(".part") and not f.endswith(".ytdl")
                        ]
                        if not produced:
                            raise yt_dlp.utils.DownloadError(
                                f"El cliente {client_name} no produjo ningún archivo descargable en el directorio de trabajo."
                            )

                if job_id and not download:
                    append_job_log(job_id, f"[+] Metadatos obtenidos exitosamente vía {client_name}.")
                return res
        except (yt_dlp.utils.DownloadCancelled, yt_dlp.utils.MaxDownloadsReached):
            return None
        except _PlaylistClientRetry as re_err:
            last_exc = yt_dlp.utils.DownloadError(str(re_err))
            if job_id:
                with JOBS_LOCK:
                    if JOBS.get(job_id, {}).get("status") == "cancelled":
                        return None
            continue
        except yt_dlp.utils.DownloadError as e:
            last_exc = e
            if job_id:
                with JOBS_LOCK:
                    if JOBS.get(job_id, {}).get("status") == "cancelled":
                        return None
            if is_permanent_error(str(e)):
                break
            continue
        except Exception as e:
            last_exc = e
            if job_id:
                with JOBS_LOCK:
                    if JOBS.get(job_id, {}).get("status") == "cancelled":
                        return None
            break

    if job_id:
        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return None

    # Automatic fallback to Proxy Failsafe if not already using a proxy
    if not proxy_url:
        try:
            res_cfg = get_download_proxy_config()
            if res_cfg.get("mode") == "failsafe" and res_cfg.get("url"):
                if job_id:
                    append_job_log(job_id, "[*] Reintentando inspección mediante Proxy de Respaldo...")
                p_opts = dict(ydl_opts_base)
                if "socket_timeout" not in p_opts:
                    p_opts["socket_timeout"] = 15
                if "retries" not in p_opts:
                    p_opts["retries"] = 3
                p_opts["proxy"] = res_cfg["url"]
                if has_cookies:
                    p_opts["cookiefile"] = COOKIES_FILE
                p_opts["extractor_args"] = player_client_opts(["web", "mweb"], for_download=download)["extractor_args"]
                with yt_dlp.YoutubeDL(p_opts) as ydl:
                    res = ydl.extract_info(url, download=download)
                    if res:
                        if job_id and download:
                            job_dir = os.path.join(DOWNLOAD_DIR, job_id)
                            if os.path.isdir(job_dir):
                                produced = [
                                    f for f in os.listdir(job_dir)
                                    if not f.endswith(".part") and not f.endswith(".ytdl")
                                ]
                                if not produced:
                                    raise yt_dlp.utils.DownloadError(
                                        "Proxy de Respaldo no produjo ningún archivo descargable."
                                    )
                        return res
        except Exception as pe:
            last_exc = pe

    if last_exc:
        raise last_exc
    return None



def normalize_url(url: str) -> str:
    url = url.strip()
    # Normalize YouTube Music browse playlist URLs (browse/VL...) to standard playlist URL
    ytm_browse_vl = re.match(r"^https?://music\.youtube\.com/browse/VL([a-zA-Z0-9_-]+)", url)
    if ytm_browse_vl:
        list_id = ytm_browse_vl.group(1)
        return f"https://www.youtube.com/playlist?list={list_id}"
    # Normalize YouTube Shorts to standard watch URL for maximum compatibility
    shorts_match = re.match(r"^https?://(?:www\.)?youtube\.com/shorts/([a-zA-Z0-9_-]+)", url)
    if shorts_match:
        video_id = shorts_match.group(1)
        return f"https://www.youtube.com/watch?v={video_id}"
    # Normalize Instagram URLs by stripping tracking parameters (mdxt, igsh, utm, etc.)
    ig_match = re.match(r"^https?://(?:www\.)?instagram\.com/((?:reel|reels|p|tv)/[a-zA-Z0-9_-]+)", url)
    if ig_match:
        return f"https://www.instagram.com/{ig_match.group(1)}/"
    return url


def detect_platform(url: str) -> str:
    url_lower = (url or "").lower()
    if "deezer.com" in url_lower or "deezer.page.link" in url_lower:
        return "Deezer"
    if "spotify.com" in url_lower:
        return "Spotify"
    if "youtube.com/shorts" in url_lower:
        return "YouTube Shorts"
    if "youtube.com" in url_lower or "youtu.be" in url_lower:
        return "YouTube"
    if "instagram.com" in url_lower:
        return "Instagram"
    if "facebook.com" in url_lower or "fb.watch" in url_lower:
        return "Facebook"
    if "twitch.tv" in url_lower:
        return "Twitch"
    if "kick.com" in url_lower:
        return "Kick"
    if "tiktok.com" in url_lower:
        return "TikTok"
    if "twitter.com" in url_lower or "x.com" in url_lower:
        return "Twitter / X"
    if "reddit.com" in url_lower or "redd.it" in url_lower:
        return "Reddit"
    if "soundcloud.com" in url_lower:
        return "SoundCloud"
    if "vimeo.com" in url_lower:
        return "Vimeo"
    if "pinterest.com" in url_lower or "pin.it" in url_lower:
        return "Pinterest"
    if "bilibili.com" in url_lower:
        return "Bilibili"
    if "dailymotion.com" in url_lower:
        return "Dailymotion"
    return "Web"


def strip_playlist_from_url(url: str) -> str:
    """If the URL contains both an individual video and playlist/mix parameters
    (e.g., YouTube watch?v=...&list=RD... or youtu.be/...&list=...),
    strips the playlist, radio, mix and index parameters so that only the single video is targeted.
    """
    if not url:
        return url
    try:
        parsed = urlparse(url.strip())
        netloc = (parsed.netloc or "").lower()
        if "youtube.com" in netloc or "youtu.be" in netloc:
            # Check youtu.be/<video_id>?list=...
            if "youtu.be" in netloc:
                video_id = parsed.path.lstrip("/").split("/")[0]
                if video_id:
                    qs = parse_qs(parsed.query)
                    clean_query = {"v": video_id}
                    if "t" in qs:
                        clean_query["t"] = qs["t"][0]
                    return f"https://www.youtube.com/watch?{urlencode(clean_query)}"

            # Check youtube.com/watch?v=<video_id>&list=...
            if "/watch" in parsed.path:
                qs = parse_qs(parsed.query)
                video_id = qs.get("v", [None])[0]
                if video_id:
                    clean_query = {"v": video_id}
                    if "t" in qs:
                        clean_query["t"] = qs["t"][0]
                    scheme = parsed.scheme or "https"
                    return f"{scheme}://{parsed.netloc}/watch?{urlencode(clean_query)}"
    except Exception:
        pass
    return url


def is_pure_playlist_url(url: str) -> bool:
    """Returns True ONLY if the URL represents a playlist/album without an individual track/video id."""
    url_l = (url or "").lower()
    if ("youtube.com/playlist" in url_l or "youtube.com/browse/vl" in url_l) and "watch?v=" not in url_l:
        return True
    if ("spotify.com/playlist" in url_l or "spotify.com/album" in url_l) and "/track/" not in url_l:
        return True
    if ("deezer.com/playlist" in url_l or "deezer.com/album" in url_l) and "/track/" not in url_l:
        return True
    if "soundcloud.com" in url_l and "/sets/" in url_l:
        return True
    return False


def is_playlist_url(url: str) -> bool:
    url_l = (url or "").lower()
    if "youtube.com/playlist" in url_l or "list=" in url_l:
        return True
    if "spotify.com/playlist" in url_l or "spotify.com/album" in url_l:
        return True
    if "deezer.com/playlist" in url_l or "deezer.com/album" in url_l:
        return True
    return False


def get_deezer_info(url: str):

    try:
        track_m = re.search(r"deezer\.com/(?:[a-zA-Z-]+/)?track/(\d+)", url)
        if track_m:
            track_id = track_m.group(1)
            r = requests.get(f"https://api.deezer.com/track/{track_id}", timeout=10)
            data = r.json()
            if "error" not in data:
                artist = data.get("artist", {}).get("name", "Artista")
                title = data.get("title", "Canción")
                album = data.get("album", {}).get("title", "")
                cover = data.get("album", {}).get("cover_xl") or data.get("album", {}).get("cover_big")
                return {
                    "type": "video",
                    "platform": "Deezer",
                    "title": f"{artist} - {title}",
                    "artist": artist,
                    "track_title": title,
                    "album": album,
                    "duration": data.get("duration"),
                    "thumbnail": cover,
                    "url": url,
                }

        album_m = re.search(r"deezer\.com/(?:[a-zA-Z-]+/)?album/(\d+)", url)
        if album_m:
            album_id = album_m.group(1)
            r = requests.get(f"https://api.deezer.com/album/{album_id}", timeout=10)
            data = r.json()
            if "error" not in data:
                tracks = data.get("tracks", {}).get("data", [])
                artist = data.get("artist", {}).get("name", "Artista")
                title = data.get("title", "Álbum")
                cover = data.get("cover_xl") or data.get("cover_big")
                items = [
                    {
                        "index": i + 1,
                        "id": str(t.get("id")),
                        "title": f"{t.get('artist', {}).get('name', artist)} - {t.get('title', '')}",
                        "url": t.get("link") or f"https://www.deezer.com/track/{t.get('id')}",
                        "duration": t.get("duration"),
                        "duration_formatted": f"{int(t.get('duration', 0))//60}:{int(t.get('duration', 0))%60:02d}" if t.get("duration") else None,
                        "thumbnail": cover,
                    }
                    for i, t in enumerate(tracks[:300])
                ]
                return {
                    "type": "playlist",
                    "platform": "Deezer",
                    "title": f"{artist} - {title}",
                    "count": len(tracks),
                    "thumbnail": cover,
                    "entries": tracks,
                    "items": items,
                    "url": url,
                }

        playlist_m = re.search(r"deezer\.com/(?:[a-zA-Z-]+/)?playlist/(\d+)", url)
        if playlist_m:
            pl_id = playlist_m.group(1)
            r = requests.get(f"https://api.deezer.com/playlist/{pl_id}", timeout=10)
            data = r.json()
            if "error" not in data:
                tracks = data.get("tracks", {}).get("data", [])
                cover = data.get("picture_xl") or data.get("picture_big")
                items = [
                    {
                        "index": i + 1,
                        "id": str(t.get("id")),
                        "title": f"{t.get('artist', {}).get('name', 'Artista')} - {t.get('title', '')}",
                        "url": t.get("link") or f"https://www.deezer.com/track/{t.get('id')}",
                        "duration": t.get("duration"),
                        "duration_formatted": f"{int(t.get('duration', 0))//60}:{int(t.get('duration', 0))%60:02d}" if t.get("duration") else None,
                        "thumbnail": (t.get("album", {}).get("cover_medium") or cover),
                    }
                    for i, t in enumerate(tracks[:300])
                ]
                return {
                    "type": "playlist",
                    "platform": "Deezer",
                    "title": f"Playlist: {data.get('title', 'Deezer')}",
                    "count": len(tracks),
                    "thumbnail": cover,
                    "entries": tracks,
                    "items": items,
                    "url": url,
                }
    except Exception:
        pass
    return None


def get_spotify_info(url: str):
    try:
        track_m = re.search(r"open\.spotify\.com/(?:[a-zA-Z-]+/)?track/([a-zA-Z0-9]+)", url)
        if track_m:
            r = requests.get(f"https://open.spotify.com/oembed?url={url}", timeout=10)
            if r.status_code == 200:
                data = r.json()
                raw_title = data.get("title", "Spotify Track")
                parts = raw_title.split(" by ", 1)
                if len(parts) == 2:
                    track_title, artist = parts[0], parts[1]
                else:
                    track_title, artist = raw_title, "Artista"
                return {
                    "type": "video",
                    "platform": "Spotify",
                    "title": f"{artist} - {track_title}",
                    "artist": artist,
                    "track_title": track_title,
                    "album": "Spotify",
                    "thumbnail": data.get("thumbnail_url"),
                    "url": url,
                }
    except Exception:
        pass
    return None


# ==================== BUSCADOR MULTIMEDIA INTEGRADO (v2.0.0) ====================

def format_views(views) -> str | None:
    if not views:
        return None
    try:
        v = int(views)
        if v >= 1_000_000_000:
            return f"{v / 1_000_000_000:.1f}B vistas"
        if v >= 1_000_000:
            return f"{v / 1_000_000:.1f}M vistas"
        if v >= 1_000:
            return f"{v / 1_000:.1f}K vistas"
        return f"{v} vistas"
    except Exception:
        return None


def search_youtube(query: str, limit: int = 10) -> list[dict]:
    """Busca videos en YouTube utilizando yt-dlp con extracción plana rápida de metadatos."""
    query = (query or "").strip()
    if not query:
        return []
    limit = max(1, min(int(limit), 25))
    ydl_opts = {
        "quiet": True,
        "skip_download": True,
        "extract_flat": True,
        "socket_timeout": 10,
        "ignoreerrors": True,
        **cookies_opts(for_url="https://www.youtube.com"),
    }
    results = []
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            res = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            entries = res.get("entries", []) if res else []
            for e in entries:
                if not e:
                    continue
                vid_id = e.get("id") or ""
                vid_url = e.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else "")
                if not vid_url:
                    continue
                thumbs = e.get("thumbnails") or []
                thumb = thumbs[-1]["url"] if thumbs else (f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg" if vid_id else None)
                dur = e.get("duration")
                views = e.get("view_count")
                results.append({
                    "id": vid_id,
                    "title": e.get("title") or "Sin título",
                    "url": vid_url,
                    "uploader": e.get("uploader") or e.get("channel") or "YouTube",
                    "duration_seconds": dur,
                    "duration_formatted": format_seconds(dur) if dur else None,
                    "thumbnail": thumb,
                    "views": views,
                    "views_formatted": format_views(views),
                    "platform": "youtube",
                })
    except Exception as err:
        print(f"[Search] Error buscando en YouTube: {err}")
    return results


def search_deezer(query: str, limit: int = 10) -> list[dict]:
    """Busca canciones oficiales de estudio en la API pública de Deezer con carátula y preview de 30s."""
    query = (query or "").strip()
    if not query:
        return []
    limit = max(1, min(int(limit), 25))
    results = []
    try:
        import urllib.parse
        encoded = urllib.parse.quote(query)
        url = f"https://api.deezer.com/search?q={encoded}&limit={limit}"
        r = requests.get(url, timeout=10)
        data = r.json()
        tracks = data.get("data", [])
        for t in tracks:
            if not t:
                continue
            track_id = str(t.get("id", ""))
            artist = t.get("artist", {}).get("name", "Artista")
            title = t.get("title", "Canción")
            album_title = t.get("album", {}).get("title", "")
            cover = t.get("album", {}).get("cover_medium") or t.get("album", {}).get("cover_big")
            dur = t.get("duration")
            results.append({
                "id": track_id,
                "title": f"{artist} - {title}",
                "track_title": title,
                "artist": artist,
                "album": album_title,
                "url": t.get("link") or f"https://www.deezer.com/track/{track_id}",
                "uploader": artist,
                "duration_seconds": dur,
                "duration_formatted": format_seconds(dur) if dur else None,
                "thumbnail": cover,
                "preview_url": t.get("preview"),
                "platform": "deezer",
            })
    except Exception as err:
        print(f"[Search] Error buscando en Deezer: {err}")
    return results


def search_soundcloud(query: str, limit: int = 10) -> list[dict]:
    """Busca canciones y mezclas en SoundCloud mediante yt-dlp."""
    query = (query or "").strip()
    if not query:
        return []
    limit = max(1, min(int(limit), 25))
    ydl_opts = {
        "quiet": True,
        "skip_download": True,
        "extract_flat": True,
        "socket_timeout": 10,
        "ignoreerrors": True,
    }
    results = []
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            res = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
            entries = res.get("entries", []) if res else []
            for e in entries:
                if not e:
                    continue
                sc_url = e.get("url") or ""
                if not sc_url:
                    continue
                thumbs = e.get("thumbnails") or []
                thumb = thumbs[-1]["url"] if thumbs else None
                dur = e.get("duration")
                results.append({
                    "id": str(e.get("id") or ""),
                    "title": e.get("title") or "Pista de SoundCloud",
                    "url": sc_url,
                    "uploader": e.get("uploader") or "SoundCloud",
                    "duration_seconds": dur,
                    "duration_formatted": format_seconds(dur) if dur else None,
                    "thumbnail": thumb,
                    "platform": "soundcloud",
                })
    except Exception as err:
        print(f"[Search] Error buscando en SoundCloud: {err}")
    return results


def search_media(query: str, platform: str = "all", limit: int = 10) -> list[dict]:
    """Enrutador de búsqueda multicanal para YouTube, Deezer y SoundCloud."""
    platform = (platform or "all").lower().strip()
    limit = max(1, min(int(limit), 25))

    if platform == "youtube":
        return search_youtube(query, limit)
    elif platform == "deezer":
        return search_deezer(query, limit)
    elif platform == "soundcloud":
        return search_soundcloud(query, limit)
    elif platform in ("all", "todo"):
        half = max(2, limit // 2)
        yt_results = search_youtube(query, half)
        dz_results = search_deezer(query, half)
        combined = []
        max_len = max(len(yt_results), len(dz_results))
        for i in range(max_len):
            if i < len(yt_results):
                combined.append(yt_results[i])
            if i < len(dz_results):
                combined.append(dz_results[i])
        return combined[:limit]
    else:
        return search_youtube(query, limit)


def run_download_music(job_id: str, url: str, quality: str, deezer_arl: str = "", music_meta: dict = None, owner: str = "admin", user_cloud_sync: dict = None, folder_name: str = None, group_id: str = None):
    job_dir = os.path.join(DOWNLOAD_DIR, job_id)

    os.makedirs(job_dir, exist_ok=True)

    try:
        platform = detect_platform(url)
        meta = music_meta or {}
        if not meta:
            if platform == "Deezer":
                meta = get_deezer_info(url) or {}
            elif platform == "Spotify":
                meta = get_spotify_info(url) or {}

        title = meta.get("track_title") or meta.get("title") or "Canción"
        artist = meta.get("artist") or "Artista"
        album = meta.get("album") or "Música"
        cover_url = meta.get("thumbnail")
        display_name = f"{artist} - {title}"

        raw_audio_tmpl = os.path.join(job_dir, "raw_audio.%(ext)s")
        cover_file = os.path.join(job_dir, "cover.jpg")
        final_filename = safe_filename(display_name) + ".mp3"
        final_path = os.path.join(DOWNLOAD_DIR, f"{job_id}_{final_filename}")

        downloaded_direct = False

        # Attempt direct Deezer download if ARL is provided
        if platform == "Deezer" and deezer_arl:
            with JOBS_LOCK:
                JOBS[job_id].update({
                    "status": "downloading",
                    "current_title": f"Descargando de Deezer Hi-Fi ({display_name})...",
                    "file_percent": 10,
                })
            try:
                ydl_opts = {
                    "format": "best",
                    "outtmpl": raw_audio_tmpl,
                    "quiet": True,
                    "http_headers": {"Cookie": f"arl={deezer_arl}"},
                }
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.extract_info(url, download=True)
                downloaded_direct = True
            except Exception as e:
                with JOBS_LOCK:
                    JOBS[job_id].update({
                        "current_title": f"ARL inválido o expirado. Descargando sin ARL ({display_name})...",
                    })

        if not downloaded_direct:
            search_query = f"ytsearch1:{artist} - {title} audio"
            with JOBS_LOCK:
                JOBS[job_id].update({
                    "status": "downloading",
                    "current_title": f"Buscando audio de alta calidad para '{display_name}'...",
                    "file_percent": 20,
                })
            ydl_opts = {
                "format": "bestaudio/best",
                "outtmpl": raw_audio_tmpl,
                "quiet": True,
                **cookies_opts(for_url="youtube"),
            }
            extract_with_fallback(search_query, ydl_opts, download=True, job_id=job_id)


        found_files = [f for f in os.listdir(job_dir) if f.startswith("raw_audio.")]
        if not found_files:
            raise RuntimeError("No se pudo descargar el stream de audio")
        actual_audio = os.path.join(job_dir, found_files[0])

        with JOBS_LOCK:
            JOBS[job_id].update({
                "status": "processing",
                "current_title": "Incrustando carátula y metadatos ID3...",
            })

        # Download Cover
        has_cover = False
        if cover_url:
            try:
                cr = requests.get(cover_url, timeout=10)
                if cr.status_code == 200:
                    with open(cover_file, "wb") as cf:
                        cf.write(cr.content)
                    has_cover = True
            except Exception:
                pass

        # Target bitrate
        bitrate_map = {"audio_128": "128k", "audio_192": "192k", "audio_256": "256k", "audio_320": "320k"}
        br = bitrate_map.get(quality, "320k")

        ffmpeg_cmd = ["ffmpeg", "-y", "-i", actual_audio]
        if has_cover:
            ffmpeg_cmd.extend([
                "-i", cover_file,
                "-map", "0:a", "-map", "1:v",
                "-c:v", "mjpeg",
                "-metadata:s:v", 'title="Album cover"',
                "-metadata:s:v", 'comment="Cover (front)"'
            ])
        else:
            ffmpeg_cmd.extend(["-map", "0:a"])

        ffmpeg_cmd.extend([
            "-c:a", "libmp3lame", "-b:a", br, "-id3v2_version", "3",
            "-metadata", f"title={title}",
            "-metadata", f"artist={artist}",
            "-metadata", f"album={album}",
            final_path,
        ])

        proc = subprocess.run(ffmpeg_cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {proc.stderr[:200]}")

        if not os.path.exists(final_path) or os.path.getsize(final_path) == 0:
            raise RuntimeError("El archivo de audio descargado está vacío (0 bytes).")

        with JOBS_LOCK:
            JOBS[job_id].update({
                "status": "finished",
                "percent": 100,
                "file_percent": 100,
                "filepath": final_path,
                "filename": final_filename,
                "finished_at": time.time(),
                "speed": None,
                "owner": owner,
            })
            job_snap = dict(JOBS[job_id])
            job_snap["job_id"] = job_id
            job_snap["id"] = job_id

        if os.path.exists(final_path):
            record_download_meta(job_id, final_filename, owner, os.path.getsize(final_path), folder_name=folder_name, group_id=group_id)
        plugin_manager.trigger_hook("on_download_complete", job_snap)
        threading.Thread(target=sync_to_cloud, args=(final_path, final_filename, job_snap, user_cloud_sync), daemon=True).start()
    except Exception as e:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            is_cancelled = (job and job.get("status") == "cancelled") or "cancelled" in str(e).lower()
            if is_cancelled:
                if job:
                    job["status"] = "cancelled"
                    job["finished_at"] = time.time()
                append_job_log(job_id, "[!] Descarga de música cancelada por el usuario.")
            else:
                if job:
                    job.update({
                        "status": "error",
                        "error": str(e),
                        "finished_at": time.time(),
                    })
                append_job_log(job_id, f"[!] Error en motor musical: {e}")
        if is_cancelled:
            return
        raise
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


def append_job_log(job_id: str, message: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job:
            job["last_progress_at"] = time.time()
            if "logs" not in job:
                job["logs"] = []
            job["logs"].append({"time": time.strftime("%H:%M:%S"), "text": message})
            if len(job["logs"]) > 150:
                job["logs"] = job["logs"][-150:]


def run_download_cobalt(job_id: str, url: str, quality: str, video_title: str = "", owner: str = "admin",
                        user_cloud_sync: dict = None, folder_name: str = None, group_id: str = None,
                        video_format: str = "mp4"):
    job_dir = os.path.join(DOWNLOAD_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)
    platform = detect_platform(url)
    append_job_log(job_id, f"[*] [Cobalt v11] Solicitando stream optimizado para {platform}: {url}")

    try:
        payload = {
            "url": url,
            "downloadMode": "auto",
            "filenameStyle": "pretty",
            "convertGif": True,
            "alwaysProxy": True,
        }
        is_audio = is_audio_quality(quality)
        target_audio_ext = "mp3"
        target_audio_bitrate = COBALT_AUDIO_BITRATES.get(quality, "320")
        if is_audio:
            payload["downloadMode"] = "audio"
            target_audio_ext = video_format.lower() if video_format and video_format.lower() in ("mp3", "ogg", "wav", "opus") else "mp3"
            payload["audioFormat"] = target_audio_ext
            if target_audio_bitrate:
                payload["audioBitrate"] = target_audio_bitrate
            if platform == "TikTok":
                payload["tiktokFullAudio"] = True
        else:
            payload["videoQuality"] = COBALT_QUALITY_MAP.get(quality, "max")
            vf = video_format.lower() if video_format and video_format.lower() in ("mp4", "webm", "mkv") else "mp4"
            payload["youtubeVideoContainer"] = vf

        resp = requests.post(
            COBALT_URL, json=payload,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=60,
        )
        data = resp.json()
        status = data.get("status")

        if status == "error":
            raw_code = (data.get("error") or {}).get("code", "error.unknown")
            msg = COBALT_ERROR_TRANSLATIONS.get(raw_code, f"Error de Cobalt: {raw_code}")
            raise RuntimeError(msg)

        audio_stream_url = data.get("audio")
        out_path = None
        base_name = safe_filename(video_title) or "descarga"
        default_ext = f".{target_audio_ext}" if is_audio else f".{video_format.lower() if video_format else 'mp4'}"
        ext = default_ext

        if status == "picker":
            items = data.get("picker") or []
            if not items:
                raise RuntimeError("Cobalt devolvió varias opciones pero ninguna usable")

            video_items = [it for it in items if it.get("type") == "video"]
            photo_items = [it for it in items if it.get("type") == "photo"]

            if not is_audio_quality(quality):
                if video_items:
                    chosen = video_items[0]
                    stream_url = chosen.get("url")
                    if len(video_items) > 1 or photo_items:
                        append_job_log(job_id, f"[*] [Cobalt v11] Carrusel detectado ({len(video_items)} video(s), {len(photo_items)} foto(s)). Extrayendo video prioritario...")
                elif audio_stream_url and photo_items:
                    # Publicación con foto fija y música de fondo (sticker de audio de Instagram)
                    append_job_log(job_id, "[*] [Cobalt v11] Publicación con foto y música detectada. Generando video MP4 con audio sincronizado...")
                    with JOBS_LOCK:
                        JOBS[job_id]["status"] = "downloading"
                    temp_photo = os.path.join(job_dir, "temp_ig_photo.jpg")
                    temp_audio = os.path.join(job_dir, "temp_ig_audio.mp3")
                    with requests.get(photo_items[0].get("url"), stream=True, timeout=60) as r_p:
                        r_p.raise_for_status()
                        with open(temp_photo, "wb") as f_p:
                            for chunk in r_p.iter_content(chunk_size=1024 * 128):
                                f_p.write(chunk)
                    with requests.get(audio_stream_url, stream=True, timeout=60) as r_a:
                        r_a.raise_for_status()
                        with open(temp_audio, "wb") as f_a:
                            for chunk in r_a.iter_content(chunk_size=1024 * 128):
                                f_a.write(chunk)
                    ext = ".mp4"
                    out_path = os.path.join(job_dir, base_name + ext)
                    with JOBS_LOCK:
                        JOBS[job_id]["status"] = "processing"
                    append_job_log(job_id, "[*] Procesando con FFmpeg: fusionando imagen y música en video MP4...")
                    merge_cmd = [
                        "ffmpeg", "-y", "-loop", "1", "-i", temp_photo, "-i", temp_audio,
                        "-c:v", "libx264", "-tune", "stillimage", "-c:a", "aac", "-b:a", "192k",
                        "-pix_fmt", "yuv420p", "-shortest", out_path
                    ]
                    subprocess.run(merge_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
                    stream_url = None
                else:
                    # No video and no audio; user asked for a video. Let yt-dlp try!
                    raise RuntimeError("Cobalt solo encontró fotos fijas en esta publicación. Derivando a yt-dlp para verificar...")
            else:
                if audio_stream_url:
                    stream_url = audio_stream_url
                    append_job_log(job_id, "[*] [Cobalt v11] Extrayendo pista de audio oficial del post...")
                elif video_items:
                    chosen = video_items[0]
                    stream_url = chosen.get("url")
                else:
                    raise RuntimeError("Cobalt no encontró flujos de audio ni video en esta publicación.")
        elif status in ("tunnel", "redirect"):
            stream_url = data.get("url")
        else:
            raise RuntimeError(f"Respuesta inesperada de Cobalt: {status}")

        if not stream_url and not out_path:
            raise RuntimeError("Cobalt no devolvió un link de descarga")

        if stream_url and not out_path:
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "downloading"

            append_job_log(job_id, f"[*] [Cobalt v11] Descargando stream directo desde CDN ({platform})...")
            with requests.get(stream_url, stream=True, timeout=300) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or 0)

                cd = r.headers.get("Content-Disposition", "")
                base_name = safe_filename(video_title) or "descarga"
                ext = CONTENT_TYPE_EXT.get((r.headers.get("Content-Type") or "").split(";")[0].strip().lower(), default_ext)
                if 'filename="' in cd:
                    orig_fn = cd.split('filename="')[1].split('"')[0]
                    if orig_fn:
                        fname, fext = os.path.splitext(orig_fn)
                        if fname:
                            base_name = safe_filename(fname)
                        if fext:
                            ext = fext.lower()

                if ext.lower() in ('.jpg', '.jpeg', '.png', '.webp') and not is_audio_quality(quality):
                    raise RuntimeError(f"Cobalt devolvió una imagen estática ({ext}) en lugar del video solicitado.")

                out_path = os.path.join(job_dir, base_name + ext)

                downloaded = 0
                last_update = time.time()
                last_downloaded = 0
                with open(out_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 256):
                        with JOBS_LOCK:
                            if JOBS.get(job_id, {}).get("status") == "cancelled":
                                return
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        now = time.time()
                        if now - last_update >= 0.5:
                            speed = (downloaded - last_downloaded) / (now - last_update)
                            tg_chat = None
                            with JOBS_LOCK:
                                job = JOBS.get(job_id)
                                if job:
                                    job["file_percent"] = int(downloaded * 100 / total) if total else 0
                                    job["percent"] = job["file_percent"]
                                    job["speed"] = format_speed(speed)
                                    job["completed_count"] = 0
                                    tg_chat = job.get("telegram_chat_id")
                            if tg_chat:
                                try:
                                    from core.telegram_bot import telegram_bot
                                    telegram_bot.notify_progress(job_id, job["percent"], job.get("speed"), None)
                                except Exception:
                                    pass
                            last_update = now
                            last_downloaded = downloaded

        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return

        if not out_path or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            raise RuntimeError("El archivo descargado por Cobalt está vacío (0 bytes).")

        if is_audio and target_audio_ext == "mp3" and ext.lower() != ".mp3":
            converted_path = os.path.join(job_dir, base_name + ".mp3")
            br = f"{target_audio_bitrate}k" if target_audio_bitrate else "320k"
            append_job_log(job_id, f"[*] [Cobalt v11] Convirtiendo pista ({ext}) a MP3 {br}...")
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["status"] = "processing"
            proc = subprocess.run(
                ["ffmpeg", "-y", "-i", out_path, "-vn", "-c:a", "libmp3lame", "-b:a", br, converted_path],
                capture_output=True, text=True
            )
            if proc.returncode == 0 and os.path.exists(converted_path) and os.path.getsize(converted_path) > 0:
                try:
                    os.remove(out_path)
                except OSError:
                    pass
                out_path = converted_path
                ext = ".mp3"
            else:
                raise RuntimeError(f"Error al convertir a MP3 con FFmpeg: {(proc.stderr or '')[:200]}")

        final_name = base_name + ext
        final_path = os.path.join(DOWNLOAD_DIR, f"{job_id}_{final_name}")
        shutil.move(out_path, final_path)

        with JOBS_LOCK:
            JOBS[job_id].update({
                "status": "finished",
                "percent": 100,
                "filepath": final_path,
                "filename": final_name,
                "finished_at": time.time(),
                "speed": None,
                "owner": owner,
            })
            job_snap = dict(JOBS[job_id])
            job_snap["job_id"] = job_id
            job_snap["id"] = job_id
        if os.path.exists(final_path):
            record_download_meta(job_id, final_name, owner, os.path.getsize(final_path), folder_name=folder_name, group_id=group_id)
        append_job_log(job_id, f"[+] Archivo completado vía Cobalt v11: {final_name}")
        plugin_manager.trigger_hook("on_download_complete", job_snap)
        threading.Thread(target=sync_to_cloud, args=(final_path, final_name, job_snap, user_cloud_sync), daemon=True).start()
    except Exception as e:
        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return
            JOBS[job_id].update({"status": "error", "error": str(e), "finished_at": time.time()})
        append_job_log(job_id, f"[!] Error en Cobalt: {e}")
        raise
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


class YtDlpJobLogger:
    """Captura advertencias y errores por elemento de yt-dlp durante la descarga."""
    _CLIENT_ROTATION_KEYWORDS = (
        "requested format is not available",
        "po token",
        "sabr",
        "page needs to be reloaded",
        "sign in",
        "not a bot",
        "http error 403",
        "unable to extract",
    )
    _LOGGABLE_KEYWORDS = (
        "unavailable", "private", "not available", "restricted", "blocked",
        "deleted", "requiere", "denied", "requested format", "sign in",
        "not a bot", "403", "429", "po token", "sabr", "reload",
        "unable to extract", "http error", "timed out"
    )

    def __init__(self, job_id: str, job_dir: str = None, is_playlist: bool = False):
        self.job_id = job_id
        self.job_dir = job_dir
        self.is_playlist = is_playlist
        self._logged_messages = set()
        self.consecutive_errors = 0
        self.client_errors = 0
        self._aborted = False

    def reset_errors(self):
        self.consecutive_errors = 0
        self.client_errors = 0

    def reset_for_next_candidate(self):
        self.consecutive_errors = 0
        self.client_errors = 0
        self._aborted = False
        self._logged_messages.clear()

    def _has_produced_files(self) -> bool:
        if not self.job_dir or not os.path.isdir(self.job_dir):
            return False
        return any(
            not f.endswith(".part") and not f.endswith(".ytdl")
            for f in os.listdir(self.job_dir)
        )

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        if self._aborted:
            raise _PlaylistClientRetry("Cliente actual cancelado en serie; rotando cliente...")

        msg_str = str(msg).strip()
        if not msg_str:
            return

        clean = msg_str.replace("ERROR: ", "").strip()
        first_line = clean.splitlines()[0] if clean else ""
        low = first_line.lower()

        if msg_str not in self._logged_messages:
            self._logged_messages.add(msg_str)
            if len(self._logged_messages) > 100:
                self._logged_messages.clear()
            if any(w in low for w in self._LOGGABLE_KEYWORDS):
                append_job_log(self.job_id, f"[!] Aviso en elemento: {first_line}")

        if self.is_playlist and not self._has_produced_files():
            self.consecutive_errors += 1
            if any(k in low for k in self._CLIENT_ROTATION_KEYWORDS):
                self.client_errors += 1
            if self.client_errors >= 2 or self.consecutive_errors >= 5:
                self._aborted = True
                append_job_log(self.job_id, "[*] Cliente actual falló en múltiples elementos iniciales de la playlist; rotando automáticamente...")
                raise _PlaylistClientRetry(first_line or "Fallo múltiple en elementos de la playlist")


def run_download(job_id: str, url: str, quality: str, playlist_mode: bool, total_count: int = 0,
                  start_time=None, end_time=None, video_format="mp4", subtitles="none",
                  owner: str = "admin", user_cloud_sync: dict = None,
                  selected_indexes: list = None, playlist_delivery: str = "zip",
                  folder_name: str = None, group_id: str = None, proxy_url: str = None):
    job_dir = os.path.join(DOWNLOAD_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)
    append_job_log(job_id, f"[*] [yt-dlp] Iniciando proceso de descarga ({quality})...")

    completed_ids = set()
    started_ids = set()
    prepared_ids = set()
    last_log_milestone = [-1]
    last_log_time = [0.0]
    first_chunk_logged = [False]
    job_logger = YtDlpJobLogger(job_id, job_dir=job_dir, is_playlist=bool(playlist_mode))

    def check_cancelled():
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job or job.get("status") == "cancelled":
                raise yt_dlp.utils.DownloadCancelled("Descarga cancelada por el usuario.")

    def match_filter_cancel(info_dict, *args, **kwargs):
        check_cancelled()
        if info_dict:
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job:
                    job["last_progress_at"] = time.time()
                    pl_idx = info_dict.get("playlist_index")
                    pl_cnt = info_dict.get("playlist_count") or total_count
                    vid_id = info_dict.get("id") or info_dict.get("display_id")
                    vtitle = info_dict.get("title") or ""
                    if pl_cnt:
                        job["total_count"] = pl_cnt
                    if pl_idx:
                        job["current_index"] = pl_idx
                    if vtitle:
                        job["current_title"] = vtitle
                    if playlist_mode and vid_id and vid_id not in prepared_ids:
                        prepared_ids.add(vid_id)
                        c_num = pl_idx or len(prepared_ids)
                        t_num = pl_cnt or total_count or "?"
                        t_disp = f"'{vtitle}'" if vtitle else f"ID: {vid_id}"
                        if "logs" not in job:
                            job["logs"] = []
                        job["logs"].append({
                            "time": time.strftime("%H:%M:%S"),
                            "text": f"[*] [Playlist {c_num}/{t_num}] Preparando pista: {t_disp}..."
                        })
                        if len(job["logs"]) > 150:
                            job["logs"] = job["logs"][-150:]
        return None

    def hook(d):
        check_cancelled()
        if d.get("status") in ("downloading", "finished"):
            job_logger.reset_errors()
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                return
            job["last_progress_at"] = time.time()

            info = d.get("info_dict") or {}
            playlist_index = info.get("playlist_index")
            playlist_count = info.get("playlist_count") or total_count
            video_id = info.get("id") or info.get("display_id")
            video_title = info.get("title") or ""

            if playlist_count:
                job["total_count"] = playlist_count
            if playlist_index:
                job["current_index"] = playlist_index
            if video_title:
                job["current_title"] = video_title

            is_multi = playlist_mode or bool(playlist_count and playlist_count > 1)

            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                job["file_percent"] = int(downloaded * 100 / total) if total else 0
                job["speed"] = format_speed(d.get("speed"))
                job["eta_seconds"] = d.get("eta")
                job["status"] = "downloading"
                if not first_chunk_logged[0]:
                    first_chunk_logged[0] = True
                    if "logs" not in job:
                        job["logs"] = []
                    job["logs"].append({
                        "time": time.strftime("%H:%M:%S"),
                        "text": "[+] Conexión establecida con el servidor multimedia. Transfiriendo datos..."
                    })
                # Per-item start announcement for playlists
                if is_multi and video_id and video_id not in started_ids:
                    started_ids.add(video_id)
                    curr_num = playlist_index or len(started_ids)
                    total_num = playlist_count or total_count or "?"
                    title_disp = f"'{video_title}'" if video_title else f"ID: {video_id}"
                    if "logs" not in job:
                        job["logs"] = []
                    job["logs"].append({
                        "time": time.strftime("%H:%M:%S"),
                        "text": f"[*] [Playlist {curr_num}/{total_num}] Descargando elemento: {title_disp}..."
                    })
            elif d["status"] == "finished":
                if video_id and video_id not in completed_ids:
                    completed_ids.add(video_id)
                    if is_multi:
                        curr_num = len(completed_ids)
                        total_num = playlist_count or total_count or "?"
                        title_disp = f"'{video_title}'" if video_title else f"ID: {video_id}"
                        if "logs" not in job:
                            job["logs"] = []
                        job["logs"].append({
                            "time": time.strftime("%H:%M:%S"),
                            "text": f"[+] [Playlist {curr_num}/{total_num}] Elemento completado: {title_disp}"
                        })
                job["completed_count"] = len(completed_ids)
                job["status"] = "processing"
                job["speed"] = None

            job["completed_count"] = len(completed_ids)
            total_for_pct = job.get("total_count") or 1
            file_fraction = (job.get("file_percent") or 0) / 100
            job["percent"] = min(100, int((job["completed_count"] + file_fraction) / total_for_pct * 100))

            if job.get("telegram_chat_id"):
                try:
                    from core.telegram_bot import telegram_bot
                    from core.utils import format_seconds
                    eta_s = format_seconds(job.get("eta_seconds")) if job.get("eta_seconds") else None
                    telegram_bot.notify_progress(job_id, job["percent"], job.get("speed"), eta_s)
                except Exception:
                    pass

            # Periodic user-friendly console logging
            milestone = job["percent"] // 10
            now = time.time()
            has_progress = (job["percent"] > 0) or (job.get("file_percent", 0) > 0)
            if has_progress and (milestone > last_log_milestone[0] or (now - last_log_time[0] >= 5.0)):
                last_log_milestone[0] = milestone
                last_log_time[0] = now
                if "logs" not in job:
                    job["logs"] = []
                speed_str = job.get("speed") or "estable"
                from core.utils import format_seconds
                eta_str = f" - Restante: {format_seconds(job.get('eta_seconds'))}" if job.get("eta_seconds") else ""
                if is_multi:
                    c_idx = job.get("current_index") or (len(completed_ids) + 1)
                    t_cnt = playlist_count or total_count or "?"
                    item_pct = job.get("file_percent", 0)
                    progress_msg = f"[+] Progreso Playlist: {job['percent']}% (Ítem {c_idx}/{t_cnt}: {item_pct}%) - Velocidad: {speed_str}{eta_str}"
                else:
                    progress_msg = f"[+] Progreso: {job['percent']}% (Velocidad: {speed_str}{eta_str})"

                job["logs"].append({
                    "time": time.strftime("%H:%M:%S"),
                    "text": progress_msg
                })
                if len(job["logs"]) > 150:
                    job["logs"] = job["logs"][-150:]


    try:
        outtmpl = os.path.join(job_dir, "%(playlist_index&{:02d} - |)s%(title).100B.%(ext)s")

        is_ig = detect_platform(url) == "Instagram"
        ydl_opts = {
            "outtmpl": outtmpl,
            "progress_hooks": [hook],
            "postprocessor_hooks": [lambda d: check_cancelled()],
            "match_filter": match_filter_cancel,
            "quiet": True,
            "no_warnings": True,
            "logger": job_logger,
            "noplaylist": (not playlist_mode) if not is_ig else False,
            "ignoreerrors": bool(playlist_mode or is_ig),
            "socket_timeout": 15,
            "retries": 3,
            "fragment_retries": 5,
            "extractor_retries": 3,
            **cookies_opts(for_url=url),
            **player_client_opts(for_download=True),
        }

        if selected_indexes and len(selected_indexes) > 0:
            ydl_opts["playlist_items"] = ",".join(str(i) for i in selected_indexes)
        elif playlist_mode:
            ydl_opts["playlistend"] = 300

        if is_audio_quality(quality):
            bitrate_map = {
                "audio_128": "128", "audio_192": "192",
                "audio_256": "256", "audio_320": "320",
            }
            target_format = "mp3"
            if quality in ("flac", "m4a", "opus", "wav"):
                target_format = quality

            pp = {
                "key": "FFmpegExtractAudio",
                "preferredcodec": target_format,
            }
            if target_format == "mp3":
                pp["preferredquality"] = bitrate_map.get(quality, "320")

            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["postprocessors"] = [pp]
        else:
            fmt_str = QUALITY_FORMAT_MAP.get(quality, "bestvideo+bestaudio/best")
            ydl_opts["format"] = fmt_str
            ydl_opts["merge_output_format"] = video_format if video_format in ("mp4", "mkv", "webm") else "mp4"

        if subtitles in ("embed", "download"):
            ydl_opts["writesubtitles"] = True
            ydl_opts["writeautomaticsub"] = True
            ydl_opts["subtitleslangs"] = ["es", "en", "all"]
            if subtitles == "embed" and not is_audio_quality(quality):
                if "postprocessors" not in ydl_opts:
                    ydl_opts["postprocessors"] = []
                ydl_opts["postprocessors"].append({
                    "key": "FFmpegEmbedSubtitle",
                    "already_have_subtitle": False,
                })

        if start_time is not None or end_time is not None:
            st_str = format_seconds(start_time) if start_time else "00:00"
            et_str = format_seconds(end_time) if end_time else "fin"
            append_job_log(job_id, f"[*] Recorte temporal inteligente: solicitando rango {st_str} -> {et_str}.")
            append_job_log(job_id, "[*] Descarga por segmentos activos (sin transferir el video completo).")
            ydl_opts["download_ranges"] = yt_dlp.utils.download_range_func(
                None, [(start_time or 0, end_time or float("inf"))]
            )
            ydl_opts["force_keyframes_at_cuts"] = True

        if proxy_url:
            ydl_opts["proxy"] = proxy_url

        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return
            JOBS[job_id]["status"] = "downloading"

        extract_with_fallback(url, ydl_opts, download=True, job_id=job_id, proxy_url=proxy_url)

        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job or job.get("status") == "cancelled":
                append_job_log(job_id, "[!] Proceso detenido: descarga cancelada.")
                return

        files = [f for f in os.listdir(job_dir) if not f.endswith(".part") and not f.endswith(".ytdl")]
        if not files:
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
            raise RuntimeError("No se generó ningún archivo")

        if is_ig and not is_audio_quality(quality):
            only_images = all(os.path.splitext(f)[1].lower() in ('.jpg', '.jpeg', '.webp', '.png') for f in files)
            if only_images:
                append_job_log(job_id, "[*] [Instagram] La publicación contiene imágenes estáticas (no se detectó stream de video reproducible).")

        # Check if single video download from YouTube was forced to 360p (SABR) on datacenter IP
        is_yt = detect_platform(url) == "YouTube"
        res_cfg = get_download_proxy_config()
        if is_yt and not proxy_url and not playlist_mode and len(files) == 1 and res_cfg.get("mode") in ("failsafe", "always") and res_cfg.get("url") and res_cfg.get("fallback_on_quality_loss", True):
            if quality in ("1080p", "720p", "1440p", "2160p"):
                try:
                    fpath_temp = os.path.join(job_dir, files[0])
                    probe_cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height", "-of", "csv=p=0", fpath_temp]
                    p_res = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                    h_val = int(p_res.stdout.strip()) if p_res.stdout.strip().isdigit() else 0
                    if 0 < h_val <= 360:
                        append_job_log(job_id, f"[!] Restricción SABR detectada en servidor: video limitado a {h_val}p. Escalando a Proxy de Respaldo...")
                        for f in files:
                            try:
                                os.remove(os.path.join(job_dir, f))
                            except Exception:
                                pass
                        raise yt_dlp.utils.DownloadError(f"Calidad degradada a {h_val}p por política SABR del servidor.")
                except Exception as probe_e:
                    if "SABR" in str(probe_e):
                        raise

        if playlist_mode or len(files) > 1:
            individual_files = []
            f_group_name = folder_name or JOBS.get(job_id, {}).get("current_title") or f"Playlist {job_id[:8]}"
            f_group_id = group_id or f"pl_{job_id}"
            
            for idx, f in enumerate(files, start=1):
                item_jid = f"{job_id}_{idx}"
                fname = f"{item_jid}_{f}"
                fpath = os.path.join(DOWNLOAD_DIR, fname)
                shutil.move(os.path.join(job_dir, f), fpath)
                fsize = os.path.getsize(fpath) if os.path.exists(fpath) else 0
                record_download_meta(item_jid, f, owner, fsize, folder_name=f_group_name, group_id=f_group_id)
                individual_files.append({"name": f, "path": fpath, "size": fsize, "job_id": item_jid})
            
            zip_filename = f"{safe_filename(f_group_name)}.zip"
            zip_path = os.path.join(DOWNLOAD_DIR, f"{job_id}_{zip_filename}")
            if playlist_delivery == "zip":
                with JOBS_LOCK:
                    JOBS[job_id]["status"] = "zipping"
                    JOBS[job_id]["current_title"] = "Generando archivo ZIP de la playlist..."
                append_job_log(job_id, "[*] Comprimiendo elementos en archivo ZIP...")
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    for item in individual_files:
                        if os.path.exists(item["path"]):
                            zf.write(item["path"], arcname=item["name"])
                final_path = zip_path
                final_name = zip_filename
            else:
                final_path = individual_files[0]["path"] if individual_files else None
                final_name = f"{len(files)} archivos descargados en la carpeta '{f_group_name}'"

            with JOBS_LOCK:
                JOBS[job_id].update({
                    "status": "finished",
                    "percent": 100,
                    "filepath": final_path,
                    "filename": final_name,
                    "files_count": len(files),
                    "finished_at": time.time(),
                    "speed": None,
                    "owner": owner,
                    "delivery": playlist_delivery,
                    "folder_name": f_group_name,
                    "group_id": f_group_id,
                })
            append_job_log(job_id, f"[+] Se descargaron {len(files)} archivos en la carpeta '{f_group_name}'.")
        else:

            final_filename = f"{job_id}_{files[0]}"
            final_path = os.path.join(DOWNLOAD_DIR, final_filename)
            shutil.move(os.path.join(job_dir, files[0]), final_path)
            final_name = files[0]

            if not os.path.exists(final_path) or os.path.getsize(final_path) == 0:
                raise RuntimeError("El archivo descargado está vacío (0 bytes).")

            with JOBS_LOCK:
                JOBS[job_id].update({
                    "status": "finished",
                    "percent": 100,
                    "filepath": final_path,
                    "filename": final_name,
                    "finished_at": time.time(),
                    "speed": None,
                    "owner": owner,
                })
            if os.path.exists(final_path):
                record_download_meta(job_id, final_name, owner, os.path.getsize(final_path), folder_name=folder_name, group_id=group_id)
            append_job_log(job_id, f"[+] Archivo descargado: {final_name}")

        job_snap = dict(JOBS[job_id])
        job_snap["job_id"] = job_id
        job_snap["id"] = job_id
        plugin_manager.trigger_hook("on_download_complete", job_snap)
        if final_path and os.path.exists(final_path):
            threading.Thread(target=sync_to_cloud, args=(final_path, final_name, job_snap, user_cloud_sync), daemon=True).start()
    except Exception as e:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            is_cancelled = (job and job.get("status") == "cancelled") or "cancelled" in str(e).lower() or isinstance(e, yt_dlp.utils.DownloadCancelled)
            if is_cancelled:
                if job:
                    job["status"] = "cancelled"
                    job["finished_at"] = time.time()
                append_job_log(job_id, "[!] Descarga abortada y cancelada por el usuario.")
            else:
                friendly_msg = format_friendly_error(str(e))
                if job:
                    job.update({"status": "error", "error": friendly_msg, "finished_at": time.time()})
                append_job_log(job_id, f"[!] Error en yt-dlp: {friendly_msg}")
        if is_cancelled:
            return
        raise
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


def run_download_cascade(job_id: str, url: str, quality: str, playlist_mode: bool, total_count: int = 0,
                         start_time=None, end_time=None, video_format="mp4", subtitles="none",
                         owner: str = "admin", user_cloud_sync: dict = None,
                         selected_indexes: list = None, playlist_delivery: str = "zip",
                         video_title: str = "", deezer_arl: str = "",
                         folder_name: str = None, group_id: str = None):
    attempts = []
    platform = detect_platform(url)
    append_job_log(job_id, f"[*] [Cascada Inteligente] Analizando contenido ({platform})...")

    # 1. Specialized Music Engine if Spotify/Deezer
    if platform in ("Deezer", "Spotify") and not playlist_mode:
        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return
        append_job_log(job_id, f"[*] [1/3] Probando Motor Musical Especializado ({platform})...")
        try:
            run_download_music(job_id, url, quality, deezer_arl, None, owner, user_cloud_sync, folder_name=folder_name, group_id=group_id)
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "finished":
                    append_job_log(job_id, "[+] Proceso finalizado exitosamente con Motor Musical.")
                    return
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
        except Exception as e:
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
            err = str(e)
            attempts.append({"engine": f"Motor Música ({platform})", "status": "failed", "error": err})
            append_job_log(job_id, f"[!] Motor musical no pudo procesar ({err}). Pasando a siguiente método...")

    proxy_cfg = get_download_proxy_config()
    proxy_mode = proxy_cfg.get("mode", "disabled")
    proxy_url = proxy_cfg.get("url", "").strip() if (proxy_mode in ("always", "failsafe") and proxy_cfg.get("url")) else None

    # Si el modo configurado es "always" (Proxy Global), enrutar forzosamente por el proxy
    if proxy_mode == "always" and proxy_url:
        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return
        append_job_log(job_id, "[*] Modo Proxy Global activo: enrutando descarga vía proxy configurado...")
        try:
            run_download(
                job_id, url, quality, playlist_mode, total_count, start_time, end_time,
                video_format, subtitles, owner, user_cloud_sync, selected_indexes, playlist_delivery,
                folder_name=folder_name, group_id=group_id, proxy_url=proxy_url
            )
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "finished":
                    append_job_log(job_id, "[+] Proceso finalizado exitosamente vía Proxy Global.")
                    return
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
        except Exception as e:
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
            err = format_friendly_error(str(e))
            attempts.append({"engine": "yt-dlp (Proxy Global)", "status": "failed", "error": err})
            append_job_log(job_id, f"[!] Proxy Global falló: {err}")

    # 2. Smart Routing for Cobalt v11:
    # Prioritize Cobalt for native social networks (TikTok, Instagram, Twitter/X, Reddit, etc.)
    # For YouTube, only attempt Cobalt if authenticated cookies are synchronized
    has_active_proxy = bool(proxy_url and proxy_mode in ("always", "failsafe"))
    cobalt_eligible = (not playlist_mode and start_time is None and end_time is None and subtitles == "none")
    should_try_cobalt = False
    if cobalt_eligible:
        if platform in COBALT_NATIVE_PLATFORMS:
            should_try_cobalt = True
        elif platform in ("YouTube", "YouTube Shorts"):
            if has_cobalt_youtube_cookies():
                should_try_cobalt = True
            else:
                append_job_log(job_id, f"[*] [{platform}] Derivando directamente a yt-dlp (con PO Token & Deno)...")
        elif platform == "Instagram":
            if has_cobalt_instagram_cookies() or has_active_proxy:
                should_try_cobalt = True
            else:
                append_job_log(job_id, "[*] [Instagram] Sin cookies ni proxy en Cobalt. Derivando directamente a yt-dlp (extracción nativa Polaris & DASH 1080p)...")
                should_try_cobalt = False
        else:
            should_try_cobalt = True

    if should_try_cobalt:
        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return
        append_job_log(job_id, f"[*] Probando extracción acelerada con Motor Cobalt Oficial ({platform})...")
        try:
            run_download_cobalt(job_id, url, quality, video_title, owner, user_cloud_sync, folder_name=folder_name, group_id=group_id, video_format=video_format)
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "finished":
                    append_job_log(job_id, "[+] Proceso finalizado exitosamente con Cobalt v11.")
                    return
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
        except Exception as e:
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
            err = str(e)
            attempts.append({"engine": "Cobalt v11 (API)", "status": "failed", "error": err})
            append_job_log(job_id, f"[!] Cobalt no pudo extraer el stream ({err}). Pasando a siguiente método...")

    # 3. Third attempt: yt-dlp with PoToken Provider and fallback clients (Direct VPS)
    if proxy_mode != "always":
        with JOBS_LOCK:
            if JOBS.get(job_id, {}).get("status") == "cancelled":
                return
        append_job_log(job_id, "[*] Probando extracción directa con yt-dlp (PoToken & Multi-Cliente)...")
        ytdlp_success = False
        try:
            run_download(
                job_id, url, quality, playlist_mode, total_count, start_time, end_time,
                video_format, subtitles, owner, user_cloud_sync, selected_indexes, playlist_delivery,
                folder_name=folder_name, group_id=group_id
            )
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "finished":
                    append_job_log(job_id, "[+] Proceso finalizado exitosamente con yt-dlp.")
                    ytdlp_success = True
                    return
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
        except Exception as e:
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
            err = format_friendly_error(str(e))
            attempts.append({"engine": "yt-dlp (Extractor Directo)", "status": "failed", "error": err})
            append_job_log(job_id, f"[!] yt-dlp directo falló: {err}")

        # 4. Fourth attempt: Fallback Failsafe (Túnel / Proxy de Respaldo)
        if not ytdlp_success and proxy_mode == "failsafe" and proxy_url:
            with JOBS_LOCK:
                if JOBS.get(job_id, {}).get("status") == "cancelled":
                    return
                JOBS[job_id]["status"] = "downloading"
            append_job_log(job_id, "[*] Activando método de último recurso: Proxy de Respaldo (Failsafe)...")
            try:
                run_download(
                    job_id, url, quality, playlist_mode, total_count, start_time, end_time,
                    video_format, subtitles, owner, user_cloud_sync, selected_indexes, playlist_delivery,
                    folder_name=folder_name, group_id=group_id, proxy_url=proxy_url
                )
                with JOBS_LOCK:
                    if JOBS.get(job_id, {}).get("status") == "finished":
                        append_job_log(job_id, "[+] Proceso finalizado exitosamente vía Proxy de Respaldo (Failsafe).")
                        return
                    if JOBS.get(job_id, {}).get("status") == "cancelled":
                        return
            except Exception as e:
                with JOBS_LOCK:
                    if JOBS.get(job_id, {}).get("status") == "cancelled":
                        return
                err = format_friendly_error(str(e))
                attempts.append({"engine": "Proxy de Respaldo (Failsafe)", "status": "failed", "error": err})
                append_job_log(job_id, f"[!] Proxy de Respaldo falló: {err}")

    # If all engines failed, record detailed error report
    with JOBS_LOCK:
        if JOBS.get(job_id, {}).get("status") != "cancelled":
            JOBS[job_id].update({
                "status": "error",
                "error": "Todos los métodos y motores de descarga fallaron al procesar este enlace.",
                "attempts": attempts,
                "finished_at": time.time(),
            })
            append_job_log(job_id, "[!] ERROR: Se agotaron todos los métodos de descarga disponibles.")


def build_batch_zip(batch_id: str, force: bool = False):
    """Empaqueta los archivos finalizados de un lote en un único archivo ZIP.

    Si force=False, solo empaqueta automáticamente cuando delivery == 'zip' y todos los
    trabajos del lote alcanzaron un estado terminal (finished, error o cancelled).
    """
    with BATCH_LOCK:
        batch = BATCH_JOBS.get(batch_id)
        if not batch:
            return None
        existing_path = batch.get("zip_filepath")
        if existing_path and os.path.isfile(existing_path) and os.path.getsize(existing_path) > 0:
            return {
                "zip_path": existing_path,
                "zip_filename": batch.get("zip_filename") or os.path.basename(existing_path),
                "zip_job_id": batch.get("zip_job_id"),
            }
        delivery = batch.get("delivery", "individual")
        if not force and delivery != "zip":
            return None
        if batch.get("zip_status") == "zipping":
            return None
        job_ids = list(batch.get("job_ids") or [])
        folder_name = batch.get("folder_name") or f"Lote {batch_id[:8]}"
        owner = batch.get("owner") or "admin"

    files_to_zip = []
    with JOBS_LOCK:
        for jid in job_ids:
            j = JOBS.get(jid)
            if not j:
                continue
            st = j.get("status")
            if not force and st not in ("finished", "error", "cancelled"):
                return None
            if st == "finished" and j.get("filepath") and os.path.exists(j["filepath"]):
                files_to_zip.append((j["filepath"], j.get("filename") or os.path.basename(j["filepath"])))

    if not files_to_zip:
        with BATCH_LOCK:
            if batch_id in BATCH_JOBS:
                BATCH_JOBS[batch_id]["zip_status"] = "empty"
        return None

    with BATCH_LOCK:
        batch = BATCH_JOBS.get(batch_id)
        if not batch:
            return None
        existing_path = batch.get("zip_filepath")
        if existing_path and os.path.isfile(existing_path) and os.path.getsize(existing_path) > 0:
            return {
                "zip_path": existing_path,
                "zip_filename": batch.get("zip_filename") or os.path.basename(existing_path),
                "zip_job_id": batch.get("zip_job_id"),
            }
        if batch.get("zip_status") == "zipping":
            return None
        batch["zip_status"] = "zipping"

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    zip_job_id = f"bzip{batch_id[:16]}"
    safe_base = safe_filename(folder_name) or f"lote_{batch_id[:8]}"
    zip_filename = f"{safe_base}.zip"
    zip_path = os.path.join(DOWNLOAD_DIR, f"{zip_job_id}_{zip_filename}")
    tmp_zip_path = zip_path + ".tmp"

    try:
        used_arcnames = {}
        with zipfile.ZipFile(tmp_zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for fpath, fname in files_to_zip:
                if not os.path.exists(fpath):
                    continue
                arcname = fname
                if arcname in used_arcnames:
                    used_arcnames[arcname] += 1
                    base, ext = os.path.splitext(fname)
                    arcname = f"{base} ({used_arcnames[arcname]}){ext}"
                else:
                    used_arcnames[arcname] = 1
                zf.write(fpath, arcname=arcname)

        os.replace(tmp_zip_path, zip_path)
        zip_size = os.path.getsize(zip_path) if os.path.exists(zip_path) else 0
        record_download_meta(zip_job_id, zip_filename, owner, zip_size, folder_name=None, group_id=None)

        with BATCH_LOCK:
            if batch_id in BATCH_JOBS:
                BATCH_JOBS[batch_id].update({
                    "zip_status": "ready",
                    "zip_filepath": zip_path,
                    "zip_filename": zip_filename,
                    "zip_job_id": zip_job_id,
                })
        return {"zip_path": zip_path, "zip_filename": zip_filename, "zip_job_id": zip_job_id}
    except Exception:
        if os.path.exists(tmp_zip_path):
            try:
                os.remove(tmp_zip_path)
            except OSError:
                pass
        with BATCH_LOCK:
            if batch_id in BATCH_JOBS and BATCH_JOBS[batch_id].get("zip_status") == "zipping":
                BATCH_JOBS[batch_id]["zip_status"] = "error"
        raise


def _sync_active_worker_job():
    global ACTIVE_WORKER_JOB
    first_active = next(iter(ACTIVE_WORKER_JOBS), None)
    core.state.ACTIVE_WORKER_JOB = first_active
    ACTIVE_WORKER_JOB = first_active


def _execute_worker_job(job_id: str, job_copy: dict):
    try:
        engine = job_copy.get("engine", "auto")
        url = job_copy.get("url")
        quality = job_copy.get("quality", "best")
        format_type = job_copy.get("format_type", "")
        playlist_mode = job_copy.get("playlist", False)
        total_count = job_copy.get("total_count", 0)
        start_time = job_copy.get("start_time")
        end_time = job_copy.get("end_time")
        video_format = job_copy.get("video_format", "mp4")
        quality, video_format = normalize_audio_params(quality, format_type, video_format)
        subtitles = job_copy.get("subtitles", "none")
        owner = job_copy.get("owner", "admin")

        user_cloud_sync = job_copy.get("user_cloud_sync")
        selected_indexes = job_copy.get("selected_indexes")
        playlist_delivery = job_copy.get("playlist_delivery", "zip")
        video_title = job_copy.get("video_title", "")
        deezer_arl = job_copy.get("deezer_arl", "")
        folder_name = job_copy.get("folder_name")
        group_id = job_copy.get("group_id")

        if engine in ("auto", "cascade"):
            run_download_cascade(
                job_id, url, quality, playlist_mode, total_count, start_time, end_time,
                video_format, subtitles, owner, user_cloud_sync, selected_indexes,
                playlist_delivery, video_title, deezer_arl, folder_name=folder_name, group_id=group_id
            )
        elif detect_platform(url) in ("Deezer", "Spotify") and not playlist_mode:
            run_download_music(
                job_id, url, quality, deezer_arl, None, owner, user_cloud_sync,
                folder_name=folder_name, group_id=group_id
            )
        elif engine == "cobalt":
            run_download_cobalt(
                job_id, url, quality, video_title, owner, user_cloud_sync,
                folder_name=folder_name, group_id=group_id, video_format=video_format
            )
        else:
            run_download(
                job_id, url, quality, playlist_mode, total_count, start_time, end_time,
                video_format, subtitles, owner, user_cloud_sync, selected_indexes,
                playlist_delivery, folder_name=folder_name, group_id=group_id
            )
    except Exception as e:
        with JOBS_LOCK:
            if job_id in JOBS and JOBS[job_id].get("status") != "cancelled":
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = str(e)
                JOBS[job_id]["finished_at"] = time.time()
    finally:
        with QUEUE_LOCK:
            if job_id in QUEUE_LIST:
                QUEUE_LIST.remove(job_id)
            ACTIVE_WORKER_JOBS.discard(job_id)
            _sync_active_worker_job()
        save_queue_state()
        batch_id = job_copy.get("batch_id")
        if batch_id:
            try:
                build_batch_zip(batch_id)
            except Exception as bz_err:
                print(f"[Batch ZIP Error] {bz_err}")


def dispatch_pending_queue_jobs(runner=None) -> int:
    """Despacha trabajos pendientes desde la cola respetando la concurrencia de lotes configurada."""
    batch_limit = get_batch_concurrent_limit()
    to_launch = []

    with QUEUE_LOCK:
        # 1. Limpieza de trabajos terminados, huérfanos o bloqueados por watchdog (> 20 min)
        for jid in list(QUEUE_LIST):
            with JOBS_LOCK:
                j = JOBS.get(jid)
                status = j.get("status") if j else None
                last_act = (j.get("last_progress_at") or j.get("started_at", 0)) if j else 0
            if status in ("finished", "error", "cancelled", None):
                if jid in QUEUE_LIST:
                    QUEUE_LIST.remove(jid)
                ACTIVE_WORKER_JOBS.discard(jid)
            elif status == "downloading" and last_act > 0 and (time.time() - last_act > 1200):
                with JOBS_LOCK:
                    if jid in JOBS:
                        JOBS[jid]["status"] = "error"
                        JOBS[jid]["error"] = "Tiempo de espera agotado: la descarga superó el límite de inactividad de 20 minutos."
                        JOBS[jid]["finished_at"] = time.time()
                if jid in QUEUE_LIST:
                    QUEUE_LIST.remove(jid)
                ACTIVE_WORKER_JOBS.discard(jid)

        for ajid in list(ACTIVE_WORKER_JOBS):
            with JOBS_LOCK:
                aj = JOBS.get(ajid)
                ast = aj.get("status") if aj else None
                alast = (aj.get("last_progress_at") or aj.get("started_at", 0)) if aj else 0
            if ast in ("finished", "error", "cancelled", None):
                ACTIVE_WORKER_JOBS.discard(ajid)
            elif ast == "downloading" and alast > 0 and (time.time() - alast > 1200):
                with JOBS_LOCK:
                    if ajid in JOBS:
                        JOBS[ajid]["status"] = "error"
                        JOBS[ajid]["error"] = "Tiempo de espera agotado: la descarga superó el límite de inactividad de 20 minutos."
                        JOBS[ajid]["finished_at"] = time.time()
                ACTIVE_WORKER_JOBS.discard(ajid)

        _sync_active_worker_job()

        # 2. Seleccionar próximos trabajos a iniciar
        for jid in list(QUEUE_LIST):
            if jid in ACTIVE_WORKER_JOBS:
                continue

            with JOBS_LOCK:
                job = JOBS.get(jid)
                if not job or job.get("status") != "queued":
                    continue
                is_batch = bool(job.get("batch_id"))
                active_count = len(ACTIVE_WORKER_JOBS)
                if is_batch:
                    if active_count >= batch_limit:
                        break
                else:
                    if active_count > 0:
                        continue

                job["status"] = "downloading"
                job["started_at"] = time.time()
                job_copy = dict(job)

            ACTIVE_WORKER_JOBS.add(jid)
            _sync_active_worker_job()
            to_launch.append((jid, job_copy))

            if not is_batch:
                break

    if to_launch:
        save_queue_state()
        for jid, job_copy in to_launch:
            if runner:
                runner(jid, job_copy)
            else:
                threading.Thread(target=_execute_worker_job, args=(jid, job_copy), daemon=True).start()

    return len(to_launch)


def background_queue_worker():
    while True:
        try:
            launched = dispatch_pending_queue_jobs()
            if launched == 0:
                time.sleep(0.5)
            else:
                time.sleep(0.1)
        except Exception:
            time.sleep(1)
