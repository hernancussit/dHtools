import os
import json
import time
import re
import shutil
import threading
import urllib.parse
import smtplib
import subprocess
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from core.config import (
    CONFIG_FILE, CLOUD_CONFIG_FILE, DOWNLOADS_META_FILE, QUEUE_STATE_FILE,
    COOKIES_FILE, DOWNLOAD_DIR, PLAYER_CLIENTS_ENV,
    CLEANUP_AFTER_HOURS, DISK_EMERGENCY_THRESHOLD_PERCENT,
    DISK_EMERGENCY_MIN_FREE_GB, POT_PROVIDER_URL
)
from core.state import (
    JOBS_LOCK, JOBS, QUEUE_LIST, QUEUE_LOCK,
    TELEGRAM_LINK_TOKENS, TELEGRAM_LINK_LOCK
)

def validate_media_url(url: str) -> bool:
    """Strictly validates media URLs to prevent command injection, RCE, and protocol smuggling."""
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    if len(url) > 2048:
        return False
    # Check for forbidden shell metacharacters / control chars / quotes (note: & is allowed as standard URL query delimiter)
    forbidden = [";", "|", "`", "$", "\n", "\r", "\t", "<", ">", '"', "'", "\0", "\\"]
    if any(c in url for c in forbidden):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if not parsed.netloc:
            return False
        return True
    except Exception:
        return False


def safe_download_path(filename_or_subpath: str) -> str:
    """Verifies that filename_or_subpath resolves strictly inside DOWNLOAD_DIR without path traversal."""
    if not filename_or_subpath:
        return None
    try:
        raw = str(filename_or_subpath).strip()
        abs_download_dir = os.path.abspath(DOWNLOAD_DIR)
        if os.path.isabs(raw):
            full_path = os.path.abspath(raw)
        else:
            clean = os.path.normpath(raw).lstrip("/\\")
            full_path = os.path.abspath(os.path.join(abs_download_dir, clean))

        if os.path.commonpath([full_path, abs_download_dir]) == abs_download_dir:
            return full_path
    except Exception:
        pass
    return None


def ensure_ffmpeg_in_path() -> bool:
    """Ensures ffmpeg and ffprobe are discoverable in PATH, especially on Windows environments."""
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return True

    candidates = [
        r"C:\ffmpeg\bin",
        r"C:\Program Files\ffmpeg\bin",
        r"C:\Program Files (x86)\ffmpeg\bin",
        r"C:\Program Files (x86)\YouTube Playlist Downloader"
    ]
    local_app_data = os.environ.get("LOCALAPPDATA") or os.path.expandvars(r"%LOCALAPPDATA%")
    if local_app_data and os.path.isdir(local_app_data):
        winget_dir = os.path.join(local_app_data, "Microsoft", "WinGet", "Packages")
        if os.path.exists(winget_dir):
            try:
                for root, dirs, files in os.walk(winget_dir):
                    if "ffmpeg.exe" in files:
                        candidates.insert(0, root)
                        break
            except Exception:
                pass

    for path in candidates:
        if os.path.exists(path) and os.path.exists(os.path.join(path, "ffmpeg.exe")):
            curr_path = os.environ.get("PATH", "")
            if path not in curr_path:
                os.environ["PATH"] = path + os.pathsep + curr_path
            break
    return bool(shutil.which("ffmpeg"))


# Initialize FFmpeg discovery on load
ensure_ffmpeg_in_path()


def format_speed(bytes_per_sec):

    if not bytes_per_sec:
        return None
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bytes_per_sec < 1024:
            return f"{bytes_per_sec:.1f} {unit}"
        bytes_per_sec /= 1024
    return f"{bytes_per_sec:.1f} TB/s"


