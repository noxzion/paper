import logging
import shutil
from urllib.parse import parse_qs, urlencode, urlparse

from yt_dlp.extractor.youtube._search import YoutubeMusicSearchURLIE
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import (
    DownloadError,
    ExtractorError,
    RetryManager,
    parse_duration,
    traverse_obj,
)

from .network import METADATA_TIMEOUT, curl_request

MUSIC_HOST = "music.youtube.com"
MUSIC_URL = f"https://{MUSIC_HOST}"


class CatalogUnavailable(RuntimeError):
    pass


def music_search_url(query, section="songs"):
    return f"{MUSIC_URL}/search?{urlencode({'q': query})}#{section.replace(' ', '+')}"


def catalog_entries(y, url):
    y.add_info_extractor(MusicCatalogIE())
    try:
        result = (
            y.extract_info(
                url, download=False, process=False, ie_key=MusicCatalogIE.ie_key()
            )
            or {}
        )
        yield from result.get("entries") or ()
    except (DownloadError, ExtractorError) as exc:
        logging.warning("YouTube Music catalog request failed: %s", exc)
        raise CatalogUnavailable("YouTube Music недоступен") from exc


class MusicCatalogIE(YoutubeMusicSearchURLIE):
    IE_NAME = "ppr:music"
    _VALID_URL = (
        r"https://music\.youtube\.com/(?:search\?|playlist\?|browse/(?:MPRE|VL))"
    )

    @property
    def skip_webpage(self):
        return not self.is_authenticated or super().skip_webpage

    def RetryManager(self, **kwargs):
        return RetryManager(0, self._error_or_warning, **kwargs)

    def _download_json(
        self, url, video_id, *, data=None, headers=None, query=None, **kwargs
    ):
        request = self._create_request(
            url,
            data=data,
            headers=headers,
            query=query,
            extensions={"timeout": METADATA_TIMEOUT},
        )
        curl = (
            shutil.which("curl") if request.data and not self.is_authenticated else None
        )
        if not curl:
            return super()._download_json(request, video_id, **kwargs)

        try:
            with curl_request(curl, request) as response:
                content = response.read().decode("utf-8")
        except RequestError as exc:
            raise ExtractorError(str(exc), cause=exc) from exc
        return self._parse_json(content, video_id, fatal=kwargs.get("fatal", True))

    def _artwork(self, renderer):
        thumbs = self._extract_thumbnails(
            renderer,
            (
                "thumbnail",
                ("musicThumbnailRenderer", "croppedSquareThumbnailRenderer"),
                "thumbnail",
            ),
        )
        squares = [
            thumb
            for thumb in thumbs
            if thumb["width"] and thumb["width"] == thumb["height"]
        ]
        if squares:
            return max(squares, key=lambda thumb: thumb["width"])["url"]

    def _music_reponsive_list_entry(self, renderer):
        title_path = (
            "flexColumns",
            0,
            "musicResponsiveListItemFlexColumnRenderer",
            "text",
        )
        entry = super()._music_reponsive_list_entry(renderer)
        if not entry:
            endpoint = (
                traverse_obj(
                    renderer,
                    (
                        (
                            (*title_path, "runs", 0, "navigationEndpoint"),
                            (
                                "overlay",
                                "musicItemThumbnailOverlayRenderer",
                                "content",
                                "musicPlayButtonRenderer",
                                "playNavigationEndpoint",
                            ),
                        ),
                        {dict},
                    ),
                    get_all=False,
                )
                or {}
            )
            watch = endpoint.get("watchEndpoint") or {}
            if (video_id := watch.get("videoId")) and not watch.get("playlistId"):
                entry = self.url_result(
                    f"{MUSIC_URL}/watch?{urlencode({'v': video_id})}",
                    ie="Youtube",
                    video_id=video_id,
                )
            else:
                entry = super()._music_reponsive_list_entry(
                    {"navigationEndpoint": endpoint}
                )
            if not entry:
                return None
        path = urlparse(entry["url"])
        title = self._get_text(renderer, title_path)
        playlist = parse_qs(path.query).get("list")
        if title:
            entry["title"] = title
        if path.path.startswith("/browse/VL"):
            entry["url"] = (
                f"{MUSIC_URL}/playlist?{urlencode({'list': entry['id'][2:]})}"
            )
        elif playlist:
            entry["url"] = f"{MUSIC_URL}/playlist?{urlencode({'list': playlist[0]})}"

        runs = traverse_obj(
            renderer,
            (
                "flexColumns",
                slice(1, None),
                "musicResponsiveListItemFlexColumnRenderer",
                "text",
                "runs",
                ...,
                {dict},
            ),
        )
        artists, album = [], None
        for run in runs:
            browse_id = (
                traverse_obj(
                    run, ("navigationEndpoint", "browseEndpoint", "browseId", {str})
                )
                or ""
            )
            if not (name := run.get("text")):
                continue
            if browse_id.startswith("UC"):
                artists.append(name)
            elif browse_id.startswith("MPRE"):
                album = name
        if not artists:
            labels = {
                "",
                "song",
                "album",
                "single",
                "ep",
                "трек",
                "композиция",
                "альбом",
                "сингл",
            }
            subtitle = []
            for run in runs:
                name = (run.get("text") or "").strip()
                if name in ("·", "•") and subtitle:
                    break
                if name.casefold() not in labels and name not in ("·", "•", album):
                    subtitle.append(name)
            if subtitle and not any(
                parse_duration(name) is not None for name in subtitle
            ):
                artists.append(" ".join(subtitle))
        if artists:
            entry["artist"] = ", ".join(dict.fromkeys(artists))

        if artwork := self._artwork(renderer):
            entry["thumbnail"] = artwork
        if path.path == "/watch" and not playlist and title:
            entry.update(
                extractor_key="Youtube",
                track=title,
                _player_music_song=True,
                _player_is_clip=False,
            )
            if album:
                entry["album"] = album
        return entry

    def _real_extract(self, url):
        parsed = urlparse(url)
        if parsed.path == "/search":
            return super()._real_extract(url)
        if parsed.path == "/playlist":
            browse_id = "VL" + parse_qs(parsed.query)["list"][0]
        else:
            browse_id = parsed.path.rsplit("/", 1)[-1]
        return self.playlist_result(self._playlist_songs(browse_id), browse_id)

    def _playlist_songs(self, browse_id):
        client = "web_music"
        query = {"browseId": browse_id}
        seen = set()
        album = {}
        while query:
            response = self._extract_response(
                browse_id,
                query,
                default_client=client,
                headers=self.generate_api_headers(default_client=client),
            )
            sections = traverse_obj(
                response,
                (
                    "contents",
                    (
                        "singleColumnBrowseResultsRenderer",
                        "twoColumnBrowseResultsRenderer",
                    ),
                    (("tabs", ..., "tabRenderer", "content"), "secondaryContents"),
                    "sectionListRenderer",
                    "contents",
                    ...,
                    {dict},
                ),
            )
            if browse_id.startswith("MPRE") and "browseId" in query:
                header = (
                    traverse_obj(
                        sections,
                        (..., "musicResponsiveHeaderRenderer", {dict}),
                        get_all=False,
                    )
                    or traverse_obj(
                        response, ("header", "musicDetailHeaderRenderer", {dict})
                    )
                    or {}
                )
                if name := self._get_text(header, "title"):
                    album["album"] = name
                if artwork := self._artwork(header):
                    album["thumbnail"] = artwork

            shelves = traverse_obj(
                sections,
                (..., ("musicPlaylistShelfRenderer", "musicShelfRenderer"), {dict}),
            )
            shelves += traverse_obj(
                response,
                (
                    (
                        (
                            "continuationContents",
                            (
                                "musicPlaylistShelfContinuation",
                                "musicShelfContinuation",
                            ),
                        ),
                        (
                            ("onResponseReceivedActions", "onResponseReceivedCommands"),
                            ...,
                            "appendContinuationItemsAction",
                        ),
                    ),
                    {dict},
                ),
            )
            query = None
            for shelf in shelves:
                rows = shelf.get("contents") or shelf.get("continuationItems") or []
                for row in rows:
                    renderer = traverse_obj(
                        row, ("musicResponsiveListItemRenderer", {dict})
                    )
                    if renderer and (
                        item := self._music_reponsive_list_entry(renderer)
                    ):
                        yield {**item, **album}
                query = (
                    self._extract_continuation(shelf)
                    or self._extract_continuation({"contents": rows})
                    or query
                )
            if query:
                token = query.get("continuation")
                if token in seen:
                    return
                seen.add(token)
