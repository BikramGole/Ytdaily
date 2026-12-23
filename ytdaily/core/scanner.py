"""
YouTube channel and playlist scanner with video gap detection.
"""

import json
import logging
import re
import subprocess
import time
from typing import Dict, Any, List, Optional, Tuple
from rich.tree import Tree
from ytdaily.config import Config
from ytdaily.core.state import StateManager
from ytdaily.theme import console
from ytdaily.utils.cache import format_duration


class Scanner:
    """Scans YouTube channels and playlists for new content."""

    def __init__(self, config: Config, state: StateManager, logger: Optional[logging.Logger] = None):
        self.config = config
        self.state = state
        self.logger = logger or logging.getLogger("ytdaily")
        self.last_query_error: str = ""

    def _run_yt_dlp(
        self,
        cmd: List[str],
        timeout: int,
        check: bool = False,
    ) -> subprocess.CompletedProcess:
        """Run yt-dlp, retrying transient network errors and falling back to IPv4."""
        attempts = [
            list(cmd),
            list(cmd[:1]) + ["--force-ipv4"] + list(cmd[1:]),
        ]
        last_result: Optional[subprocess.CompletedProcess] = None
        last_error: Optional[Exception] = None
        for attempt_cmd in attempts:
            if "--socket-timeout" not in attempt_cmd:
                attempt_cmd = attempt_cmd[:1] + ["--socket-timeout", "15"] + attempt_cmd[1:]
            for retry in range(2):
                try:
                    result = subprocess.run(
                        attempt_cmd,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        check=check,
                    )
                except subprocess.TimeoutExpired as exc:
                    last_error = exc
                    self.logger.warning("⚠️ yt-dlp query timed out, retrying with --force-ipv4...")
                    break
                except subprocess.CalledProcessError as exc:
                    last_error = exc
                    if not self._is_transient_error(f"{exc.stderr or ''}{exc.stdout or ''}"):
                        raise
                    self.logger.warning("⚠️ yt-dlp hit a transient network error, retrying...")
                    time.sleep(1)
                    continue

                last_result = result
                if result.returncode == 0:
                    return result
                if not self._is_transient_error(f"{result.stderr or ''}{result.stdout or ''}"):
                    return result
                last_error = None
                self.logger.warning("⚠️ yt-dlp hit a transient network error, retrying...")
                time.sleep(1)

        if last_result is not None and not check:
            return last_result
        if last_error is not None:
            raise last_error
        raise RuntimeError("yt-dlp query failed without producing a result")

    @staticmethod
    def _is_transient_error(text: str) -> bool:
        """Detect retryable DNS/connection failures in yt-dlp output."""
        lowered = text.lower()
        markers = (
            "temporary failure in name resolution",
            "failed to resolve",
            "name or service not known",
            "nodename nor servname",
            "connection reset",
            "connection refused",
            "connection aborted",
            "timed out",
        )
        return any(marker in lowered for marker in markers)

    @staticmethod
    def _youtube_tab_args(url: str) -> List[str]:
        """Skip the youtube:tab auth pre-check for YouTube URLs.

        YouTube intermittently serves bot-check/login pages instead of the
        playlist webpage, which makes yt-dlp abort public playlist queries with
        'Playlists that require authentication may not extract correctly...'.
        Passing ``youtubetab:skip=authcheck`` skips that pre-check so public
        playlists still extract.
        """
        if re.search(r'(?:youtube\.com|youtu\.be)', url, re.IGNORECASE):
            return ["--extractor-args", "youtubetab:skip=authcheck"]
        return []

    def get_all_recent_videos(
        self,
        url: str,
        source_name: str,
        max_videos: Optional[int] = 100,
        silent: bool = False,
    ) -> List[Dict[str, Any]]:
        """Get recent videos from a channel or playlist URL."""
        videos = []
        for attempt in range(self.config.max_retries):
            try:
                cmd = [
                    "yt-dlp",
                    "--flat-playlist",
                    "--dump-json",
                    "--no-warnings",
                        *self.config.get_cookie_args_for_url(url),
                        *self.config.get_network_args(),
                        *self._youtube_tab_args(url),
                        url,
                ]
                if max_videos is not None:
                    cmd[2:2] = ["--playlist-items", f"1-{max_videos}"]

                result = self._run_yt_dlp(
                    cmd,
                    timeout=self.config.query_timeout * 2,
                    check=True,
                )

                if result.stdout.strip():
                    for position, line in enumerate(result.stdout.strip().split("\n"), start=1):
                        if not line.strip():
                            continue
                        try:
                            data = json.loads(line)
                            video_id = str(data.get("id", "unknown"))
                            title = data.get("title") or data.get("description") or f"Item {position}"
                            uploader = data.get("uploader") or data.get("channel") or data.get("creator") or source_name

                            duration = data.get("duration", 0)
                            if not duration:
                                duration = data.get("average_duration", 0)
                            if not duration:
                                duration = 0

                            entry_url = data.get("url") or data.get("webpage_url")
                            if not entry_url or not str(entry_url).startswith("http"):
                                if "youtube" in url or "youtu.be" in url:
                                    entry_url = f"https://www.youtube.com/watch?v={video_id}"
                                else:
                                    entry_url = url

                            videos.append({
                                "id": video_id,
                                "title": title,
                                "url": entry_url,
                                "uploader": uploader,
                                "duration": duration,
                                "duration_formatted": format_duration(duration),
                                "playlist_index": data.get("playlist_index") or position,
                            })
                        except json.JSONDecodeError:
                            continue

                    return videos

                return []

            except subprocess.TimeoutExpired:
                self.logger.warning(f"⚠️ Query timeout for {source_name} (attempt {attempt + 1})")
                if attempt < self.config.max_retries - 1:
                    time.sleep(self.config.retry_delay)
                continue

            except subprocess.CalledProcessError as e:
                error_msg = e.stderr.strip() if e.stderr else "Unknown error"
                self.logger.error(f"❌ Query command failed for {source_name}: {error_msg}")
                if attempt == self.config.max_retries - 1:
                    return self._fallback_recent_videos(url, source_name, max_videos, silent)
                time.sleep(self.config.retry_delay)
                continue

            except Exception as e:
                self.logger.error(f"❌ Query error for {source_name}: {e}")
                if attempt < self.config.max_retries - 1:
                    time.sleep(self.config.retry_delay)
                continue

        return []

    def _fallback_recent_videos(
        self,
        url: str,
        source_name: str,
        limit: Optional[int],
        silent: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fallback query when flat playlist fails."""
        try:
            self.logger.info(f"🔄 Trying fallback query for {source_name}")
            videos = []
            # A full flat-playlist query can fail without reporting its length. Keep
            # the legacy fallback bounded in that uncommon case.
            fallback_limit = limit if limit is not None else 100
            max_videos = fallback_limit if self.state.is_first_run() else min(fallback_limit, 50)
            for i in range(1, max_videos + 1):
                try:
                    cmd = [
                        "yt-dlp",
                        "--flat-playlist",
                        "--playlist-items", str(i),
                        "--print", "%(id)s\t%(title)s\t%(uploader)s\t%(duration)s",
                        "--no-warnings",
                        *self.config.get_cookie_args_for_url(url),
                            *self.config.get_network_args(),
                            *self._youtube_tab_args(url),
                    ]
                    result = self._run_yt_dlp(
                        cmd,
                        timeout=30,
                        check=False,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        parts = result.stdout.strip().split("\t")
                        if len(parts) >= 2:
                            video_id = parts[0]
                            title = parts[1] if len(parts) > 1 else "Unknown"
                            uploader = parts[2] if len(parts) > 2 else source_name
                            duration_str = parts[3] if len(parts) > 3 else "0"
                            try:
                                duration = int(duration_str) if duration_str.isdigit() else 0
                            except (ValueError, TypeError):
                                duration = 0

                            entry_url = f"https://www.youtube.com/watch?v={video_id}" if ("youtube" in url or "youtu.be" in url) else url
                            videos.append({
                                "id": str(video_id),
                                "title": title,
                                "url": entry_url,
                                "uploader": uploader,
                                "duration": duration,
                                "duration_formatted": format_duration(duration),
                                "playlist_index": i,
                            })
                except Exception as e:
                    self.logger.warning(f"⚠️ Fallback video {i} failed for {source_name}: {e}")
                    break

            return videos
        except Exception as e:
            self.logger.error(f"❌ Fallback query failed for {source_name}: {e}")
            return []

    def get_video_info(self, video_url: str) -> Optional[Dict[str, Any]]:
        """Fetch metadata for a single video (used for live preview before download).

        YouTube occasionally hides every format from an authenticated session
        (the SABR-only experiment). When the cookie-backed query fails, retry
        anonymously before giving up so public videos still resolve.
        """
        use_cookies = bool(self.config.get_cookie_args_for_url(video_url))
        cookie_attempts = [True, False] if use_cookies else [False]
        self.last_query_error = ""

        for allow_cookies in cookie_attempts:
            try:
                cmd = [
                    "yt-dlp",
                    "--dump-json",
                    "--no-playlist",
                    "--no-warnings",
                    *self.config.get_cookie_args_for_url(video_url, allow_cookies=allow_cookies),
                    *self.config.get_network_args(),
                    video_url,
                ]
                result = self._run_yt_dlp(cmd, timeout=30, check=False)
                if result.returncode == 0 and result.stdout.strip():
                    data = json.loads(result.stdout.strip().split("\n")[0])
                    return self._build_video_info(data, video_url)

                detail = (result.stderr or result.stdout or "").strip().splitlines()
                self.last_query_error = detail[-1][:300] if detail else f"yt-dlp exited with code {result.returncode}"
                self.logger.warning(f"⚠️ Could not fetch video info for {video_url}: {self.last_query_error}")
            except subprocess.TimeoutExpired:
                self.last_query_error = "Query timed out after 30 seconds"
                self.logger.warning(f"⚠️ Could not fetch video info for {video_url}: {self.last_query_error}")
            except Exception as e:
                self.last_query_error = str(e)[:300]
                self.logger.warning(f"⚠️ Could not fetch video info for {video_url}: {e}")

            if allow_cookies and len(cookie_attempts) > 1:
                self.logger.info(f"🔄 Retrying video info without cookies for {video_url}")

        return None

    def _build_video_info(self, data: Dict[str, Any], video_url: str) -> Dict[str, Any]:
        """Normalize yt-dlp metadata into the preview/download info shape."""
        duration = data.get("duration") or data.get("duration_seconds") or 0
        if not duration:
            duration = self._probe_duration(data)
        description = (data.get("description") or "").strip()
        title = (data.get("title") or "").strip()
        generic_title = re.match(
            r"^(?:video|reel|post|photo|instagram video|instagram reel)\s+by\s+",
            title,
            re.IGNORECASE,
        )
        if (not title or generic_title) and description:
            caption = next((line.strip() for line in description.splitlines() if line.strip()), "")
            if caption:
                title = caption
        if not title:
            title = f"Video {data.get('id', '')}"
        if len(title) > 120:
            title = title[:117].rstrip() + "…"
        uploader = data.get("uploader") or data.get("channel") or data.get("creator") or data.get("uploader_id") or "Unknown"
        resolved_url = data.get("webpage_url") or data.get("url") or video_url
        return {
            "id": str(data.get("id", "")),
            "title": title,
            "description": description,
            "uploader": uploader,
            "duration": duration,
            "duration_formatted": format_duration(duration) if duration else "Unknown",
            "thumbnail": data.get("thumbnail") or (data.get("thumbnails")[-1].get("url") if data.get("thumbnails") else ""),
            "view_count": data.get("view_count", 0),
            "upload_date": data.get("upload_date", ""),
            "url": resolved_url,
        }

    def _probe_duration(self, data: Dict[str, Any]) -> int:
        """Best-effort duration via ffprobe for extractors that omit it (e.g. Instagram)."""
        formats = data.get("requested_formats") or data.get("formats") or []
        stream_url = ""
        for fmt in formats:
            if fmt.get("vcodec") not in (None, "none") and fmt.get("url"):
                stream_url = fmt["url"]
                break
        if not stream_url:
            for fmt in formats:
                if fmt.get("url"):
                    stream_url = fmt["url"]
                    break
        if not stream_url:
            return 0
        try:
            result = subprocess.run(
                [
                    "ffprobe", "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    stream_url,
                ],
                capture_output=True,
                text=True,
                timeout=min(self.config.query_timeout, 30),
            )
            return int(round(float((result.stdout or "").strip())))
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return 0

    def get_playlist_info(self, playlist_url: str) -> Optional[Dict[str, Any]]:
        """Get playlist title, uploader, and video count."""
        try:
            cmd = [
                "yt-dlp",
                "--flat-playlist",
                "--print", "%(playlist_title)s",
                "--print", "%(playlist_count)s",
                "--print", "%(uploader)s",
                "--no-download",
                "--no-warnings",
                *self.config.get_cookie_args_for_url(playlist_url),
                *self.config.get_network_args(),
                *self._youtube_tab_args(playlist_url),
                playlist_url,
            ]
            result = self._run_yt_dlp(
                cmd,
                timeout=self.config.query_timeout,
                check=False,
            )
            if result.returncode == 0 and result.stdout.strip():
                lines = result.stdout.strip().split("\n")
                playlist_title = lines[0] if len(lines) > 0 else "Unknown Playlist"
                video_count = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else 0
                uploader = lines[2] if len(lines) > 2 else "Unknown"
                return {
                    "title": playlist_title,
                    "uploader": uploader,
                    "video_count": video_count,
                }
            else:
                # Fallback for just title
                cmd = [
                    "yt-dlp",
                    "--print", "%(title)s",
                    "--no-download",
                    "--no-warnings",
                    *self.config.get_cookie_args_for_url(playlist_url),
                    *self.config.get_network_args(),
                    *self._youtube_tab_args(playlist_url),
                    playlist_url,
                ]
                result = self._run_yt_dlp(
                    cmd,
                    timeout=self.config.query_timeout,
                    check=False,
                )
                if result.returncode == 0 and result.stdout.strip():
                    return {
                        "title": result.stdout.strip(),
                        "uploader": "Unknown",
                        "video_count": 0,
                    }
                detail = (result.stderr or result.stdout or "").strip().splitlines()
                self.last_query_error = detail[-1][:300] if detail else f"yt-dlp exited with code {result.returncode}"
        except subprocess.TimeoutExpired:
            self.last_query_error = f"Query timed out after {self.config.query_timeout} seconds"
        except Exception as e:
            self.last_query_error = str(e)[:300]
            self.logger.error(f"❌ Error getting playlist info: {e}")
        return None

    def get_playlist_videos(
        self,
        playlist_url: str,
        playlist_name: str,
        video_count: int = 0,
    ) -> List[Dict[str, Any]]:
        """Fetch all available entries for interactive playlist selection."""
        return self.get_all_recent_videos(
            playlist_url,
            playlist_name,
            max_videos=video_count or None,
            silent=True,
        )

    def check_subtitles_available(self, video_url: str) -> bool:
        """Check if subtitles are available to avoid 429 errors."""
        if not re.search(r'(?:youtube\.com|youtu\.be)', video_url, re.IGNORECASE):
            return False
        try:
            cmd = [
                "yt-dlp",
                "--list-subs",
                "--no-warnings",
                *self.config.get_cookie_args_for_url(video_url),
                *self.config.get_network_args(),
                video_url,
            ]
            result = self._run_yt_dlp(cmd, timeout=30, check=False)
            if result.returncode == 0:
                lines = result.stdout.strip().split("\n")
                for line in lines:
                    if "Language" in line and "Formats" in line:
                        if len(lines) > 2:
                            return True
                    if line.startswith("en ") or "english" in line.lower():
                        return True
            return False
        except Exception as e:
            self.logger.warning(f"⚠️ Could not check subtitles: {e}")
            return False

    def process_channel_auto(self, handle: str, display_name: str) -> List[Tuple[Dict[str, Any], str, str]]:
        """Queue only the newest video from a channel when not yet downloaded."""
        download_tasks = []
        channel_url = handle if handle.startswith("http") else f"https://www.youtube.com/@{handle}/videos"
        with console.status(f"[bold blue]🔍 Checking {display_name}...[/]"):
            recent_videos = self.get_all_recent_videos(
                channel_url,
                display_name,
                max_videos=1,
                silent=True,
            )

        if not recent_videos:
            console.print(f"[dim]🔍 {display_name}: No new videos[/dim]")
            return []

        recent_videos = recent_videos[:1]
        shorts_skipped = 0
        new_videos = []

        for video_info in recent_videos:
            video_id = video_info["id"]
            if self.config.filter_shorts and video_info.get("duration", 0) < 60:
                shorts_skipped += 1
                continue
            if self.state.is_video_downloaded(handle, video_id):
                continue
            download_tasks.append((video_info, display_name, "channel"))
            new_videos.append(video_info)

        if new_videos:
            tree = Tree(f"[bold blue]🔍 {display_name}[/]")
            tree.add(f"[bold green]✅ Found {len(new_videos)} NEW video[/]")
            if shorts_skipped > 0:
                tree.add(f"[dim]⏭️ Skipped {shorts_skipped} Shorts (<60s)[/dim]")
            node = tree.add(f"📥 [bold]1[/bold] to download")
            node.add(f"[cyan]{new_videos[0].get('title', 'Unknown')}[/cyan]")
            console.print(tree)
            console.print("")
        else:
            msg = f"[dim]🔍 {display_name}: No new videos[/dim]"
            if shorts_skipped > 0:
                msg += f" [dim](skipped {shorts_skipped} Shorts)[/dim]"
            console.print(msg)

        return download_tasks

    def process_playlist_auto(self, playlist_url: str, playlist_name: str) -> List[Tuple[Dict[str, Any], str, str]]:
        """Queue only the newest video from a playlist when not yet downloaded."""
        download_tasks = []
        with console.status(f"[bold blue]🔍 Checking {playlist_name}...[/]"):
            recent_videos = self.get_all_recent_videos(playlist_url, playlist_name, max_videos=1, silent=True)

        if not recent_videos:
            console.print(f"[dim]🔍 {playlist_name}: No videos found or error[/dim]")
            return []

        recent_videos = recent_videos[:1]
        shorts_skipped = 0
        new_videos = []

        for video_info in recent_videos:
            video_id = video_info["id"]
            if self.config.filter_shorts and video_info.get("duration", 0) < 60:
                shorts_skipped += 1
                continue
            if self.state.is_video_downloaded(playlist_url, video_id):
                continue
            download_tasks.append((video_info, playlist_name, "playlist"))
            new_videos.append(video_info)

        if new_videos:
            tree = Tree(f"[bold blue]🔍 {playlist_name}[/]")
            tree.add(f"[bold green]✅ Found {len(new_videos)} NEW video[/]")
            if shorts_skipped > 0:
                tree.add(f"[dim]⏭️ Skipped {shorts_skipped} Shorts (<60s)[/dim]")
            node = tree.add(f"📥 [bold]1[/bold] to download")
            node.add(f"[cyan]{new_videos[0].get('title', 'Unknown')}[/cyan]")
            console.print(tree)
            console.print("")
        else:
            msg = f"[dim]🔍 {playlist_name}: No new videos[/dim]"
            if shorts_skipped > 0:
                msg += f" [dim](skipped {shorts_skipped} Shorts)[/dim]"
            console.print(msg)

        return download_tasks

    def process_channel_first_run(
        self,
        handle_or_url: str,
        display_name: str,
        video_limit: int,
        item_type: str = "channel",
    ) -> List[Tuple[Dict[str, Any], str, str]]:
        """Process a channel or playlist on first run with limit."""
        if video_limit == 0:
            console.print(f"[dim]🔍 {display_name}: Skipped (limit 0)[/dim]")
            return []

        target_url = (
            handle_or_url
            if handle_or_url.startswith("http") or item_type != "channel"
            else f"https://www.youtube.com/@{handle_or_url}/videos"
        )

        with console.status(f"[bold blue]🔍 Scanning {display_name}...[/]"):
            recent_videos = self.get_all_recent_videos(
                target_url,
                display_name,
                max_videos=max(video_limit, 20),
                silent=True,
            )

        if not recent_videos:
            console.print(f"[dim]🔍 {display_name}: No videos found or error[/dim]")
            return []

        if len(recent_videos) > video_limit:
            videos_to_process = recent_videos[:video_limit]
            videos_to_mark = recent_videos[video_limit:]
            for v in videos_to_mark:
                self.state.update_channel_history(handle_or_url, v)
            recent_videos = videos_to_process

        download_tasks = []
        for video_info in recent_videos:
            download_tasks.append((video_info, display_name, item_type))

        tree = Tree(f"[bold blue]🔍 {display_name}[/]")
        tree.add(f"[bold green]✅ Found {len(recent_videos)} videos to download[/]")
        node = tree.add(f"📥 [bold]{len(recent_videos)}[/bold] videos")
        for i, video_info in enumerate(recent_videos):
            if i < 3:
                node.add(f"[cyan]{video_info.get('title', 'Unknown')}[/cyan]")
        if len(recent_videos) > 3:
            node.add(f"[dim]... and {len(recent_videos) - 3} more[/dim]")

        console.print(tree)
        console.print("")
        return download_tasks
