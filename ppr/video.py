import json
import logging
import math
import shutil
import subprocess
import threading
from collections import deque

from PIL import Image

from .process import stop

UI_FPS = 24


def has_video_stream(path):
    if not path or not shutil.which("ffprobe"):
        return False
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                path,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        return result.returncode == 0 and result.stdout.strip() == "video"
    except (OSError, subprocess.TimeoutExpired):
        return False


def video_info(path, width=160):
    if not path or not shutil.which("ffprobe"):
        return None
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,duration:stream_tags=DURATION:format=duration",
                "-of",
                "json",
                path,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        info = json.loads(result.stdout)
        stream = info["streams"][0]
        source_width, source_height = stream["width"], stream["height"]
        if source_width <= 0 or source_height <= 0:
            return None
        dimensions = width, max(1, round(width * source_height / source_width))
        for value in (
            stream.get("duration"),
            stream.get("tags", {}).get("DURATION"),
            info.get("format", {}).get("duration"),
        ):
            try:
                duration = 0.0
                for part in str(value).split(":"):
                    duration = duration * 60 + float(part)
            except ValueError:
                continue
            if math.isfinite(duration) and duration > 0:
                return dimensions, duration
        return dimensions, None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, IndexError):
        return None


def video_frame_size(path, width=160):
    if info := video_info(path, width):
        return info[0]


class VideoStream:
    FPS = UI_FPS
    WIDTH = 160

    def __init__(
        self, path, *, dimensions=None, clocked=False, loop=False, duration=None
    ):
        self.path = path
        self.dimensions = dimensions
        self.clocked = clocked
        self.loop = loop
        self.duration = duration
        self.proc = None
        self.thread = None
        self.frame = None
        self.failed = False
        self._lock = threading.Condition()
        self.frames = deque()
        self.frame_index = 0
        self.offset = 0
        self.stopping = False

    def start(self, offset=0):
        self.stop()
        if self.dimensions:
            source_width, source_height = self.dimensions
            size = self.WIDTH, max(1, round(self.WIDTH * source_height / source_width))
        else:
            info = video_info(self.path, self.WIDTH)
            size, self.duration = info if info else (None, None)
        if not size:
            with self._lock:
                self.frame, self.failed = None, True
            return
        width, height = size
        scale = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,fps={self.FPS}"
        )
        seek_time = max(0, offset)
        if self.loop and self.duration:
            seek_time %= self.duration
            if self.duration - seek_time < 1 / self.FPS:
                seek_time = 0
        seek = ["-ss", str(seek_time)] if seek_time else []
        if self.loop and seek_time and self.duration:
            inputs = [
                *seek,
                "-an",
                "-i",
                self.path,
                "-stream_loop",
                "-1",
                "-an",
                "-i",
                self.path,
            ]
            filters = [
                "-filter_complex_threads",
                "1",
                "-filter_complex",
                f"[0:v:0][1:v:0]concat=n=2:v=1:a=0,{scale}[video]",
                "-map",
                "[video]",
            ]
        elif self.loop:
            inputs = ["-stream_loop", "-1", "-an", "-i", self.path]
            if seek_time:
                scale = f"trim=start={seek_time},setpts=PTS-STARTPTS,{scale}"
            filters = ["-map", "0:v:0", "-vf", scale]
        else:
            inputs = [*seek, "-i", self.path]
            filters = ["-map", "0:v:0", "-vf", scale]
        try:
            proc = subprocess.Popen(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    *([] if self.clocked else ["-re"]),
                    *inputs,
                    *filters,
                    "-an",
                    "-threads:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            logging.warning("Video stream failed: %s", exc)
            with self._lock:
                self.frame, self.failed = None, True
            return
        with self._lock:
            self.failed = False
            self.frame = None
            self.frames.clear()
            self.frame_index = 0
            self.offset = offset
            self.stopping = False
        self.proc = proc
        self.thread = threading.Thread(
            target=self._read, args=(proc.stdout, width, height), daemon=True
        )
        self.thread.start()

    def _read(self, stdout, width, height):
        frame_size = width * height * 3
        produced = False
        while True:
            try:
                data = stdout.read(frame_size)
            except (OSError, ValueError):
                break
            if len(data) < frame_size:
                break
            try:
                frame = Image.frombytes("RGB", (width, height), data)
            except ValueError:
                break
            produced = True
            with self._lock:
                if self.clocked:
                    self._lock.wait_for(
                        lambda: len(self.frames) < self.FPS or self.stopping
                    )
                    if self.stopping:
                        break
                    self.frames.append(frame)
                else:
                    self.frame = frame
        if not produced:
            with self._lock:
                self.failed = True

    def latest(self, position=None):
        with self._lock:
            if self.clocked and position is not None:
                index = int((position - self.offset) * self.FPS)
                while self.frames and self.frame_index <= index:
                    self.frame = self.frames.popleft()
                    self.frame_index += 1
                self._lock.notify()
            return self.frame, self.failed

    def stop(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        with self._lock:
            self.stopping = True
            self._lock.notify()
        stop(proc)
        if self.thread:
            self.thread.join()
            self.thread = None
        if proc.stdout:
            proc.stdout.close()
