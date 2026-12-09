import logging
import re
import shutil
from contextlib import nullcontext
from itertools import chain, islice
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from .cache import cache_metadata
from .catalog import MUSIC_HOST, MUSIC_URL, catalog_entries, music_search_url
from .metadata import (
    YOUTUBE_HOSTS,
    clip_release_details,
    has_clip_title,
    is_auto_generated,
    is_music_video,
    is_youtube,
    is_youtube_music,
    music_metadata,
    normalized,
    title_core,
)
from .video import UI_FPS, has_video_stream

SEARCH_LIMIT = 10


def playlist_search_name(query):
    parts = query.split(maxsplit=1)
    if parts and parts[0] == "/p":
        return parts[1].strip() if len(parts) == 2 else ""
    return None


def is_playlist_url(query):
    parsed = urlparse(query)
    return (
        parsed.scheme in ("http", "https")
        and parsed.hostname in YOUTUBE_HOSTS
        and (
            bool(parse_qs(parsed.query).get("list"))
            or (
                parsed.hostname == MUSIC_HOST
                and parsed.path.startswith(("/browse/VL", "/browse/MPRE"))
            )
        )
    )


def search_target(query, source="youtube"):
    if source not in ("youtube", "youtube-music"):
        raise ValueError("Поддерживается только YouTube Music и клипы YouTube")
    parsed = urlparse(query)
    if "://" not in query:
        return music_search_url(query)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in YOUTUBE_HOSTS:
        raise ValueError("Поддерживаются только ссылки YouTube Music и YouTube")
    params = parse_qs(parsed.query)
    if playlist := params.get("list"):
        return f"{MUSIC_URL}/playlist?{urlencode({'list': playlist[0]})}"
    if parsed.hostname == MUSIC_HOST and parsed.path == "/search" and params.get("q"):
        return music_search_url(params["q"][0])
    if parsed.path == "/watch" and params.get("v"):
        return f"https://{parsed.hostname}/watch?{urlencode({'v': params['v'][0]})}"
    if parsed.hostname == MUSIC_HOST and is_playlist_url(query):
        return MUSIC_URL + parsed.path
    if parsed.hostname != MUSIC_HOST:
        if (
            parsed.hostname == "youtu.be"
            and parsed.path.strip("/")
            or parsed.path.startswith(("/shorts/", "/live/"))
        ):
            return query
    raise ValueError("Вставьте ссылку на трек, клип или плейлист")


def search_playlists(y, name, cache=None, *, cancelled=None):
    if not name or (cancelled and cancelled.is_set()):
        return []
    key = (
        cache.key(
            {"extractor_key": "youtube", "id": normalized(name)}, "music-playlists-v1"
        )
        if cache
        else None
    )
    if cache and (cached := cache.get_info(key, max_age=7 * 24 * 60 * 60)):
        return cached

    playlists = {}
    for section in ("community playlists", "featured playlists"):
        for entry in music_results(
            y, music_search_url(name, section), SEARCH_LIMIT, cancelled
        ):
            url, title = entry.get("url"), entry.get("title")
            if (
                title
                and url
                and urlparse(url).hostname == MUSIC_HOST
                and is_playlist_url(url)
            ):
                playlists.setdefault(url, {"title": title, "url": url})
        if playlists:
            break
    results = list(playlists.values())
    if cancelled and cancelled.is_set():
        return []
    if cache and results:
        cache.store_info(key, results)
    return results


def track_metadata(extract_info, entry, cache):
    url = entry.get("webpage_url") or entry.get("url")
    if not url:
        return None
    key = cache.key(entry, "metadata-v2") if cache else None
    with cache.lock(key) if key else nullcontext():
        if key and (metadata := cache.get_info(key, max_age=24 * 60 * 60)) is not None:
            return metadata
        metadata = extract_info(url, download=False)
        if metadata and key:
            cache.store_info(key, cache_metadata(metadata))
        return metadata