def load_config() -> dict:
    default_cfg = {
        "site_title": "⚡ dHtools",
        "site_subtitle": "Suite multimedia avanzada para descargas y extracción.",
        "default_theme": "cyberpunk",
        "cleanup_after_hours": CLEANUP_AFTER_HOURS,
        "disk_emergency_threshold": DISK_EMERGENCY_THRESHOLD_PERCENT,
        "default_engine": "ytdlp",
        "batch_concurrent_downloads": 3,
        "smtp": {
            "enabled": False,
            "host": "",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
            "use_tls": True,
            "use_ssl": False,
        },
        "download_proxy": {
            "mode": "disabled",  # "disabled" | "failsafe" | "always"
            "url": "",
            "fallback_on_quality_loss": True,
            "enabled": False,
            "auto_fallback": True
        }
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                for k, v in cfg.items():
                    if k == "smtp" and isinstance(v, dict):
                        default_cfg["smtp"].update(v)
                    elif k in ("residential_proxy", "download_proxy") and isinstance(v, dict):
                        default_cfg["download_proxy"].update(v)
                    else:
                        default_cfg[k] = v
        except Exception:
            pass

    # Determinar modo normalizado inspeccionando la configuración original guardada
    p_raw = default_cfg.get("download_proxy", {})
    raw_saved = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved_json = json.load(f)
                raw_saved = saved_json.get("download_proxy") or saved_json.get("residential_proxy") or {}
        except Exception:
            raw_saved = {}

    if "mode" in raw_saved:
        mode = raw_saved["mode"]
    elif "enabled" in raw_saved:
        mode = ("failsafe" if raw_saved.get("auto_fallback", True) else "always") if raw_saved.get("enabled") else "disabled"
    else:
        mode = "disabled"

    p_raw["mode"] = mode
    p_raw["enabled"] = (mode != "disabled")
    p_raw["auto_fallback"] = (mode == "failsafe")
    default_cfg["residential_proxy"] = p_raw
    return default_cfg


def save_config(cfg: dict):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def get_batch_concurrent_limit() -> int:
    """Retorna la cantidad máxima de descargas simultáneas permitidas para lotes (1..10, defecto 3)."""
    try:
        cfg = load_config()
        val = int(cfg.get("batch_concurrent_downloads", 3))
        return max(1, min(10, val))
    except Exception:
        return 3


def get_download_proxy_config() -> dict:
    """Obtiene la configuración normalizada del proxy de descargas."""
    cfg = load_config()
    p_cfg = dict(cfg.get("download_proxy") or cfg.get("residential_proxy") or {})
    mode = p_cfg.get("mode")
    if not mode:
        if p_cfg.get("enabled"):
            mode = "failsafe" if p_cfg.get("auto_fallback", True) else "always"
        else:
            mode = "disabled"
    p_cfg["mode"] = mode
    p_cfg["enabled"] = (mode != "disabled")
    p_cfg["auto_fallback"] = (mode == "failsafe")
    if "fallback_on_quality_loss" not in p_cfg:
        p_cfg["fallback_on_quality_loss"] = True
    return p_cfg


def get_residential_proxy_config() -> dict:
    """Alias de retrocompatibilidad para get_download_proxy_config."""
    return get_download_proxy_config()


def save_download_proxy_config(proxy_cfg: dict):
    """Guarda la configuración del proxy de descargas sincronizando claves legadas."""
    cfg = load_config()
    current = cfg.get("download_proxy", {})
    if not isinstance(current, dict):
        current = {}
    current.update(proxy_cfg)

    # Determinar modo según datos recibidos
    if "mode" in proxy_cfg:
        mode = proxy_cfg["mode"]
    elif "enabled" in proxy_cfg:
        if proxy_cfg.get("enabled"):
            mode = "failsafe" if proxy_cfg.get("auto_fallback", current.get("auto_fallback", True)) else "always"
        else:
            mode = "disabled"
    else:
        mode = current.get("mode") or ("failsafe" if current.get("enabled") else "disabled")

    current["mode"] = mode
    current["enabled"] = (mode != "disabled")
    current["auto_fallback"] = (mode == "failsafe")

    cfg["download_proxy"] = current
    cfg["residential_proxy"] = current
    save_config(cfg)


def save_residential_proxy_config(proxy_cfg: dict):
    """Alias de retrocompatibilidad para save_download_proxy_config."""
    save_download_proxy_config(proxy_cfg)



def test_residential_proxy_connection(proxy_url: str) -> dict:
    import requests
    import yt_dlp

    proxy_url = (proxy_url or "").strip()
    if not proxy_url:
        return {"success": False, "message": "No se especificó ninguna URL de proxy residencial."}

    if not re.match(r"^[a-zA-Z0-9+.-]+://", proxy_url):
        proxy_url = f"socks5h://{proxy_url}"

    # 1. Measure direct network ping (TCP RTT) to the proxy endpoint
    import socket

    ping_ms = None
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        p_host = parsed.hostname
        p_port = parsed.port or (1080 if "socks" in parsed.scheme else 8080)
        if p_host:
            t_ping0 = time.time()
            sock = socket.create_connection((p_host, p_port), timeout=5)
            ping_ms = round((time.time() - t_ping0) * 1000)
            sock.close()
    except Exception:
        ping_ms = None

    t0 = time.time()
    try:
        proxies = {"http": proxy_url, "https": proxy_url}
        resp = requests.get("https://api.ipify.org?format=json", proxies=proxies, timeout=12)
        resp.raise_for_status()
        out_ip = resp.json().get("ip", "Desconocida")
        http_time = round((time.time() - t0) * 1000)
        latency = ping_ms if ping_ms is not None else http_time

        isp_name = "Proveedor Residencial"
        try:
            geo = requests.get(f"https://ipinfo.io/{out_ip}/json", proxies=proxies, timeout=6)
            if geo.status_code == 200:
                geo_data = geo.json()
                isp_name = geo_data.get("org") or geo_data.get("company", {}).get("name") or geo_data.get("city", "") or isp_name
        except Exception:
            pass

        yt_opts = {
            "proxy": proxy_url,
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 15,
        }
        if os.path.isfile(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0:
            yt_opts["cookiefile"] = COOKIES_FILE

        yt_ok = False
        yt_msg = "YouTube respondió correctamente."
        try:
            with yt_dlp.YoutubeDL(yt_opts) as ydl:
                canary = ydl.extract_info("https://www.youtube.com/watch?v=aqz-KE-bpKQ", download=False)
                if canary and canary.get("title"):
                    yt_ok = True
                    yt_msg = f"Canary OK: '{canary.get('title')[:30]}' accesible sin bloqueos."
        except Exception as yt_err:
            raw_err = str(yt_err)
            if "Sign in to confirm you’re not a bot" in raw_err:
                yt_msg = "Túnel residencial activo. YouTube requiere cookies.txt (subir en Admin) o PO Token para extracción directa."
            elif "HTTP Error 429" in raw_err:
                yt_msg = "IP con rate limit temporal en YouTube (HTTP 429)."
            else:
                yt_msg = f"Aviso YouTube: {raw_err[:120]}"

        return {
            "success": True,
            "ip": out_ip,
            "isp": isp_name,
            "latency_ms": latency,
            "ping_ms": ping_ms,
            "http_time_ms": http_time,
            "yt_ok": yt_ok,
            "yt_msg": yt_msg,
            "message": f"Conexión exitosa. IP detectada: {out_ip} ({isp_name}). Ping: {latency} ms (HTTP: {http_time} ms). {yt_msg}"
        }
    except Exception as e:
        return {
            "success": False,
            "message": f"Error de conexión con el proxy: {str(e)}"
        }


def send_system_email(to_email: str, subject: str, html_content: str, text_content: str = None) -> tuple:
    """Sends an email using configured SMTP settings. Returns (success, message)."""
    cfg = load_config()
    smtp_cfg = cfg.get("smtp", {})
    if not smtp_cfg.get("enabled"):
        return False, "El servicio SMTP no está habilitado en la configuración."
    host = smtp_cfg.get("host", "").strip()
    port = int(smtp_cfg.get("port") or 587)
    user = smtp_cfg.get("user", "").strip()
    password = smtp_cfg.get("password", "").strip()
    from_email = smtp_cfg.get("from_email", "").strip() or user
    use_tls = bool(smtp_cfg.get("use_tls", True))
    use_ssl = bool(smtp_cfg.get("use_ssl", False))

    if not host or not to_email:
        return False, "Falta el servidor SMTP o la dirección de correo destinataria."

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"dHtools <{from_email}>"
    msg["To"] = to_email

    if text_content:
        msg.attach(MIMEText(text_content, "plain", "utf-8"))
    if html_content:
        msg.attach(MIMEText(html_content, "html", "utf-8"))

    try:
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=12)
        else:
            server = smtplib.SMTP(host, port, timeout=12)
            if use_tls:
                server.starttls()

        if user and password:
            server.login(user, password)

        server.send_message(msg)
        server.quit()
        return True, "Correo enviado correctamente."
    except Exception as e:
        return False, f"Error al conectar con el servidor SMTP: {str(e)}"



def load_cloud_config() -> dict:
    default_cfg = {
        "s3": {"enabled": False, "endpoint_url": "", "bucket_name": "", "access_key": "", "secret_key": "", "region": "us-east-1", "remote_dir": ""},
        "webdav": {"enabled": False, "url": "", "username": "", "password": "", "remote_path": "/dhtools"},
        "ftp": {"enabled": False, "host": "", "port": 21, "username": "", "password": "", "remote_dir": "/"},
        "telegram": {"enabled": False, "bot_token": "", "chat_id": ""},
        "webhook": {"enabled": False, "url": ""},
    }
    if os.path.exists(CLOUD_CONFIG_FILE):
        try:
            with open(CLOUD_CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                for k, v in cfg.items():
                    if k in default_cfg and isinstance(v, dict):
                        default_cfg[k].update(v)
        except Exception:
            pass
    return default_cfg


def save_cloud_config(cfg: dict):
    with open(CLOUD_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    try:
        os.chmod(CLOUD_CONFIG_FILE, 0o600)
    except Exception:
        pass



def get_user_cloud_presets(username: str) -> list:
    """Returns the list of saved cloud presets for a user."""
    if not username:
        return []
    from routes.auth import load_users
    users = load_users()
    user = users.get(username, {})
    return user.get("cloud_presets", [])


def save_user_cloud_preset(username: str, preset_dict: dict) -> tuple[bool, dict]:
    """Saves or updates a user cloud preset."""
    if not username or not preset_dict:
        return False, {}
    import uuid
    from routes.auth import load_users, save_users
    users = load_users()
    if username not in users:
        return False, {}

    presets = users[username].get("cloud_presets", [])
    preset_id = preset_dict.get("id") or uuid.uuid4().hex[:10]
    preset_dict["id"] = preset_id
    preset_dict["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    found = False
    for i, p in enumerate(presets):
        if p.get("id") == preset_id:
            presets[i] = preset_dict
            found = True
            break
    if not found:
        presets.append(preset_dict)

    users[username]["cloud_presets"] = presets
    save_users(users)
    return True, preset_dict


def delete_user_cloud_preset(username: str, preset_id: str) -> bool:
    """Deletes a user cloud preset."""
    if not username or not preset_id:
        return False
    from routes.auth import load_users, save_users
    users = load_users()
    if username not in users:
        return False

    presets = users[username].get("cloud_presets", [])
    new_presets = [p for p in presets if p.get("id") != preset_id]
    if len(new_presets) != len(presets):
        users[username]["cloud_presets"] = new_presets
        save_users(users)
        return True
    return False


def get_git_info() -> dict:
    """Extracts branch, commit, and tag info from git."""
    is_repo = False
    branch = "main"
    commit = "unknown"
    commit_date = ""
    tag = ""
    remote_repo = "hernancussit/dHtools"
    try:
        subprocess.run(["git", "config", "--global", "--add", "safe.directory", "*"], capture_output=True, timeout=2)
        subprocess.run(["git", "config", "--global", "--add", "safe.directory", "/app"], capture_output=True, timeout=2)

        r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True, timeout=3)
        if r.returncode == 0 and r.stdout.strip() == "true":
            is_repo = True
            br = subprocess.run(["git", "branch", "--show-current"], capture_output=True, text=True, timeout=3)
            branch = br.stdout.strip() or "main"

            cm = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=3)
            commit = cm.stdout.strip() or "unknown"

            cd = subprocess.run(["git", "log", "-1", "--format=%cd", "--date=short"], capture_output=True, text=True, timeout=3)
            commit_date = cd.stdout.strip()

            tg = subprocess.run(["git", "describe", "--tags", "--always"], capture_output=True, text=True, timeout=3)
            tag = tg.stdout.strip()

            rem = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True, timeout=3)
            if rem.returncode == 0 and rem.stdout.strip():
                rem_str = rem.stdout.strip()
                m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", rem_str)
                if m:
                    remote_repo = m.group(1)
    except Exception:
        pass
    return {
        "is_repo": is_repo,
        "branch": branch,
        "commit": commit,
        "commit_date": commit_date,
        "tag": tag,
        "remote_repo": remote_repo,
    }


def test_cloud_connection(service: str, config: dict) -> tuple[bool, str]:
    """Tests cloud connection for a given service and config."""
    import ftplib
    import requests
    service = (service or "").lower()
    if service == "webhook":
        url = config.get("url")
        if not url:
            return False, "Falta URL Webhook"
        try:
            r = requests.post(url, json={"test": True, "message": "dHtools test"}, timeout=6)
            return True, f"Webhook respondió HTTP {r.status_code}"
        except Exception as e:
            return False, f"Error Webhook: {e}"

    if service == "telegram":
        token = config.get("bot_token")
        chat_id = config.get("chat_id")
        if not token or not chat_id:
            return False, "Falta Bot Token o Chat ID"
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": "✅ Prueba de conexión de dHtools exitosa!"},
                timeout=8,
            )
            res = r.json()
            if res.get("ok"):
                return True, "Mensaje de prueba enviado a Telegram correctamente"
            return False, res.get("description", "Error de Telegram")
        except Exception as e:
            return False, f"Error Telegram: {e}"

    if service == "ftp":
        host = config.get("host")
        port = int(config.get("port", 21))
        user = config.get("username", "anonymous")
        pwd = config.get("password", "")
        if not host:
            return False, "Falta host FTP"
        try:
            ftp = ftplib.FTP()
            ftp.connect(host, port, timeout=8)
            ftp.login(user, pwd)
            ftp.quit()
            return True, "Conexión FTP exitosa"
        except Exception as e:
            return False, f"Error FTP: {e}"

    if service == "webdav":
        url = config.get("url")
        if not url:
            return False, "Falta URL WebDAV"
        try:
            auth = (config.get("username", ""), config.get("password", "")) if config.get("username") else None
            r = requests.request("PROPFIND", url, auth=auth, headers={"Depth": "0"}, timeout=8)
            if r.status_code in (200, 207, 301, 302, 401):
                if r.status_code == 401:
                    return False, "Autenticación WebDAV fallida (401)"
                return True, f"Servidor WebDAV respondió HTTP {r.status_code}"
            return False, f"WebDAV respondió HTTP {r.status_code}"
        except Exception as e:
            return False, f"Error WebDAV: {e}"

    if service in ("s3", "minio", "r2", "b2", "wasabi"):
        from core.cloud_sync import test_s3_connection
        return test_s3_connection(config)

    return False, "Servicio desconocido"


