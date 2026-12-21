"""Small bundled detector for dog and cat bodies, plus a head box."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

PACKAGE_DIR = Path(__file__).resolve().parent
PET_MODEL = PACKAGE_DIR / "object_detection_nanodet_2022nov_int8.onnx"
PET_CLASSES = {15: "cat", 16: "dog"}
PET_SCORE = 0.45
PET_MIN_SIDE = 48


class PetDetector:
    """Keep one NanoDet network alive and return dog and cat boxes."""

    def __init__(self, model_path: Path = PET_MODEL) -> None:
        self.strides = (8, 16, 32)
        self.image_shape = (416, 416)
        self.reg_max = 7
        self.project = np.arange(self.reg_max + 1)
        self.mean = np.array([103.53, 116.28, 123.675], dtype=np.float32).reshape(1, 1, 3)
        self.std = np.array([57.375, 57.12, 58.395], dtype=np.float32).reshape(1, 1, 3)
        self.net = cv2.dnn.readNet(str(model_path))
        self.anchors = []
        for stride in self.strides:
            feat_h = self.image_shape[0] // stride
            feat_w = self.image_shape[1] // stride
            shift_x = np.arange(feat_w) * stride
            shift_y = np.arange(feat_h) * stride
            grid_x, grid_y = np.meshgrid(shift_x, shift_y)
            center_x = grid_x.flatten() + 0.5 * (stride - 1)
            center_y = grid_y.flatten() + 0.5 * (stride - 1)
            self.anchors.append(np.column_stack((center_x, center_y)))

    def detect(self, image: np.ndarray) -> list[tuple[int, int, int, int, float, str]]:
        boxed, letterbox = _letterbox(image, self.image_shape)
        rgb = cv2.cvtColor(boxed, cv2.COLOR_BGR2RGB).astype(np.float32)
        blob = cv2.dnn.blobFromImage((rgb - self.mean) / self.std)
        self.net.setInput(blob)
        outputs = self.net.forward(self.net.getUnconnectedOutLayersNames())
        class_scores = sorted((out for out in outputs if out.shape[-1] == 80), key=lambda out: -out.shape[1])
        box_preds = sorted((out for out in outputs if out.shape[-1] == 32), key=lambda out: -out.shape[1])
        if len(class_scores) != 3 or len(box_preds) != 3:
            return []
        decoded = self._decode(class_scores, box_preds)
        height, width = image.shape[:2]
        found: list[tuple[int, int, int, int, float, str]] = []
        for x1, y1, x2, y2, score, class_id in decoded:
            kind = PET_CLASSES.get(int(class_id))
            if kind is None or score < PET_SCORE:
                continue
            box = _unletterbox((x1, y1, x2, y2), (height, width), letterbox)
            left, top, right, bottom = (int(v) for v in box)
            box_w, box_h = right - left, bottom - top
            if box_w < PET_MIN_SIDE or box_h < PET_MIN_SIDE:
                continue
            found.append((left, top, box_w, box_h, float(score), kind))
        return found

    def _decode(self, class_scores, box_preds) -> list[tuple[float, float, float, float, float, int]]:
        boxes = []
        scores = []
        for stride, class_score, box_pred, anchors in zip(self.strides, class_scores, box_preds, self.anchors):
            class_score = class_score.reshape(-1, class_score.shape[-1])
            box_pred = box_pred.reshape(-1, box_pred.shape[-1])
            bins = np.exp(box_pred.reshape(-1, self.reg_max + 1))
            bins = bins / np.sum(bins, axis=1, keepdims=True)
            distances = np.dot(bins, self.project).reshape(-1, 4) * stride
            x1 = np.clip(anchors[:, 0] - distances[:, 0], 0, self.image_shape[1])
            y1 = np.clip(anchors[:, 1] - distances[:, 1], 0, self.image_shape[0])
            x2 = np.clip(anchors[:, 0] + distances[:, 2], 0, self.image_shape[1])
            y2 = np.clip(anchors[:, 1] + distances[:, 3], 0, self.image_shape[0])
            boxes.append(np.column_stack((x1, y1, x2, y2)))
            scores.append(class_score)
        boxes = np.concatenate(boxes, axis=0)
        scores = np.concatenate(scores, axis=0)
        widths = boxes.copy()
        widths[:, 2:4] = boxes[:, 2:4] - boxes[:, 0:2]
        class_ids = np.argmax(scores, axis=1)
        confidences = np.max(scores, axis=1)
        indices = cv2.dnn.NMSBoxes(widths.tolist(), confidences.tolist(), PET_SCORE, 0.6)
        if len(indices) == 0:
            return []
        decoded = []
        for index in np.array(indices).reshape(-1):
            x1, y1, x2, y2 = boxes[index]
            decoded.append((float(x1), float(y1), float(x2), float(y2), float(confidences[index]), int(class_ids[index])))
        return decoded


def pet_head_box(image: np.ndarray, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Return a head box inside a dog or cat detection."""
    x, y, w, h = box
    height, width = image.shape[:2]
    x = max(0, min(x, width - 1))
    y = max(0, min(y, height - 1))
    w = max(1, min(w, width - x))
    h = max(1, min(h, height - y))
    crop = image[y : y + h, x : x + w]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    best = None
    for mask in (
        (blur < np.percentile(blur, 48)).astype(np.uint8),
        (blur > np.percentile(blur, 52)).astype(np.uint8),
    ):
        candidate = _head_from_mask(mask, w, h)
        if candidate is not None:
            best = candidate
            break
    if best is None:
        head_h = max(PET_MIN_SIDE, int(h * 0.48))
        return (x, y, w, min(h, head_h))
    hx, hy, hw, hh = best
    return (x + hx, y + hy, hw, hh)


