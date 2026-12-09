import signal
import subprocess


def suspend(proc, paused):
    if proc is not None and proc.poll() is None:
        try:
            proc.send_signal(signal.SIGSTOP if paused else signal.SIGCONT)
        except ProcessLookupError:
            pass


def stop(proc):
    if proc is not None and proc.poll() is None:
        suspend(proc, False)
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