DOWNLOADS_META_LOCK = threading.RLock()
QUEUE_STATE_FILE_LOCK = threading.RLock()


def load_downloads_meta() -> dict:
    with DOWNLOADS_META_LOCK:
        if os.path.exists(DOWNLOADS_META_FILE):
            try:
                with open(DOWNLOADS_META_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}


def save_downloads_meta(meta: dict):
    with DOWNLOADS_META_LOCK:
        tmp_path = f"{DOWNLOADS_META_FILE}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, DOWNLOADS_META_FILE)
        except Exception as e:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            print(f"Error saving downloads meta: {e}")


def record_download_meta(job_id: str, filename: str, username: str, size_bytes: int, folder_name: str = None, group_id: str = None):
    with DOWNLOADS_META_LOCK:
        meta = load_downloads_meta()
        meta[job_id] = {
            "job_id": job_id,
            "filename": filename,
            "username": username or "admin",
            "size_bytes": size_bytes,
            "created_at": time.time(),
            "folder_name": folder_name,
            "group_id": group_id,
        }
        save_downloads_meta(meta)


def delete_download_meta(job_id: str):
    with DOWNLOADS_META_LOCK:
        meta = load_downloads_meta()
        if job_id in meta:
            meta.pop(job_id, None)
            save_downloads_meta(meta)