def search_tracks(
    y, query, source="youtube", cache=None, *, make_downloader=None, cancelled=None
):
    if cancelled and cancelled.is_set():
        return []
    target = search_target(query, source)
    parsed = urlparse(target)
    music_search = parsed.path == "/search"
    playlist = is_playlist_url(target)
    variant = (
        "music-search-v1"
        if music_search
        else "music-playlist-v1"
        if playlist
        else "media-link-v1"
    )
    identity = normalized(query) if "://" not in query else target
    search_key = (
        cache.key({"extractor_key": "youtube", "id": identity}, variant)
        if cache
        else None
    )
    if cache:
        cached = cache.get_info(search_key, max_age=7 * 24 * 60 * 60)
        if cached:
            return cached
    if music_search or playlist:
        tracks = [
            entry
            for entry in music_results(
                y, target, SEARCH_LIMIT if music_search else None, cancelled
            )
            if entry.get("_player_music_song")
        ]
    else:
        tracks = []
        for entry in search_entries(y.extract_info, target):
            if parsed.hostname == MUSIC_HOST and is_youtube_music(entry):
                tracks.append(
                    {**entry, "webpage_url": target, "_player_is_clip": False}
                )
            elif parsed.hostname != MUSIC_HOST and is_music_video(entry):
                tracks.append({**entry, "webpage_url": target, "_player_is_clip": True})
    if cancelled and cancelled.is_set():
        return []
    if cache and tracks:
        cache.store_info(search_key, [cache_metadata(item) for item in tracks])
    return tracks


def search_entries(extract_info, target):
    result = extract_info(target, download=False) or {}
    return [
        item
        for item in result.get("entries", [result]) or ()
        if item and not item.get("has_drm")
    ]


def music_results(y, target, limit, cancelled):
    if cancelled and cancelled.is_set():
        return
    for entry in islice(catalog_entries(y, target), limit):
        if cancelled and cancelled.is_set():
            return
        if entry and not entry.get("has_drm"):
            yield entry


def attach_video_companions(tracks):
    clips = [
        item
        for item in tracks
        if item.get("_player_is_clip") and has_clip_title(item.get("title"))
    ]
    for track in tracks:
        if track.get("_player_is_clip"):
            continue
        song = music_metadata(track).get("track") or track.get("title")
        title = title_core(song)
        if not title:
            continue
        for clip in clips:
            if title in title_core(clip.get("title")):
                track["_player_video_entry"] = clip
                if is_auto_generated(track):
                    clip.setdefault("_player_album_entry", cache_metadata(track))
                logging.warning(
                    "Paired audio %r with clip %r",
                    track.get("title"),
                    clip.get("title"),
                )
                break
    return tracks


def find_companion_video(y, track, cache=None, *, cancelled=None):
    def extract_info(url, *, download):
        if not (cancelled and cancelled.is_set()):
            return y.extract_info(url, download=download)

    key = cache.key(track, "companion-search-v2") if cache else None
    if (
        key
        and (candidate := cache.get_info(key, max_age=7 * 24 * 60 * 60))
        and has_clip_title(candidate.get("title"))
    ):
        return candidate
    metadata = music_metadata(track)
    if not (
        (metadata["track"] or track.get("title"))
        and (metadata["artist"] or track.get("uploader"))
    ):
        track = {**track, **(track_metadata(extract_info, track, cache) or {})}
        metadata = music_metadata(track)
    if is_music_video(track):
        return None
    artist = metadata["artist"] or (track.get("uploader") or "").removesuffix(
        " - Topic"
    )
    song = metadata["track"] or track.get("title")
    title = title_core(song)
    if not artist or not title:
        return None

    query = f"{artist} {song}"
    markers = (
        ("клип", "video")
        if re.search(r"[а-яё]", normalized(query))
        else ("video", "клип")
    )
    candidates = chain.from_iterable(
        search_entries(extract_info, f"ytsearch5:{query} {marker}")
        for marker in markers
    )
    checked = set()
    for candidate in candidates:
        if cancelled and cancelled.is_set():
            return None
        if is_youtube(track) and track.get("id") and track["id"] == candidate.get("id"):
            continue
        candidate_title = candidate.get("title")
        if (
            not has_clip_title(candidate_title)
            or f" {title} " not in f" {title_core(candidate_title)} "
        ):
            continue
        identity = (
            candidate.get("id") or candidate.get("webpage_url") or candidate.get("url")
        )
        if not identity or identity in checked:
            continue
        checked.add(identity)
        info = track_metadata(extract_info, candidate, cache)
        if not info:
            continue
        clip = {**candidate, **info}
        if not is_music_video(clip) or not has_clip_title(clip.get("title")):
            continue
        credits, _ = clip_release_details(clip)
        if title_core(credits["track"]) != title or not artist_matches(
            artist, credits["artist"]
        ):
            continue
        clip.setdefault(
            "webpage_url", candidate.get("webpage_url") or candidate.get("url")
        )
        if key and not (cancelled and cancelled.is_set()):
            cache.store_info(key, cache_metadata(clip))
        return clip
    return None


def music_name(value):
    return normalized(value).replace("ё", "е")


