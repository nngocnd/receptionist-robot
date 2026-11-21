"""Camera capture for the robot: reads a local camera and feeds a LiveKit VideoSource.

The camera opens when a conversation starts and closes when it ends, so the robot never
films the lobby while idle. The agent keeps about one frame per second, so a low frame
rate is enough and leaves the robot's CPU and uplink to the audio. The optional preview
window opens and closes with the camera, and closing it only stops the preview.
"""

import logging
import sys
import threading
import time

import cv2
from livekit import rtc
import numpy as np

log = logging.getLogger("robot")

MAX_MISSES = 5  # failed reads in a row before giving up on the camera
PREVIEW_WINDOW = "Robot camera"


class Camera:
    def __init__(
        self, device: int | str, width: int, height: int, fps: float, preview: bool = False
    ) -> None:
        self._device = device
        self._size = (width, height)
        self._min_gap = 1.0 / fps
        self._preview = preview
        self._cap: cv2.VideoCapture | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.source: rtc.VideoSource | None = None

    def open(self) -> bool:
        """Blocking (a few seconds on Windows). False means no usable camera."""
        # OpenCV's default on Windows, Media Foundation, can open a webcam it can't read from.
        use_dshow = sys.platform == "win32" and isinstance(self._device, int)
        cap = cv2.VideoCapture(self._device, cv2.CAP_DSHOW if use_dshow else cv2.CAP_ANY)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._size[0])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._size[1])
        ok, frame = cap.read() if cap.isOpened() else (False, None)
        if not ok:
            cap.release()
            return False
        height, width = frame.shape[:2]  # the camera may not honor the requested size
        self._size = (width, height)
        self._cap = cap
        self.source = rtc.VideoSource(width, height)
        return True

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        width, height = self._size
        last = 0.0
        misses = 0
        try:
            # read() returns at the camera's pace. Reading every frame and sending only some keeps
            # the picture current instead of seconds old in the driver's queue. Don't split it into
            # grab() and retrieve(): retrieve() fails on Windows DirectShow.
            while not self._stop.is_set():
                ok, bgr = self._cap.read()
                if not ok:
                    misses += 1
                    if misses >= MAX_MISSES:
                        log.warning("camera stopped; continuing with audio only")
                        return
                    continue
                misses = 0
                if self._preview:
                    self._show(bgr)
                now = time.monotonic()
                if now - last < self._min_gap:
                    continue
                last = now
                rgba = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGBA)
                self.source.capture_frame(
                    rtc.VideoFrame(width, height, rtc.VideoBufferType.RGBA, rgba.tobytes())
                )
        finally:
            self._cap.release()  # here, so it can't happen during a read()
            self._close_preview()

    # The window calls stay on the camera thread: OpenCV windows belong to the thread that made them.
    def _show(self, bgr: np.ndarray) -> None:
        """Best effort: the preview must never interrupt the stream to the agent."""
        try:
            cv2.imshow(PREVIEW_WINDOW, bgr)
            cv2.waitKey(1)  # also what lets the window paint and react to the mouse
            if cv2.getWindowProperty(PREVIEW_WINDOW, cv2.WND_PROP_VISIBLE) < 1:
                log.info("camera preview closed; the camera keeps streaming")
                self._preview = False
        except cv2.error:
            log.warning("can't show the camera preview; continuing without it")
            self._preview = False

    def _close_preview(self) -> None:
        if not self._preview:
            return
        try:
            cv2.destroyWindow(PREVIEW_WINDOW)
            cv2.waitKey(1)
        except cv2.error:
            pass  # the session ended before the first frame was shown

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        elif self._cap:
            self._cap.release()
