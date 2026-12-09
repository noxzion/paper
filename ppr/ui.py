import curses
import logging
import math
import os
import sys
import time
from concurrent.futures import Future
from multiprocessing.pool import ThreadPool
from pathlib import Path
from threading import Event, Thread

from yt_dlp.utils import DownloadCancelled

from .artwork import crop_black_borders, load_art
from .cache import MediaCache
from .catalog import CatalogUnavailable
from .media import (
    download_companion_video,
    download_track,
    find_album_release,
    find_companion_video,
    find_youtube_album,
    is_playlist_url,
    media_path,
    playlist_search_name,
    search_playlists,
    search_tracks,
)
from .metadata import clip_release_details, is_music_video, music_metadata
from .network import PlayerDownloader
from .render import VIDEO_PANEL_GAP, TerminalImageRenderer, char_width
from .spectrum import AudioStream
from .video import UI_FPS, VideoStream, video_info

VISUALIZER_MIN_ROWS = 4
PLAYBACK_FPS = 60
CLIP_WAIT_SECONDS = 5
COVER_TRANSITION_SECONDS = 0.45


SEARCH_TITLE = "ppr"


SEARCH_ART = (
    "    (`/\\",
    "    `=\\/\\",
    "     `=\\/\\",
    "      `=\\/",
    "         \\",
)


SEARCH_HINT = "Enter — искать · Esc — выход"


def read_key(screen):
    screen.untouchwin()
    key = screen.getch()
    if key == curses.KEY_MOUSE:
        try:
            curses.getmouse()
        except curses.error:
            pass
        return -1
    return key


def clip_area_rows(vis_bottom, min_visualizer_rows=VISUALIZER_MIN_ROWS):
    return max(1, vis_bottom - 2 - min_visualizer_rows)


def visualizer_top(vis_bottom, clip_height, min_visualizer_rows=VISUALIZER_MIN_ROWS):
    top = 1 + clip_height + 1 if clip_height else vis_bottom - min_visualizer_rows
    return max(1, min(top, vis_bottom - 1))


class Visualizer:
    ATTACK_TAU = 0.045
    RELEASE_TAU = 0.24
    STEP = 2
    MIN_WIDTH = 8

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.values = []
        self.last_time = None

    def _resize(self, count):
        if not self.values:
            self.values = [0.0] * count
        elif len(self.values) != count:
            old = self.values
            last = len(old) - 1
            self.values = [
                old[round(i * last / max(1, count - 1))] for i in range(count)
            ]

    def advance(self, count, paused=False, levels=()):
        now = self.clock()
        dt = 0.0 if self.last_time is None else min(0.2, max(0.0, now - self.last_time))
        self.last_time = now
        self._resize(count)
        if paused or not dt:
            return
        attack = -math.expm1(-dt / self.ATTACK_TAU)
        release = -math.expm1(-dt / self.RELEASE_TAU)
        for index, current in enumerate(self.values):
            left = index * len(levels) // count
            right = (index + 1) * len(levels) // count
            target = max(levels[left : max(left + 1, right)], default=0.0)
            self.values[index] = current + (target - current) * (
                attack if target >= current else release
            )

    def draw(
        self,
        screen,
        top,
        width,
        bottom,
        column=0,
        paused=False,
        levels=(),
        *,
        second_panel=None,
    ):
        height = bottom - top
        if height < 1:
            return
        panels = [(column, width)]
        if second_panel is not None:
            panels.append(second_panel)
        columns = []
        for start, panel_width in panels:
            if panel_width < self.MIN_WIDTH:
                continue
            bars = (panel_width + self.STEP - 1) // self.STEP
            span = (bars - 1) * self.STEP + 1
            first = start + (panel_width - span) // 2
            columns.extend(range(first, first + span, self.STEP))
        if not columns:
            return
        self.advance(len(columns), paused, levels)
        blocks = " ▁▂▃▄▅▆▇█"
        max_level = height * 8 - 1
        for col, value in zip(columns, self.values):
            level = int(value * max_level + 0.5)
            full, part = divmod(level, 8)
            for y in range(height):
                row = top + height - 1 - y
                if y < full:
                    ch = "█"
                elif y == full and part:
                    ch = blocks[part]
                else:
                    continue
                try:
                    screen.addstr(row, col, ch)
                except curses.error:
                    pass


