"""Decides whether a photo shows the same title as the lot's reference photos.

Two checks, both calibrated on the reference photos themselves:
1. ORB features + RANSAC homography: how many print points line up with a reference.
2. After aligning, the largest patch of the page that differs. This catches books
   from the same series whose layout is identical and only the title or picture
   changes. It is measured against the two best references and the smaller value
   kept: a real difference shows against every reference, noise does not.
Pages with too little print for features (near blank) fall back to normalised
cross-correlation of a small blurred copy.

With matching.book_area on (conveyor), only the paper is compared: the book is found in every
photo as the large, smooth area with the brightness of the paper, print points are taken on it
alone, and the belt and the machine around it no longer count. The camera may look at the belt
at a slight angle, and the light may be uneven: lining up allows a little perspective, and paper
brightness is evened out before comparing.
A book of which too little is in the photo is reported as "not fully seen": it is never called
good, and never called a different book either, because neither can be told from a part of it.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass

import cv2
import numpy as np


class TeachError(Exception):
    pass


@dataclass
class Result:
    same: bool
    reason: str
    inliers: int = 0
    inlier_threshold: int = 0
    diff_patch: int = 0
    diff_threshold: int = 0
    ncc: float | None = None
    ms: float = 0.0
    seen: float = 1.0         # share of the book inside the photo (1.0 when book_area is off)
    found: bool = True        # False: book_area is on, but there is no paper in this photo at all
    partial: bool = False     # too much is cut off to say "good" or "different"

    def to_dict(self) -> dict:
        return asdict(self)


def _stretch(img: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Map the 2nd..98th percentile of img (inside mask) to 0..255."""
    cdf = np.cumsum(cv2.calcHist([img], [0], mask, [256], [0, 256]).ravel())
    lo = int(np.searchsorted(cdf, 0.02 * cdf[-1]))
    hi = int(np.searchsorted(cdf, 0.98 * cdf[-1]))
    lut = np.clip((np.arange(256) - lo) * (255.0 / max(hi - lo, 1)), 0, 255).astype(np.uint8)
    return cv2.LUT(img, lut)


