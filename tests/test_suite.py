"""
Comprehensive unit and integration tests for Ytdaily.
"""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ytdaily.config import Config
from ytdaily.core.downloader import Downloader
from ytdaily.core.scanner import Scanner
from ytdaily.core.sponsorblock import (
    build_video_download_command,
    build_audio_download_command,
    build_playlist_download_command,
)
from ytdaily.core.state import StateManager
from ytdaily.ui.widgets.tables import (
    create_item_table,
    create_summary_table,
    create_history_table,
    create_status_bar,
)
from ytdaily.ui.widgets.playlist_selector import (
    all_playlist_row_indices,
    selected_playlist_indices,
)
from ytdaily.ui.screens.single_download import download_playlist_interactive
from ytdaily.utils.browser import detect_browser, SUPPORTED_BROWSERS
from ytdaily.utils.cache import (
    format_duration,
    format_duration_short,
    DURATION_REGEX,
    DirectoryDurationCache,
)
from ytdaily.utils.system import check_dependencies, get_disk_space_info


class TestYtdailyCore(unittest.TestCase):
    """Test core business logic, configuration, and helpers."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_root = Path(self.temp_dir.name)
        self.config = Config(
            base_video_dir=self.test_root / "Videos",
            base_audio_dir=self.test_root / "Music",
            base_playlist_dir=self.test_root / "Playlists",
            base_podcast_dir=self.test_root / "Podcasts",
            log_dir=self.test_root / "logs",
        )
        self.state = StateManager(self.config)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_duration_helpers(self):
        self.assertEqual(format_duration(0), "00:00")
        self.assertEqual(format_duration(65), "01:05")
        self.assertEqual(format_duration(3665), "01:01:05")
        self.assertEqual(format_duration(-1), "Unknown")
        self.assertEqual(format_duration(None), "Unknown")

        self.assertEqual(format_duration_short(45), "45sec")
        self.assertEqual(format_duration_short(125), "2min 5sec")
        self.assertEqual(format_duration_short(3600), "1hr")
        self.assertEqual(format_duration_short(3660), "1hr 1min")

    def test_duration_regex(self):
        self.assertTrue(DURATION_REGEX.search("YT_feed -28hr 17min"))
        self.assertTrue(DURATION_REGEX.search("My Channel -45sec"))
        self.assertTrue(DURATION_REGEX.search("Music -2.5hr"))
        self.assertFalse(DURATION_REGEX.search("Regular Video Title"))

    def test_config_validation(self):
        cfg = Config(
            max_resolution="9999",
            max_parallel_downloads=99,
            browser="nonexistent_browser",
            log_dir=self.test_root / "logs2",
        )
        issues = cfg.validate()
        self.assertTrue(len(issues) > 0)
        self.assertEqual(cfg.max_resolution, "720")
        self.assertEqual(cfg.max_parallel_downloads, 3)
        self.assertEqual(cfg.browser, "auto")

    def test_state_manager_operations(self):
        self.state.channels["testchan"] = "Test Channel"
        self.state.playlists["https://youtube.com/playlist?list=123"] = "Test Playlist"
        self.state.save_config()

        # Reload state in fresh instance
        new_state = StateManager(self.config)
        self.assertIn("testchan", new_state.channels)
        self.assertEqual(new_state.channels["testchan"], "Test Channel")
        self.assertIn("https://youtube.com/playlist?list=123", new_state.playlists)

        # Video history tracking
        video_data = {"id": "vid123", "title": "Great Video", "url": "https://youtube.com/watch?v=vid123"}
        self.assertFalse(new_state.is_video_downloaded("testchan", "vid123"))
        new_state.update_channel_history("testchan", video_data)
        self.assertTrue(new_state.is_video_downloaded("testchan", "vid123"))

        # Resume state operations
        new_state.update_resume_state("video", "vid123", {"progress": 45})
        resume = new_state.get_resume_state("video", "vid123")
        self.assertIsNotNone(resume)
        self.assertEqual(resume["progress"], 45)
        new_state.clear_resume_state("video", "vid123")
        self.assertIsNone(new_state.get_resume_state("video", "vid123"))

        # Query all downloaded videos
        history_list = new_state.get_all_downloaded_videos(query="Great")
        self.assertEqual(len(history_list), 1)
        self.assertEqual(history_list[0]["title"], "Great Video")

    def test_sponsorblock_command_generation(self):
        video_cmd = build_video_download_command(
            self.config,
            "https://youtube.com/watch?v=12345",
            self.config.current_video_dir,
            skip_subs=False,
            resume=True,
        )
        self.assertIn("yt-dlp", video_cmd)
        self.assertIn("--sponsorblock-remove", video_cmd)
        self.assertIn("--continue", video_cmd)
        self.assertIn("--embed-subs", video_cmd)

        audio_cmd = build_audio_download_command(
            self.config,
            "https://youtube.com/watch?v=12345",
            self.config.current_audio_dir,
            resume=False,
        )
        self.assertIn("--extract-audio", audio_cmd)
        self.assertIn("--audio-format", audio_cmd)
        self.assertIn("mp3", audio_cmd)
        self.assertIn("--no-continue", audio_cmd)

        playlist_cmd, _ = build_playlist_download_command(
            self.config,
            "https://youtube.com/playlist?list=12345",
            "Test Playlist",
            playlist_items=[3, 1, 3],
        )
        selected_index = playlist_cmd.index("--playlist-items")
        self.assertEqual(playlist_cmd[selected_index + 1], "1,3")

    def test_cookie_fallback_arguments(self):
        cfg = Config(
            base_video_dir=self.test_root / "Videos",
            base_audio_dir=self.test_root / "Music",
            base_playlist_dir=self.test_root / "Playlists",
            base_podcast_dir=self.test_root / "Podcasts",
            log_dir=self.test_root / "logs_cookie",
            browser="firefox",
        )
        yt_url = "https://youtube.com/watch?v=12345"
        self.assertIn("--cookies-from-browser", cfg.get_cookie_args_for_url(yt_url))
        self.assertEqual(cfg.get_cookie_args_for_url(yt_url, allow_cookies=False), [])

        anon_cmd = build_audio_download_command(
            cfg, yt_url, cfg.current_audio_dir, allow_cookies=False,
        )
        self.assertNotIn("--cookies-from-browser", anon_cmd)

        self.assertTrue(Downloader._should_retry_anonymously("ERROR: Requested format is not available"))
        self.assertTrue(Downloader._should_retry_anonymously("ERROR: No video formats found!"))
        self.assertTrue(Downloader._should_retry_anonymously("ERROR: NLwy0KCpJIs: The page needs to be reloaded."))
        self.assertFalse(Downloader._should_retry_anonymously("network error"))

    def test_multi_platform_command_generation(self):
        non_yt_urls = [
            "https://www.tiktok.com/@user/video/1234567890",
            "https://www.facebook.com/watch/?v=1234567890",
            "https://www.instagram.com/reel/1234567890",
            "https://twitter.com/user/status/1234567890",
            "https://x.com/user/status/1234567890",
        ]
        for url in non_yt_urls:
            cmd = build_video_download_command(
                self.config,
                url,
                self.config.current_video_dir,
                skip_subs=True,
                resume=False,
            )
            self.assertIn("yt-dlp", cmd)
            self.assertNotIn("--sponsorblock-remove", cmd)
            fmt_arg = cmd[cmd.index("-f") + 1]
            self.assertTrue(fmt_arg.endswith("/bestvideo+bestaudio/best"))
            self.assertEqual(cmd[-1], url)

    def test_scanner_preserves_multi_platform_video_info(self):
        scanner = Scanner(self.config, self.state)
        self.assertFalse(scanner.check_subtitles_available("https://twitter.com/user/status/123"))

        sample_meta = (
            '{"id": "78910", "title": "Media Post", "uploader": "content_creator", '
            '"duration": 42, "webpage_url": "https://www.instagram.com/reel/78910/"}'
        )
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = sample_meta
            info = scanner.get_video_info("https://www.instagram.com/reel/78910/")
            self.assertIsNotNone(info)
            self.assertEqual(info["url"], "https://www.instagram.com/reel/78910/")
            self.assertEqual(info["id"], "78910")
            self.assertEqual(info["title"], "Media Post")
            self.assertEqual(info["uploader"], "content_creator")

    def test_playlist_selection_uses_playlist_positions(self):
        videos = [
            {"title": "One", "playlist_index": 1},
            {"title": "Three", "playlist_index": 3},
        ]
        self.assertEqual(selected_playlist_indices(videos, {2}), [3])

    def test_playlist_selector_all_rows_supports_include_or_exclude_workflows(self):
        videos = [
            {"title": "One", "playlist_index": 1},
            {"title": "Three", "playlist_index": 3},
            {"title": "Four", "playlist_index": 4},
        ]
        all_rows = all_playlist_row_indices(videos)

        # "All" gives an exclusion workflow; clearing it supports explicit inclusion.
        self.assertEqual(all_rows, {1, 2, 3})
        self.assertEqual(selected_playlist_indices(videos, all_rows - {2}), [1, 4])
        self.assertEqual(selected_playlist_indices(videos, {2}), [3])

    def test_interactive_playlist_uses_the_selector_before_downloading(self):
        class PlaylistScanner:
            def get_playlist_info(self, url):
                return {"title": "Sample playlist", "uploader": "Creator", "video_count": 3}

            def get_playlist_videos(self, url, name, video_count):
                self.request = (url, name, video_count)
                return [
                    {"title": "One", "playlist_index": 1},
                    {"title": "Two", "playlist_index": 2},
                    {"title": "Three", "playlist_index": 3},
                ]

        class PlaylistDownloader:
            def download_playlist(self, url, download_type, playlist_items):
                self.request = (url, download_type, playlist_items)
                return True, Path("/tmp/playlist")

        scanner = PlaylistScanner()
        downloader = PlaylistDownloader()
        url = "https://www.youtube.com/playlist?list=example"
        with (
            patch("ytdaily.ui.screens.single_download.ask_string", side_effect=[url, ""]),
            patch("ytdaily.ui.screens.single_download.ask_choice", return_value="1"),
            patch("ytdaily.ui.screens.single_download.ask_confirm") as confirm,
            patch("ytdaily.ui.screens.single_download.select_playlist_videos", return_value=[1, 3]),
        ):
            download_playlist_interactive(downloader, scanner, self.config)

        self.assertEqual(scanner.request, (url, "Sample playlist", 3))
        self.assertEqual(downloader.request, (url, "video", [1, 3]))
        confirm.assert_not_called()

    def test_downloader_progress_parser(self):
        scanner = Scanner(self.config, self.state)
        downloader = Downloader(self.config, self.state, scanner)

        dl_line = "[download]  45.2% of ~  12.50MiB at    1.20MiB/s ETA 00:05"
        parsed = downloader.parse_progress(dl_line)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["type"], "download")
        self.assertEqual(parsed["percent"], "45.2")
        self.assertEqual(parsed["eta"], "00:05")

        playlist_line = "[download] Downloading item 3 of 10"
        parsed_pl = downloader.parse_progress(playlist_line)
        self.assertIsNotNone(parsed_pl)
        self.assertEqual(parsed_pl["type"], "playlist_progress")
        self.assertEqual(parsed_pl["current"], "3")
        self.assertEqual(parsed_pl["total"], "10")

    def test_ui_table_builders(self):
        items = {"mreflow": "Matt Wolfe", "mkbhd": "Marques Brownlee"}
        item_table = create_item_table("Channels", items, item_type="Channel")
        self.assertEqual(item_table.row_count, 2)

        summary_table = create_summary_table(5, 12.5)
        self.assertEqual(summary_table.row_count, 3)

        status_bar = create_status_bar(self.config, self.state)
        self.assertIsNotNone(status_bar)

    def test_system_and_browser(self):
        ok, missing = check_dependencies()
        self.assertTrue(
            ok,
            f"Missing external dependencies: {', '.join(missing)}",
        )

        disk_info = get_disk_space_info(self.test_root)
        self.assertIn("total_gb", disk_info)
        self.assertIn("free_gb", disk_info)

        browser = detect_browser()
        self.assertIsInstance(browser, str)


class TestBracketTitleGlobSafety(unittest.TestCase):
    """Brackets in YouTube titles are glob metacharacters and must be escaped."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_root = Path(self.temp_dir.name)
        self.config = Config(
            base_video_dir=self.test_root / "Videos",
            base_audio_dir=self.test_root / "Music",
            base_playlist_dir=self.test_root / "Playlists",
            base_podcast_dir=self.test_root / "Podcasts",
            log_dir=self.test_root / "logs",
        )
        self.state = StateManager(self.config)
        self.scanner = Scanner(self.config, self.state)
        self.downloader = Downloader(self.config, self.state, self.scanner)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_cleanup_subtitle_files_removes_only_this_videos_subtitles(self):
        video_dir = self.config.current_video_dir
        video_dir.mkdir(parents=True, exist_ok=True)

        target = video_dir / "Launch [Official] Video.en.srt"
        other = video_dir / "Other Channel.en.srt"
        target.write_text("[Script Info]", encoding="utf-8")
        other.write_text("[Script Info]", encoding="utf-8")
        old_time = time.time() - 2 * 86400
        os.utime(other, (old_time, old_time))

        self.downloader.cleanup_subtitle_files("Launch [Official] Video")

        self.assertFalse(target.exists(), "Expected this video's subtitle file to be removed")
        self.assertTrue(other.exists(), "Subtitle files owned by other videos must not be removed")

    def test_check_existing_download_matches_bracketed_titles(self):
        video_dir = self.config.current_video_dir
        video_dir.mkdir(parents=True, exist_ok=True)
        (video_dir / "Launch [Official] Video.mp4").write_bytes(b"x" * (1024 * 1024 + 1))
        (video_dir / "Plain Video.mp4").write_bytes(b"x" * (1024 * 1024 + 1))

        can_resume, percent = self.downloader.check_existing_download(
            {"id": "abc", "title": "Launch [Official] Video"}, "video"
        )
        self.assertEqual((can_resume, percent), (True, 50))

        can_resume, percent = self.downloader.check_existing_download({"id": "abc", "title": "Plain Video"}, "video")
        self.assertEqual((can_resume, percent), (True, 50))

    def test_anonymous_fallback_survives_subtitle_retry(self):
        self.config.browser = "firefox"
        video = {
            "id": "abc",
            "url": "https://www.youtube.com/watch?v=abc",
            "title": "Banned Book Breakdown #1: Animal Farm",
        }
        attempts = []

        def fake_execute(cmd, *args, **kwargs):
            attempts.append(cmd)
            if len(attempts) == 1:
                return False, "abc", "ERROR: Requested format is not available"
            if len(attempts) == 2:
                return False, "abc", "ERROR: Unable to download subtitles: HTTP Error 429"
            return True, "abc", ""

        with patch.object(self.downloader.scanner, "check_subtitles_available", return_value=True), \
                patch.object(self.downloader, "_execute_download", side_effect=fake_execute), \
                patch.object(self.downloader, "_save_download_success"):
            ok, _ = self.downloader.download_video(video, "Desi Philosopher", show_console=False)

        self.assertTrue(ok)
        self.assertEqual(len(attempts), 3)
        self.assertIn("--cookies-from-browser", attempts[0])
        self.assertNotIn("--cookies-from-browser", attempts[1])
        self.assertNotIn("--cookies-from-browser", attempts[2])
        self.assertIn("--embed-subs", attempts[1])
        self.assertNotIn("--embed-subs", attempts[2])


