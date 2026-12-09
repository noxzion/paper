import fcntl
import gzip
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from .metadata import is_youtube

CACHE_INFO_FIELDS = (
    "id",
    "title",
    "artist",
    "track",
    "album",
    "uploader",
    "duration",
    "description",
    "thumbnail",
    "extractor",
    "extractor_key",
    "webpage_url",
    "is_live",
    "live_status",
    "has_drm",
    "url",
    "_type",
    "_player_is_clip",
    "_player_music_song",
)


def cache_metadata(info):
    fields = {
        name: info[name]
        for name in CACHE_INFO_FIELDS
        if isinstance(info.get(name), (str, int, float, bool))
    }
    if info.get("categories"):
        fields["categories"] = info["categories"]
    return fields


class MediaCache:
    def __init__(self, root=None):
        if root is None:
            base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
            root = base / "terminal-music-player" / "v1"
        self.root = Path(root).expanduser().resolve()
        self.media_dir = self.root / "media"
        self.art_dir = self.root / "artwork"
        self.metadata_dir = self.root / "metadata"
        self.lock_dir = self.root / "locks"

    @staticmethod
    def key(entry, variant):
        extractor = (entry.get("extractor_key") or entry.get("extractor") or "").lower()
        if extractor.startswith("youtube") or is_youtube(entry):
            extractor = "youtube"
        identity = (
            entry.get("id")
            or entry.get("webpage_url")
            or entry.get("original_url")
            or entry.get("url")
            or ""
        )
        value = f"{variant}\0{extractor}\0{identity}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def output_template(self, key):
        directory = self.media_dir / key
        directory.mkdir(parents=True, exist_ok=True)
        return str(directory / "%(id)s.%(ext)s")

    def lock(self, key):
        return _CacheLock(self.lock_dir / f"{key}.lock")

    def _atomic_write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", dir=path.parent
        )
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def _write_record(self, name, record):
        data = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        self._atomic_write(
            self.metadata_dir / (name + ".gz"),
            gzip.compress(data, compresslevel=9, mtime=0),
        )

    def _read_record(self, name):
        data = gzip.decompress((self.metadata_dir / (name + ".gz")).read_bytes())
        record = json.loads(data)
        if not isinstance(record, dict):
            raise ValueError("Invalid cache record")
        return record

    def get_info(self, key, max_age=None):
        try:
            record = self._read_record(f"info-{key}.json")
            if max_age is not None and time.time() - record["saved_at"] > max_age:
                return None
            return record["data"]
        except (OSError, EOFError, ValueError, TypeError, KeyError):
            return None

    def store_info(self, key, data):
        self._write_record(f"info-{key}.json", {"saved_at": time.time(), "data": data})

    def _cached_file(self, relative):
        if not relative:
            return None
        root = self.root.resolve()
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            return None
        return path if path.is_file() and path.stat().st_size > 0 else None

    def get_media(self, key):
        try:
            record = self._read_record(f"media-{key}.json")
            path = self._cached_file(record.get("file"))
        except (OSError, EOFError, ValueError, TypeError):
            return None
        if not path:
            return None
        if record.get("size") != path.stat().st_size:
            self.invalidate_media(key)
            return None
        return {"filepath": str(path), "info": record.get("info") or {}}

    def invalidate_media(self, key):
        metadata_path = self.metadata_dir / f"media-{key}.json.gz"
        try:
            record = self._read_record(f"media-{key}.json")
            path = self._cached_file(record.get("file"))
            if path:
                path.unlink()
        except (OSError, EOFError, ValueError, TypeError):
            pass
        try:
            metadata_path.unlink()
        except OSError:
            pass

    def store_media(self, key, path, info):
        path = Path(path).resolve()
        try:
            relative = str(path.relative_to(self.root))
        except ValueError as exc:
            raise ValueError(
                "Media cache only accepts files inside its cache directory"
            ) from exc
        if not path.is_file() or path.stat().st_size == 0:
            return
        fields = cache_metadata(info)
        self._write_record(
            f"media-{key}.json",
            {
                "file": relative,
                "size": path.stat().st_size,
                "info": fields,
            },
        )

    def get_art(self, key):
        try:
            record = self._read_record(f"art-{key}.json")
            path = self._cached_file(record.get("file"))
            if not path:
                return None
            if path.stat().st_size != record.get("size"):
                return None
            return path.read_bytes(), record.get("label", "Обложка · кэш")
        except (OSError, EOFError, ValueError, TypeError):
            return None

    def store_art(self, key, data, label):
        path = self.art_dir / f"{key}.img"
        self._atomic_write(path, data)
        self._write_record(
            f"art-{key}.json",
            {
                "file": str(path.relative_to(self.root)),
                "size": len(data),
                "label": label,
            },
        )


class _CacheLock:
    def __init__(self, path):
        self.path = path
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        fcntl.flock(self.file.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        self.file.close()
