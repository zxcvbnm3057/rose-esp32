"""Bounded, in-memory diagnostics for a Rose Assistant session."""

from collections import deque
from time import monotonic, time
from uuid import uuid4

MAX_AUDIO_SECONDS = 120


class VoiceDebugSession:
    def __init__(self, input_rate):
        self.id = uuid4().hex
        self.active = True
        self._discarded = False
        self.rates = {"input": input_rate}
        self.audio = {"input": bytearray(), "output": bytearray()}
        self.input_timestamp = None
        self.truncated = set()
        self.text = {}
        self._traffic = {track: deque() for track in self.audio}

    @staticmethod
    def _expire(samples, now):
        while samples and samples[0][0] <= now - 1:
            samples.popleft()

    def recording(self, track, pcm):
        if self._discarded:
            return
        if track == "input" and pcm and self.input_timestamp is None:
            self.input_timestamp = time()
        now = monotonic()
        samples = self._traffic[track]
        self._expire(samples, now)
        samples.append((now, len(pcm)))
        data = self.audio[track]
        remaining = self.rates[track] * 2 * MAX_AUDIO_SECONDS - len(data)
        data.extend(pcm[:remaining])
        if len(pcm) > remaining:
            self.truncated.add(track)

    def event(self, event):
        if self._discarded:
            return
        kind = event["type"]
        if kind not in ("input_committed", "user_text_partial", "user_text", "user_text_discard", "assistant_text"):
            return
        assistant = kind == "assistant_text"
        identifier = (event.get("response_id") or event.get("item_id")) if assistant else event.get("item_id")
        if not isinstance(identifier, str) or not identifier:
            return
        role = "assistant" if assistant else "user"
        key = (role, identifier)
        if kind == "user_text_discard":
            self.text.pop(key, None)
            return
        previous = self.text.get(key)
        if previous and (kind == "input_committed" or (kind == "user_text_partial" and not previous["partial"])):
            return
        text = event.get("text", "")
        if not isinstance(text, str):
            return
        if assistant and previous:
            text = previous["text"] + text
        self.text[key] = {
            "role": role, "text": text[:8192], "partial": kind in ("input_committed", "user_text_partial"),
            "timestamp": previous["timestamp"] if previous else time(),
        }
        if len(self.text) > 100:
            del self.text[next(iter(self.text))]

    def discard(self):
        self._discarded = True
        self.input_timestamp = None
        self.text.clear()
        self.truncated.clear()
        for track in self.audio:
            self.audio[track].clear()
            self._traffic[track].clear()

    def snapshot(self):
        now = monotonic()
        for samples in self._traffic.values():
            self._expire(samples, now)
        return {
            "id": self.id, "active": self.active, "text": list(self.text.values()),
            "input_timestamp": self.input_timestamp,
            "tracks": {track: {"bytes": len(pcm), "truncated": track in self.truncated,
                                "bitrate": 8 * sum(size for _, size in self._traffic[track]) if self.active else 0}
                       for track, pcm in self.audio.items()},
        }