def _fit_similarity(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    """Least-squares shift + rotation + scale mapping src -> dst points (2x3 matrix).

    Written with complex numbers: dst - mean = z * (src - mean), z = scale * e^(i*angle).
    """
    ms, md = src.mean(axis=0), dst.mean(axis=0)
    s = (src[:, 0] - ms[0]) + 1j * (src[:, 1] - ms[1])
    d = (dst[:, 0] - md[0]) + 1j * (dst[:, 1] - md[1])
    z = np.vdot(s, d) / max(np.vdot(s, s).real, 1e-9)
    M = np.array([[z.real, -z.imag, 0.0], [z.imag, z.real, 0.0]])
    M[:, 2] = md - M[:, :2] @ ms
    return M


PAPER_BELOW, PAPER_ABOVE = 56, 14    # grey levels around the paper's own that still count as paper


def _smooth_parts(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(lightly blurred photo, where it is smooth): paper is smooth, belt, plates and edges are not."""
    q = cv2.GaussianBlur(gray, (3, 3), 0)
    return q, cv2.morphologyEx(q, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) < 14


def _paper_at(q: np.ndarray, smooth: np.ndarray, level: int) -> tuple[np.ndarray, float] | None:
    """(outline, how much of it is paper) of the largest smooth area about as bright as level."""
    m = (smooth & (q >= level - PAPER_BELOW) & (q <= level + PAPER_ABOVE)).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(m)
    outline, filled = None, 0.0
    for i in np.argsort(-stats[1:, cv2.CC_STAT_AREA])[:8] + 1:
        x, y, w, h, area = stats[i]
        if area < 0.003 * q.size:
            break
        contours, _ = cv2.findContours((labels[y:y + h, x:x + w] == i).astype(np.uint8), cv2.RETR_EXTERNAL,
                                       cv2.CHAIN_APPROX_SIMPLE, offset=(int(x), int(y)))
        contour = max(contours, key=cv2.contourArea)
        hull, part = cv2.convexHull(contour), cv2.contourArea(contour)
        if outline is None:
            outline, filled = hull, part
            continue
        # A line of big letters can split the paper in two; take a piece in only if the two fit together.
        both = cv2.convexHull(np.vstack([outline, hull]))
        big, small = cv2.contourArea(outline), cv2.contourArea(hull)
        if cv2.contourArea(both) <= big + 1.4 * small:
            outline, filled = both, filled + part
    area = cv2.contourArea(outline) if outline is not None else 0.0
    return (outline, filled / area) if area > 0 else None


def _paper_level(gray: np.ndarray) -> int | None:
    """The paper's brightness in a photo of a whole book; None when no clear book stands out."""
    q, smooth = _smooth_parts(gray)
    best, best_score = None, 0.0
    for level in range(118, 254, 8):
        found = _paper_at(q, smooth, level)
        if found is None:
            continue
        score = cv2.contourArea(found[0]) * found[1] ** 2
        if score > best_score:
            best, best_score = level, score
    return best


def find_book(gray: np.ndarray, level: int | None = None, whole: bool = True) -> np.ndarray | None:
    """Mask (0/1) of the book, print included.

    level is the paper's brightness if it is known already. whole=True asks for a clear, complete
    book (reference photos); None then means that the caller must compare the whole photo, for
    example for a dark cover. With whole=False a part of a book will do.
    """
    if level is None:
        level = _paper_level(gray)
        if level is None:
            return None
    q, smooth = _smooth_parts(gray)
    found, best = None, 0.0
    for step in (0, -14, 14, -28, 28, 44):    # the light is not the same in every photo
        other = _paper_at(q, smooth, level + step)
        score = cv2.contourArea(other[0]) * other[1] ** 2 if other is not None else 0.0
        if score > 1.15 * best:
            found, best = other, score
    if found is None or found[1] < (0.75 if whole else 0.5):
        return None
    if cv2.contourArea(found[0]) < (0.08 if whole else 0.01) * gray.size:
        return None
    mask = np.zeros_like(gray)
    cv2.drawContours(mask, [found[0]], -1, 1, cv2.FILLED)
    outside = mask == 0
    if whole and outside.mean() > 0.02 and \
            float(np.median(gray[~outside])) - float(np.median(gray[outside])) < 25:
        return None
    return mask


def _even_light(gray: np.ndarray) -> np.ndarray:
    """Every spot divided by the paper brightness close to it: shadows go, print stays."""
    paper = cv2.morphologyEx(cv2.blur(gray, (5, 5)), cv2.MORPH_CLOSE, np.ones((25, 25), np.uint8))
    paper = cv2.blur(paper, (15, 15))
    even = cv2.divide(gray, cv2.max(paper, 30), scale=228)
    return cv2.convertScaleAbs(cv2.max(even, 140), alpha=255 / 80, beta=-140 * 255 / 80)   # 140..220 -> 0..255


def _warp(img: np.ndarray, H: np.ndarray, shape: tuple) -> np.ndarray:
    size = (shape[1], shape[0])
    return cv2.warpPerspective(img, H, size) if H.shape[0] == 3 else cv2.warpAffine(img, H, size)


@dataclass
class _Page:
    small: np.ndarray
    kp: tuple
    des: np.ndarray | None
    book: np.ndarray | None = None    # book_area only: where the book is (0/1)
    inner: np.ndarray | None = None   # the same without a thin border (shadow, uneven trimming)
    even: np.ndarray | None = None    # book_area only: the photo with the light evened out


def ignore_boxes(camera: dict) -> list[tuple]:
    """camera.ignore (pixels of the full photo) as shares of the cropped photo, for PageMatcher."""
    x, y, w, h = camera.get("crop") or (0, 0, *((camera["height"], camera["width"])
                                                if int(camera.get("rotate") or 0) % 180 else
                                                (camera["width"], camera["height"])))
    return [((bx - x) / w, (by - y) / h, bw / w, bh / h) for bx, by, bw, bh in camera.get("ignore") or ()]


class PageMatcher:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.orb = cv2.ORB_create(nfeatures=int(cfg["orb_features"]), fastThreshold=10)
        self.bf = cv2.BFMatcher(cv2.NORM_HAMMING)
        self.clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        self.refs: list[_Page] = []
        self.use_ncc = False
        self.inlier_threshold = int(cfg["min_inliers"])
        self.diff_threshold = int(cfg["diff_min_patch"])
        self.ncc_threshold = float(cfg["ncc_threshold"])
        self.paper: int | None = None   # brightness of this title's paper, learned by build()
        self.book_area = False      # set by build(): the references show a clear book to compare within
        self.baseline_patch = 0     # largest changed patch between the references themselves

    def set_diff_threshold(self, cfg: dict) -> None:
        """Changed patch allowed; replay calls this to try other settings on the same scores."""
        limit = max(int(cfg["diff_min_patch"]), int(self.baseline_patch * float(cfg["diff_factor"])))
        if self.book_area:   # uneven references must not raise the limit until another title fits under it
            limit = min(limit, max(int(cfg["diff_min_patch"]), int(cfg.get("diff_max_patch", 10 ** 6))))
        self.diff_threshold = limit

    # ---- building blocks -------------------------------------------------

    def _shrink(self, gray: np.ndarray) -> np.ndarray:
        w = int(self.cfg["work_width"])
        return cv2.resize(gray, (w, int(round(gray.shape[0] * w / gray.shape[1]))), interpolation=cv2.INTER_AREA)

    def _prepare(self, gray: np.ndarray, whole: bool = False) -> _Page:
        plain = self._shrink(gray)
        book = find_book(plain, self.paper, whole) if self.paper is not None else None
        small = self.clahe.apply(plain)
        if book is None:
            kp, des = self.orb.detectAndCompute(small, None)
            return _Page(small, kp, des, even=_even_light(plain) if self.paper is not None else None)
        clear = np.ones_like(book)
        for x, y, w, h in self.cfg.get("ignore") or ():    # machine parts in front of the book
            sy, sx = small.shape[0], small.shape[1]
            x0, y0, x1, y1 = int(x * sx) - 4, int(y * sy) - 4, int((x + w) * sx) + 5, int((y + h) * sy) + 5
            clear[max(y0, 0):max(y1, 0), max(x0, 0):max(x1, 0)] = 0
        # 255, not 1: ORB shrinks this mask for its coarser scales and drops everything below 255.
        kp, des = self.orb.detectAndCompute(small, cv2.erode(book, np.ones((9, 9), np.uint8)) * clear * 255)
        inner = cv2.erode(book, np.ones((17, 17), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=1)
        # Along the photo's own edge the +-2 px search in _changed_mask() has nothing to look at outside.
        inner[:4], inner[-4:], inner[:, :4], inner[:, -4:] = 0, 0, 0, 0
        inner *= clear
        return _Page(small, kp, des, book, inner, _even_light(plain))

    def _find_books(self, images: list[np.ndarray]) -> list[_Page] | None:
        """The references with their book areas, or None if there is no clear book in every one of them."""
        levels = [_paper_level(self._shrink(img)) for img in images]
        if any(v is None for v in levels):
            return None
        self.paper = int(np.median(levels))
        refs = [self._prepare(img, whole=True) for img in images]
        clear = [r.book is not None and r.des is not None for r in refs]
        if sum(clear) > len(refs) / 2 and not all(clear):
            raise TeachError(f"Book {clear.index(False) + 1} was cut off or not clear in its photo. "
                             "Re-teach when the whole book is in view (photo delay, gaps between books).")
        if not all(clear) or np.median([len(r.kp) for r in refs]) < float(self.cfg["min_keypoints"]):
            self.paper = None
            return None
        return refs

    def _align(self, page: _Page, ref: _Page) -> tuple[int, np.ndarray | None]:
        """Number of print points that line up, and the transform page -> ref.

        Only shift + rotation + scale is allowed: a book lying flat under a fixed camera
        cannot shear, and a free homography can fit the text block while being wrong elsewhere.
        """
        if page.des is None or ref.des is None or len(page.kp) < 8 or len(ref.kp) < 8:
            return 0, None
        good = [p[0] for p in self.bf.knnMatch(page.des, ref.des, k=2)
                if len(p) == 2 and p[0].distance < 0.75 * p[1].distance]
        if len(good) < 8:
            return 0, None
        src = np.float32([page.kp[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
        dst = np.float32([ref.kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
        # OpenCV's own refinement step is slow (~80 ms); a direct least-squares fit on the inliers is not.
        M, mask = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0,
                                              maxIters=500, confidence=0.99, refineIters=0)
        if M is None:
            return 0, None
        if ref.book is not None and not 0.85 < float(np.hypot(M[0, 0], M[1, 0])) < 1.15:
            return 0, None   # the camera does not move, so the same book cannot change size
        inl = mask.ravel().astype(bool)
        n, H = int(inl.sum()), _fit_similarity(src.reshape(-1, 2)[inl], dst.reshape(-1, 2)[inl])
        if ref.book is None:
            return n, H
        # Seen at a slight angle, a book changes shape a little as it moves along the belt. Bend the
        # plain fit only as far as that explains, and only with plenty of print points close to it.
        near = np.linalg.norm(cv2.transform(src, H) - dst, axis=2).ravel() < 10
        if near.sum() >= 30:
            P, mask = cv2.findHomography(src[near], dst[near], cv2.RANSAC, 3.0, maxIters=500, confidence=0.99)
            if P is not None and float(np.abs(P[2, :2]).max()) < 4e-4 and int(mask.sum()) >= n:
                return int(mask.sum()), P
        return n, H

    def _changed_mask(self, page: _Page, ref: _Page, H: np.ndarray) -> np.ndarray | None:
        """Pixels that differ after aligning page onto ref; None if the overlap is too small."""
        h, w = ref.small.shape
        pic, ref_pic = (page.small, ref.small) if ref.inner is None else (page.even, ref.even)
        warped = _warp(pic, H, (h, w))
        valid = _warp(np.full_like(pic, 255), H, (h, w))
        valid = cv2.erode(valid, np.ones((9, 9), np.uint8)) > 0
        if ref.inner is not None:
            valid &= ref.inner > 0
            if page.inner is not None:
                valid &= _warp(page.inner, H, (h, w)) > 0
            if not valid.any():
                return np.zeros((h, w), np.uint8)    # nothing to compare; _seen() reports it
        elif valid.sum() < 0.3 * valid.size:
            return None
        a, b = cv2.GaussianBlur(warped, (3, 3), 0), cv2.GaussianBlur(ref_pic, (3, 3), 0)
        if ref.inner is None:
            # Stretch both to the same dark..light range inside the overlap, so lighting drift is not "change".
            mask = valid.astype(np.uint8)
            a, b = _stretch(a, mask), _stretch(b, mask)
        changed = self._differs(a, b) & valid
        if ref.inner is not None:
            self._settle(a, b, changed, valid)
        return cv2.morphologyEx(changed.astype(np.uint8), cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))

    def _differs(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        """Where a and b differ. A pixel only counts if nothing within +-2 px in the other image is
        close to it, so a slightly imperfect alignment does not light up every text edge."""
        t = int(self.cfg["diff_level"])
        k = np.ones((5, 5), np.uint8)
        return ((cv2.subtract(a, cv2.dilate(b, k)) > t) | (cv2.subtract(cv2.erode(b, k), a) > t) |
                (cv2.subtract(b, cv2.dilate(a, k)) > t) | (cv2.subtract(cv2.erode(a, k), b) > t))

    def _settle(self, a: np.ndarray, b: np.ndarray, changed: np.ndarray, valid: np.ndarray,
                tile: int = 48, reach: int = 6, rim: int = 6) -> None:
        """Clear changes that are only the page curving up: a small piece of the page that fits after
        moving it a few pixels is the same print. It has to fit almost completely: another title
        only fits here and there."""
        h, w = b.shape
        for y in range(0, h, tile):
            for x in range(0, w, tile):
                now = changed[y:y + tile, x:x + tile]
                if np.count_nonzero(now) < 10:
                    continue
                y0, x0, y1, x1 = max(y - rim, 0), max(x - rim, 0), min(y + tile + rim, h), min(x + tile + rim, w)
                sy, sx = max(y0 - reach, 0), max(x0 - reach, 0)
                area, piece = a[sy:min(y1 + reach, h), sx:min(x1 + reach, w)], b[y0:y1, x0:x1]
                _, _, _, (dx, dy) = cv2.minMaxLoc(cv2.matchTemplate(area, piece, cv2.TM_CCOEFF_NORMED))
                moved = self._differs(area[dy:dy + piece.shape[0], dx:dx + piece.shape[1]], piece)
                moved = moved[y - y0:y - y0 + tile, x - x0:x - x0 + tile] & valid[y:y + tile, x:x + tile]
                if np.count_nonzero(moved) <= 0.25 * np.count_nonzero(now):
                    changed[y:y + tile, x:x + tile] = moved

    @staticmethod
    def _seen(page: _Page, ref: _Page, H: np.ndarray | None) -> float:
        """Share of the reference's book that is in this photo: by its outline, and, when the print
        lines up (H given), by where the rest of the book would lie."""
        if ref.book is None:
            return 1.0
        whole = max(cv2.countNonZero(ref.book), 1)
        seen = 1.0
        if page.book is not None:
            (_, _, w, h), (_, _, ref_w, ref_h) = cv2.boundingRect(page.book), cv2.boundingRect(ref.book)
            short, long = sorted((w / ref_w, h / ref_h))
            # Cut off = shorter one way, the same the other way. A smaller book is smaller both ways.
            if long > 0.85 and short < 0.9:
                seen = min(1.0, cv2.countNonZero(page.book) / whole)
        if H is not None:
            in_view = _warp(np.ones(page.small.shape, np.uint8), H, ref.small.shape)
            seen = min(seen, cv2.countNonZero(cv2.bitwise_and(in_view, ref.book)) / whole)
            # The print counts too: with the title outside the photo, the rest proves nothing.
            print_ = ((ref.even < 110) & (ref.inner > 0)).astype(np.uint8)
            seen = min(seen, cv2.countNonZero(cv2.bitwise_and(in_view, print_)) / max(cv2.countNonZero(print_), 1))
        return float(seen)

    def _diff_patch(self, page: _Page, ref: _Page, H: np.ndarray) -> int:
        """Changed pixels in the largest patch of change (letters of one word join into one patch)."""
        changed = self._changed_mask(page, ref, H)
        if changed is None:
            return 10 ** 6
        joined = cv2.dilate(changed, np.ones((9, 9), np.uint8))
        n, labels = cv2.connectedComponents(joined)
        if n <= 1:
            return 0
        counts = np.bincount(labels[changed > 0], minlength=n)
        return int(counts[1:].max())

    @staticmethod
    def _ncc(page: _Page, ref: _Page) -> float:
        a = cv2.GaussianBlur(cv2.resize(page.small, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA), (5, 5), 0)
        b = cv2.GaussianBlur(cv2.resize(ref.small, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA), (5, 5), 0)
        h, w = a.shape
        my, mx = int(h * 0.15), int(w * 0.15)
        templ = a[my:h - my, mx:w - mx]
        if templ.std() < 2:  # blank page: compare brightness only
            return 1.0 if abs(float(templ.mean()) - float(b.mean())) < 15 else 0.0
        return float(cv2.matchTemplate(b, templ, cv2.TM_CCOEFF_NORMED).max())

    # ---- public ------------------------------------------------------------

    def build(self, images: list[np.ndarray]) -> dict:
        """Learn the title from reference photos. Raises TeachError if they disagree."""
        if len(images) < 3:
            raise TeachError("Need at least 3 reference photos.")
        self.paper, self.book_area = None, False
        pages = refs = (self._find_books(images) if self.cfg.get("book_area") else None) or \
            [self._prepare(img) for img in images]
        self.book_area = refs[0].book is not None
        keypoints = [len(r.kp) for r in refs]
        use_ncc = float(np.median(keypoints)) < float(self.cfg["min_keypoints"])

        if use_ncc:
            scores = [[self._ncc(refs[i], refs[j]) if i != j else 1.0 for j in range(len(refs))]
                      for i in range(len(refs))]
            worst = [min(row) for row in scores]
            if min(worst) < self.ncc_threshold:
                raise TeachError(f"Reference photos do not look alike (check book {int(np.argmin(worst)) + 1}). "
                                 "Re-teach with good books.")
            self.use_ncc, self.refs = True, refs
            return {"method": "whole-page", "keypoints": keypoints}

        # Check every reference against the others exactly as a production book will be checked.
        inliers, patches, seen = [], [], []
        for i, page in enumerate(pages):
            others = refs[:i] + refs[i + 1:]
            n, patch, part = self._score(page, others)
            inliers.append(n)
            patches.append(patch)
            seen.append(part)
        typical = float(np.median(inliers))
        if self.book_area and min(seen) < self._min_seen():
            raise TeachError(f"Book {int(np.argmin(seen)) + 1} was cut off in its photo. "
                             "Re-teach when the whole book is in view (photo delay, gaps between books).")
        need = max(int(self.cfg["min_inliers"]), int(typical * float(self.cfg["inlier_ratio"])))
        if self.book_area:   # points on the book only, so far fewer already prove that it is this layout
            need = min(need, int(self.cfg.get("max_inliers_needed", 60)))
        if min(inliers) < need:
            raise TeachError(f"Reference photos do not match each other (check book {int(np.argmin(inliers)) + 1}). "
                             "Re-teach with good books, and check light and photo delay.")
        self.inlier_threshold = need
        self.baseline_patch = int(max(patches))
        self.set_diff_threshold(self.cfg)
        self.use_ncc, self.refs = False, refs
        return {
            "method": "print points",
            "keypoints": keypoints,
            "typical_inliers": int(typical),
            "inlier_threshold": self.inlier_threshold,
            "baseline_patch": int(max(patches)),
            "diff_threshold": self.diff_threshold,
            "compared": "book only" if self.book_area else "whole photo",
        }

    def _min_seen(self) -> float:
        return float(self.cfg.get("min_seen", 0.8))

    def _score(self, page: _Page, refs: list[_Page]) -> tuple[int, int, float]:
        """(best inlier count, smallest changed patch against the two best-aligned refs,
        share of the book in view)."""
        aligned = []
        for ref in refs:
            n, H = self._align(page, ref)
            if H is not None:
                aligned.append((n, H, ref))
            if len(aligned) >= 2 and min(a[0] for a in aligned[:2]) >= 2 * self.inlier_threshold:
                break  # two clearly good alignments are enough
            if len(aligned) >= 2 and max(a[0] for a in aligned) < self.inlier_threshold / 2:
                break  # clearly a different book; save the time
        if not aligned:
            return 0, 10 ** 6, min(self._seen(page, ref, None) for ref in refs)
        aligned.sort(key=lambda a: a[0], reverse=True)
        best_n = aligned[0][0]
        patch = min(self._diff_patch(page, ref, H) for _, H, ref in aligned[:2])
        # Too few points in line say nothing about where the book lies.
        trusted = best_n >= max(int(self.cfg["min_inliers"]), 30)
        seen = min(self._seen(page, ref, H if trusted else None) for _, H, ref in aligned[:2])
        return best_n, patch, seen

    # Used by the packing station, which asks several titles' matchers about one photo.
    def prepare(self, gray: np.ndarray) -> _Page:
        return self._prepare(gray)

    def best_inliers(self, page: _Page) -> int:
        best = 0
        for i, ref in enumerate(self.refs):
            best = max(best, self._align(page, ref)[0])
            if best >= 2 * self.inlier_threshold or (i >= 1 and best < self.inlier_threshold / 2):
                break
        return best

    def score_page(self, page: _Page) -> tuple[int, int]:
        """(print points that line up, largest changed patch) for an already prepared photo."""
        return self._score(page, self.refs)[:2]

    def score_book(self, page: _Page) -> tuple[int, int, float]:
        """score_page() plus the share of the book in view, for decide()."""
        return self._score(page, self.refs)

    def check(self, gray: np.ndarray) -> Result:
        t0 = time.perf_counter()
        page = self._prepare(gray)

        if self.use_ncc:
            best = max(self._ncc(page, r) for r in self.refs)
            same = best >= self.ncc_threshold
            return Result(same, "ok" if same else "Page looks different", ncc=round(best, 3),
                          ms=round((time.perf_counter() - t0) * 1000, 1))

        result = self.decide(*self._score(page, self.refs))
        result.found = not self.book_area or page.book is not None
        result.ms = round((time.perf_counter() - t0) * 1000, 1)
        return result

    def decide(self, n: int, patch: int, seen: float = 1.0) -> Result:
        """Same title or not, from the scores of _score()."""
        # A book that is partly cut off has fewer print points, so ask only for its share of them.
        need = max(int(self.cfg["min_inliers"]), int(self.inlier_threshold * min(seen, 1.0)))
        result = Result(False, "", inliers=n, inlier_threshold=need, seen=round(seen, 2),
                        diff_patch=min(patch, 10 ** 6), diff_threshold=self.diff_threshold)
        if self.book_area and seen < self._min_seen():
            # Too little to tell a good book from a different one, so say neither.
            result.partial = True
            result.reason = f"Only {seen * 100:.0f}% of the book is in the photo"
        elif n < need:
            result.reason = "Different book: print does not match"
            result.diff_patch = 0
        elif patch > self.diff_threshold:
            result.reason = "Different book: part of the page differs"
        else:
            result.same, result.reason = True, "ok"
        return result
