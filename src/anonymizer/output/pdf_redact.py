"""Write a redacted PDF by searching cleartext and applying black-box redactions."""

from __future__ import annotations

import logging
from pathlib import Path

from anonymizer.anonymize.surfaces import (
    RedactSurface,
    form_in_text,
    is_bounded_word_form,
    surface_search_variants,
)
from anonymizer.output.native_stats import NativeRedactStats

logger = logging.getLogger(__name__)


def _iter_uri_links(doc) -> list[tuple[object, dict, str]]:
    """Yield ``(page, link_dict, uri)`` for http(s)/mailto links."""
    out: list[tuple[object, dict, str]] = []
    for page in doc:
        try:
            links = page.get_links() or []
        except Exception:  # noqa: BLE001
            continue
        for link in links:
            uri = (link.get("uri") or link.get("url") or "").strip()
            if not uri:
                continue
            if not uri.lower().startswith(("http://", "https://", "mailto:")):
                continue
            out.append((page, link, uri))
    return out


def _scrub_uri_links(doc, *, fill: tuple[float, float, float]) -> int:
    """Black-box link hotspots and delete URI annotations (corporate hosts in href).

    Returns number of link rects marked for redaction.
    """
    n = 0
    for page, link, _uri in _iter_uri_links(doc):
        rect = link.get("from")
        if rect is not None:
            try:
                page.add_redact_annot(rect, fill=fill)
                n += 1
            except Exception as exc:  # noqa: BLE001
                logger.debug("link rect redact failed: %s", exc)
        try:
            page.delete_link(link)
        except Exception:  # noqa: BLE001
            try:
                # Fallback: blank the URI so the href no longer leaks
                link["uri"] = ""
                page.update_link(link)
            except Exception as exc:  # noqa: BLE001
                logger.debug("link delete/update failed: %s", exc)
    return n


def _scrub_annotations_and_forms(doc) -> tuple[int, int, list[str]]:
    """Remove form widgets and non-redact annotations (comments, free text, …).

    Returns ``(annotations_scrubbed, widgets_scrubbed, error_samples)``.
    """
    ann_count = 0
    widget_count = 0
    errors: list[str] = []
    for page in doc:
        try:
            widgets = list(page.widgets() or [])
        except Exception:  # noqa: BLE001
            widgets = []
        for widget in widgets:
            try:
                page.delete_widget(widget)
                widget_count += 1
            except Exception:  # noqa: BLE001
                try:
                    widget.field_value = ""
                    widget.update()
                    widget_count += 1
                except Exception as exc:  # noqa: BLE001
                    msg = f"widget scrub failed: {exc}"
                    logger.warning("%s", msg)
                    errors.append(msg)

        try:
            annots = list(page.annots() or [])
        except Exception:  # noqa: BLE001
            annots = []
        for annot in annots:
            try:
                type_info = annot.type
                tname = (
                    type_info[1]
                    if isinstance(type_info, tuple) and len(type_info) > 1
                    else ""
                )
                if tname == "Redact":
                    continue
                page.delete_annot(annot)
                ann_count += 1
            except Exception as exc:  # noqa: BLE001
                msg = f"annot scrub failed: {exc}"
                logger.warning("%s", msg)
                errors.append(msg)

    return ann_count, widget_count, errors