def save_queue_state():
    with QUEUE_STATE_FILE_LOCK:
        try:
            with QUEUE_LOCK:
                q_ids = list(QUEUE_LIST)
            with JOBS_LOCK:
                jobs_to_save = {
                    jid: {k: v for k, v in JOBS[jid].items() if k not in ("user_cloud_sync",)}
                    for jid in q_ids if jid in JOBS and JOBS[jid].get("status") in ("queued", "downloading")
                }
            state = {"queue": q_ids, "jobs": jobs_to_save}
            tmp_path = f"{QUEUE_STATE_FILE}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, QUEUE_STATE_FILE)
        except Exception:
            pass


def load_queue_state():
    if os.path.exists(QUEUE_STATE_FILE):
        try:
            with open(QUEUE_STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
                saved_jobs = state.get("jobs", {})
                with JOBS_LOCK:
                    for jid, data in saved_jobs.items():
                        if jid not in JOBS:
                            if data.get("status") in ("downloading", "processing"):
                                data["status"] = "queued"
                            JOBS[jid] = data
                with QUEUE_LOCK:
                    QUEUE_LIST[:] = [jid for jid in state.get("queue", []) if jid in saved_jobs]
        except Exception:
            pass


def enqueue_job(job_id: str, job_spec: dict):
    if job_spec is not None:
        job_spec["job_id"] = job_id
        job_spec["id"] = job_id
    with JOBS_LOCK:
        JOBS[job_id] = job_spec
    with QUEUE_LOCK:
        if job_id not in QUEUE_LIST:
            QUEUE_LIST.append(job_id)
    save_queue_state()


def get_project_memory_bytes() -> int:
    # 1. Try cgroups v2 (standard inside modern Docker)
    if os.path.exists("/sys/fs/cgroup/memory.current"):
        try:
            with open("/sys/fs/cgroup/memory.current", "r") as f:
                val = int(f.read().strip())
                if val > 0:
                    return val
        except Exception:
            pass
    # 2. Try cgroups v1
    for p in ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory.usage_in_bytes"):
        if os.path.exists(p):
            try:
                with open(p, "r") as f:
                    val = int(f.read().strip())
                    if val > 0:
                        return val
            except Exception:
                pass
    # 3. Fallback to /proc/self/status VmRSS
    if os.path.exists("/proc/self/status"):
        try:
            with open("/proc/self/status", "r") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        return int(parts[1]) * 1024
        except Exception:
            pass
    return 0


def get_ram_status():
    try:
        total = 0
        free = 0
        used = 0
        percent = 0
        if os.path.exists("/proc/meminfo"):
            meminfo = {}
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        key = parts[0].strip()
                        val = parts[1].strip().split()[0]
                        meminfo[key] = int(val) * 1024
            total = meminfo.get("MemTotal", 0)
            free = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            used = total - free
            percent = round((used / total) * 100, 1) if total > 0 else 0

        project_bytes = get_project_memory_bytes()
        project_percent = round((project_bytes / total) * 100, 2) if total > 0 else 0

        return {
            # VPS System RAM
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "total_formatted": format_bytes(total),
            "used_formatted": format_bytes(used),
            "free_formatted": format_bytes(free),
            "percent_used": percent,

            # Project / Container RAM
            "project_bytes": project_bytes,
            "project_formatted": format_bytes(project_bytes),
            "project_percent_used": project_percent,
        }
    except Exception:
        pass
    return {
        "total_bytes": 0, "used_bytes": 0, "free_bytes": 0,
        "total_formatted": "N/A", "used_formatted": "N/A", "free_formatted": "N/A",
        "percent_used": 0,
        "project_bytes": 0, "project_formatted": "N/A", "project_percent_used": 0,
    }


def optimize_memory() -> dict:
    """Ejecuta recolección de basura forzada y poda de cachés volátiles en RAM."""
    import gc
    from core.state import (
        JOBS, JOBS_LOCK, BATCH_JOBS, BATCH_LOCK,
        TELEGRAM_MEDIA_CACHE, TELEGRAM_MEDIA_CACHE_LOCK,
        ACTIVE_SESSIONS, ACTIVE_SESSIONS_LOCK
    )

    # 1. Podar JOBS completados/erróneos retenidos en RAM (máximo 25 más recientes)
    pruned_jobs = 0
    with JOBS_LOCK:
        finished = [
            (jid, j.get("finished_at", 0))
            for jid, j in JOBS.items()
            if j.get("status") in ("finished", "error", "cancelled")
        ]
        if len(finished) > 25:
            finished.sort(key=lambda x: x[1])
            for jid, _ in finished[:-25]:
                JOBS.pop(jid, None)
                pruned_jobs += 1

    # 2. Podar lotes masivos completados
    pruned_batches = 0
    with BATCH_LOCK:
        if len(BATCH_JOBS) > 20:
            b_items = sorted(BATCH_JOBS.items(), key=lambda x: x[1].get("created_at", 0))
            for bid, _ in b_items[:-20]:
                BATCH_JOBS.pop(bid, None)
                pruned_batches += 1

    # 3. Podar pre-caché de Telegram (expirados > 1h o max 30)
    pruned_tg = 0
    now = time.time()
    with TELEGRAM_MEDIA_CACHE_LOCK:
        expired_keys = [k for k, v in TELEGRAM_MEDIA_CACHE.items() if (now - v.get("created_at", now)) > 3600]
        for k in expired_keys:
            TELEGRAM_MEDIA_CACHE.pop(k, None)
            pruned_tg += 1
        if len(TELEGRAM_MEDIA_CACHE) > 30:
            tg_sorted = sorted(TELEGRAM_MEDIA_CACHE.keys(), key=lambda k: TELEGRAM_MEDIA_CACHE[k].get("created_at", 0))
            for k in tg_sorted[:-30]:
                TELEGRAM_MEDIA_CACHE.pop(k, None)
                pruned_tg += 1

    # 4. Limpiar sesiones expiradas (> 24h)
    with ACTIVE_SESSIONS_LOCK:
        stale_sess = [sid for sid, s in ACTIVE_SESSIONS.items() if (now - s.get("last_seen", now)) > 86400]
        for sid in stale_sess:
            ACTIVE_SESSIONS.pop(sid, None)

    # 5. Ejecutar recolección de basura forzada (todas las generaciones)
    gc.collect(0)
    gc.collect(1)
    gc.collect(2)

    return {
        "success": True,
        "pruned_jobs": pruned_jobs,
        "pruned_batches": pruned_batches,
        "pruned_tg": pruned_tg,
        "ram": get_ram_status()
    }


def format_bytes(bytes_val: int) -> str:
    if bytes_val is None:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if bytes_val < 1024:
            return f"{bytes_val:.1f} {unit}"
        bytes_val /= 1024
    return f"{bytes_val:.1f} PB"


def get_disk_status():
    try:
        total, used, free = shutil.disk_usage(DOWNLOAD_DIR)
        percent = round((used / total) * 100, 1) if total > 0 else 0
        return {
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "total_formatted": format_bytes(total),
            "used_formatted": format_bytes(used),
            "free_formatted": format_bytes(free),
            "percent_used": percent,
            "is_emergency": (percent >= DISK_EMERGENCY_THRESHOLD_PERCENT) or (free < (DISK_EMERGENCY_MIN_FREE_GB * (1024**3))),
        }
    except Exception as e:
        return {
            "total_bytes": 0, "used_bytes": 0, "free_bytes": 0,
            "total_formatted": "N/A", "used_formatted": "N/A", "free_formatted": "N/A",
            "percent_used": 0, "is_emergency": False, "error": str(e),
        }


def safe_filename(name: str) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    return name.strip()[:150] or "video"


def format_for_quality(quality: str) -> str:
    mapping = {
        "best": "bv*+ba/b",
        "2160p": "bv*[height<=2160]+ba/b[height<=2160]/bv*+ba/b",
        "1440p": "bv*[height<=1440]+ba/b[height<=1440]/bv*+ba/b",
        "1080p": "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
        "720p": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
        "480p": "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
    }
    if quality in mapping:
        return mapping[quality]
    if quality.startswith("audio"):
        return "ba/b"
    return mapping["best"]


def is_audio_quality(quality: str) -> bool:
    if not quality:
        return False
    q = str(quality).lower()
    return q.startswith("audio_") or q in (
        "flac", "m4a", "opus", "wav", "mp3", "aac", "alac", "vorbis"
    )


def normalize_audio_params(quality: str, format_type: str = "", video_format: str = "mp4") -> tuple[str, str]:
    """Normaliza solicitudes con format_type='audio' a audio_320 y contenedor de audio apropiado."""
    q = (quality or "best").strip()
    ft = (format_type or "").strip().lower()
    vf = (video_format or "mp4").strip().lower()
    if ft == "audio" and not is_audio_quality(q):
        q = "audio_320"
    if is_audio_quality(q) and vf == "mp4":
        vf = q if q in ("flac", "m4a", "opus", "wav") else "mp3"
    return q, vf


def parse_time_to_seconds(value):
    if value is None or value == "":
        return None
    value = str(value).strip()
    parts = value.split(":")
    try:
        parts = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"Formato de tiempo inválido: '{value}' (usá HH:MM:SS, MM:SS o segundos)")
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds


