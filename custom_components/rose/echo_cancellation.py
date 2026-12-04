"""Adaptive echo cancellation for the Rose full-duplex PCM stream."""

from collections import deque

import numpy as np

FRAME_SAMPLES = 160
FFT_SIZE = 8192
FILTER_SAMPLES = 4800  # 300 ms of transport, playback, and room impulse response.


class EchoCanceller:
    """Estimate the acoustic echo from the PCM written to the speaker."""

    def __init__(self):
        self._frame = 0
        self._playback: deque[tuple[int, bytes]] = deque()
        self._history = np.zeros(FFT_SIZE)
        self._spectrum = np.zeros(FFT_SIZE // 2 + 1, dtype=np.complex128)
        self._power = np.zeros(FFT_SIZE // 2 + 1)
        self._error = np.zeros(FFT_SIZE)
        self._tail_frames = 0

    def record_playback(self, pcm: bytes) -> None:
        frame = max(self._frame, self._playback[-1][0] + 1) if self._playback else self._frame
        self._playback.append((frame, pcm))

    def process_capture(self, pcm: bytes) -> bytes:
        frame = self._frame
        self._frame += 1
        if self._playback and self._playback[0][0] == frame:
            _, reference = self._playback.popleft()
            self._tail_frames = (FFT_SIZE + FRAME_SAMPLES - 1) // FRAME_SAMPLES
        elif self._tail_frames:
            reference = None
            self._tail_frames -= 1
        else:
            return pcm

        self._history[:-FRAME_SAMPLES] = self._history[FRAME_SAMPLES:]
        self._history[-FRAME_SAMPLES:] = np.frombuffer(reference, dtype="<i2") if reference else 0
        spectrum = np.fft.rfft(self._history)
        echo = np.fft.irfft(self._spectrum * spectrum)[-FRAME_SAMPLES:]
        signal = np.frombuffer(pcm, dtype="<i2")
        residual = signal - echo

        # Normalize the block LMS update by the playback spectrum and constrain it to causal taps.
        self._power *= 0.8
        self._power += 0.2 * np.abs(spectrum) ** 2
        self._error[-FRAME_SAMPLES:] = residual
        correction = spectrum.conj() * np.fft.rfft(self._error) / (self._power + 1e8)
        taps = np.fft.irfft(correction)
        taps[FILTER_SAMPLES:] = 0
        self._spectrum += 0.35 * np.fft.rfft(taps)

        return np.rint(residual).clip(-32768, 32767).astype("<i2").tobytes()