class TestCorruptedStateFileRecovery(unittest.TestCase):
    """Corrupted (non-dict) JSON state files must reset to defaults instead of poisoning state."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_root = Path(self.temp_dir.name)
        self.config = Config(
            base_video_dir=self.test_root / "Videos",
            base_audio_dir=self.test_root / "Music",
            base_playlist_dir=self.test_root / "Playlists",
            base_podcast_dir=self.test_root / "Podcasts",
            log_dir=self.test_root / "logs",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def _corrupt(self, attr: str):
        path = getattr(self.config, attr)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[1, 2, 3]", encoding="utf-8")

    def test_corrupted_channel_history_resets_to_empty(self):
        self._corrupt("channel_history_path")
        new_state = StateManager(self.config)
        self.assertIsInstance(new_state.channel_history, dict)
        self.assertFalse(new_state.is_video_downloaded("chan", "vid"))

    def test_corrupted_resume_state_resets_to_empty(self):
        self._corrupt("resume_state_path")
        new_state = StateManager(self.config)
        self.assertIsInstance(new_state.resume_state, dict)
        self.assertIsNone(new_state.get_resume_state("video", "vid"))

    def test_corrupted_download_history_resets_to_empty(self):
        self._corrupt("download_log_path")
        new_state = StateManager(self.config)
        self.assertIsInstance(new_state.download_history, dict)


if __name__ == "__main__":
    unittest.main()