def terminal_size(fallback):
    try:
        size = os.get_terminal_size(sys.stdout.fileno())
    except (OSError, ValueError):
        return fallback
    return size.lines, size.columns


def tail_for_width(text, budget):
    used = 0
    start = len(text)
    while start > 0:
        width = char_width(text[start - 1])
        if used + width > budget:
            break
        used += width
        start -= 1
    return text[start:], used


def draw_search_prompt(renderer, text, results=(), selected=None, status=""):
    rows, cols = renderer.getmaxyx()
    renderer.erase()
    art_width = max(len(line) for line in SEARCH_ART)
    gap = 3
    logo_width = len(SEARCH_TITLE) + gap + art_width
    total_rows = len(SEARCH_ART) + 1 + 3 + 1 + 1
    top = max(0, (rows - total_rows) // 2)

    if cols >= logo_width:
        logo_x = max(0, (cols - logo_width) // 2)
        renderer.addstr(top, logo_x, SEARCH_TITLE, curses.A_BOLD)
        art_x = logo_x + len(SEARCH_TITLE) + gap
        for offset, line in enumerate(SEARCH_ART):
            renderer.addstr(top + offset, art_x, line)
    else:
        renderer.addstr(
            top, max(0, (cols - len(SEARCH_TITLE)) // 2), SEARCH_TITLE, curses.A_BOLD
        )

    box_width = min(cols, max(12, min(56, cols - 6)))
    box_x = max(0, (cols - box_width) // 2)
    inner = box_width - 2
    box_top = min(top + len(SEARCH_ART) + 1, max(0, rows - 5))
    renderer.addstr(box_top, box_x, "┌" + "─" * inner + "┐")

    middle = box_top + 1
    renderer.addstr(middle, box_x, "│")
    visible, used = tail_for_width("".join(text), max(0, inner - 1))
    if visible:
        renderer.addstr(middle, box_x + 1, visible)
    renderer.addstr(middle, box_x + 1 + used, "▏")
    renderer.addstr(middle, box_x + box_width - 1, "│")
    renderer.addstr(box_top + 2, box_x, "└" + "─" * inner + "┘")

    count = min(len(results), max(0, rows - box_top - 5))
    start = max(0, (selected or 0) - count + 1)
    for index in range(start, start + count):
        row = box_top + 3 + index - start
        active = index == selected
        item = results[index]
        label = item.get("title") or "Без названия"
        if item.get("artist"):
            label += f" · {item['artist']}"
        label = " ".join(label.split())
        available = max(0, inner - 2)
        end = 0
        for char in label:
            available -= char_width(char)
            if available < 0:
                break
            end += 1
        renderer.addstr(
            row,
            box_x,
            "│" + ("› " if active else "  ") + label[:end],
            curses.A_BOLD if active else 0,
        )
        renderer.addstr(row, box_x + box_width - 1, "│")
    if count:
        renderer.addstr(box_top + 3 + count, box_x, "└" + "─" * inner + "┘")
    elif status:
        renderer.addstr(box_top + 3, box_x, status, curses.A_DIM)
    hint = "↑/↓ — выбрать · Enter · Esc — выход" if count else SEARCH_HINT
    if not count and len(hint) + len(" · /p название") <= cols:
        hint += " · /p название"
    if len(hint) <= cols:
        renderer.addstr(
            box_top + 4 + count, (cols - len(hint)) // 2, hint, curses.A_DIM
        )
    return count


def prompt_search(renderer, screen, lookup=None):
    text = ""
    query = ""
    results = []
    selected = None
    pending = cancelled = None
    running = []
    searched = None
    status = ""
    search_after = 0
    submitted = False

    def fetch(future, value, cancel):
        try:
            future.set_result(lookup(value, cancel))
        except CatalogUnavailable as exc:
            future.set_exception(exc)
        except Exception as exc:
            logging.warning("Search preview failed: %s", exc)
            future.set_exception(exc)

    def accept(index):
        if playlist_search_name(query) is not None:
            return results[0 if index is None else index]["url"]
        return results, index

    try:
        while True:
            playlist_name = playlist_search_name(query)
            eligible = lookup and (
                bool(playlist_name)
                if playlist_name is not None
                else len(query) >= 2 and "://" not in query
            )
            if pending and pending.done():
                try:
                    results = pending.result()
                    status = (
                        ""
                        if results
                        else (
                            "Плейлисты не найдены"
                            if playlist_name is not None
                            else "Ничего не найдено"
                        )
                    )
                except CatalogUnavailable as exc:
                    status = str(exc)
                except Exception:
                    status = "Ошибка поиска"
                if submitted and results:
                    return accept(None)
                submitted = False
                pending = None

            running = [job for job in running if not job.done()]
            if (
                eligible
                and not pending
                and query != searched
                and len(running) < 2
                and time.monotonic() >= search_after
            ):
                searched = query
                cancelled = Event()
                pending = Future()
                running.append(pending)
                Thread(
                    target=fetch, args=(pending, query, cancelled), daemon=True
                ).start()

            loading = eligible and (pending or query != searched)
            if playlist_name == "":
                status = "Введите название плейлиста"
            searching = "Поиск плейлистов…" if playlist_name is not None else "Поиск…"
            renderer.resize(*terminal_size(screen.getmaxyx()))
            count = draw_search_prompt(
                renderer, text, results, selected, searching if loading else status
            )
            renderer.flush()
            try:
                screen.untouchwin()
                key = screen.get_wch()
            except KeyboardInterrupt:
                return None
            except curses.error:
                continue

            if key in ("\n", "\r", curses.KEY_ENTER):
                if results:
                    return accept(selected if count else None)
                if playlist_name == "":
                    continue
                if not eligible:
                    if text:
                        return text
                else:
                    submitted = True
                    search_after = 0
                    if not pending:
                        searched = None
            elif key in ("\x1b", "\x03"):
                return None
            elif key == curses.KEY_RESIZE:
                renderer.invalidate()
            elif count and key in (curses.KEY_UP, curses.KEY_DOWN):
                if selected is None:
                    selected = 0 if key == curses.KEY_DOWN else len(results) - 1
                else:
                    selected = (selected + (1 if key == curses.KEY_DOWN else -1)) % len(
                        results
                    )
            elif key in ("\x7f", "\b", curses.KEY_BACKSPACE, curses.KEY_DC):
                text = text[:-1]
            elif isinstance(key, str) and key >= " ":
                text += key

            value = text.strip()
            if value != query:
                query = value
                results = []
                selected = None
                status = ""
                submitted = False
                search_after = time.monotonic() + 0.35
                if pending:
                    cancelled.set()
                    pending = None
                searched = None
    finally:
        if pending and not pending.done():
            cancelled.set()


class DownloadProgress:
    def __init__(self, cancelled):
        self.cancelled = cancelled
        self.started = False
        self.fraction = None

    def __call__(self, status):
        if self.cancelled.is_set():
            raise DownloadCancelled("Playback selection changed")
        if status["status"] == "downloading":
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            downloaded = status.get("downloaded_bytes")
            self.fraction = (
                min(1.0, downloaded / total)
                if total and downloaded is not None
                else None
            )
        elif status["status"] == "finished":
            self.fraction = 1.0
        else:
            return
        self.started = True


def draw_transfer(renderer, column, bottom, label, progress, now):
    renderer.addstr(0, column, label, curses.A_DIM)
    rows = max(0, bottom - 1)
    blocks = "░▁▂▃▄▅▆▇█"
    if progress is None:
        travel = max(1, rows - 2)
        phase = int(now * 12) % (2 * travel)
        first = min(phase, 2 * travel - phase)
    else:
        filled = round(rows * 8 * progress)
    for index in range(rows):
        if progress is None:
            level = 8 if first <= index < first + 2 else 0
        else:
            level = min(8, max(0, filled - (rows - index - 1) * 8))
        renderer.addstr(index + 1, column, blocks[level], 0 if level else curses.A_DIM)


def draw_playback(
    renderer,
    title,
    artist,
    art,
    frame,
    visualizer,
    *,
    position,
    duration,
    levels,
    paused,
    progress,
    status,
    video_status,
    now,
    playlist_position=None,
    album="",
    cover_focus=0.0,
):
    rows, cols = renderer.getmaxyx()
    renderer.erase()
    if not cols or not rows:
        return
    content_width = max(0, cols - 4)
    two_panels = cols >= 60
    if two_panels:
        width, right = renderer.video_panel_geometry(content_width)
        right += 2
    else:
        width, right = content_width, 2
    cover_focus = cover_focus if art else 0.0
    bottom = rows - 2
    vis_bottom = bottom - 1
    cover_width = width + round((content_width - width) * cover_focus)

    def centered(row, value, attr=0, *, column=2, available_width=cover_width):
        used = 0
        value = " ".join(value.split())
        end = 0
        for char in value:
            used += char_width(char)
            if used > available_width:
                used -= char_width(char)
                break
            end += 1
        renderer.addstr(row, column + (available_width - used) // 2, value[:end], attr)

    extra_row = bool(album and playlist_position)
    cover_growth = round((2 if two_panels else 1) * cover_focus)
    cover_limit = max(0, rows - (10 if two_panels else 15) - extra_row + cover_growth)
    cover_max_width = 100 + round(32 * cover_focus)
    if two_panels:
        cover_max_width = min(
            cover_max_width,
            content_width - 2 * (Visualizer.MIN_WIDTH + VIDEO_PANEL_GAP),
        )
    cover_rows = (
        renderer.draw(
            art,
            1,
            cover_width,
            cover_limit,
            column=2,
            cache=True,
            max_width=cover_max_width,
        )
        if art
        else 0
    )
    row = cover_rows + 2 - round(cover_focus)

    vis_column, vis_width, second_panel = right, width, None
    if cover_focus and two_panels and cover_rows:
        cover_left, image_width, _ = renderer.image_geometry(
            art, cover_width, cover_limit, 2, max_width=cover_max_width
        )
        right_edge = cover_left + image_width + VIDEO_PANEL_GAP
        right_start = max(right_edge, round(right + (right_edge - right) * cover_focus))
        left_width = round(max(0, cover_left - VIDEO_PANEL_GAP - 2) * cover_focus)
        vis_column, vis_width = 2, left_width
        second_panel = right_start, cols - 2 - right_start
        split_top = (
            visualizer_top(vis_bottom, 0) if frame is not None or video_status else 2
        )
        vis_top = round(split_top + (1 - split_top) * cover_focus)
        cover_bottom = min(vis_bottom, 1 + cover_rows)
        vis_bottom = round(vis_bottom + (cover_bottom - vis_bottom) * cover_focus)
    elif two_panels and (frame is not None or video_status):
        clip_height = (
            renderer.draw(
                frame, 1, width, clip_area_rows(vis_bottom), column=right, cache="video"
            )
            if frame is not None
            else 0
        )
        vis_top = visualizer_top(vis_bottom, clip_height)
        if clip_height == 0:
            centered(
                max(1, vis_top // 2),
                video_status,
                curses.A_DIM,
                column=right,
                available_width=width,
            )
    elif two_panels:
        vis_top = 2
    else:
        vis_top = max(row + extra_row + 7, vis_bottom - 5)
    if vis_top < vis_bottom:
        visualizer.draw(
            renderer,
            vis_top,
            vis_width,
            vis_bottom,
            column=vis_column,
            paused=paused,
            levels=levels,
            second_panel=second_panel,
        )

    centered(row, title, curses.A_BOLD)
    centered(row + 1, artist, curses.A_DIM)
    if album:
        centered(row + 2, album, curses.A_DIM)
    if playlist_position:
        current, total = playlist_position
        centered(row + 2 + extra_row, f"Плейлист {current}/{total}", curses.A_DIM)
    row += extra_row
    bar_width = max(1, min(48, cover_width - 18))
    filled = round(bar_width * min(1, position / duration)) if duration else 0

    def clock(seconds):
        return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"

    timebar = "━" * filled + "─" * (bar_width - filled)
    centered(
        row + 3,
        f"{clock(position)}  {timebar}  {clock(duration) if duration else '--:--'}",
    )
    centered(row + 4, status, curses.A_DIM)
    centered(row + 5, "↑/↓ трек · ←/→ ±10с", curses.A_DIM)
    centered(row + 6, "Пробел пауза · q выход", curses.A_DIM)

    if "track" in progress:
        draw_transfer(renderer, 0, bottom, "♪", progress["track"], now)
    if "clip" in progress and cols > 1:
        draw_transfer(renderer, cols - 1, bottom, "▶", progress["clip"], now)


class TrackPreparation:
    def __init__(self, entry, cache, pool, make_client):
        self.entry = entry
        self.cache = cache
        self.pool = pool
        self.make_client = make_client
        self.cancelled = Event()
        self.release = None
        self.art_job = None
        self.track_progress = DownloadProgress(self.cancelled)
        self.clip_progress = DownloadProgress(self.cancelled)
        self.clip_found = Event()
        if entry.get("_player_video_entry"):
            self.clip_found.set()
        if entry.get("_player_music_song") and entry.get("thumbnail"):
            self.art_job = self.submit(self.prepare_display, entry)
        self.track_job = self.submit(self.prepare_track, entry, self.track_progress)
        self.clip_job = None
        if entry.get("_player_video_entry") or not is_music_video(entry):
            self.clip_job = self.submit(self.prepare_clip, entry, self.clip_progress)

    def submit(self, task, item, progress=None):
        def prepare():
            if self.cancelled.is_set():
                return None
            try:
                with self.make_client(progress) as client:
                    return task(client, item, self.cache)
            except DownloadCancelled:
                return None
            except Exception as exc:
                logging.warning(
                    "Could not prepare %s: %s", task.__name__, type(exc).__name__
                )
                return None

        return self.pool.apply_async(prepare)

    def prepare_track(self, client, item, cache):
        def start_display(track):
            if self.art_job is None:
                self.art_job = self.submit(self.prepare_display, track)

        downloaded = download_track(
            client, item, cache=cache, on_metadata=start_display
        )
        if not downloaded:
            return None
        path = media_path(client, downloaded)
        if not path or not Path(path).is_file():
            logging.warning("Downloaded track file missing for %r", item.get("title"))
            return None
        track = {**item, **downloaded}
        info = video_info(path) if is_music_video(track) else None
        return track, path, (path, *info) if info else None

    def prepare_clip(self, client, item, cache):
        candidate = item.get("_player_video_entry")
        if not candidate:
            candidate = find_companion_video(
                client, item, cache=cache, cancelled=self.cancelled
            )
            if (
                self.track_job.ready()
                and (prepared := self.track_job.get())
                and prepared[2]
            ):
                return None
        if candidate and not self.cancelled.is_set():
            self.clip_found.set()
            path = download_companion_video(client, candidate, cache=cache)
            if path and (info := video_info(path)):
                return path, *info

    def prepare_display(self, client, track, cache):
        clip = is_music_video(track)
        credits = clip_release_details(track)[0] if clip else music_metadata(track)
        known_album = bool(credits["artist"] and credits["album"])
        if credits["album"]:
            self.release = credits
        catalog_song = track.get("_player_music_song")

        def cover(downloader, release):
            if not release or self.cancelled.is_set():
                return None
            image, _ = load_art(downloader, release, cache, cancelled=self.cancelled)
            return (release, crop_black_borders(image)) if image else None

        def album_art(downloader, tags=credits):
            release = find_youtube_album(
                downloader, tags, cache, cancelled=self.cancelled
            )
            return cover(downloader, release)

        def song_art(downloader):
            release = find_album_release(
                downloader, track, cache, cancelled=self.cancelled
            )
            if not release or self.cancelled.is_set():
                return None
            if not known_album:
                self.release = release
            result = cover(downloader, release)
            if result or known_album:
                return result
            return album_art(downloader, music_metadata(release))

        def attempt(source, separate_client=False):
            if self.cancelled.is_set():
                return None
            try:
                if separate_client:
                    with self.make_client(None) as downloader:
                        return source(downloader)
                return source(client)
            except Exception as exc:
                logging.warning(
                    "Album artwork lookup via %s failed: %s",
                    source.__name__,
                    type(exc).__name__,
                )
                return None

        if catalog_song:
            result = cover(client, track) or (known_album and attempt(album_art))
        elif known_album:
            with ThreadPool(2) as lookup_pool:
                results = lookup_pool.imap_unordered(
                    lambda source: attempt(source, True), (album_art, song_art)
                )
                result = next((item for item in results if item), None)
        else:
            result = attempt(song_art)
        if result and not self.cancelled.is_set():
            release, image = result
            self.release = release
            return image


def play_track(
    screen,
    renderer,
    entry,
    cache,
    pool,
    make_client,
    *,
    playlist_position=None,
    preparation=None,
    on_playing=None,
):
    preparation = preparation or TrackPreparation(entry, cache, pool, make_client)
    companion = entry.get("_player_video_entry")
    track_job, clip_job = preparation.track_job, preparation.clip_job
    track_progress, clip_progress = (
        preparation.track_progress,
        preparation.clip_progress,
    )
    displayed_release = None
    art_loaded = False
    audio = video = art = None
    own_video = clip = None
    video_expected = bool(companion) or is_music_video(entry)
    video_error = False
    visualizer = Visualizer()
    paused = False
    offset = 0
    metadata = music_metadata(entry)
    title = metadata["track"] or entry.get("title") or ""
    artist = metadata["artist"] or entry.get("uploader") or ""
    album = metadata["album"] or ""
    duration = float(entry.get("duration") or 0)
    cover_transition = 0.0
    last_frame = time.monotonic()
    clip_deadline = last_frame + CLIP_WAIT_SECONDS

    try:
        while True:
            if track_job and track_job.ready():
                prepared = track_job.get()
                if not prepared:
                    return 0
                track, path, own_video = prepared
                track_job = None
                if displayed_release is None:
                    metadata = music_metadata(track)
                    title = metadata["track"] or track.get("title") or title
                    artist = metadata["artist"] or track.get("uploader") or artist
                    album = metadata["album"] or album
                duration = float(track.get("duration") or duration)
                audio = AudioStream(path)
                audio.start(offset)
                if paused:
                    audio.pause(True)
                video_expected = bool(companion) or is_music_video(track)

            if clip_job and clip_job.ready():
                clip = clip_job.get()
                clip_job = None
            if (
                release := preparation.release
            ) is not None and release is not displayed_release:
                displayed_release = release
                metadata = music_metadata(release)
                title = metadata["track"] or release.get("title") or title
                artist = metadata["artist"] or release.get("uploader") or artist
                album = metadata["album"] or album
            if not art_loaded and (art_job := preparation.art_job) and art_job.ready():
                art = art_job.get()
                art_loaded = True

            position = audio.position if audio else None
            ended = audio is not None and audio.ended
            if ended and (position is None or (playlist_position and audio.failed)):
                return 0
            if ended:
                if (
                    not audio.failed
                    and playlist_position
                    and playlist_position[0] < playlist_position[1]
                ):
                    return 1
                if duration and not audio.failed:
                    position = duration
                if video:
                    video.stop()
                    video = None
            elif position is not None and on_playing:
                on_playing()
                on_playing = None

            if audio and not ended and not video and not video_error:
                if source := own_video or clip:
                    path, dimensions, clip_duration = source
                    video = VideoStream(
                        path,
                        dimensions=dimensions,
                        clocked=True,
                        loop=True,
                        duration=clip_duration,
                    )
                elif video_expected and not clip_job:
                    video_error = True
            frame = None
            if video and position is not None:
                if video.proc is None and not video_error and not ended:
                    video.start(position)
                frame, video_error = video.latest(position)

            clip_downloading = clip_job is not None and preparation.clip_found.is_set()
            has_clip = not video_error and (
                own_video or clip or clip_downloading or (track_job and video_expected)
            )
            now = time.monotonic()
            if art is not None and not has_clip and now >= clip_deadline:
                elapsed = now - max(last_frame, clip_deadline)
                cover_transition = min(
                    1.0, cover_transition + elapsed / COVER_TRANSITION_SECONDS
                )
            else:
                cover_transition = max(
                    0.0,
                    cover_transition - (now - last_frame) / COVER_TRANSITION_SECONDS,
                )
            last_frame = now
            cover_focus = cover_transition**2 * (3 - 2 * cover_transition)

            status = ""
            if paused:
                status = "Пауза"
            elif position is None:
                status = "Запуск звука…" if audio else "Загрузка трека…"
            elif ended and audio.failed:
                status = "Ошибка воспроизведения"
            video_status = ""
            if not ended and frame is None:
                if video_error:
                    video_status = "Клип недоступен"
                elif clip_job:
                    video_status = (
                        "Загрузка клипа…" if clip_downloading else "Поиск клипа…"
                    )
                elif video:
                    video_status = "Подготовка видео…"
            progress = {}
            if track_job and track_progress.started:
                progress["track"] = track_progress.fraction
            if not ended and clip_job and clip_progress.started:
                progress["clip"] = clip_progress.fraction

            renderer.resize(*terminal_size(screen.getmaxyx()))
            draw_playback(
                renderer,
                title,
                artist,
                art,
                frame,
                visualizer,
                position=offset if position is None else position,
                duration=duration,
                levels=audio.levels(position) if audio and not ended else (),
                paused=paused,
                progress=progress,
                status=status,
                video_status=video_status,
                now=now,
                playlist_position=playlist_position,
                album=album,
                cover_focus=cover_focus,
            )
            renderer.flush()

            key = read_key(screen)
            if key == curses.KEY_RESIZE:
                renderer.invalidate()
            elif key in (ord("q"), 27):
                return None
            elif key == ord(" "):
                paused = not paused
                if audio:
                    audio.pause(paused)
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                return 1 if key == curses.KEY_DOWN else -1
            elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
                delta = 10 if key == curses.KEY_RIGHT else -10
                offset = max(0, (offset if position is None else position) + delta)
                if duration:
                    offset = min(offset, max(0, duration - 0.25))
                paused = False
                visualizer = Visualizer()
                if video:
                    video.stop()
                video_error = False
                if audio:
                    audio.start(offset)
    finally:
        preparation.cancelled.set()
        if audio:
            audio.stop()
        if video:
            video.stop()


def run(s, args):
    cache = MediaCache(getattr(args, "cache_dir", None))
    curses.curs_set(0)
    s.keypad(True)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    curses.mouseinterval(0)
    s.timeout(round(1000 / UI_FPS))
    renderer = TerminalImageRenderer(color=not args.no_color)
    s.refresh()
    renderer.resize(*terminal_size(s.getmaxyx()))
    options = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "socket_timeout": 15,
        "ignoreerrors": True,
        "extract_flat": "in_playlist",
        "concurrent_fragment_downloads": 4,
        "retries": 1,
        "extractor_retries": 1,
        "js_runtimes": {"deno": {}, "node": {}},
        "extractor_args": {"youtubetab": {"skip": ["webpage"]}},
    }

    def make_downloader(progress=None):
        hooks = [progress] if progress is not None else []
        return PlayerDownloader(
            {
                **options,
                "logger": logging.getLogger("yt_dlp"),
                "noplaylist": True,
                "noprogress": True,
                "progress_hooks": hooks,
            }
        )

    def lookup(query, cancelled=None):
        with make_downloader() as y:
            if (name := playlist_search_name(query)) is not None:
                return search_playlists(y, name, cache=cache, cancelled=cancelled)
            return search_tracks(y, query, cache=cache, cancelled=cancelled)

    query = args.query
    if not query:
        query = prompt_search(renderer, s, lookup)
        if not query:
            return
    if isinstance(query, tuple):
        tracks, index = query
        playlist = False
    else:
        query = query.strip()
        if (name := playlist_search_name(query)) is not None:
            if not name:
                raise RuntimeError("Введите название плейлиста после /p")
            renderer.erase()
            renderer.addstr(0, 0, "Поиск плейлистов…")
            renderer.flush()
            playlists = lookup(query)
            if not playlists:
                raise RuntimeError("Плейлисты не найдены")
            query = playlists[0]["url"]
        playlist = is_playlist_url(query)
        renderer.erase()
        renderer.addstr(0, 0, "Загрузка плейлиста…" if playlist else "Поиск музыки…")
        renderer.flush()
        tracks, index = lookup(query), None
    if not tracks:
        raise RuntimeError(
            "Нет доступных треков: результаты защищены DRM, недоступны или произошла ошибка сети"
        )
    if index is None:
        index = 0
    s.timeout(round(1000 / PLAYBACK_FPS))
    curses.flushinp()
    with ThreadPool(4) as pool:
        upcoming = None

        def prefetch_next():
            nonlocal upcoming
            if index + 1 < len(tracks):
                upcoming = TrackPreparation(
                    tracks[index + 1], cache, pool, make_downloader
                )

        try:
            while True:
                preparation, upcoming = upcoming, None
                position = (index + 1, len(tracks)) if playlist else None
                change = play_track(
                    s,
                    renderer,
                    tracks[index],
                    cache,
                    pool,
                    make_downloader,
                    playlist_position=position,
                    preparation=preparation,
                    on_playing=prefetch_next,
                )
                if change is None:
                    return
                if change == 0:
                    del tracks[index]
                    if not tracks:
                        raise RuntimeError(
                            "Не удалось воспроизвести ни одного доступного трека"
                        )
                    if playlist and index == len(tracks):
                        return
                index = (index + change) % len(tracks)
                if upcoming and upcoming.entry is not tracks[index]:
                    upcoming.cancelled.set()
                    upcoming = None
        finally:
            if upcoming:
                upcoming.cancelled.set()
