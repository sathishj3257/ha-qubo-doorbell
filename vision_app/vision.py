"""Person detection (YOLOX-S) and face recognition (YuNet + SFace) with OpenCV only.

Models are from OpenCV's model zoo (github.com/opencv/opencv_zoo):
  object_detection_yolox_2022nov.onnx   Apache-2.0
  face_detection_yunet_2023mar.onnx     MIT
  face_recognition_sface_2021dec.onnx   Apache-2.0

Faces of enrolled people live in <faces_dir>/<Name>/*.jpg. Only enrolled people are
stored; faces that match nobody are reported as "unknown" and never kept.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

_LOGGER = logging.getLogger(__name__)

YOLOX_SIZE = 640
PERSON_SCORE = 0.45
NMS_IOU = 0.45
FACE_SCORE = 0.8
# SFace cosine similarity needed to name someone. OpenCV's own cutoff is 0.363, but on
# small, downward-looking doorbell faces two different people scored 0.41 while the same
# person scored 0.51, so this is stricter: a missed name is better than a wrong one.
MATCH_COSINE = 0.45
MIN_FACE_PX = 40
# Smaller faces are reported as "unknown" without trying to match them.
MIN_MATCH_FACE_PX = 50


@dataclass
class Result:
    persons: list[dict] = field(default_factory=list)
    faces: list[dict] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        return sorted({f["name"] for f in self.faces if f["name"] != "unknown"})

    def as_dict(self) -> dict:
        return {
            "person": bool(self.persons),
            "person_count": len(self.persons),
            "person_score": max((p["score"] for p in self.persons), default=0.0),
            "names": self.names,
            "unknown_faces": sum(1 for f in self.faces if f["name"] == "unknown"),
            "persons": self.persons,
            "faces": self.faces,
        }


class Vision:
    def __init__(self, models_dir: str | os.PathLike, faces_dir: str | os.PathLike | None = None) -> None:
        m = Path(models_dir)
        self.det = cv2.dnn.readNet(str(m / "object_detection_yolox_2022nov.onnx"))
        self.face_det = cv2.FaceDetectorYN.create(
            str(m / "face_detection_yunet_2023mar.onnx"), "", (320, 320), FACE_SCORE, 0.3, 50
        )
        self.face_rec = cv2.FaceRecognizerSF.create(str(m / "face_recognition_sface_2021dec.onnx"), "")
        self._grid, self._stride = self._make_grid()
        self.faces_dir = Path(faces_dir) if faces_dir else None
        self.known: dict[str, list[np.ndarray]] = {}
        self.load_faces()

    # ---- person detection -------------------------------------------------
    @staticmethod
    def _make_grid() -> tuple[np.ndarray, np.ndarray]:
        grids, strides = [], []
        for s in (8, 16, 32):
            n = YOLOX_SIZE // s
            xv, yv = np.meshgrid(np.arange(n), np.arange(n))
            g = np.stack((xv, yv), 2).reshape(-1, 2)
            grids.append(g)
            strides.append(np.full((g.shape[0], 1), s))
        return np.concatenate(grids).astype(np.float32), np.concatenate(strides).astype(np.float32)

    def detect_persons(self, img: np.ndarray) -> list[dict]:
        h, w = img.shape[:2]
        r = min(YOLOX_SIZE / h, YOLOX_SIZE / w)
        nh, nw = int(h * r), int(w * r)
        padded = np.full((YOLOX_SIZE, YOLOX_SIZE, 3), 114, dtype=np.uint8)
        padded[:nh, :nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        blob = padded.transpose(2, 0, 1)[None].astype(np.float32)
        self.det.setInput(blob)
        out = self.det.forward()[0]
        xy = (out[:, :2] + self._grid) * self._stride
        wh = np.exp(out[:, 2:4]) * self._stride
        score = out[:, 4] * out[:, 5]  # objectness * class 0 (person)
        keep = score > PERSON_SCORE
        if not keep.any():
            return []
        xy, wh, score = xy[keep], wh[keep], score[keep]
        boxes = np.concatenate([xy - wh / 2, wh], 1) / r
        idx = cv2.dnn.NMSBoxes(boxes.tolist(), score.tolist(), PERSON_SCORE, NMS_IOU)
        res = []
        for i in np.array(idx).reshape(-1):
            x, y, bw, bh = boxes[i]
            x0, y0 = max(0, int(x)), max(0, int(y))
            x1, y1 = min(w, int(x + bw)), min(h, int(y + bh))
            res.append({"score": round(float(score[i]), 3), "box": [x0, y0, x1 - x0, y1 - y0]})
        return sorted(res, key=lambda p: -p["score"])

    # ---- faces ------------------------------------------------------------
    def _faces(self, img: np.ndarray) -> list[np.ndarray]:
        h, w = img.shape[:2]
        self.face_det.setInputSize((w, h))
        _, faces = self.face_det.detect(img)
        if faces is None:
            return []
        return [f for f in faces if min(f[2], f[3]) >= MIN_FACE_PX]

    def _embed(self, img: np.ndarray, face: np.ndarray) -> np.ndarray:
        return self.face_rec.feature(self.face_rec.alignCrop(img, face))

    def load_faces(self) -> dict[str, int]:
        """(Re)build embeddings from <faces_dir>/<Name>/*.jpg; returns photos used per name."""
        self.known = {}
        used: dict[str, int] = {}
        if not self.faces_dir or not self.faces_dir.is_dir():
            return used
        for person in sorted(p for p in self.faces_dir.iterdir() if p.is_dir()):
            embs = []
            for f in sorted(person.iterdir()):
                if f.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                    continue
                img = cv2.imread(str(f))
                if img is None:
                    continue
                faces = self._faces(img)
                if not faces:
                    _LOGGER.warning("No face found in %s", f)
                    continue
                biggest = max(faces, key=lambda x: x[2] * x[3])
                embs.append(self._embed(img, biggest))
            if embs:
                self.known[person.name] = embs
                used[person.name] = len(embs)
        _LOGGER.info("Enrolled faces: %s", used or "none")
        return used

    def _who(self, emb: np.ndarray) -> tuple[str, float]:
        best, best_sim = "unknown", 0.0
        for name, embs in self.known.items():
            for e in embs:
                sim = float(self.face_rec.match(emb, e, cv2.FaceRecognizerSF_FR_COSINE))
                if sim > best_sim:
                    best, best_sim = name, sim
        return (best if best_sim >= MATCH_COSINE else "unknown"), best_sim

    # ---- main -------------------------------------------------------------
    def analyze(self, img: np.ndarray) -> Result:
        res = Result(persons=self.detect_persons(img))
        for f in self._faces(img):
            matchable = self.known and min(f[2], f[3]) >= MIN_MATCH_FACE_PX
            name, sim = self._who(self._embed(img, f)) if matchable else ("unknown", 0.0)
            res.faces.append({
                "name": name,
                "similarity": round(sim, 3),
                "score": round(float(f[14]), 3),
                "box": [int(v) for v in f[:4]],
            })
        return res

    def analyze_bytes(self, data: bytes) -> Result:
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("not an image")
        return self.analyze(img)