def artist_matches(expected, actual):
    expected_name, actual_name = music_name(expected), music_name(actual)
    if expected_name == actual_name:
        return True
    return bool(
        actual_name
        and (
            expected_name in map(str.strip, actual_name.split(","))
            or actual_name in map(str.strip, expected_name.split(","))
        )
    )


def find_album_release(y, track, cache=None, *, cancelled=None):
    clip = is_music_video(track)
    tags, full_song = (
        clip_release_details(track) if clip else (music_metadata(track), None)
    )
    artist = tags["artist"] or (track.get("uploader") or "").removesuffix(" - Topic")
    song = tags["track"] or track.get("title")
    if not artist or not song or (cancelled and cancelled.is_set()):
        return None

    key = cache.key(track, "music-song-release-v1") if cache else None
    if key and (cached := cache.get_info(key, max_age=7 * 24 * 60 * 60)):
        return cached

    expected_songs = {music_name(name) for name in (song, full_song) if name}
    expected_album = music_name(tags["album"])
    for release in music_results(
        y, music_search_url(f"{artist} {song}"), SEARCH_LIMIT, cancelled
    ):
        if not release.get("_player_music_song") or (
            clip and release.get("id") == track.get("id")
        ):
            continue
        if (
            music_name(release.get("track")) not in expected_songs
            or not artist_matches(artist, release.get("artist"))
            or (expected_album and music_name(release.get("album")) != expected_album)
        ):
            continue
        if key:
            cache.store_info(key, cache_metadata(release))
        return release
    return None


def find_youtube_album(y, credits, cache=None, *, cancelled=None):
    artist, album, song = (credits.get(key) for key in ("artist", "album", "track"))
    if not artist or not album or (cancelled and cancelled.is_set()):
        return None
    identity = f"{music_name(artist)}\0{music_name(album)}"
    key = (
        cache.key({"extractor_key": "youtube", "id": identity}, "music-album-v1")
        if cache
        else None
    )
    if key and (cached := cache.get_info(key, max_age=7 * 24 * 60 * 60)):
        return {**cached, "track": song}

    for query in (f"{artist} {album}", album):
        for entry in music_results(
            y, music_search_url(query, "albums"), SEARCH_LIMIT, cancelled
        ):
            path = urlparse(entry.get("url") or "")
            if (
                path.hostname != MUSIC_HOST
                or not path.path.startswith("/browse/MPRE")
                or music_name(entry.get("title")) != music_name(album)
                or not artist_matches(artist, entry.get("artist"))
                or not entry.get("thumbnail")
            ):
                continue
            release = {**entry, "extractor_key": "YoutubeTab", "album": entry["title"]}
            if key:
                cache.store_info(key, cache_metadata(release))
            return {**release, "track": song}
    return None


def media_path(y, info):
    return (
        info.get("filepath")
        or next(
            (
                item.get("filepath")
                for item in info.get("requested_downloads", [])
                if item.get("filepath")
            ),
            None,
        )
        or y.prepare_filename(info)
    )


def set_download_format(y, format_spec):
    y.params["format"] = format_spec
    y.format_selector = y.build_format_selector(format_spec)


def download_resolved(y, metadata, url):
    if not metadata.get("formats"):
        return y.extract_info(url, download=True)
    info = metadata.copy()
    info.pop("_type", None)
    info.pop("requested_formats", None)
    info.pop("requested_downloads", None)
    return y.process_ie_result(info, download=True)


def select_video_format(info):
    formats = [
        item
        for item in info.get("formats", [])
        if item.get("vcodec") not in (None, "none")
        and item.get("format_id")
        and not item.get("has_drm")
    ]
    if not formats:
        return None
    low_res = [
        item for item in formats if not item.get("height") or item["height"] <= 480
    ]
    return max(
        low_res or formats,
        key=lambda item: (
            (item.get("height") or 0) * (1 if low_res else -1),
            item.get("acodec") == "none",
            item.get("protocol") in ("http", "https"),
            min(item.get("fps") or 0, UI_FPS),
            -(item.get("filesize") or item.get("filesize_approx") or float("inf")),
        ),
    )["format_id"]


