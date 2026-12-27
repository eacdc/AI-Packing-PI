"""Decides whether a photo shows the same title as the lot's reference photos.

Two checks, both calibrated on the reference photos themselves:
1. ORB features + RANSAC homography: how many print points line up with a reference.
2. After aligning, the largest patch of the page that differs. This catches books
   from the same series whose layout is identical and only the title or picture
   changes. It is measured against the two best references and the smaller value
   kept: a real difference shows against every reference, noise does not.
Pages with too little print for features (near blank) fall back to normalised
cross-correlation of a small blurred copy.

With matching.book_area on (conveyor), only the paper is compared: the book is found in the
reference photos as the largest bright area, and lining the print up puts that same area on
the book in every new photo, wherever it lies. The belt and things beside it no longer count.
The share of the book inside the photo is measured too: a book that matches but is mostly cut
off is reported as "not fully seen" instead of as good or as a different book.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, replace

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
    partial: bool = False     # matches as far as it can be seen, but too much is cut off to say "good"

    def to_dict(self) -> dict:
        return asdict(self)


def _stretch(img: np.ndarray, mask: np.ndarray, min_span: int = 1) -> np.ndarray:
    """Map the 2nd..98th percentile of img (inside mask) to 0..255.

    min_span keeps a strip of almost bare paper from having its noise stretched into "print"."""
    cdf = np.cumsum(cv2.calcHist([img], [0], mask, [256], [0, 256]).ravel())
    lo = int(np.searchsorted(cdf, 0.02 * cdf[-1]))
    hi = int(np.searchsorted(cdf, 0.98 * cdf[-1]))
    lut = np.clip((np.arange(256) - lo) * (255.0 / max(hi - lo, min_span)), 0, 255).astype(np.uint8)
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


def find_book(gray: np.ndarray) -> np.ndarray | None:
    """Mask (0/1) of the book: the largest bright area on the darker belt, print included.

    None when no clear book stands out (for example a dark cover), so the caller can compare
    the whole photo as before.
    """
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    _, bright = cv2.threshold(blur, 0, 1, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    bright = cv2.morphologyEx(bright, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(bright, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    book = max(contours, key=cv2.contourArea)
    hull = cv2.convexHull(book)          # a page is convex; this takes in dark print at its edge
    hull_area = cv2.contourArea(hull)
    if hull_area < 0.08 * gray.size or cv2.contourArea(book) < 0.8 * hull_area:
        return None
    mask = np.zeros_like(gray)
    cv2.drawContours(mask, [hull], -1, 1, cv2.FILLED)
    outside = mask == 0
    if outside.mean() > 0.02 and float(np.median(blur[~outside])) - float(np.median(blur[outside])) < 25:
        return None
    return mask


@dataclass
class _Page:
    small: np.ndarray
    kp: tuple
    des: np.ndarray | None
    book: np.ndarray | None = None    # references only: where the book is (0/1)
    inner: np.ndarray | None = None   # the same without a thin border (shadow, uneven trimming)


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
        self.book_area = False      # set by build(): the references show a clear book to compare within
        self.baseline_patch = 0     # largest changed patch between the references themselves

    def set_diff_threshold(self, cfg: dict) -> None:
        """Changed patch allowed; replay calls this to try other settings on the same scores."""
        self.diff_threshold = max(int(cfg["diff_min_patch"]), int(self.baseline_patch * float(cfg["diff_factor"])))

    # ---- building blocks -------------------------------------------------

    def _prepare(self, gray: np.ndarray) -> _Page:
        w = int(self.cfg["work_width"])
        h = int(round(gray.shape[0] * w / gray.shape[1]))
        small = cv2.resize(gray, (w, h), interpolation=cv2.INTER_AREA)
        small = self.clahe.apply(small)
        kp, des = self.orb.detectAndCompute(small, None)
        return _Page(small, kp, des)

    def _as_ref(self, page: _Page, gray: np.ndarray) -> _Page | None:
        """The page as a reference that knows where its book is; keeps only print points on the book."""
        book = find_book(cv2.resize(gray, page.small.shape[::-1], interpolation=cv2.INTER_AREA))
        if book is None or page.des is None:
            return None
        on = [i for i, k in enumerate(page.kp) if book[min(int(k.pt[1]), book.shape[0] - 1),
                                                       min(int(k.pt[0]), book.shape[1] - 1)]]
        inner = cv2.erode(book, np.ones((17, 17), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=1)
        # Along the photo's own edge the +-2 px search in _changed_mask() has nothing to look at outside.
        inner[:4], inner[-4:], inner[:, :4], inner[:, -4:] = 0, 0, 0, 0
        return replace(page, kp=tuple(page.kp[i] for i in on), des=page.des[on], book=book, inner=inner)

    def _find_books(self, pages: list[_Page], images: list[np.ndarray]) -> list[_Page] | None:
        """The references with their book areas, or None if those areas do not agree with each other."""
        refs = [self._as_ref(p, img) for p, img in zip(pages, images)]
        if any(r is None for r in refs):
            return None
        h, w = pages[0].small.shape
        for i, a in enumerate(refs):
            b = refs[i - 1]
            n, H = self._align(a, b)
            if n < int(self.cfg["min_inliers"]):
                continue     # not the same book: build() reports that
            in_view = cv2.warpAffine(np.ones_like(a.book), H, (w, h)) > 0
            wa, wb = (cv2.warpAffine(a.book, H, (w, h)) > 0) & in_view, (b.book > 0) & in_view
            if (wa & wb).sum() < 0.85 * max((wa | wb).sum(), 1):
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
        if ref.book is not None and not 0.9 < float(np.hypot(M[0, 0], M[1, 0])) < 1.1:
            return 0, None   # the camera does not move, so the same book cannot change size
        inl = mask.ravel().astype(bool)
        return int(inl.sum()), _fit_similarity(src.reshape(-1, 2)[inl], dst.reshape(-1, 2)[inl])

    def _changed_mask(self, page: _Page, ref: _Page, H: np.ndarray) -> np.ndarray | None:
        """Pixels that differ after aligning page onto ref; None if the overlap is too small."""
        h, w = ref.small.shape
        warped = cv2.warpAffine(page.small, H, (w, h))
        valid = cv2.warpAffine(np.full_like(page.small, 255), H, (w, h))
        valid = cv2.erode(valid, np.ones((9, 9), np.uint8)) > 0
        span = 1
        if ref.inner is not None:
            valid &= ref.inner > 0
            span = 64
            if not valid.any():
                return np.zeros((h, w), np.uint8)    # nothing to compare; _seen() reports it
        elif valid.sum() < 0.3 * valid.size:
            return None
        mask = valid.astype(np.uint8)
        # Stretch both to the same dark..light range inside the overlap, so lighting drift is not "change".
        a = _stretch(cv2.GaussianBlur(warped, (3, 3), 0), mask, span)
        b = _stretch(cv2.GaussianBlur(ref.small, (3, 3), 0), mask, span)
        # A pixel only counts as changed if nothing within +-2 px in the other image is close to it,
        # so a slightly imperfect alignment does not light up every text edge.
        t = int(self.cfg["diff_level"])
        k = np.ones((5, 5), np.uint8)
        changed = ((cv2.subtract(a, cv2.dilate(b, k)) > t) | (cv2.subtract(cv2.erode(b, k), a) > t) |
                   (cv2.subtract(b, cv2.dilate(a, k)) > t) | (cv2.subtract(cv2.erode(a, k), b) > t)) & valid
        return cv2.morphologyEx(changed.astype(np.uint8), cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))

    @staticmethod
    def _seen(page: _Page, ref: _Page, H: np.ndarray) -> float:
        """Share of the reference's book area that lies inside this photo."""
        if ref.book is None:
            return 1.0
        h, w = ref.small.shape
        in_view = cv2.warpAffine(np.ones(page.small.shape, np.uint8), H, (w, h))
        return float(cv2.countNonZero(cv2.bitwise_and(in_view, ref.book))) / max(cv2.countNonZero(ref.book), 1)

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
        pages = refs = [self._prepare(img) for img in images]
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

        if self.cfg.get("book_area"):
            refs = self._find_books(pages, images) or pages
        self.book_area = refs is not pages

        # Check every reference against the others exactly as a production book will be checked.
        inliers, patches, seen = [], [], []
        for i, page in enumerate(pages):
            others = refs[:i] + refs[i + 1:]
            n, patch, part = self._score(page, others)
            inliers.append(n)
            patches.append(patch)
            seen.append(part)
        typical = float(np.median(inliers))
        if self.book_area and min(inliers) >= self.cfg["min_inliers"] and min(seen) < self._min_seen():
            raise TeachError(f"Book {int(np.argmin(seen)) + 1} was cut off in its photo. "
                             "Re-teach when the whole book is in view (photo delay, gaps between books).")
        if min(inliers) < max(self.cfg["min_inliers"], typical * float(self.cfg["inlier_ratio"])):
            raise TeachError(f"Reference photos do not match each other (check book {int(np.argmin(inliers)) + 1}). "
                             "Re-teach with good books, and check light and photo delay.")
        self.inlier_threshold = max(int(self.cfg["min_inliers"]), int(typical * float(self.cfg["inlier_ratio"])))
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
        return float(self.cfg.get("min_seen", 0.7))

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
            return 0, 10 ** 6, 1.0
        aligned.sort(key=lambda a: a[0], reverse=True)
        best_n = aligned[0][0]
        patch = min(self._diff_patch(page, ref, H) for _, H, ref in aligned[:2])
        seen = min(self._seen(page, ref, H) for _, H, ref in aligned[:2])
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
        result.ms = round((time.perf_counter() - t0) * 1000, 1)
        return result

    def decide(self, n: int, patch: int, seen: float = 1.0) -> Result:
        """Same title or not, from the scores of _score()."""
        # Half a book has about half the print points, so ask only for its share of them.
        need = max(int(self.cfg["min_inliers"]), int(self.inlier_threshold * min(seen, 1.0)))
        result = Result(False, "", inliers=n, inlier_threshold=need, seen=round(seen, 2),
                        diff_patch=min(patch, 10 ** 6), diff_threshold=self.diff_threshold)
        if n < need:
            result.reason = "Different book: print does not match"
            result.diff_patch = 0
        elif patch > self.diff_threshold:
            result.reason = "Different book: part of the page differs"
        elif seen < self._min_seen():
            result.partial = True
            result.reason = f"Only {seen * 100:.0f}% of the book is in the photo"
        else:
            result.same, result.reason = True, "ok"
        return result
