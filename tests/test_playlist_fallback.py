import os
import shutil
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from core.downloader import extract_with_fallback, YtDlpJobLogger, JOBS, JOBS_LOCK, append_job_log
from core.config import DOWNLOAD_DIR


class TestPlaylistFallback(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.job_id = "test_pl_job_123"
        with JOBS_LOCK:
            JOBS[self.job_id] = {
                "id": self.job_id,
                "status": "queued",
                "logs": [],
                "percent": 0,
                "file_percent": 0,
            }

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)
        with JOBS_LOCK:
            JOBS.pop(self.job_id, None)

    def test_playlist_candidates_exclude_web_music(self):
        """Verifica que para playlists estándar de YouTube, web_music no sea candidato primario."""
        url = "https://www.youtube.com/playlist?list=PLr7vGfvSkIyF6Nn3FOPEdbbGT3d6lVmhc"
        ydl_opts_base = {"quiet": True, "noplaylist": False}

        captured_candidates = []

        with patch("yt_dlp.YoutubeDL") as mock_ydl_cls:
            mock_instance = MagicMock()
            mock_ydl_cls.return_value.__enter__.return_value = mock_instance
            mock_instance.extract_info.return_value = {"id": "test_pl", "entries": []}

            # Simular directorio con archivo para evitar raise de 0 archivos
            job_dir = os.path.join(DOWNLOAD_DIR, self.job_id)
            os.makedirs(job_dir, exist_ok=True)
            dummy_file = os.path.join(job_dir, "test.mp3")
            with open(dummy_file, "w") as f:
                f.write("data")

            try:
                extract_with_fallback(url, ydl_opts_base, download=True, job_id=self.job_id)
            finally:
                shutil.rmtree(job_dir, ignore_errors=True)

            # Verificar que el primer candidato usado no sea web_music
            call_opts = mock_ydl_cls.call_args[0][0]
            player_clients = call_opts.get("extractor_args", {}).get("youtube", {}).get("player_client", [])
            self.assertNotIn("web_music", player_clients)

    def test_music_url_uses_web_music_primary(self):
        """Verifica que playlists de music.youtube.com NO fuercen web_music como primario, y tracks individuales sí lo incluyan como respaldo."""
        pl_url = "https://music.youtube.com/playlist?list=PL12345"
        ydl_opts_base = {"quiet": True, "noplaylist": False}

        with patch("yt_dlp.YoutubeDL") as mock_ydl_cls:
            mock_instance = MagicMock()
            mock_ydl_cls.return_value.__enter__.return_value = mock_instance
            mock_instance.extract_info.return_value = {"id": "music_pl"}

            extract_with_fallback(pl_url, ydl_opts_base, download=False, job_id=self.job_id)

            call_opts = mock_ydl_cls.call_args[0][0]
            player_clients = call_opts.get("extractor_args", {}).get("youtube", {}).get("player_client", [])
            self.assertNotIn("web_music", player_clients)

        # Track individual de music.youtube.com: default primero, luego web_music si falla default
        track_url = "https://music.youtube.com/watch?v=fOT0BUpITw8"
        seen_clients = []

        def track_side_effect(u, download=False):
            if "web_music" not in (seen_clients[-1] if seen_clients else []):
                import yt_dlp
                raise yt_dlp.utils.DownloadError("default client failed")
            return {"id": "fOT0BUpITw8"}

        with patch("yt_dlp.YoutubeDL") as mock_ydl_cls:
            def capture_ydl(opts):
                seen_clients.append(opts.get("extractor_args", {}).get("youtube", {}).get("player_client", []))
                m = MagicMock()
                m.__enter__.return_value = m
                m.extract_info.side_effect = track_side_effect
                return m

            mock_ydl_cls.side_effect = capture_ydl
            extract_with_fallback(track_url, {"quiet": True}, download=False, job_id=self.job_id)
            self.assertEqual(seen_clients[0], [])
            self.assertTrue(any("web_music" in c for c in seen_clients))

    def test_music_browse_vl_normalization_and_fast_abort(self):
        """Verifica normalización de browse/VL y rotación rápida ante errores repetidos de cliente en playlist."""
        from core.downloader import normalize_url, is_pure_playlist_url, _PlaylistClientRetry

        raw_browse = "https://music.youtube.com/browse/VLPLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI"
        self.assertTrue(is_pure_playlist_url(raw_browse))
        self.assertEqual(
            normalize_url(raw_browse),
            "https://www.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI"
        )

        # Fast-fail circuit breaker en YtDlpJobLogger
        job_dir = os.path.join(DOWNLOAD_DIR, self.job_id)
        os.makedirs(job_dir, exist_ok=True)
        try:
            logger = YtDlpJobLogger(self.job_id, job_dir=job_dir, is_playlist=True)
            logger.error("ERROR: [youtube] id1: Requested format is not available.")
            with self.assertRaises(_PlaylistClientRetry):
                logger.error("ERROR: [youtube] id2: Requested format is not available.")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)

    def test_fallback_advances_when_zero_files_produced(self):
        """Verifica que si extract_info retorna dict pero no produce archivos en job_dir, avanza al siguiente candidato."""
        url = "https://www.youtube.com/watch?v=sample123"
        ydl_opts_base = {"quiet": True}

        attempts = []

        def side_effect_extract(u, download=False):
            attempts.append(len(attempts) + 1)
            job_dir = os.path.join(DOWNLOAD_DIR, self.job_id)
            os.makedirs(job_dir, exist_ok=True)
            if len(attempts) == 1:
                # Intento 1: No genera archivos (simula fallo silencioso con ignoreerrors)
                return {"id": "sample123"}
            else:
                # Intento 2: Genera archivo válido
                with open(os.path.join(job_dir, "video.mp4"), "w") as f:
                    f.write("content")
                return {"id": "sample123"}

        with patch("yt_dlp.YoutubeDL") as mock_ydl_cls:
            mock_instance = MagicMock()
            mock_ydl_cls.return_value.__enter__.return_value = mock_instance
            mock_instance.extract_info.side_effect = side_effect_extract

            job_dir = os.path.join(DOWNLOAD_DIR, self.job_id)
            try:
                res = extract_with_fallback(url, ydl_opts_base, download=True, job_id=self.job_id)
                self.assertIsNotNone(res)
                self.assertGreaterEqual(len(attempts), 2, "Debería haber probado el segundo candidato al no hallar archivos")
            finally:
                shutil.rmtree(job_dir, ignore_errors=True)

    def test_ytdlp_job_logger_captures_item_errors(self):
        """Verifica que YtDlpJobLogger capture errores de elementos de la playlist a los logs del job."""
        logger = YtDlpJobLogger(self.job_id)
        logger.error("ERROR: [youtube] p_oH-bEQxNM: Video unavailable. This video is not available")

        with JOBS_LOCK:
            logs = JOBS[self.job_id]["logs"]
            self.assertTrue(any("Aviso en elemento:" in l["text"] for l in logs))
            self.assertTrue(any("Video unavailable" in l["text"] for l in logs))


if __name__ == "__main__":
    unittest.main()
