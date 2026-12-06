"""Score auto-crop against the labelled test set.

Three outcomes matter, and they are not equally bad:

  good     the corners land on the card (IoU >= 0.85)
  off      a crop, but noticeably wrong (0.60 <= IoU < 0.85)
  WRONG    a confident crop of something that isn't the card (IoU < 0.60)
  missed   no crop offered, photo kept whole

WRONG is the one to drive to zero: a bad crop is worse than no crop, because
the person has to notice it before they can fix it. "missed" is a safe
outcome -- the whole photo is kept and the crop editor is one click away.
"""
import json
import os
import sys

import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import autocrop  # noqa: E402

GOOD, OFF = 0.85, 0.60


def mask(quad, shape):
    m = np.zeros(shape[:2], np.uint8)
    cv2.fillPoly(m, [np.array(quad, np.int32)], 1)
    return m


def iou(a, b, shape):
    ma, mb = mask(a, shape), mask(b, shape)
    inter = int(np.count_nonzero(ma & mb))
    union = int(np.count_nonzero(ma | mb))
    return inter / union if union else 0.0


def main(d):
    index = json.load(open(os.path.join(d, "index.json")))
    tally = {"good": 0, "off": 0, "WRONG": 0, "missed": 0}
    rows = []
    for rec in index:
        bgr = cv2.imread(os.path.join(d, rec["file"]))
        found = autocrop.find_card(bgr)
        if found is None:
            verdict, score = "missed", 0.0
        else:
            score = iou(found, rec["quad"], bgr.shape)
            verdict = "good" if score >= GOOD else "off" if score >= OFF else "WRONG"
        tally[verdict] += 1
        rows.append((verdict, score, rec["case"]))

    for verdict, score, case in rows:
        flag = {"good": "  ", "off": " ~", "WRONG": " !", "missed": " ."}[verdict]
        print("%s %-7s IoU %.2f  %s" % (flag, verdict, score, case))
    n = len(index)
    print("\n%d photos: %d good, %d off, %d WRONG, %d missed"
          % (n, tally["good"], tally["off"], tally["WRONG"], tally["missed"]))
    print("usable crops: %d/%d (%.0f%%)   confidently wrong: %d"
          % (tally["good"], n, 100.0 * tally["good"] / n, tally["WRONG"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "testset"))
