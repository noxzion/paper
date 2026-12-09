import os
import re
import subprocess
from collections import deque
from threading import Lock, Thread

from PIL import Image

from .process import stop, suspend


class AudioStream:
    WIDTH = 128
    HEIGHT = 48
    FPS = 48

    def __init__(self, path):
        self.path = path
        self.decoder = self.player = None
        self.readers = []
        self.lock = Lock()
        self.offset = 0
        self.clock = None
        self.frames = deque(maxlen=self.FPS * 2)
        self.last_frame = None
        self.last_levels = ()

    def start(self, offset=0):
        self.stop()
        self.offset = offset
        self.clock = None
        self.frames.clear()
        self.last_frame = None
        self.last_levels = ()
        read_fd, write_fd = os.pipe()
        graph = (
            "[0:a:0]aresample=48000,asplit[play][meter];"
            f"[meter]showfreqs=s={self.WIDTH}x{self.HEIGHT}:r={self.FPS}:"
            "ascale=cbrt:fscale=log:win_size=4096:overlap=0.75:colors=white|white,"
            "format=gray[spectrum]"
        )
        seek = ["-ss", str(offset)] if offset else []
        try:
            self.decoder = subprocess.Popen(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-re",
                    *seek,
                    "-i",
                    self.path,
                    "-filter_complex_threads",
                    "1",
                    "-filter_complex",
                    graph,
                    "-map",
                    "[play]",
                    "-ac",
                    "2",
                    "-c:a",
                    "pcm_s16le",
                    "-f",
                    "wav",
                    "pipe:1",
                    "-map",
                    "[spectrum]",
                    "-r",
                    str(self.FPS),
                    "-c:v",
                    "rawvideo",
                    "-threads:v",
                    "1",
                    "-f",
                    "rawvideo",
                    f"pipe:{write_fd}",
                ],
                pass_fds=(write_fd,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self.player = subprocess.Popen(
                [
                    "ffplay",
                    "-nodisp",
                    "-autoexit",
                    "-loglevel",
                    "error",
                    "-stats",
                    "-f",
                    "wav",
                    "-probesize",
                    "32",
                    "-analyzeduration",
                    "0",
                    "-i",
                    "pipe:0",
                ],
                stdin=self.decoder.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env={**os.environ, "AV_LOG_FORCE_NOCOLOR": "1"},
            )
        except OSError:
            os.close(read_fd)
            self.stop()
            raise
        finally:
            os.close(write_fd)
            if self.decoder is not None:
                self.decoder.stdout.close()

        self.readers = [
            Thread(
                target=self._read_spectrum,
                args=(os.fdopen(read_fd, "rb"),),
                daemon=True,
            ),
            Thread(target=self._read_clock, args=(self.player.stderr,), daemon=True),
        ]
        for reader in self.readers:
            reader.start()

    def _read_spectrum(self, stream):
        frame_size = self.WIDTH * self.HEIGHT
        with stream:
            index = 0
            while len(data := stream.read(frame_size)) == frame_size:
                with self.lock:
                    self.frames.append((index, data))
                index += 1

    def _read_clock(self, stream):
        with stream:
            buffer = b""
            while chunk := stream.read1(4096):
                *lines, buffer = (buffer + chunk).split(b"\r")
                for line in lines:
                    match = re.search(rb"(-?\d+\.\d+)\s+M-A:", line)
                    if match:
                        with self.lock:
                            self.clock = max(float(match[1]), self.clock or 0.0)

    @property
    def position(self):
        with self.lock:
            return None if self.clock is None else self.offset + self.clock

    @property
    def ended(self):
        return self.player is not None and self.player.poll() is not None

    @property
    def failed(self):
        return self.ended and (
            self.position is None
            or self.player.returncode != 0
            or self.decoder.poll() not in (None, 0)
        )

    def levels(self, position):
        if position is None:
            return ()
        index = int((position - self.offset) * self.FPS)
        with self.lock:
            frame = next(
                (data for number, data in reversed(self.frames) if number <= index),
                None,
            )
        if frame is None or frame is self.last_frame:
            return self.last_levels

        measured = Image.frombytes("L", (self.WIDTH, self.HEIGHT), frame)
        levels = []
        for column in range(self.WIDTH):
            box = measured.crop((column, 0, column + 1, self.HEIGHT - 1)).getbbox()
            levels.append(
                (self.HEIGHT - 1 - box[1]) / (self.HEIGHT - 1) if box else 0.0
            )
        self.last_frame, self.last_levels = frame, levels
        return levels

    def pause(self, paused):
        suspend(self.player, paused)
        suspend(self.decoder, paused)

    def stop(self):
        stop(self.player)
        stop(self.decoder)
        if self.decoder is not None:
            self.decoder.stdout.close()
        for reader in self.readers:
            reader.join()
        self.player = self.decoder = None
        self.readers = []
