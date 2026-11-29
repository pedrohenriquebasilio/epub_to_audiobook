import logging
import os
import re
import unicodedata
from collections import Counter
from typing import List, Tuple

import pymupdf

from audiobook_generator.book_parsers.base_book_parser import BaseBookParser
from audiobook_generator.config.general_config import GeneralConfig

logger = logging.getLogger(__name__)

DEFAULT_PAGES_PER_CHAPTER = 10
# Lines in the top/bottom margin of the page are candidates for header/footer removal
EDGE_MARGIN_RATIO = 0.1
# A margin line repeated on at least this ratio of pages is considered header/footer
REPEATED_LINE_RATIO = 0.3
# A PDF is considered without text layer if it has fewer chars than this per page on average
MIN_CHARS_PER_PAGE = 20
HEADING_SIZE_RATIO = 1.25
HEADING_BOLD_SIZE_RATIO = 1.1
HEADING_MAX_LENGTH = 120
SENTENCE_END = ".!?:;\"'»”)…"

PAGE_NUMBER_PATTERN = re.compile(
    r"^[\W_]*((p[áa]g(ina)?|page|p)\.?\s*)?\d{1,4}(\s*(/|de|of)\s*\d{1,4})?[\W_]*$", re.IGNORECASE
)
# Text flags: expand ligatures (ﬁ -> fi) and skip images
TEXT_FLAGS = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_LIGATURES & ~pymupdf.TEXT_PRESERVE_IMAGES


