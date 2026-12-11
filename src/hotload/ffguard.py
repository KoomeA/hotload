"""Wall-clock limit for the FFmpeg/ffprobe runs that yt-dlp's post-processors make.

Why this exists: post-processing (merging video and audio, extracting audio, embedding subtitles, cutting SponsorBlock
segments) runs FFmpeg through `yt_dlp.utils.Popen.run` with no timeout. FFmpeg's own `-t`/`-fs` bound what it writes, but
not how long it takes, so a pathological input could hold a worker slot until the job timeout. Worse, that timeout only
cancels the coroutine: the download thread and its FFmpeg child keep running after the job has been reported failed.

Inside `limit(seconds)`, the FFmpeg/ffprobe runs made by this thread share one wall-clock budget of `seconds`: each
`Popen.run` gets the time that is left as its timeout. On expiry the child is killed (yt-dlp's `communicate_or_kill`) and a
PostProcessingError is raised, which yt-dlp reports as a normal download error. Once the budget is spent, further runs fail
at once, so a step that tolerates a failed run (a duration probe) cannot restart the clock. The budget is per job, not
per run: a job with several slow steps (merge, audio extraction, thumbnail, metadata) still ends in time.
Threads outside a `limit()` are unaffected, and a call that already passes its own timeout keeps it.

Scope: only `Popen.run`. The FFmpeg that yt-dlp uses as a *downloader* (trimming, live recording) is started differently
and is bounded by its own `-t` and `-rw_timeout` arguments (engine.build_download_opts).
"""

import subprocess
import threading
import time
from contextlib import contextmanager

from yt_dlp.utils import Popen, PostProcessingError

_state = threading.local()
_real_run = Popen.run.__func__


class ProcessingTimeout(PostProcessingError):
    pass


def _limited_run(cls, *args, timeout=None, **kwargs):
    budget = getattr(_state, "budget", None)
    if timeout is not None or budget is None:
        return _real_run(cls, *args, timeout=timeout, **kwargs)
    message = f"Processing took longer than {budget['total']:g} seconds and was stopped"
    left = budget["total"] - budget["used"]
    if left <= 0:
        raise ProcessingTimeout(message)
    started = time.monotonic()
    try:
        return _real_run(cls, *args, timeout=left, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise ProcessingTimeout(message) from exc
    finally:
        budget["used"] += time.monotonic() - started


def install() -> None:
    """Idempotent. Harmless for threads outside a limit()."""
    if Popen.__dict__["run"].__func__ is not _limited_run:
        Popen.run = classmethod(_limited_run)


@contextmanager
def limit(seconds: float | None):
    """Give the FFmpeg/ffprobe runs this thread makes inside the block `seconds` of wall-clock time in total
    (None or 0: no limit)."""
    previous = getattr(_state, "budget", None)
    _state.budget = {"total": seconds, "used": 0.0} if seconds else None
    try:
        yield
    finally:
        _state.budget = previous


install()
