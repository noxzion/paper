import argparse
import curses
import logging
import os
import shutil

from .ui import run


def main():
    parser = argparse.ArgumentParser(description="PPR ASCII player")
    parser.add_argument(
        "query",
        nargs="?",
        help="Название, ссылка YouTube Music или ссылка на клип YouTube",
    )
    parser.add_argument(
        "--cache-dir",
        help="Каталог постоянного кэша (по умолчанию $XDG_CACHE_HOME/terminal-music-player/v1)",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Монохромный вывод: без ANSI-цветов, изображения из блоков",
    )
    args = parser.parse_args()
    logging.basicConfig(
        filename="player.log", level=logging.WARNING, format="%(asctime)s %(message)s"
    )
    if not shutil.which("ffplay") or not shutil.which("ffmpeg"):
        parser.error("Установите пакет FFmpeg с ffmpeg и ffplay")
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(run, args)
    except (Exception, KeyboardInterrupt) as exc:
        print("Остановка:", exc)