def _scrub_metadata(doc) -> list[str]:
    """Best-effort document info / XML metadata / embedded-file wipe.

    Returns error sample strings (empty on full success).
    """
    errors: list[str] = []
    try:
        doc.set_metadata(
            {
                "title": "",
                "author": "",
                "subject": "",
                "keywords": "",
                "creator": "",
                "producer": "anonymizer",
            }
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"set_metadata failed: {exc}"
        logger.warning("%s", msg)
        errors.append(msg)
    try:
        doc.del_xml_metadata()
    except Exception as exc:  # noqa: BLE001
        msg = f"del_xml_metadata failed: {exc}"
        logger.warning("%s", msg)
        errors.append(msg)
    try:
        for name in list(doc.embfile_names()):  # type: ignore[attr-defined]
            try:
                doc.embfile_del(name)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001
                msg = f"embfile_del failed: {exc}"
                logger.warning("%s", msg)
                errors.append(msg)
    except Exception as exc:  # noqa: BLE001
        msg = f"embfile scrub failed: {exc}"
        logger.warning("%s", msg)
        errors.append(msg)
    return errors


def _clear_outline(doc) -> list[str]:
    """Remove bookmarks / outline entries (common silent PII channel)."""
    errors: list[str] = []
    try:
        doc.set_toc([])
    except Exception as exc:  # noqa: BLE001
        msg = f"set_toc failed: {exc}"
        logger.warning("%s", msg)
        errors.append(msg)
        return errors
    try:
        # Named destinations (best-effort; API varies by PyMuPDF version)
        if hasattr(doc, "set_destinations"):
            doc.set_destinations([])  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        msg = f"set_destinations failed: {exc}"
        logger.debug("%s", msg)
    return errors


def _inventory_images(doc) -> tuple[int, list[int]]:
    """Return ``(total_images, 1-based page numbers that contain images)``."""
    total = 0
    pages: list[int] = []
    for i, page in enumerate(doc):
        try:
            imgs = page.get_images(full=True) or []
        except Exception:  # noqa: BLE001
            imgs = []
        n = len(imgs)
        if n:
            total += n
            pages.append(i + 1)
    return total, pages


def _page_image_rects(page) -> list:
    """Bounding boxes for images placed on *page*."""
    rects = []
    try:
        infos = page.get_images(full=True) or []
    except Exception:  # noqa: BLE001
        return rects
    for info in infos:
        xref = info[0]
        try:
            found = page.get_image_rects(xref) or []
        except Exception:  # noqa: BLE001
            continue
        rects.extend(found)
    return rects


def _redact_letterhead_images(
    doc,
    *,
    fill: tuple[float, float, float],
    top_frac: float = 0.30,
    bottom_frac: float = 0.32,
) -> int:
    """Black-box images in header/footer bands and repeating page chrome logos.

    Covers:
    - Top/bottom page bands (letterhead / footer marks) on every page
    - Images whose xref appears on most pages (running logo chrome)

    Returns number of image rects marked for redaction. Caller must
    ``apply_redactions``.
    """
    page_count = max(int(doc.page_count), 1)
    # xref → pages it appears on (1-based) — running logos hit many pages
    xref_pages: dict[int, set[int]] = {}
    page_rects: list[list] = []
    for page_index, page in enumerate(doc):
        rects_here = []
        try:
            infos = page.get_images(full=True) or []
        except Exception:  # noqa: BLE001
            infos = []
        for info in infos:
            xref = info[0]
            try:
                found = page.get_image_rects(xref) or []
            except Exception:  # noqa: BLE001
                found = []
            if found:
                xref_pages.setdefault(xref, set()).add(page_index + 1)
                for rect in found:
                    rects_here.append((xref, rect))
        page_rects.append(rects_here)

    running = {
        xref
        for xref, pages in xref_pages.items()
        if len(pages) >= max(2, (page_count + 1) // 2)
    }

    n = 0
    for page_index, page in enumerate(doc):
        page_h = float(page.rect.height) or 1.0
        top_y = page_h * top_frac
        bottom_y = page_h * (1.0 - bottom_frac)
        for xref, rect in page_rects[page_index]:
            try:
                y0, y1 = float(rect.y0), float(rect.y1)
            except Exception:  # noqa: BLE001
                continue
            in_top = y1 <= top_y or y0 <= page_h * 0.10
            in_bottom = y0 >= bottom_y
            cover = bool(in_top or in_bottom or xref in running)
            if not cover:
                continue
            try:
                page.add_redact_annot(rect, fill=fill)
                n += 1
            except Exception as exc:  # noqa: BLE001
                logger.debug("letterhead redact failed: %s", exc)
    return n


def _word_core(word: str) -> str:
    """Drop punctuation PyMuPDF glues onto a word, keep an internal hyphen."""
    core = word
    while core and not (core[-1].isalnum() or core[-1] in "-'\u2019"):
        core = core[:-1]
    return core


def _word_covering_rect(rect, words) -> str | None:
    """Return the page word whose box contains most of *rect*.

    ``search_for`` reports the glyphs of a hit, so ``Matti`` inside ``Mattila``
    is a prefix of the word box. The word string is what decides the boundary.
    """
    try:
        search_area = float(rect.get_area())
    except Exception:  # noqa: BLE001
        search_area = 0.0
    if search_area <= 0:
        return None
    import pymupdf as fitz

    best_text: str | None = None
    best_area = 0.0
    for word in words:
        try:
            word_rect = fitz.Rect(word[:4])
            overlap = rect & word_rect
            if overlap is None or overlap.is_empty:
                continue
            area = float(overlap.get_area())
        except Exception:  # noqa: BLE001
            continue
        if area > best_area:
            best_area = area
            best_text = str(word[4])
    if best_text is None or best_area / search_area < 0.5:
        return None
    return best_text


def _hit_respects_word_boundary(variant: str, word: str) -> bool:
    """True when *variant* is this word, or one piece of a split compound.

    ``Matti`` inside ``Mattila`` is false. A line-broken ``ETA-maat`` is
    searched as ``ETAmaat`` and comes back as the separate words ``ETA-``
    and ``maat``; those pieces are kept.
    """
    if form_in_text(word, variant):
        return True
    core = _word_core(word)
    if core != word and form_in_text(core, variant):
        return True
    plain_word = core.replace("-", "").replace("\u00ad", "")
    plain_variant = variant.replace("-", "").replace("\u00ad", "")
    if not plain_word or len(plain_variant) <= len(plain_word):
        return False
    if core.startswith(variant):
        return False
    return plain_variant.startswith(plain_word) or plain_variant.endswith(plain_word)


def _search_variant_rects(page, variant: str, words: list) -> list:
    """Rectangles for *variant*, dropping partial-word hits of a name token."""
    try:
        rects = page.search_for(variant)
    except Exception as exc:  # noqa: BLE001 — layout quirks
        logger.debug("search_for failed for %r: %s", variant[:40], exc)
        return []
    if not is_bounded_word_form(variant):
        return list(rects)
    kept = []
    for rect in rects:
        word = _word_covering_rect(rect, words)
        if word is not None and _hit_respects_word_boundary(variant, word):
            kept.append(rect)
    return kept


def redact_pdf(
    source: Path,
    surfaces: list[RedactSurface],
    dest: Path,
    *,
    fill: tuple[float, float, float] = (0.0, 0.0, 0.0),
    redact_letterhead_images: bool = False,
) -> NativeRedactStats:
    """Copy *source* to *dest* with black-box redaction over each surface.

    Uses PyMuPDF ``search_for`` + ``add_redact_annot`` / ``apply_redactions`` so
    text is removed from the content stream (not merely covered).

    After redaction: clear outline/bookmarks, scrub forms/annotations, wipe
    metadata, then run an **independent** residual check (text + TOC + xrefs).
    Soft-wrapped mid-glyph splits and image-only text may still miss — check
    ``stats.residuals`` / ``is_clean``.

    When *redact_letterhead_images* is True, images in header/footer bands
    (especially page 1) are blacked out as well.
    """
    import pymupdf as fitz

    source = Path(source)
    dest = Path(dest)
    stats = NativeRedactStats(format="pdf", surfaces_total=len(surfaces))
    scrub_errs: list[str] = []

    doc = fitz.open(source)
    try:
        img_total, img_pages = _inventory_images(doc)
        stats.images_total = img_total
        stats.image_pages = img_pages

        if not surfaces and not redact_letterhead_images:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source.read_bytes())
            stats.output_path = str(dest)
            stats.verified = True
            return stats

        # Also search/redact URIs that live only in PDF link annotations
        link_uris = sorted(
            {uri for _page, _link, uri in _iter_uri_links(doc)},
            key=lambda u: (-len(u), u),
        )
        extra_clears = [
            RedactSurface(clear=uri, placeholder=f"[URL_LINK_{i}]")
            for i, uri in enumerate(link_uris, start=1)
            if not any(
                uri == s.clear or uri.rstrip("/") == s.clear.rstrip("/")
                for s in surfaces
            )
        ]
        all_surfaces = list(surfaces) + extra_clears

        found_surfaces: set[str] = set()
        for page in doc:
            try:
                page_words = page.get_text("words") or []
            except Exception as exc:  # noqa: BLE001
                logger.debug("page words failed: %s", exc)
                page_words = []
            for surface in all_surfaces:
                page_hits = 0
                for variant in surface_search_variants(surface.clear):
                    rects = _search_variant_rects(page, variant, page_words)
                    for rect in rects:
                        page.add_redact_annot(rect, fill=fill)
                        page_hits += 1
                        stats.hit_count += 1
                if page_hits:
                    found_surfaces.add(surface.clear)
                    for s in surfaces:
                        if s.clear.rstrip("/") == surface.clear.rstrip("/"):
                            found_surfaces.add(s.clear)

        link_n = _scrub_uri_links(doc, fill=fill)
        stats.hit_count += link_n

        letterhead_n = 0
        if redact_letterhead_images:
            letterhead_n = _redact_letterhead_images(doc, fill=fill)
            stats.letterhead_redacted = letterhead_n > 0
            stats.images_redacted = letterhead_n

        for page in doc:
            page.apply_redactions()

        link_norm = {u.rstrip("/").casefold() for u in link_uris}
        for surface in surfaces:
            clear = surface.clear
            if clear in found_surfaces:
                stats.surfaces_found += 1
                continue
            cnorm = clear.rstrip("/").casefold()
            if cnorm in link_norm or any(
                cnorm in u.rstrip("/").casefold() or u.rstrip("/").casefold() in cnorm
                for u in link_uris
            ):
                stats.surfaces_found += 1
                continue
            stats.surfaces_missed += 1
            stats.missed.append(clear)

        ann_n, widget_n, ann_errs = _scrub_annotations_and_forms(doc)
        stats.annotations_scrubbed = ann_n
        stats.widgets_scrubbed = widget_n
        scrub_errs.extend(ann_errs)
        scrub_errs.extend(_scrub_metadata(doc))
        scrub_errs.extend(_clear_outline(doc))

        dest.parent.mkdir(parents=True, exist_ok=True)
        doc.save(dest, garbage=4, deflate=True, encryption=fitz.PDF_ENCRYPT_NONE)
        stats.output_path = str(dest)
    finally:
        doc.close()

    # Verify the written file (garbage rewrite may drop xref leftovers)
    from anonymizer.output.native_verify import verify_pdf_file

    residuals = verify_pdf_file(dest, surfaces) if surfaces else []
    stats.verified = True
    stats.residuals_found = len(residuals)
    stats.residuals = residuals
    stats.scrub_errors = len(scrub_errs)
    stats.scrub_error_samples = scrub_errs[:8]
    return stats
