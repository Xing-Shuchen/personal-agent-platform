"""Local recognition of centered white, single-line subtitles on a dark strip."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path


def samples(path: Path, top: int, bottom: int, fps: int = 5):
    import numpy as np

    meta = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=width,height:format=duration", "-of", "json", str(path)]))
    stream = meta["streams"][0]
    width = stream["width"]
    height = bottom - top
    if not 0 <= top < bottom <= stream["height"] or height < 12:
        raise ValueError("Check subtitle strip coordinates")
    command = ["ffmpeg", "-v", "error", "-threads", "4", "-i", str(path),
               "-vf", f"fps={fps},format=gray,crop=iw:{height}:0:{top}",
               "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    count = 0
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        while data := process.stdout.read(width * height):
            yield count * 1000 // fps, np.frombuffer(data, np.uint8).reshape(height, width)
            count += 1
        if process.wait() or count < float(meta["format"]["duration"]) * fps - 2:
            raise ValueError("Incomplete video decode")


def strip(frame):
    import numpy as np

    h, w = frame.shape
    mid = w // 2
    # The top and bottom margins of the translucent subtitle box contain no ink.
    dark = (frame[[0, 1, -2, -1]].mean(axis=0) < 108)
    edges = np.flatnonzero(~dark)
    left, right = edges[edges < mid], edges[edges >= mid]
    radius = min(mid, mid-left[-1] if left.size else mid, right[0]-mid if right.size else mid)
    if radius < h * .35:
        return None
    ink = frame[:, mid-radius:mid+radius] > 178
    cols = np.flatnonzero(ink.sum(axis=0) >= 2)
    if len(cols) < h * .25:
        return None
    # Exclude distant background details on dark footage.
    groups = np.split(cols, np.flatnonzero(np.diff(cols) > h * .95) + 1)
    group = min(groups, key=lambda g: abs((g[0]+g[-1])/2-radius))
    extent = max(radius-group[0], group[-1]-radius)
    if abs((group[0]+group[-1])/2-radius) > h or extent < h * .16:
        return None
    r = min(radius, extent + max(3, h//8))
    return frame[:, mid-r:mid+r]


def recognize(path, top, bottom):
    import cv2
    import numpy as np
    from rapidocr import RapidOCR

    reader = RapidOCR(params={"EngineConfig.onnxruntime.intra_op_num_threads": 2,
                              "EngineConfig.onnxruntime.inter_op_num_threads": 1})
    rows = []
    frames = []
    previous = None

    def emit(end):
        if len(frames) < 2:
            return
        start = frames[0][0]
        image = frames[len(frames)//2][1]
        variants = [image, 255-image, np.clip((image.astype(float)-75)*1.6, 0, 255).astype("uint8")]
        best = 0
        for variant in variants:
            result = reader(cv2.cvtColor(variant, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False)
            if result.txts and result.scores[0] > best:
                text, best = result.txts[0].strip(), float(result.scores[0])
                if best > .996:
                    break
        if best < .65 or not text:
            return
        if rows and rows[-1]["text"] == text and start - rows[-1]["end"] <= 400:
            rows[-1]["end"] = end
        else:
            rows.append(dict(start=start, end=end, text=text, score=round(best, 5)))

    for ms, frame in samples(path, top, bottom):
        crop = strip(frame)
        if crop is None:
            emit(ms)
            frames.clear()
            previous = None
            continue
        mask = crop > 170
        if previous is not None:
            radius = min(mask.shape[1], previous.shape[1])//2
            def center(a):
                mid = a.shape[1]//2
                return a[:, mid-radius:mid+radius]
            diff = np.count_nonzero(center(mask) != center(previous))
            if diff > .32 * max(1, center(previous).sum()):
                emit(ms)
                frames.clear()
        previous = mask
        frames.append((ms, crop))
    if frames:
        emit(frames[-1][0]+200)
    if not rows:
        raise ValueError("No readable captions. Check the sampled video and crop.")
    return rows
