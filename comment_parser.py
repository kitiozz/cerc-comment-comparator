"""Extract numbered submissions or formal stakeholder letters from PDFs."""

from collections import Counter
from pathlib import Path
import re

import pymupdf


GREETING = re.compile(r"^Dear\s+[^\n]+[:,][ \t]*$", re.I | re.M)
SIGNOFF = re.compile(r"^(?:Sincerely|Respectfully(?: submitted)?|Best regards|Yours sincerely),?[ \t]*$", re.I | re.M)
ORDINAL = re.compile(r"^(First|Second|Third|Fourth|Fifth|Sixth|Finally),", re.I)
NUMBERED = re.compile(
    r"^(?:(?:comment|issue|suggestion|point|clause|submission|item)\s*)?#?\s*\d+[.:)]\s+[a-z]",
    re.I,
)
PAGE_LABEL = re.compile(r"^Page\s+(?:[A-Za-z]+|\d+)$", re.I)
LETTER_DATE = re.compile(r"^[A-Za-z]+ \d{1,2}, \d{4}$")


def read_comment_text(path: Path) -> str:
    with pymupdf.open(path) as document:
        pages = [page.get_text("blocks", flags=pymupdf.TEXTFLAGS_BLOCKS & ~pymupdf.TEXT_PRESERVE_IMAGES, sort=True) for page in document]
        original = "\n".join(block[4].strip() for page in pages for block in page if block[4].strip())
        greeting = GREETING.search(original)
        if not greeting or not SIGNOFF.search(original, greeting.end()):
            return original

        # The body of a formal letter is usually set in a single dominant font size.
        # Discard smaller footnote spans and retain paragraph breaks between text blocks.
        text_pages = [page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES, sort=True)["blocks"] for page in document]
    sizes = Counter()
    for page in text_pages:
        for block in page:
            for line in block["lines"]:
                for span in line["spans"]:
                    sizes[round(span["size"], 1)] += len(span["text"].strip())
    if not sizes:
        return original
    body_size = sizes.most_common(1)[0][0]
    page_paragraphs = []
    for page in text_pages:
        paragraphs = []
        for block in page:
            lines = []
            was_bold = False
            for line in block["lines"]:
                spans = [span for span in line["spans"] if span["size"] >= body_size * 0.9]
                text = "".join(span["text"] for span in spans).strip()
                if not text or PAGE_LABEL.fullmatch(text) or LETTER_DATE.fullmatch(text):
                    continue
                bold = all(span["flags"] & pymupdf.TEXT_FONT_BOLD for span in spans if span["text"].strip())
                if lines and (bold != was_bold or ORDINAL.match(text)):
                    paragraphs.append("\n".join(lines))
                    lines = []
                lines.append(text)
                was_bold = bold
            if lines:
                paragraphs.append("\n".join(lines))
        page_paragraphs.append(paragraphs)
    return "\n\n".join(part for page in page_paragraphs for part in page)


def letter_comments(text: str) -> list[str]:
    greeting = GREETING.search(text)
    signoff = SIGNOFF.search(text, greeting.end()) if greeting else None
    if not signoff:
        return []
    body = text[greeting.end():signoff.start()].strip()
    paragraphs = [
        " ".join(part.split())
        for part in re.split(r"\n[ \t]*\n+", body)
        if part.strip()
    ]
    sections: list[tuple[str, list[str]]] = []
    for paragraph in paragraphs:
        if paragraph.casefold() in {"summary", "conclusion"}:
            break
        words = re.findall(r"[^\W\d_]+", paragraph)
        if (
            3 <= len(words) <= 24
            and not paragraph.endswith((".", "!", "?", ";"))
            and sum(word[0].isupper() for word in words) / len(words) >= 0.55
        ):
            sections.append((paragraph, []))
        elif sections:
            sections[-1][1].append(paragraph)

    requests = []
    for title, contents in sections:
        first = next((index for index, part in enumerate(contents) if part.lower().startswith("first,")), None)
        if first is None or not any(part.lower().startswith("second,") for part in contents[first + 1:]):
            if contents:
                requests.append("\n\n".join([title, *contents]))
            continue
        groups: list[list[str]] = []
        for paragraph in contents[first:]:
            if ORDINAL.match(paragraph):
                groups.append([])
            groups[-1].append(paragraph)
        requests.extend("\n\n".join(group) for group in groups)
    return requests or ([body] if body else [])


def parse_comments(text: str) -> list[str]:
    if not text.strip():
        return []
    letter = letter_comments(text)
    if letter:
        return letter
    groups: list[list[str]] = [[]]
    for line in text.splitlines():
        if NUMBERED.match(line.strip()) and "\n".join(groups[-1]).strip():
            groups.append([])
        groups[-1].append(line.strip())
    comments = ["\n".join(group).strip() for group in groups if "\n".join(group).strip()]
    if len(comments) > 1 and not NUMBERED.match(comments[0].splitlines()[0]):
        # Numbered submissions often begin with a cover note describing the proposal.
        comments = comments[1:]
    return comments
