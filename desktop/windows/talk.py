"""UI-independent microphone and echo lifecycle. All methods run on the UI thread."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from secrets import token_hex
from threading import Event
import time

from .capture import FRAME_BYTES, FRAME_SAMPLES, SAMPLE_RATE, Microphone, ReplyVAD, cue, pcm_level, pcm_wav
from .voice_settings import voice_cooldown
from .backend import CancelledRequest, PairingRejected, RemoteBackend, RequestCancellation
from .delivery import DeliveryResult, UNKNOWN, direct_result, receipt_result, valid_claim, valid_upload

GUARD_S = 0.3
MAX_CAPTURE_S = 30
MAX_CAPTURE_FRAMES = MAX_CAPTURE_S * SAMPLE_RATE // FRAME_SAMPLES
LIMIT_WARNING_S = 5
DRAFT_S = 55
VOICE_HOLD_S = 60
PREVIEW_INTERVAL_S = 1.0
PREVIEW_FRAMES = 5 * SAMPLE_RATE // FRAME_SAMPLES


@dataclass
class Capture:
    mode: str
    deadline: float
    window: dict | None = None
    mic: object = None
    vad: object = None
    frames: list = field(default_factory=list)
    hold: object = None
    claim: object = None
    preparing: object = None
    idle_since: float | None = None
    target: tuple[str, str] | None = None
    hint: tuple[str, str] | None = None
    dictation: object = None
    recipient_changed: bool = False
    ready: bool = False
    limit_warned: bool = False
    incomplete: bool = False
    hands_free: bool = True
    checked_frames: int = 0
    transients_guarded: bool = False
    level: float = 0.0
    partial: str = ""
    hints: object = None
    preview_at: float = 0.0
    preview_frames: int = 0
    prefix: dict | None = None
    recipient_check: object = None


class Talk:
    def __init__(self, backend, *, device, speaker_status, notice, echo, recording,
                 consent=False, clock=time.monotonic, wall=time.time,
                 mic=Microphone, vad=ReplyVAD, beep=cue, executor=None, delivery_changed=lambda _phase: None,
                 check_recipient=None, upload_notice=None, call_soon=lambda callback: callback(),
                 cooldown=None):
        self.backend = backend
        self.device = device
        self.speaker_status = speaker_status  # (local speaker alive, playback/queue busy)
        self.notice = notice
        self.upload_notice = upload_notice or (lambda message, *, show=False: notice(message))
        self.call_soon = call_soon
        self.closed = False
        self.echo = echo
        self.recording = recording
        self.consent = consent
        self.clock, self.wall = clock, wall
        self.last_confirmed_at = None
        self.mic, self.vad, self.beep = mic, vad, beep
        self.io = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire voice")
        self.controls = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire microphone controls")
        self.preview = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire voice preview")
        self.preview_work = None
        self.cooldown = cooldown
        self.capture = self.pending = self.draft = None
        self.pending_target = None
        self.pending_changed = False
        self.pending_dictation = False
        self.pending_prefix = None
        self.upload = None
        self.connected = False
        self.state = {}
        self.previous_held = True  # require an up transition even if launched while held
        self.delivering = None
        self.delivery_changed = delivery_changed
        self.check_recipient = check_recipient
        self.delivery_phase = ""
        self.delivery_result = None
        self.send_request = None
        self.wake_allowed = None
        self.wake_send = None
        self.wake_receipts = None
        self.wake_cancel = None
        self.wake_hold_until = 0

    def event(self, kind, data):
        if kind == "state":
            self.connected, self.state = True, data
            if not self.eligible():
                self.cancel_reply()
        elif kind == "disconnect":
            self.connected = False
            if self.upload is not None:
                self.cancel()
            self.cancel_reply()
        elif kind == "line" and data.get("device") == self.device and self.capture and self.capture.window:
            self.cancel()
        elif kind == "window":
            self.arm(data)

    def eligible(self):
        state = self.state
        reply = state.get("reply_window")
        return (self.consent and self.connected and state.get("you") == self.device
                and state.get("speaker") == self.device and state.get("muted") is False
                and isinstance(reply, dict) and reply.get("enabled") is True)

    def arm(self, event):
        if not self.eligible() or event.get("device") != self.device:
            return
        if self.capture and self.capture.mode == "reply" and not self.capture.claim:
            self.cancel()
        if any((self.capture, self.pending, self.draft, self.delivering, self.previous_held)):
            return
        try:
            left = datetime.fromisoformat(event["expires_at"]).timestamp() - self.wall()
            if not 0 < left <= 12 or not all(isinstance(event[k], str) and event[k]
                                             for k in ("id", "thread", "origin")):
                return
        except (KeyError, ValueError, TypeError, OSError, OverflowError):
            return
        self.capture = Capture("reply", self.clock() + left, window=event,
                               preparing=self.io.submit(self.vad))

    def _open(self, capture):
        try:
            capture.mic = self.mic()
        except Exception:
            self.cancel()
            self.notice("Microphone unavailable. Check Windows microphone access.")

    def _ready(self, capture):
        capture.ready = True
        if capture.window:
            self.beep(True)
        self.recording(True)

    def _hold(self, capture):
        backend, target = self.backend, capture.target
        check = capture.recipient_check or self.check_recipient
        if not target or check is None:
            capture.hold = self.controls.submit(backend.listening, True)
            return

        def hold():
            backend.listening(True)
            try:
                return check(backend, dict(zip(("origin", "thread"), target)))
            except Exception:
                return False

        capture.hold = self.controls.submit(hold)

    def _release(self, capture):
        if capture.hints:
            capture.hints.cancel()
        if capture.preparing:
            capture.preparing.cancel()
        if self.preview_work and self.preview_work[0] is capture:
            future = self.preview_work[1]
            future.cancel()
            self.preview_work = None, future
        try:
            if capture.hold and not capture.hold.cancel():
                self.controls.submit(self.backend.listening, False)
        finally:
            if capture.mic:
                try:
                    capture.mic.close()
                except Exception:
                    self.notice("Windows reported an error closing the microphone.")
                self.recording(False)
                if capture.window and capture.ready:
                    try:
                        self.beep(False)
                    except RuntimeError:
                        pass
            else:
                self.recording(False)

    def cancel_reply(self):
        if ((self.capture and self.capture.window) or (self.pending and self.pending[1])
                or (self.draft and self.draft[1] and not self.delivery_dispatched())):
            self.cancel()

    def delivery_dispatched(self):
        return bool(self.draft and (self.delivery_phase == "unknown"
                                   or self.send_request and self.send_request.started))

    def cancel(self):
        capture, self.capture = self.capture, None
        upload, self.upload = self.upload, None
        pending, self.pending = self.pending, None
        if pending:
            future, window, _ = pending
            if upload:
                backend = self.backend
                release = (lambda: self.controls.submit(backend.cancel_claim, window["id"])
                           ) if (window and not future.done() and isinstance(backend, RemoteBackend)
                                 and not backend.pairing_rejected) else None
                upload.cancel(release)
                future.add_done_callback(lambda result: self.upload_result(result, backend, cancelled=True))
            future.cancel()
        if self.wake_cancel:
            self.wake_cancel.set()
            self.wake_cancel = None
        if self.send_request:
            self.send_request.cancel()
            self.send_request = None
        if self.delivering is not None:
            self.delivering.cancel()
            self.delivering = None
        self.delivery_phase = ""
        self.delivery_result = None
        self.draft = None
        self.pending_target = None
        self.pending_changed = False
        self.pending_dictation = False
        self.pending_prefix = None
        self.wake_allowed = None
        self.wake_send = None
        self.wake_receipts = None
        try:
            if capture:
                if capture.claim and isinstance(self.backend, RemoteBackend) and not self.backend.pairing_rejected:
                    self.controls.submit(self.backend.cancel_claim, capture.window["id"])
                for work in (capture.preparing, capture.claim):
                    if work:
                        work.cancel()
                self._release(capture)
        finally:
            self.echo(None)

    def upload_result(self, future, backend, *, cancelled=False):
        if future.cancelled() or self.backend is not backend or getattr(backend, "pairing_rejected", False) is True:
            return
        try:
            result = future.result()
        except Exception:
            if not cancelled:
                raise
            return
        if not cancelled:
            return result
        settled = (isinstance(result, DeliveryResult) and result.status == "settled"
                   or isinstance(result, dict) and result.get("verdict") == "card_answered" and valid_upload(result))
        if settled:
            def report():
                if not self.closed and self.backend is backend and getattr(backend, "pairing_rejected", False) is not True:
                    self.last_confirmed_at = self.clock()
                    self.notice("Your recording had already reached the hub: it recorded your answer.")

            self.call_soon(report)

    def _finish(self, capture, now):
        self.capture = None
        frames = capture.vad.frames if capture.window and capture.vad else capture.frames
        capture.vad = None
        self._release(capture)
        if not frames or (capture.window and not capture.claim):
            if capture.prefix:
                self._suggest(dict(capture.prefix, auto_send_voice=False), None, now + DRAFT_S, now)
            elif capture.dictation is not None:
                self.upload_notice("No audio captured. Choose Dictate in the thread to try again.")
            return
        expiry = now + DRAFT_S
        key = token_hex(16) if self.state.get("delivery_receipts") is True else None
        self.upload = cancellation = RequestCancellation(lambda: self.clock() < expiry)
        request = self.io.submit(self._upload, self.backend, cancellation, key, expiry, capture, frames)
        self.pending = request, capture.window, expiry
        self.pending_target = capture.target
        self.pending_changed = capture.recipient_changed
        self.pending_dictation = capture.dictation is not None
        self.pending_prefix = capture.prefix

    def _upload(self, backend, cancellation, key, expiry, capture, frames):
        if capture.dictation is not None:
            return self._upload_dictation(backend, cancellation, expiry, capture, frames)
        changed = capture.hold is not None and capture.hold.result() is False
        if changed:
            return DeliveryResult("refused", "reply_target_unavailable")
        if (not capture.window and not capture.incomplete
                and isinstance(backend, RemoteBackend) and capture.hints is not None):
            try:
                fetched_hints = capture.hints.result()
            except Exception:
                fetched_hints = None
            if fetched_hints:
                try:
                    hint_target = capture.hint or capture.target
                    extra = {"hint_target": hint_target} if hint_target else {}
                    data = backend.recognize_voice(
                        b"".join(frames), cancellation=cancellation, hints=fetched_hints, **extra
                    )
                except (CancelledRequest, PairingRejected):
                    return None
                except Exception:
                    if cancellation.started:
                        return UNKNOWN
                    data = None
                if data is not None:
                    return data if valid_upload(data) else direct_result(data, None, "utterance")
        args, target, card = (), None, None
        if capture.window:
            claim = capture.claim.result()
            if not valid_claim(claim, capture.window):
                return DeliveryResult("refused", "window_unavailable")
            args = (capture.window["thread"], capture.window["id"])
            target = {field: capture.window[field] for field in ("origin", "thread")}
            card = claim.get("card")
            if card:
                if capture.incomplete:
                    if isinstance(backend, RemoteBackend):
                        self.controls.submit(backend.cancel_claim, capture.window["id"])
                    return DeliveryResult("refused", "incomplete_card")
                target["card"] = card
        wav = pcm_wav(frames)
        if cancellation.cancelled or self.clock() >= expiry:
            return None
        options = {"receipt_key": key} if key else {}
        capture_incomplete = capture.incomplete
        data = None
        try:
            if isinstance(backend, RemoteBackend):
                options["cancellation"] = cancellation
                hint_target = capture.hint or capture.target
                if hint_target:
                    options["hint_target"] = hint_target
            else:
                cancellation.begin()
            data = backend.utterance(wav, *args, **options)
        except PairingRejected:
            return None
        except Exception:
            pass
        finally:
            del wav, frames, capture
        outcome = direct_result(data, key, "utterance", target)
        if not card and target and valid_upload(data) and data["verdict"] in ("card_answered", "card_retry"):
            card = data["card"]
            target["card"] = card
        if outcome.status == "unknown" and cancellation.started:
            if cancellation.release is not None:
                try:
                    cancellation.release.result(timeout=5)
                except Exception:
                    pass  # An older hub may not support releasing a claim.
            outcome = self.read_once(backend, key, "utterance", target)
        if cancellation.cancelled:
            return outcome if outcome.status == "settled" else None
        if outcome.status == "unknown":
            return self.question_outcome(backend, card, target) if card and cancellation.started else UNKNOWN
        if outcome.status in ("review", "settled") and valid_upload(data):
            return dict(data, incomplete=True) if capture_incomplete else data
        return outcome

    def _upload_dictation(self, backend, cancellation, expiry, capture, frames):
        """Recognize verbatim speech bound to the thread checked during capture."""
        if capture.hold and capture.hold.result() is False:
            return DeliveryResult("refused", "thread_unavailable")
        origin, thread = capture.target
        card = capture.dictation
        incomplete = capture.incomplete
        prefix = capture.prefix
        try:
            if cancellation.cancelled or self.clock() >= expiry:
                return None
            data = None
            options = {}
            if isinstance(backend, RemoteBackend):
                options["cancellation"] = cancellation
                data = backend.recognize_voice(b"".join(frames), cancellation=cancellation,
                                               dictation=capture.target)
            if data is None and not cancellation.cancelled:
                data = backend.dictate(pcm_wav(frames), origin, thread, **options)
        except (PairingRejected, CancelledRequest):
            return None
        except Exception:
            return UNKNOWN
        if not isinstance(data, dict) or "transcript" not in data:
            # A refusal (unavailable thread, rejected speaker) or a lost response.
            if isinstance(data, dict) and data.get("status") == "refused":
                return DeliveryResult("refused", data.get("code", "refused"))
            return UNKNOWN
        transcript = data.get("transcript")
        verification = data.get("verification", "off")
        if not isinstance(transcript, str) or not transcript.strip():
            return {"verdict": "empty", "verification": verification, "candidates": [],
                    "sessions": [], "address": "", "transcript": transcript or "",
                    "message": "", "echo": None, "risky": False}
        if not isinstance(card, dict) or card.get("origin") != origin or card.get("thread") != thread:
            return DeliveryResult("refused", "thread_unavailable")
        if prefix:
            transcript = prefix["message"].rstrip() + " " + transcript.lstrip()
        from talkback import risky

        tripwire = data.get("tripwire_risky", False) is not False or risky(transcript, data.get("language"))
        return dict(
            verdict="send",
            message=transcript,
            transcript=transcript,
            address=prefix.get("address", "") if prefix else "",
            candidates=[card],
            sessions=[],
            verification=verification,
            risky=tripwire or data.get("risky", False) is not False,
            tripwire_risky=tripwire,
            auto_send_voice=data.get("auto_send_voice") is True,
            cooldown_seconds=data.get("cooldown_seconds"),
            echo=None,
            language=data.get("language"),
            uncertain=(data.get("uncertain") is not False or bool(prefix and prefix.get("uncertain"))),
            incomplete=incomplete,
            dictated=prefix.get("dictated", False) if prefix else True,
            thread_message=True,
        )

    @staticmethod
    def question_outcome(backend, card, target):
        try:
            status = backend.question_status(card, target)
        except Exception:
            return DeliveryResult("question_unavailable")
        return DeliveryResult("question_open" if status == "pending" else "question_closed")

    def continuation(self, target=None, *, dictated=False):
        if not self.draft or self.delivering or self.delivery_phase:
            return None
        result, window, expiry, _ = self.draft
        if (window or self.wake_allowed or self.clock() >= expiry or not self._can_auto_send(result)
                or bool(result.get("dictated")) != dictated or self.needs_choice(result)):
            return None
        card = result["candidates"][0]
        identity = card["origin"], card["thread"]
        return result if target is None or identity == target else None

    def _begin_manual(self, mode, now, target=None, *, card=None, prefix=None, recipient_check=None, hint=None):
        if card is None or prefix:
            self.cancel()
        backend = self.backend
        if not backend or not getattr(backend, "push_enabled", getattr(backend, "voice_enabled", True)):
            self.notice("Pair with a hub to use dictation." if card is not None else
                        "Pair with a hub to use push-to-talk.")
            return False
        capture = self.capture = Capture(mode, now + MAX_CAPTURE_S, target=target, hint=hint or target,
                                         dictation=card, prefix=prefix, recipient_check=recipient_check)
        self._open(capture)
        if self.capture is None:
            return False
        self._hold(capture)
        if mode == "tap":
            prepare = (lambda: ReplyVAD(silence_s=1.15)) if self.vad is ReplyVAD else self.vad
            capture.preparing = self.preview.submit(prepare)
        if isinstance(backend, RemoteBackend):
            capture.hints = self.preview.submit(backend.voice_hints)
        return True

    def tap(self, target=None, *, hint=None):
        now = self.clock()
        capture = self.capture
        if capture and capture.mode == "tap":
            try:
                self._finish_manual(capture, now)
            except Exception:
                self.cancel()
                self.notice("Voice capture ended. Check microphone and hub connection.")
            self._check_results(now)
        elif not any((self.pending, self.delivering)):
            prefix = self.continuation()
            if prefix:
                card = prefix["candidates"][0]
                self._begin_manual("tap", now, (card["origin"], card["thread"]), card=card, prefix=prefix)
            elif not self.draft:
                self._begin_manual("tap", now, target, hint=hint)
            self.tick(False)

    def dictate(self, origin, thread, card, *, recipient_check=None):
        """Start or extend a take bound to one thread."""
        target = origin, thread
        prefix = self.continuation(target, dictated=True)
        if any((self.capture, self.pending, self.delivering)) or (self.draft and not prefix):
            return False
        if not self._begin_manual("tap", self.clock(), target, card=card, prefix=prefix,
                                  recipient_check=recipient_check):
            return False
        self.tick(False)
        return self.capture is not None

    def tick(self, held):
        now = self.clock()
        if self.wake_allowed and not self.wake_allowed():
            self.cancel()
        if held and not self.previous_held and not self.delivering:
            self._begin_manual("push", now)
        self.previous_held = held
        capture = self.capture
        if capture:
            try:
                self._capture_tick(capture, held, now)
            except Exception:
                self.cancel()
                self.notice("Voice capture ended. Check microphone and hub connection.")
        self._check_results(now)

    def offer_wake(self, process, allowed, *, send=None, receipts=None):
        """Join the same suggestion, review, and delivery flow as push-to-talk."""
        if any((self.capture, self.pending, self.draft, self.delivering, self.previous_held)) or not allowed():
            return
        self.wake_allowed = allowed
        self.wake_send = send
        self.wake_receipts = receipts
        cancelled = self.wake_cancel = Event()
        self.pending = (self.io.submit(process, lambda: not cancelled.is_set() and allowed()),
                        None, self.clock() + DRAFT_S)

    def _finish_manual(self, capture, now):
        if capture.mic:
            capture.frames.extend(capture.mic.drain())
        capture.incomplete = now >= capture.deadline or len(capture.frames) > MAX_CAPTURE_FRAMES
        del capture.frames[MAX_CAPTURE_FRAMES:]
        self._finish(capture, now)

    def _capture_tick(self, capture, held, now):
        if capture.mode in ("push", "tap"):
            if now >= capture.deadline:
                self._finish_manual(capture, now)
                if not capture.ready:
                    self.notice("Microphone did not deliver audio.")
                return
            if capture.mode == "push" and not held:
                self._finish_manual(capture, now)
                return
            if capture.hold.done() and capture.hold.result() is False:
                capture.recipient_changed = True
                if capture.dictation is not None:
                    self.cancel()
                    self.notice("This thread cannot receive dictation from this PC.")
                    return
            frames = capture.mic.drain()
            if frames and not capture.ready:
                self._ready(capture)
            if frames and len(frames[-1]) == FRAME_BYTES:
                capture.level = pcm_level(frames[-1])
            capture.frames.extend(frames)
            if capture.preparing and capture.preparing.done():
                try:
                    capture.vad = capture.preparing.result()
                except Exception:
                    pass  # Audio capture can still be stopped manually without the optional VAD.
                capture.preparing = None
            if capture.vad and capture.hands_free:
                if not capture.transients_guarded:
                    # Hands-free listening starts (or resumes after a hold) now: the unchecked
                    # audio holds the press and release clicks, which must not latch an
                    # utterance that the silence timer would then end at once.
                    capture.transients_guarded = True
                    guard = getattr(capture.vad, "guard_transients", None)
                    if guard is not None:
                        guard(len(capture.frames) - capture.checked_frames)
                for frame in capture.frames[capture.checked_frames:]:
                    capture.vad.feed(frame)
                    capture.checked_frames += 1
                    if capture.vad.finished:
                        del capture.frames[capture.checked_frames:]
                        self._finish(capture, now)
                        return
            elif not capture.hands_free:
                capture.transients_guarded = False  # Held: the release click is still to come.
            self._preview_tick(capture, now)
            if capture.ready and not capture.limit_warned and now >= capture.deadline - LIMIT_WARNING_S:
                capture.limit_warned = True
                self.notice("Recording ends in 5 seconds. Review the draft when it opens.")
            return
        alive, busy = self.speaker_status()
        if not alive or not self.eligible():
            self.cancel()
            return
        if capture.mic is None:
            if now >= capture.deadline:
                self.cancel()
            elif busy:
                capture.idle_since = None
            elif capture.idle_since is None:
                capture.idle_since = now
            elif now - capture.idle_since >= GUARD_S and capture.preparing.done():
                capture.vad = capture.preparing.result()
                if self.clock() < capture.deadline and self.speaker_status() == (True, False):
                    self._open(capture)
                else:
                    self.cancel()
            if capture.mic is None:
                return
        if busy or now >= capture.deadline and not capture.claim:
            self.cancel()
            if not busy and not capture.ready:
                self.notice("Microphone did not deliver audio.")
            return
        if ((capture.claim and capture.claim.done() and capture.claim.exception())
                or (capture.hold and capture.hold.done() and capture.hold.exception())):
            self.cancel()
            return
        frames = capture.mic.drain()
        if frames and not capture.ready:
            if self.clock() >= capture.deadline or self.speaker_status() != (True, False):
                self.cancel()
                return
            capture.vad.suppress_cue(len(frames))
            self._ready(capture)
            if self.clock() >= capture.deadline or self.speaker_status() != (True, False):
                self.cancel()
                return
            capture.frames = frames
            return
        if capture.frames:
            frames = capture.frames + frames
            capture.frames.clear()
        for frame in frames:
            capture.vad.feed(frame)
            if capture.vad.started and not capture.claim:
                capture.deadline = now + MAX_CAPTURE_S
                capture.claim = self.io.submit(self.backend.claim, capture.window["id"])
                self._hold(capture)
            if capture.vad.finished or len(capture.vad.frames) >= MAX_CAPTURE_FRAMES:
                break
        capped = now >= capture.deadline or len(capture.vad.frames) >= MAX_CAPTURE_FRAMES
        if capture.claim and (capture.vad.finished or capped):
            capture.incomplete = capped and not capture.vad.finished or len(capture.vad.frames) > MAX_CAPTURE_FRAMES
            del capture.vad.frames[MAX_CAPTURE_FRAMES:]
            self._finish(capture, now)

    def _preview_tick(self, capture, now):
        if self.preview_work:
            owner, future = self.preview_work
            if not future.done():
                return
            self.preview_work = None
            if owner is capture:
                capture.preview_at = now + PREVIEW_INTERVAL_S
                try:
                    from .presentation import plain
                    text = future.result()
                    if text is None:
                        capture.hints = None
                    else:
                        capture.partial = plain(text, 160)
                except Exception:
                    capture.hints = None
        if (not capture.hints or not capture.hints.done() or now < capture.preview_at
                or len(capture.frames) - capture.preview_frames < SAMPLE_RATE // FRAME_SAMPLES
                or capture.vad and capture.hands_free and not capture.vad.started):
            return
        try:
            hints = capture.hints.result()
        except Exception:
            hints = None
        if not hints:
            capture.hints = None
            return
        capture.preview_frames = len(capture.frames)
        pcm = b"".join(capture.frames[-PREVIEW_FRAMES:])
        self.preview_work = capture, self.preview.submit(self.backend.voice_partial, pcm, hints)

    def _check_results(self, now):
        if self.pending and now >= self.pending[2]:
            self.cancel()
            self.notice("Transcription took too long. Try talking again.")
        if self.pending and self.pending[0].done():
            future, window, expiry = self.pending
            self.pending = None
            self.upload = None
            target, self.pending_target = self.pending_target, None
            changed, self.pending_changed = self.pending_changed, False
            dictated, self.pending_dictation = self.pending_dictation, False
            prefix, self.pending_prefix = self.pending_prefix, None
            if now < expiry:
                try:
                    result = self.upload_result(future, self.backend)
                    if isinstance(result, DeliveryResult):
                        if result.status == "settled":
                            self.last_confirmed_at = self.clock()
                        message = ("Transcription failed. Nothing was sent. Open the original thread and choose Dictate to try again."
                                   if dictated and result.status == "unknown" else self.delivery_message(result, "utterance"))
                        if result.code == "incomplete_card":
                            self.upload_notice(message, show=True)
                        else:
                            self.upload_notice(message)
                    elif result and (not self.wake_allowed or self.wake_allowed()):
                        if self.wake_allowed and result.get("verification") in ("borderline", "reject"):
                            self.wake_hold_until = now + VOICE_HOLD_S
                        review_expiry = now + DRAFT_S if dictated else expiry
                        self._suggest(result, window, review_expiry, now, target=target, recipient_changed=changed)
                except Exception:
                    self.notice("Transcription failed.")
                if prefix and not self.draft:
                    self._suggest(dict(prefix, auto_send_voice=False), None, now + DRAFT_S, now)
            if not self.draft:
                self.wake_allowed = None
                self.wake_send = None
                self.wake_receipts = None
                self.wake_cancel = None
        if self.draft:
            _, _, expiry, auto = self.draft
            if now >= expiry:
                self.cancel()
            elif auto is not None and now >= auto:
                self.send(confirmed=False)
        if self.delivering and self.delivering.done():
            delivery, self.delivering = self.delivering, None
            cancellation, self.send_request = self.send_request, None
            if cancellation and not cancellation.cancelled and self.draft:
                try:
                    outcome = delivery.result()
                except Exception:
                    outcome = UNKNOWN
                self.finish_tell(outcome)

    @staticmethod
    def delivery_message(result, route):
        if result.status == "refused":
            return {
                "receipts_full": "The hub is busy. This did not send.",
                "receipts_unavailable": "The hub is busy. This did not send.",
                "window_unavailable": "The reply window closed. The recording was not sent.",
                "incomplete_card": "The recording reached the limit. Answer the question from its card.",
                "forbidden": "This PC is limited to its own machine.",
                "authentication_required": "Pairing was refused or revoked. Pair this PC again.",
                "reply_target_unavailable": "This thread cannot receive the message right now.",
                "thread_unavailable": "This thread cannot receive dictation right now.",
                "rejected_speaker": "Your voice was not recognized for this thread.",
            }.get(result.code, "The hub refused the recording." if route == "utterance" else "The hub refused the message.")
        return {
            "delivered": "Message delivered.",
            "queued": "Queued for the agent.",
            "settled": ("The hub recorded your answer." if route == "utterance"
                        else "The hub recorded the action. Check the agent for message delivery."),
            "review": "The hub received the recording, but the draft was lost. Record again if needed.",
            "question_open": "This question is still open.",
            "question_closed": "This question is closed.",
            "question_unavailable": "Couldn't check the question.",
        }.get(result.status, "Recording outcome unconfirmed. Check the agent before recording again."
              if route == "utterance" else "Delivery unconfirmed. Check the agent before sending again.")

    def finish_tell(self, outcome):
        if outcome.status in ("delivered", "queued", "settled"):
            if outcome.status in ("delivered", "settled"):
                self.last_confirmed_at = self.clock()
            self.cancel()
            self.notice(self.delivery_message(outcome, "tell"))
        else:
            self.delivery_result = outcome
            self.delivery_phase = outcome.status
            self.delivery_changed(outcome.status)

    def _suggest(self, result, window, expiry, now, *, target=None, recipient_changed=False):
        from .presentation import plain

        verdict = result.get("verdict")
        if result.get("verification") == "reject" or verdict in {"empty", "skip"}:
            self.notice("Skipped." if verdict == "skip" else "No speech to send.")
            return
        if verdict == "speech_command" and result.get("command") == "team_status":
            if valid_upload(result):
                self.notice(result.get("statusText") or "Verify your voice to hear team activity.")
            return
        if verdict == "card_answered":
            self.last_confirmed_at = self.clock()
            self.upload_notice("The hub recorded your answer.")
            return
        if verdict == "card_retry":
            self.upload_notice("The hub did not record an answer. Check the question before recording again.")
            return
        if verdict not in {"send", "tie", "none", "ask"} or not result.get("message"):
            self.notice("No available thread for that reply.")
            return
        message = result["message"]
        if not isinstance(message, str) or message != plain(message, 4000) or len(message.encode()) > 15500:
            self.notice("The transcript contains unsupported characters or is too long.")
            return
        candidates = result.get("candidates") or []
        if not candidates and verdict in {"ask", "none"}:
            candidates = result.get("sessions") or []
        if not isinstance(candidates, list):
            self.notice("The hub returned an invalid recipient list.")
            return
        candidates = [c for c in candidates if isinstance(c, dict)
                      and all(isinstance(c.get(key), str) and c[key] for key in ("origin", "thread"))
                      and c.get("route") and c.get("online") is not False]
        if window:
            candidates = [c for c in candidates if (c["origin"], c["thread"]) ==
                          (window["origin"], window["thread"])]
        if not candidates or (verdict == "send" and len(candidates) != 1):
            self.notice("No available thread for that reply.")
            return
        result = dict(result, candidates=candidates)
        if recipient_changed:
            result["recipient_changed"] = True
        elif target is not None:
            if not any((c["origin"], c["thread"]) == target for c in candidates):
                result["recipient_changed"] = True
        elif not window and not self.wake_allowed and not result.get("dictated"):
            address = result.get("address")
            smart_routed = verdict == "send" and bool(result.get("smart_reason"))
            if (not isinstance(address, str) or not address.strip()) and not smart_routed:
                result["recipient_required"] = True
        seconds = self.cooldown_seconds(result)
        automatic = now + seconds < expiry and now >= self.wake_hold_until and self._can_auto_send(result)
        self.draft = (result, window, expiry, None)
        can_cancel = self.echo(result, automatic)
        if self.draft and automatic and can_cancel is not False:
            self.draft = (result, window, expiry, self.clock() + seconds)

    def cooldown_seconds(self, result):
        override = self.cooldown() if self.cooldown else None
        return voice_cooldown(override, voice_cooldown(result.get("cooldown_seconds",
                                                                self.state.get("voice_cooldown_seconds"))))

    def _can_auto_send(self, result):
        if (self.state.get("auto_send_voice") is False
                or result.get("incomplete") is True or result.get("uncertain") is True
                or result.get("recipient_changed") or result.get("recipient_required")
                or result.get("tripwire_risky", False) is not False):
            return False
        if self.wake_allowed:
            from wake_remote import can_auto_send

            return can_auto_send(result, auto_send_voice=result.get("auto_send_voice"))
        return (result.get("auto_send_voice") is True and result.get("verdict") == "send"
                and result.get("risky") is False
                and result.get("verification") in (None, "off", "pass"))

    def edit_draft(self, text):
        from .presentation import plain

        if not self.draft or self.delivering:
            return False
        clean = text.strip()
        if not clean or clean != plain(clean, 4000) or len(clean.encode()) > 15500:
            return False
        result, window, expiry, _ = self.draft
        self.draft = (dict(result, message=clean, auto_send_voice=False), window, expiry, None)
        return True

    def retarget_draft(self, candidate):
        if not self.draft or self.delivering or not isinstance(candidate, dict):
            return False
        if not all(isinstance(candidate.get(key), str) and candidate[key] for key in ("origin", "thread")):
            return False
        if not candidate.get("route") or candidate.get("online") is False:
            return False
        result, window, expiry, _ = self.draft
        if window or result.get("dictated"):
            return False
        card = dict(candidate, via="voice")
        updated = dict(result, candidates=[card], verdict="send", auto_send_voice=False,
                       recipient_changed=False, recipient_required=False)
        self.draft = (updated, window, expiry, None)
        return True

    def pause_auto_send(self, *, edited=False):
        if not self.draft or (self.draft[3] is None and not edited):
            return False
        result, window, expiry, deadline = self.draft
        if edited:
            result = dict(result, auto_send_voice=False)
        self.draft = (result, window, expiry, None)
        return deadline is not None

    @staticmethod
    def needs_choice(result):
        return (result.get("risky") is True or result.get("tripwire_risky") is True
                or result.get("recipient_changed") is True or result.get("recipient_required") is True
                or len(result["candidates"]) != 1 or result.get("verdict") not in (None, "send"))

    def send(self, index=None, *, confirmed=True, resend=False):
        if not self.draft or self.delivering:
            return
        result, _, expiry, _ = self.draft
        if self.clock() >= expiry or (self.wake_allowed and not self.wake_allowed()):
            self.cancel()
            return
        if confirmed is not True and (self.clock() < self.wake_hold_until or not self._can_auto_send(result)):
            return
        if self.delivery_phase and (confirmed is not True or self.delivery_phase == "unknown"
                                    and (not resend or self.wake_allowed is not None)):
            return
        if index is None:
            if self.needs_choice(result):
                return
            index = 0
        if not 0 <= index < len(result["candidates"]):
            return
        target = result["candidates"][index]
        allowed, send, backend = self.wake_allowed, self.wake_send, self.backend
        receipts = self.wake_receipts if send else backend
        key = token_hex(16) if receipts and self.state.get("delivery_receipts") is True else None
        cancellation = self.send_request = RequestCancellation(lambda: self.clock() < expiry)
        route = "wake_tell" if send else "tell"
        dictate = result.get("thread_message") and isinstance(backend, RemoteBackend)
        self.pause_auto_send()
        self.delivery_result = None
        self.delivery_phase = "sending"
        self.delivery_changed("sending")

        def deliver():
            if cancellation.cancelled or self.clock() >= expiry or allowed and not allowed():
                return DeliveryResult("refused")
            if self.check_recipient is not None:
                try:
                    if not self.check_recipient(backend, target):
                        return DeliveryResult("recipient-unavailable")
                except Exception:
                    return DeliveryResult("recipient-unavailable")
            if cancellation.cancelled or self.clock() >= expiry or allowed and not allowed():
                return DeliveryResult("refused")
            options = {"receipt_key": key} if key else {}
            data = None
            try:
                if isinstance(receipts, RemoteBackend):
                    options["cancellation"] = cancellation
                else:
                    cancellation.begin()
                if send:
                    data = send(target, result, confirmed=confirmed, **options)
                elif dictate:
                    data = backend.send_dictation(target, result["message"], result.get("language"),
                                                  confirmed=confirmed, uncertain=result.get("uncertain") is True,
                                                  **options)
                else:
                    data = backend.tell(target, result["message"], result.get("language"),
                                        confirmed=confirmed, **options)
            except (CancelledRequest, PairingRejected):
                return UNKNOWN
            except Exception:
                pass
            outcome = direct_result(data, key, route, target)
            if outcome.status == "unknown" and cancellation.started and not cancellation.cancelled:
                return self.read_once(receipts, key, route, target)
            ack = data.get("ack") if isinstance(data, dict) else None
            if (not cancellation.cancelled and (outcome.status, ack) in
                    {("delivered", "sent"), ("queued", "queued")}):
                try:
                    self.beep(None)
                except (OSError, RuntimeError, ImportError):
                    pass
            return outcome

        self.delivering = self.io.submit(deliver)

    @staticmethod
    def read_once(backend, key, route, target):
        if not key:
            return UNKNOWN
        try:
            return receipt_result(backend.delivery_receipt(key), key, route, target)
        except Exception:
            return UNKNOWN

    def close(self):
        self.closed = True
        self.cancel()
        self.io.shutdown(wait=False)
        if self.controls is not self.io:
            self.controls.shutdown(wait=False)
            self.preview.shutdown(wait=False, cancel_futures=True)