def format_seconds(seconds) -> str:
    """Formats numeric seconds to HH:MM:SS or MM:SS string."""
    if seconds is None:
        return "00:00"
    try:
        s = int(seconds)
        m, s = divmod(s, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"
    except Exception:
        return str(seconds)



def cookies_opts(for_url: str = None, force: bool = False):
    """
    Returns cookiefile options.
    For YouTube URLs, cookies are NOT injected upfront unless force=True.
    YouTube flags logged-in account cookies into the SABR-only streaming experiment,
    which strips 1080p/720p/480p DASH streams and restricts video downloads to 360p.
    Cookies will be used as a fallback if an authentication or age-gate error occurs.
    """
    if not (os.path.isfile(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0):
        return {}
    if for_url and not force:
        u_low = str(for_url).lower()
        if "youtube.com" in u_low or "youtu.be" in u_low:
            return {}
    return {"cookiefile": COOKIES_FILE}


def player_client_opts(clients=None, for_download: bool = True):
    opts = {
        "extractor_args": {
            "youtubetab": {"skip": ["authcheck"]},
            "youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]}
        }
    }

    target = clients
    if target is None and PLAYER_CLIENTS_ENV and PLAYER_CLIENTS_ENV != "default":
        target = PLAYER_CLIENTS_ENV.split(",")
    if target and target != ["default"] and target != "default":
        if isinstance(target, str):
            target = [target]
        opts["extractor_args"]["youtube"] = {"player_client": target}
    return opts


def get_user_storage_used(username: str) -> int:
    """Returns the total disk storage in bytes currently used by the specified user."""
    meta = load_downloads_meta()
    total = 0
    existing_entries = None
    if os.path.exists(DOWNLOAD_DIR):
        try:
            existing_entries = set(os.listdir(DOWNLOAD_DIR))
        except OSError:
            existing_entries = None

    for jid, info in meta.items():
        user = info.get("username") or info.get("owner")
        if user == username:
            if existing_entries is not None:
                has_file = any(e.startswith(jid) for e in existing_entries)
                if not has_file and not info.get("cloud_offloaded"):
                    continue
            total += int(info.get("size_bytes") or info.get("size", 0))
    return total


def check_user_storage_quota(username: str) -> tuple[bool, str]:
    """
    Checks if the user has exceeded their assigned storage quota.
    Returns (True, '') if OK, or (False, error_message) if quota is exceeded.
    """
    if not username:
        return True, ""
    from routes.auth import load_users
    users = load_users()
    user = users.get(username)
    if not user:
        return True, ""
    try:
        quota_gb = float(user.get("quota_gb", 0) or 0)
    except (ValueError, TypeError):
        quota_gb = 0
    if quota_gb <= 0:
        return True, ""  # 0 = Unlimited
    quota_bytes = int(quota_gb * (1024 ** 3))
    used_bytes = get_user_storage_used(username)
    if used_bytes >= quota_bytes:
        return False, f"Has alcanzado tu límite de cuota de almacenamiento ({quota_gb:.1f} GB). Eliminá descargas anteriores desde tu panel para continuar."
    return True, ""


def get_user_by_telegram_chat_id(chat_id: int):
    """Returns (username, user_dict) for a linked Telegram chat_id or (None, None)."""
    if not chat_id:
        return None, None
    from routes.auth import load_users
    users = load_users()
    for uname, udata in users.items():
        if udata.get("telegram_chat_id") == chat_id:
            return uname, udata
    return None, None


def create_telegram_link_token(username: str) -> str:
    """Generates a temporary 6-digit link token (valid 10 minutes) for pairing with Telegram."""
    import random
    with TELEGRAM_LINK_LOCK:
        now = time.time()
        # Clean expired tokens (> 600s)
        expired = [t for t, data in TELEGRAM_LINK_TOKENS.items() if now - data.get("created_at", 0) > 600]
        for t in expired:
            del TELEGRAM_LINK_TOKENS[t]

        token = f"DHT-{random.randint(100000, 999999)}"
        TELEGRAM_LINK_TOKENS[token] = {
            "username": username,
            "created_at": now
        }
        return token


def consume_telegram_link_token(token: str, chat_id: int, telegram_username: str = "") -> tuple[bool, str]:
    """Consumes a pairing code and associates the Telegram chat_id with the dHtools username."""
    from routes.auth import load_users, save_users
    clean_token = token.strip()
    if clean_token.startswith("link_"):
        clean_token = clean_token[5:]
    if not clean_token.startswith("DHT-") and clean_token.isdigit():
        clean_token = f"DHT-{clean_token}"

    with TELEGRAM_LINK_LOCK:
        now = time.time()
        info = TELEGRAM_LINK_TOKENS.get(clean_token)
        if not info:
            return False, "El código de vinculación no existe o ya fue utilizado."
        if now - info.get("created_at", 0) > 600:
            del TELEGRAM_LINK_TOKENS[clean_token]
            return False, "El código de vinculación ha expirado. Generá uno nuevo desde la web."

        username = info["username"]
        del TELEGRAM_LINK_TOKENS[clean_token]

    users = load_users()
    if username not in users:
        return False, "Usuario no encontrado en la plataforma."

    # Unlink any existing user associated with this chat_id
    for uname, udata in users.items():
        if udata.get("telegram_chat_id") == chat_id:
            udata.pop("telegram_chat_id", None)
            udata.pop("telegram_username", None)

    users[username]["telegram_chat_id"] = chat_id
    users[username]["telegram_username"] = (telegram_username or "").lstrip("@")
    save_users(users)
    return True, username


def unlink_user_telegram(username: str) -> bool:
    """Unlinks Telegram chat_id and username for a dHtools user."""
    from routes.auth import load_users, save_users
    users = load_users()
    if username in users:
        users[username].pop("telegram_chat_id", None)
        users[username].pop("telegram_username", None)
        save_users(users)
        return True
    return False


def sync_netscape_to_cobalt_json(netscape_path_or_content: str, output_path: str = None) -> dict:
    """Converts Netscape-format cookies (cookies.txt) to the JSON structure required by Cobalt v11."""
    from core.config import COBALT_COOKIES_FILE
    if output_path is None:
        output_path = COBALT_COOKIES_FILE

    content = ""
    if isinstance(netscape_path_or_content, str) and os.path.exists(netscape_path_or_content) and os.path.isfile(netscape_path_or_content):
        try:
            with open(netscape_path_or_content, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except Exception:
            content = ""
    else:
        content = str(netscape_path_or_content or "")

    services = {
        "youtube": {},
        "instagram": {},
        "twitter": {},
        "reddit": {}
    }

    if content.strip():
        for line in content.splitlines():
            line = line.strip()
            if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                continue

            parts = line.split("\t")
            if len(parts) < 7:
                parts = line.split()
                if len(parts) < 7:
                    continue

            domain = parts[0].replace("#HttpOnly_", "").lower()
            name = parts[5].strip()
            val = parts[6].strip()

            target = None
            if any(dom in domain for dom in ("youtube.com", "google.com", "googlevideo.com")):
                target = "youtube"
            elif "instagram.com" in domain:
                target = "instagram"
            elif "twitter.com" in domain or "x.com" in domain:
                target = "twitter"
            elif "reddit.com" in domain:
                target = "reddit"

            if target and name and val:
                services[target][name] = val

    cobalt_data = {}
    for s_name, s_cookies in services.items():
        if s_cookies:
            cookie_str = "; ".join(f"{k}={v}" for k, v in s_cookies.items())
            cobalt_data[s_name] = [cookie_str]

    try:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(cobalt_data, f, indent=2)
    except Exception as e:
        print(f"[!] Error saving cobalt_cookies.json: {e}")

    return cobalt_data


def get_cobalt_cookies_status() -> dict:
    """Returns information about synchronized cookies available for Cobalt."""
    from core.config import COBALT_COOKIES_FILE
    if not os.path.isfile(COBALT_COOKIES_FILE) or os.path.getsize(COBALT_COOKIES_FILE) == 0:
        return {"has_cookies": False, "services": {}, "total_services": 0, "has_youtube_auth": False}

    try:
        with open(COBALT_COOKIES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        services = {}
        for s, arr in data.items():
            if arr and isinstance(arr, list) and len(arr) > 0 and isinstance(arr[0], str):
                count = len(arr[0].split("; "))
                services[s] = count
        has_yt_auth = "youtube" in services and any(k in data["youtube"][0] for k in ("SID=", "LOGIN_INFO=", "HSID=", "__Secure-3PSID="))
        return {
            "has_cookies": len(services) > 0,
            "services": services,
            "total_services": len(services),
            "has_youtube_auth": has_yt_auth
        }
    except Exception:
        return {"has_cookies": False, "services": {}, "total_services": 0, "has_youtube_auth": False}


def has_cobalt_youtube_cookies() -> bool:
    """Checks if Cobalt has at least one authenticated YouTube cookie string synchronized."""
    st = get_cobalt_cookies_status()
    return bool(st.get("has_youtube_auth", False))


def has_cobalt_instagram_cookies() -> bool:
    """Checks if Cobalt has at least one authenticated Instagram cookie string synchronized."""
    st = get_cobalt_cookies_status()
    services = st.get("services", {})
    return bool("instagram" in services and services["instagram"] > 0)