class PdfBookParser(BaseBookParser):
    def __init__(self, config: GeneralConfig):
        super().__init__(config)
        # Keep only plain data in the parser: it is pickled to the worker processes
        with pymupdf.open(self.config.input_file) as doc:
            if doc.needs_pass:
                raise ValueError(f"PDF Parser: PDF is password protected: {self.config.input_file}")
            self.metadata = doc.metadata or {}

    def __str__(self) -> str:
        return super().__str__()

    def validate_config(self):
        if self.config.input_file is None:
            raise ValueError("PDF Parser: Input file cannot be empty")
        if not self.config.input_file.lower().endswith(".pdf"):
            raise ValueError(f"PDF Parser: Unsupported file format: {self.config.input_file}")

    def get_book(self):
        return pymupdf.open(self.config.input_file)

    def get_book_title(self) -> str:
        if (self.metadata.get("title") or "").strip():
            return self.metadata["title"].strip()
        return os.path.splitext(os.path.basename(self.config.input_file))[0] or "Untitled"

    def get_book_author(self) -> str:
        if (self.metadata.get("author") or "").strip():
            return self.metadata["author"].strip()
        return "Unknown"

    def get_chapters(self, break_string) -> List[Tuple[str, str]]:
        with pymupdf.open(self.config.input_file) as doc:
            lines = self._extract_lines(doc)
            total_chars = sum(len(line["text"]) for line in lines)
            if total_chars < MIN_CHARS_PER_PAGE * max(doc.page_count, 1):
                raise ValueError("PDF sem texto (escaneado); OCR não suportado")

            lines = self._remove_headers_and_footers(lines, doc.page_count)
            starts = self._get_toc_chapter_starts(doc, lines)
            if starts:
                logger.info(f"Using PDF outline (TOC) for chapters: {len(starts)} entries")
            else:
                starts = self._get_heading_chapter_starts(lines)
                if starts:
                    logger.info(f"Using detected headings for chapters: {len(starts)} entries")
            if not starts:
                pages_per_chapter = self.config.pdf_pages_per_chapter or DEFAULT_PAGES_PER_CHAPTER
                starts = self._get_page_block_chapter_starts(lines, doc.page_count, pages_per_chapter)
                logger.info(f"No outline or headings found, splitting every {pages_per_chapter} pages: {len(starts)} parts")

        # Text before the first chapter (cover, preface without outline entry, etc.)
        if starts and starts[0][1] > 0:
            starts.insert(0, ("Início", 0))

        search_and_replaces = self.get_search_and_replaces()
        chapters = []
        for i, (chapter_title, start) in enumerate(starts):
            end = starts[i + 1][1] if i + 1 < len(starts) else len(lines)
            paragraphs = self._lines_to_paragraphs(lines[start:end])
            if not paragraphs:
                continue
            # Make sure the chapter title is read at the beginning of the chapter
            if not self._normalize(paragraphs[0]).startswith(self._normalize(chapter_title)[:30]):
                paragraphs.insert(0, chapter_title)
            raw = "\n\n".join(paragraphs)
            logger.debug(f"Raw text: <{raw[:]}>")

            cleaned_text = self._clean_text(raw, break_string, search_and_replaces)

            # Get proper chapter title
            if self.config.title_mode in ("auto", "tag_text"):
                title = chapter_title
            elif self.config.title_mode == "first_few":
                title = cleaned_text[:60]
            else:
                raise ValueError("Unsupported title_mode")
            logger.debug(f"Raw title: <{title}>")
            title = self._sanitize_title(title, break_string)
            logger.debug(f"Sanitized title: <{title}>")

            chapters.append((title, cleaned_text))
        return chapters

    def _clean_text(self, raw, break_string, search_and_replaces) -> str:
        # Replace excessive whitespaces and newline characters based on the mode
        if self.config.newline_mode == "single":
            cleaned_text = re.sub(r"[\n]+", break_string, raw.strip())
        elif self.config.newline_mode == "double":
            cleaned_text = re.sub(r"[\n]{2,}", break_string, raw.strip())
        elif self.config.newline_mode == "none":
            cleaned_text = re.sub(r"[\n]+", " ", raw.strip())
        else:
            raise ValueError(f"Invalid newline mode: {self.config.newline_mode}")

        cleaned_text = re.sub(r"\s+", " ", cleaned_text)

        # Removes end-note numbers
        if self.config.remove_endnotes:
            cleaned_text = re.sub(r'(?<=[a-zA-ZÀ-ÿ.,!?;”")])\d+', "", cleaned_text)

        # Removes references numbers like [1] or [2.3]
        if self.config.remove_reference_numbers:
            cleaned_text = re.sub(r'\[\d+(\.\d+)?\]', '', cleaned_text)

        # Does user defined search and replaces
        for search_and_replace in search_and_replaces:
            cleaned_text = re.sub(search_and_replace['search'], search_and_replace['replace'], cleaned_text)
        logger.debug(f"Cleaned text: <{cleaned_text[:100]}>")
        return cleaned_text

    @staticmethod
    def _extract_lines(doc) -> List[dict]:
        # Flat list of the text lines of the whole document, in reading order
        lines = []
        for page in doc:
            page_height = page.rect.height or 1
            page_dict = page.get_text("dict", flags=TEXT_FLAGS, sort=True)
            for block_no, block in enumerate(page_dict["blocks"]):
                if block.get("type", 0) != 0:
                    continue
                for line in block["lines"]:
                    spans = [span for span in line["spans"] if span["text"].strip()]
                    if not spans:
                        continue
                    text = "".join(span["text"] for span in line["spans"])
                    text = text.replace("\xad", "-").replace(" ", " ")
                    text = re.sub(r"\s+", " ", text).strip()
                    chars = sum(len(span["text"].strip()) for span in spans)
                    size = sum(span["size"] * len(span["text"].strip()) for span in spans) / max(chars, 1)
                    bold = all(span["flags"] & 16 or "bold" in span["font"].lower() for span in spans)
                    y0, y1 = line["bbox"][1], line["bbox"][3]
                    lines.append({
                        "text": text,
                        "page": page.number,
                        "block": (page.number, block_no),
                        "size": round(size, 1),
                        "bold": bold,
                        "edge": y1 < page_height * EDGE_MARGIN_RATIO or y0 > page_height * (1 - EDGE_MARGIN_RATIO),
                    })
        return lines

    @staticmethod
    def _remove_headers_and_footers(lines, page_count) -> List[dict]:
        # Headers/footers: lines in the page margins repeated on many pages (ignoring digits),
        # and standalone page numbers
        def key(text):
            return re.sub(r"\d+", "#", text.lower())

        pages_by_key = {}
        for line in lines:
            if line["edge"]:
                pages_by_key.setdefault(key(line["text"]), set()).add(line["page"])
        min_pages = max(3, int(page_count * REPEATED_LINE_RATIO))
        repeated = {k for k, pages in pages_by_key.items() if page_count >= 4 and len(pages) >= min_pages}

        result = []
        for line in lines:
            if line["edge"] and (key(line["text"]) in repeated or PAGE_NUMBER_PATTERN.match(line["text"])):
                logger.debug(f"Removing header/footer: <{line['text']}> (page {line['page'] + 1})")
                continue
            result.append(line)
        return result

    def _get_toc_chapter_starts(self, doc, lines) -> List[Tuple[str, int]]:
        toc = [entry for entry in doc.get_toc() if entry[2] >= 1]
        level = 1
        if len([entry for entry in toc if entry[0] == 1]) == 1:
            level = 2
        entries = [(title.strip(), page - 1) for lvl, title, page in toc if lvl == level and title.strip()]
        if len(entries) < 2:
            return []

        starts = []
        for title, page in sorted(entries, key=lambda entry: entry[1]):
            start = self._find_title_line(lines, title, page)
            if start is None:
                continue
            if starts and start <= starts[-1][1]:
                # Same position as the previous entry (e.g. two entries on the same page without a match)
                starts[-1] = (f"{starts[-1][0]} {title}", starts[-1][1])
                continue
            starts.append((title, start))
        return starts

    def _find_title_line(self, lines, title, page):
        # Index of the line where the title is on its page, or the first line of the page
        page_indexes = [i for i, line in enumerate(lines) if line["page"] == page]
        if not page_indexes:
            # Page without text (e.g. an image): use the next page with text
            return next((i for i, line in enumerate(lines) if line["page"] > page), None)
        normalized_title = self._normalize(title)
        for i in page_indexes:
            normalized_line = self._normalize(lines[i]["text"])
            if len(normalized_line) >= 3 and (normalized_title.startswith(normalized_line)
                                              or normalized_line.startswith(normalized_title)):
                return i
        return page_indexes[0]

    @staticmethod
    def _get_heading_chapter_starts(lines) -> List[Tuple[str, int]]:
        if not lines:
            return []
        size_chars = Counter()
        for line in lines:
            size_chars[line["size"]] += len(line["text"])
        body_size = size_chars.most_common(1)[0][0]

        def is_heading(line):
            text = line["text"]
            if len(text) > HEADING_MAX_LENGTH or not re.search(r"[^\W\d_]", text):
                return False
            return line["size"] >= body_size * HEADING_SIZE_RATIO or (
                line["bold"] and line["size"] >= body_size * HEADING_BOLD_SIZE_RATIO)

        # Group consecutive heading lines (multi-line titles)
        headings = []
        for i, line in enumerate(lines):
            if not is_heading(line):
                continue
            previous = headings[-1] if headings else None
            if previous and previous["end"] == i - 1 and lines[i - 1]["page"] == line["page"]:
                previous["title"] += " " + line["text"]
                previous["end"] = i
                previous["size"] = max(previous["size"], line["size"])
            else:
                headings.append({"title": line["text"], "start": i, "end": i, "size": line["size"]})

        # Use the biggest heading size that appears at least twice, plus anything bigger
        sizes = Counter(heading["size"] for heading in headings)
        chapter_size = next((size for size in sorted(sizes, reverse=True) if sizes[size] >= 2), None)
        if chapter_size is None:
            return []
        return [(heading["title"], heading["start"]) for heading in headings if heading["size"] >= chapter_size]

    @staticmethod
    def _get_page_block_chapter_starts(lines, page_count, pages_per_chapter) -> List[Tuple[str, int]]:
        starts = []
        for part, first_page in enumerate(range(0, page_count, pages_per_chapter), start=1):
            last_page = first_page + pages_per_chapter
            index = next((i for i, line in enumerate(lines) if first_page <= line["page"] < last_page), None)
            if index is not None:
                starts.append((f"Parte {part}", index))
        return starts

    @staticmethod
    def _lines_to_paragraphs(lines) -> List[str]:
        # Join broken lines into paragraphs, fixing end-of-line hyphenation ("infor-" + "mação")
        paragraphs = []
        current = ""
        previous_line = None
        for line in lines:
            text = line["text"]
            if previous_line is None:
                current = text
            elif line["block"] == previous_line["block"] or (
                    line["page"] != previous_line["page"] and not current.endswith(tuple(SENTENCE_END))
                    and text[:1].islower()):
                # Same paragraph (or a paragraph continued on the next page)
                if re.search(r"[^\W\d_]-$", current) and text[:1].islower():
                    current = current[:-1] + text
                else:
                    current += " " + text
            else:
                paragraphs.append(current)
                current = text
            previous_line = line
        if current:
            paragraphs.append(current)
        return paragraphs

    @staticmethod
    def _normalize(text) -> str:
        text = unicodedata.normalize("NFKD", text.lower())
        text = "".join(c for c in text if not unicodedata.combining(c))
        return re.sub(r"[\W_]+", "", text)
