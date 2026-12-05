"""Caption lifetime shared by the Windows and Mac playback meters."""
import contextlib
import math
import threading
import time


class CaptionPlayback:
    def _init_captions(self, publisher):
        self._captions = publisher
        self._caption_run = self._caption_pending = self._caption_shown = None
        self._caption_hold = self._caption_deadline = None
        self._caption_condition = threading.Condition()
        self._caption_closed = self._caption_suspended = self._caption_empty = self._caption_restore = False
        self._caption_opening = False
        self._caption_worker = None
        self._caption_retired = None
        if publisher is not None:
            try:
                worker = threading.Thread(target=self._expire_caption, name="caption expiry", daemon=True)
                worker.start()
            except RuntimeError:
                self._release_captions()
            else:
                self._caption_worker = worker

    def caption_start(self, job, *, inline=False):
        if self._captions is None:
            return
        with self._caption_condition:
            if not inline:
                self._clear_caption()
            if (self._captions is not None and not self._caption_suspended
                    and not job.get("_policy_headphones_only")
                    and (job.get("kind", "speak") == "speak"
                         or job.get("_policy_priority") in ("permission", "question"))):
                self._caption_run = time.monotonic_ns()
                self._caption_opening = ("_progress_key" in job and job.get("_progress_kind") == "opening")
            else:
                self._caption_run = None
                self._caption_opening = False

    def caption_piece(self, index, text):
        if self._caption_run is not None and self._caption_shown != index:
            with self._caption_condition:
                if self._caption_run is not None and self._caption_shown != index:
                    self._caption_pending = index, text

    def caption_boundary(self, *, failed=False):
        if self._captions is None:
            return
        with self._caption_condition:
            if failed or self._caption_shown is None:
                self._clear_caption()
            self._caption_pending = self._caption_shown = None

    def _caption_write(self, stream):
        # Called only for audible PCM after the sink accepts the write.
        if self._caption_run is None:
            return
        with self._caption_condition:
            if self._caption_pending is None and self._caption_shown is None:
                return
            if self._caption_pending is not None:
                latency = getattr(stream, "latency", 0.)
                if not isinstance(latency, (int, float)) or not math.isfinite(latency):
                    latency = 0.
                # Leave a short window for the sink and the next piece, never a synthesis timeout.
                self._caption_grace = min(.25, max(.16, latency + .08))
                index, text = self._caption_pending
                if not self._send_caption(self._caption_run, index, text):
                    return
                self._caption_shown, self._caption_pending = index, None
                self._caption_hold = self._caption_run, index
                self._caption_empty = False
            if self._caption_deadline is None:
                self._caption_condition.notify()
            self._caption_deadline = time.monotonic() + self._caption_grace

    def _send_caption(self, *snapshot):
        if self._captions is None:
            return False
        try:
            if snapshot:
                self._captions.publish(*snapshot)
            else:
                self._captions.clear()
        except Exception:
            self._caption_retired, self._captions = self._captions, None
            self._caption_run = self._caption_pending = self._caption_shown = None
            self._caption_condition.notify()
            return False
        return True

    def _clear_caption(self, *, hold=False, keep_pending=False):
        if self._caption_hold is not None:
            if hold:
                self._send_caption(*self._caption_hold, "")
            else:
                self._send_caption()
            self._caption_hold = None
            self._caption_deadline = None
            # Keep the identity of a textless transition until the next publish or clear.
            self._caption_empty = hold
        elif not hold and self._caption_empty:
            self._send_caption()
            self._caption_empty = False
        if not keep_pending:
            self._caption_pending = None
        self._caption_shown = None

    def caption_clear(self):
        if self._captions is None:
            return
        with self._caption_condition:
            self._clear_caption()
            self._caption_run = None
            self._caption_opening = False
            self._caption_restore = False

    def caption_finish(self, grace=0.35):
        """Hold an opening confirmation caption briefly (350 ms) so a fast final reply transitions smoothly."""
        if self._captions is None:
            return
        with self._caption_condition:
            if self._caption_opening and self._caption_hold is not None and self._caption_worker is not None:
                self._caption_run = None
                self._caption_opening = False
                self._caption_restore = False
                self._caption_deadline = time.monotonic() + grace
                self._caption_condition.notify()
                return
            self._clear_caption()
            self._caption_run = None
            self._caption_opening = False
            self._caption_restore = False

    @contextlib.contextmanager
    def _caption_inline(self):
        if self._captions is None:
            yield
            return
        with self._caption_condition:
            resume = self._caption_run is not None
            self._clear_caption(hold=resume)
            self._caption_run = None
            self._caption_restore = resume
        try:
            yield
        finally:
            with self._caption_condition:
                self._clear_caption(hold=self._caption_restore)
                if self._caption_restore and self._captions is not None:
                    self._caption_run = time.monotonic_ns()
                else:
                    self._caption_run = None
                self._caption_restore = False

    def caption_power(self, suspended):
        if self._captions is None:
            return
        with self._caption_condition:
            self._caption_suspended = suspended
            self._clear_caption()
            self._caption_run = None
            self._caption_restore = False

    def _expire_caption(self):
        condition = self._caption_condition
        while True:
            with condition:
                retired, self._caption_retired = self._caption_retired, None
                if self._caption_closed and retired is None:
                    return
                if retired is not None:
                    pass
                elif self._caption_deadline is None:
                    condition.wait()
                else:
                    remaining = self._caption_deadline - time.monotonic()
                    if remaining <= 0:
                        self._clear_caption(keep_pending=True)
                    else:
                        condition.wait(remaining)
            if retired is not None:
                with contextlib.suppress(Exception):
                    retired.close()

    def _release_captions(self):
        if self._captions is not None:
            with contextlib.suppress(Exception):
                self._captions.close()
            self._captions = None

    def _close_captions(self):
        with self._caption_condition:
            self._caption_closed = True
            self._clear_caption()
            self._caption_run = None
            self._release_captions()
            self._caption_condition.notify()