def download_companion_video(y, entry, directory=None, cache=None):
    url = entry.get("webpage_url") or entry["url"]
    key = cache.key(entry, "companion-video-480-v1") if cache else None
    lock = cache.lock(key) if cache else nullcontext()
    with lock:
        if cache:
            cached = cache.get_media(key)
            if cached:
                if has_video_stream(cached["filepath"]):
                    return cached["filepath"]
                cache.invalidate_media(key)

        metadata = (
            entry if entry.get("formats") else y.extract_info(url, download=False)
        )
        if not metadata or not is_music_video(metadata):
            logging.warning("No metadata for companion clip %r", entry.get("title"))
            return None
        format_id = select_video_format(metadata)
        if not format_id:
            logging.warning(
                "No video formats for companion clip %r", entry.get("title")
            )
            return None
        set_download_format(y, format_id)
        y.params["outtmpl"]["default"] = (
            cache.output_template(key)
            if cache
            else str(Path(directory) / "video-%(id)s.%(ext)s")
        )
        downloaded = download_resolved(y, metadata, url)
        if not downloaded:
            return None
        path = media_path(y, downloaded)
        if not path or not Path(path).is_file() or not has_video_stream(path):
            logging.warning(
                "Selected clip format %s contains no video: %s", format_id, path
            )
            return None
        if cache:
            cache.store_media(key, path, downloaded)
        return path


def prefer_album_release(y, entries, cache=None):
    entries = list(entries)
    for index, entry in enumerate(entries):
        if not is_youtube(entry):
            continue
        metadata = (
            entry
            if "_player_is_clip" in entry
            else track_metadata(y.extract_info, entry, cache)
        )
        if metadata and is_auto_generated(metadata):
            entries[index] = metadata
            return [entries[index], *entries[:index], *entries[index + 1 :]]
    return entries


def download_track(y, entry, cache=None, *, on_metadata=None):
    url = entry.get("webpage_url") or entry.get("url")
    if not url or entry.get("has_drm"):
        return None
    can_merge = bool(shutil.which("ffmpeg"))
    companion = entry.get("_player_video_entry")
    music_audio = urlparse(url).hostname == MUSIC_HOST
    catalog_fields = {}
    if music_audio:
        catalog_fields["webpage_url"] = url
        if entry.get("_player_music_song"):
            catalog_fields.update(
                {
                    key: entry[key]
                    for key in ("title", "artist", "track", "album")
                    if entry.get(key)
                }
            )
            catalog_fields.update(
                thumbnail=entry.get("thumbnail"), _player_music_song=True
            )

    def media_key(info, show_clip):
        return cache.key(
            info, "track-av-480-v1" if show_clip and can_merge else "track-audio-v1"
        )

    def cached_track(key, info, show_clip):
        cached = cache.get_media(key)
        if not cached:
            return None
        downloaded = {
            **cached["info"],
            **info,
            **catalog_fields,
            "filepath": cached["filepath"],
            "_player_is_clip": show_clip,
        }
        if companion:
            downloaded["_player_video_entry"] = companion
        return downloaded

    if cache:
        show_clip = not music_audio and is_music_video(entry)
        key = media_key(entry, show_clip)
        with cache.lock(key):
            cached = cached_track(key, entry, show_clip)
        if cached:
            if on_metadata:
                on_metadata(cached)
            return cached

    metadata = (
        entry if entry.get("formats") else track_metadata(y.extract_info, entry, cache)
    )
    if (
        not metadata
        or metadata.get("has_drm")
        or "entries" in metadata
        or metadata.get("_type") in ("playlist", "multi_video")
    ):
        return None
    if (
        "_player_is_clip" in entry
        and not entry.get("_player_music_song")
        and is_youtube(entry)
        and not is_youtube_music(metadata)
    ):
        return None
    show_clip = not music_audio and is_music_video(metadata)
    if on_metadata:
        on_metadata(
            {**entry, **metadata, **catalog_fields, "_player_is_clip": show_clip}
        )
    format_spec = (
        "bestvideo[height<=480]+bestaudio/bestvideo+bestaudio/best[vcodec!=none][acodec!=none]/bestaudio"
        if show_clip and can_merge
        else "bestaudio/best"
    )
    key = media_key(metadata, show_clip) if cache else None
    lock = cache.lock(key) if cache else nullcontext()
    with lock:
        if cache:
            if cached := cached_track(key, metadata, show_clip):
                return cached
            y.params["outtmpl"]["default"] = cache.output_template(key)
        set_download_format(y, format_spec)
        downloaded = download_resolved(y, metadata, url)
        if downloaded:
            downloaded = {**downloaded, **catalog_fields}
            if companion:
                downloaded["_player_video_entry"] = companion
            downloaded["_player_is_clip"] = show_clip
            if cache:
                cache.store_media(
                    key, media_path(y, downloaded), {**metadata, **downloaded}
                )
        return downloaded
