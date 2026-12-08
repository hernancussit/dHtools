import unittest
from unittest.mock import patch, MagicMock
from app import app
from core.downloader import search_youtube, search_deezer, search_soundcloud, search_media, format_views


class TestSearchApi(unittest.TestCase):
    """
    Suite de pruebas para el Buscador Multimedia Integrado (Roadmap v2.0.0):
    - Validaciones de entrada y límites.
    - Extracción y mapeo de YouTube, Deezer y SoundCloud.
    - Combinación multicanal inteligente.
    - Endpoint REST /api/search y autenticación.
    """

    def setUp(self):
        self.app = app
        self.client = self.app.test_client()

    def _login(self, username="admin", role="admin"):
        with self.client.session_transaction() as sess:
            sess["username"] = username
            sess["user_id"] = username
            sess["role"] = role

    # ==================== 1. FORMATO DE VISTAS ====================
    def test_format_views(self):
        self.assertIsNone(format_views(None))
        self.assertIsNone(format_views(0))
        self.assertEqual(format_views(500), "500 vistas")
        self.assertEqual(format_views(1500), "1.5K vistas")
        self.assertEqual(format_views(2500000), "2.5M vistas")
        self.assertEqual(format_views(1200000000), "1.2B vistas")

    # ==================== 2. AUTENTICACIÓN Y VALIDACIONES ====================
    def test_search_unauthenticated_returns_401(self):
        res = self.client.get("/api/search?q=coldplay")
        self.assertEqual(res.status_code, 401)
        self.assertIn("error", res.get_json())

    def test_search_missing_query_returns_400(self):
        self._login()
        res = self.client.get("/api/search")
        self.assertEqual(res.status_code, 400)
        self.assertIn("término de búsqueda", res.get_json()["error"])

    def test_search_empty_query_returns_400(self):
        self._login()
        res = self.client.get("/api/search?q=   ")
        self.assertEqual(res.status_code, 400)
        self.assertIn("término de búsqueda", res.get_json()["error"])

    def test_search_query_too_long_returns_400(self):
        self._login()
        long_q = "a" * 257
        res = self.client.get(f"/api/search?q={long_q}")
        self.assertEqual(res.status_code, 400)
        self.assertIn("demasiado extenso", res.get_json()["error"])

    # ==================== 3. EXTRACCIÓN Y MAPEO ====================
    @patch("yt_dlp.YoutubeDL")
    def test_search_youtube_extractor(self, mock_ydl_cls):
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = {
            "entries": [
                {
                    "id": "dQw4w9WgXcQ",
                    "title": "Rick Astley - Never Gonna Give You Up",
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "uploader": "Rick Astley",
                    "duration": 213,
                    "view_count": 1400000000,
                    "thumbnails": [{"url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"}]
                }
            ]
        }
        mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

        items = search_youtube("rick astley", limit=1)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["id"], "dQw4w9WgXcQ")
        self.assertEqual(item["title"], "Rick Astley - Never Gonna Give You Up")
        self.assertEqual(item["duration_formatted"], "03:33")
        self.assertEqual(item["platform"], "youtube")
        self.assertEqual(item["views_formatted"], "1.4B vistas")

    @patch("requests.get")
    def test_search_deezer_extractor(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "data": [
                {
                    "id": 12345,
                    "title": "Fix You",
                    "artist": {"name": "Coldplay"},
                    "album": {"title": "X&Y", "cover_medium": "https://e-cdns-images.dzcdn.net/cover.jpg"},
                    "duration": 295,
                    "link": "https://www.deezer.com/track/12345",
                    "preview": "https://cdnt-preview.dzcdn.net/sample.mp3"
                }
            ]
        }
        mock_get.return_value = mock_resp

        items = search_deezer("coldplay fix you", limit=1)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["id"], "12345")
        self.assertEqual(item["title"], "Coldplay - Fix You")
        self.assertEqual(item["artist"], "Coldplay")
        self.assertEqual(item["album"], "X&Y")
        self.assertEqual(item["duration_formatted"], "04:55")
        self.assertEqual(item["platform"], "deezer")
        self.assertEqual(item["preview_url"], "https://cdnt-preview.dzcdn.net/sample.mp3")

    @patch("yt_dlp.YoutubeDL")
    def test_search_soundcloud_extractor(self, mock_ydl_cls):
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = {
            "entries": [
                {
                    "id": 999,
                    "title": "Remix Track",
                    "url": "https://soundcloud.com/artist/remix",
                    "uploader": "DJ Producer",
                    "duration": 180,
                    "thumbnails": [{"url": "https://i1.sndcdn.com/artworks.jpg"}]
                }
            ]
        }
        mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

        items = search_soundcloud("remix", limit=1)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["platform"], "soundcloud")
        self.assertEqual(item["title"], "Remix Track")

    @patch("core.downloader.search_youtube")
    @patch("core.downloader.search_deezer")
    def test_search_media_router(self, mock_dz, mock_yt):
        mock_yt.return_value = [{"id": "yt1", "platform": "youtube"}, {"id": "yt2", "platform": "youtube"}]
        mock_dz.return_value = [{"id": "dz1", "platform": "deezer"}, {"id": "dz2", "platform": "deezer"}]

        # Canal combinado
        res_all = search_media("query", platform="all", limit=4)
        self.assertEqual(len(res_all), 4)
        # Intercalado
        self.assertEqual(res_all[0]["platform"], "youtube")
        self.assertEqual(res_all[1]["platform"], "deezer")
        self.assertEqual(res_all[2]["platform"], "youtube")
        self.assertEqual(res_all[3]["platform"], "deezer")

    # ==================== 4. ENDPOINT HTTP /api/search ====================
    @patch("routes.api.search_media")
    def test_api_media_search_endpoint(self, mock_search):
        mock_search.return_value = [
            {"id": "v1", "title": "Result 1", "platform": "youtube"},
            {"id": "v2", "title": "Result 2", "platform": "deezer"},
        ]
        self._login()

        res = self.client.get("/api/search?q=dua+lipa&platform=all&limit=5")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["query"], "dua lipa")
        self.assertEqual(data["platform"], "all")
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["results"]), 2)
        mock_search.assert_called_with("dua lipa", platform="all", limit=5)

    @patch("routes.api.search_media", side_effect=Exception("Timeout en servicio de búsqueda"))
    def test_api_media_search_error_handling(self, mock_search):
        self._login()
        res = self.client.get("/api/search?q=test")
        self.assertEqual(res.status_code, 500)
        data = res.get_json()
        self.assertIn("Fallo al buscar multimedia", data["error"])

    # ==================== 5. COMPONENTES UI DE PREVISUALIZACIÓN INTERACTIVA ====================
    def test_search_preview_modal_present_in_ui(self):
        self._login()
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        # Modal y contenedores del reproductor interactivo
        self.assertIn('id="searchPreviewModal"', html)
        self.assertIn('id="previewPlayerContainer"', html)
        self.assertIn('id="previewPlatformBadge"', html)
        self.assertIn('id="previewActionsBar"', html)
        # Funciones de control interactivo (adelantar/retroceder y reproducción)
        self.assertIn('openSearchPreview', html)
        self.assertIn('closeSearchPreview', html)
        self.assertIn('skipPreviewAudio', html)
        self.assertIn('seekPreviewAudio', html)
        # Botones de Audio en buscador deben enviar audio_320 en lugar de best
        self.assertIn("quickDownloadFromSearch('${safeUrl}', 'audio_320', 'audio')", html)
        self.assertNotIn("quickDownloadFromSearch('${safeUrl}', 'best', 'audio')", html)

    # ==================== 6. DESCARGA DE AUDIO MP3 320KBPS DESDE BUSCADOR ====================
    def test_normalize_audio_params(self):
        from core.utils import normalize_audio_params
        self.assertEqual(normalize_audio_params("best", "audio", "mp4"), ("audio_320", "mp3"))
        self.assertEqual(normalize_audio_params("audio_320", "", "mp4"), ("audio_320", "mp3"))
        self.assertEqual(normalize_audio_params("flac", "audio", "mp4"), ("flac", "flac"))
        self.assertEqual(normalize_audio_params("720p", "video", "mp4"), ("720p", "mp4"))

    @patch("routes.api.enqueue_job")
    @patch("routes.api.validate_media_url", return_value=True)
    def test_api_download_audio_format_type_forces_mp3_320(self, mock_val, mock_enq):
        self._login()
        res = self.client.post("/api/download", json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "quality": "best",
            "format_type": "audio",
            "playlist": False
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(mock_enq.called)
        job_spec = mock_enq.call_args[0][1]
        self.assertEqual(job_spec["quality"], "audio_320")
        self.assertEqual(job_spec["video_format"], "mp3")

    @patch("core.downloader.sync_to_cloud")
    @patch("core.downloader.record_download_meta")
    @patch("core.downloader.subprocess.run")
    @patch("core.downloader.requests.get")
    @patch("core.downloader.requests.post")
    def test_cobalt_audio_320_transcodes_non_mp3_stream_to_mp3(self, mock_post, mock_get, mock_subproc, mock_meta, mock_sync):
        import os
        from core.downloader import run_download_cobalt, JOBS, JOBS_LOCK
        from core.config import DOWNLOAD_DIR

        job_id = "test_cobalt_mp3_320"
        with JOBS_LOCK:
            JOBS[job_id] = {"id": job_id, "status": "queued", "logs": []}

        mock_post_resp = MagicMock()
        mock_post_resp.json.return_value = {"status": "tunnel", "url": "https://cdn.example.com/audio.m4a"}
        mock_post.return_value = mock_post_resp

        mock_get_resp = MagicMock()
        mock_get_resp.__enter__.return_value = mock_get_resp
        mock_get_resp.headers = {"Content-Type": "audio/mp4", "Content-Length": "4"}
        mock_get_resp.iter_content.return_value = [b"fake"]
        mock_get.return_value = mock_get_resp

        def fake_ffmpeg(cmd, **kwargs):
            out_mp3 = cmd[-1]
            with open(out_mp3, "wb") as f:
                f.write(b"ID3fake_mp3_320")
            m = MagicMock()
            m.returncode = 0
            return m

        mock_subproc.side_effect = fake_ffmpeg

        final_path = os.path.join(DOWNLOAD_DIR, f"{job_id}_Cancion_Test.mp3")
        try:
            run_download_cobalt(job_id, "https://soundcloud.com/artist/track", "audio_320", video_title="Cancion Test")
            self.assertTrue(mock_subproc.called)
            ffmpeg_cmd = mock_subproc.call_args[0][0]
            self.assertIn("libmp3lame", ffmpeg_cmd)
            self.assertIn("320k", ffmpeg_cmd)
            with JOBS_LOCK:
                self.assertEqual(JOBS[job_id]["status"], "finished")
                self.assertTrue(JOBS[job_id]["filename"].endswith(".mp3"))
        finally:
            with JOBS_LOCK:
                JOBS.pop(job_id, None)
            if os.path.exists(final_path):
                os.remove(final_path)


if __name__ == "__main__":
    unittest.main()