def _head_from_mask(mask: np.ndarray, width: int, height: int) -> tuple[int, int, int, int] | None:
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    chosen = None
    for index in range(1, count):
        sx, sy, sw, sh, area = (int(v) for v in stats[index])
        if area < 0.02 * width * height:
            continue
        rank = (sy, -area)
        if chosen is None or rank < chosen[0]:
            chosen = (rank, index, sx, sy, sw, sh)
    if chosen is None:
        return None
    _, index, sx, sy, sw, sh = chosen
    head_h = min(sh, max(PET_MIN_SIDE, int(height * 0.48)))
    component = (labels == index).astype(np.uint8)
    band = component[sy : sy + head_h]
    col_sum = band.sum(axis=0)
    if col_sum.max() == 0:
        return None
    active = np.where(col_sum >= max(2, col_sum.max() * 0.18))[0]
    left, right = int(active[0]), int(active[-1])
    band_w = right - left + 1
    if band_w > head_h * 1.35:
        mid = (left + right) // 2
        left_top = _band_top(band[:, left:mid])
        right_top = _band_top(band[:, mid : right + 1])
        left_mass = int(col_sum[left:mid].sum())
        right_mass = int(col_sum[mid : right + 1].sum())
        if left_top < right_top - 4 or (abs(left_top - right_top) <= 4 and left_mass >= right_mass):
            right = min(width - 1, mid + int(band_w * 0.08))
        else:
            left = max(0, mid - int(band_w * 0.08))
    pad = 8
    x1 = max(0, left - pad)
    y1 = max(0, sy - pad)
    x2 = min(width - 1, right + pad)
    y2 = min(height - 1, sy + head_h)
    return (x1, y1, max(1, x2 - x1), max(1, y2 - y1))


def _band_top(band: np.ndarray) -> int:
    rows = np.where(band.max(axis=1) > 0)[0]
    return int(rows[0]) if len(rows) else 999


def _letterbox(image: np.ndarray, target: tuple[int, int]) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    target_h, target_w = target
    height, width = image.shape[:2]
    top = left = 0
    new_h, new_w = target_h, target_w
    if height != width:
        scale = height / width
        if scale > 1:
            new_h, new_w = target_h, int(target_w / scale)
            resized = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)
            left = int((target_w - new_w) * 0.5)
            boxed = cv2.copyMakeBorder(resized, 0, 0, left, target_w - new_w - left, cv2.BORDER_CONSTANT, value=0)
        else:
            new_h, new_w = int(target_h * scale), target_w
            resized = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)
            top = int((target_h - new_h) * 0.5)
            boxed = cv2.copyMakeBorder(resized, top, target_h - new_h - top, 0, 0, cv2.BORDER_CONSTANT, value=0)
    else:
        boxed = cv2.resize(image, (target_w, target_h), interpolation=cv2.INTER_AREA)
    return boxed, (top, left, new_h, new_w)


def _unletterbox(
    box: tuple[float, float, float, float],
    original: tuple[int, int],
    letterbox: tuple[int, int, int, int],
) -> tuple[float, float, float, float]:
    height, width = original
    top, left, new_h, new_w = letterbox
    x1, y1, x2, y2 = box
    if height == width:
        ratio = height / new_h
        return (x1 * ratio, y1 * ratio, x2 * ratio, y2 * ratio)
    ratio_h, ratio_w = height / new_h, width / new_w
    return (
        max((x1 - left) * ratio_w, 0),
        max((y1 - top) * ratio_h, 0),
        min((x2 - left) * ratio_w, width),
        min((y2 - top) * ratio_h, height),
    )
