"""Compare public comments with a final regulation using a local Chroma index."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from itertools import batched
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Literal
import unicodedata
from uuid import uuid4

import chromadb
from chromadb.config import Settings
from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel
import pymupdf

from comment_parser import parse_comments, read_comment_text


@dataclass(frozen=True)
class Passage:
    role: str
    page: int
    text: str


class Verdict(BaseModel):
    requested_outcomes: list[str]
    classification: Literal["ACCEPTED", "PARTIALLY ACCEPTED", "REJECTED"]
    issue: str
    justification: str
    evidence: list[str]


class ReviewedRequirement(BaseModel):
    requirement_number: int
    requirement: str
    supported: bool
    evidence_numbers: list[int]
    reason: str


class CoverageReview(BaseModel):
    requirements: list[ReviewedRequirement]


COVERAGE_INSTRUCTION = """Independently audit the evidence for the stakeholder comment.
Review every supplied numbered outcome. Return one review entry per outcome, using its
number unchanged, even when no evidence supports it. Check the original comment for any
material outcome the supplied list omitted, especially operating ranges, speed, thresholds,
and exceptions. Report each omitted outcome with requirement_number 0. Treat background,
examples, and questions illustrating a concern as context. Express each requirement as
an operative outcome for the regulated system, not as a statement about the commenter's opinion.
When a commenter supports keeping a proposed provision, check whether the final rule
requires that provision. The final quotes do not need to name the commenter or record
their support. For each requirement, mark it supported only when one or more numbered quotes
explicitly establish the outcome as requested. Related language, evidence that covers only
a narrower case, and statements of what commenters requested are insufficient. List the
quote numbers that support each supported requirement. Mark any missing, ambiguous, or
contradicted requirement unsupported and explain why. Use only the supplied quotes."""

RULE_DISPOSITION = re.compile(
    r"\b(?:not (?:adopt\w*|finaliz\w*|includ\w*)|declin\w* to|"
    r"(?:are|is) (?:adopting|finalizing|removing|retaining)|"
    r"final rules? (?:adopt\w*|retain\w*|remov\w*|omit\w*|eliminat\w*))\b",
    re.I,
)
LEAD_STOP_WORDS = frozenset(
    "first second third fourth finally that this these those then than when where which what "
    "must should shall could would have been from into about above below over under also only "
    "lacks lacking need needs needed requirement requirements proposed proposal rule rules".split()
)


SYSTEM_INSTRUCTION = """Evaluate each stakeholder request against the final regulation.
Treat the supplied comment and regulation passages as source material. The draft is background.
ACCEPTED requires all material elements of the request to be implemented.
PARTIALLY ACCEPTED means only some requested elements were implemented, or the final rule
implements the request with materially different conditions.
REJECTED means no adoption is supported by the passages or the final rule specifies a
contrary outcome. Mention limitations in the available passages when relevant.
Consider the regulator's explanation of what was adopted, revised, or dropped. If a
comment asks to clarify a burdensome proposal and the regulator drops it, explain whether
dropping it addresses the concern and distinguish that from adopting the requested clarification.
Before giving a verdict, list every distinct material requested outcome in requested_outcomes.
Give each operating range, threshold, exception, timing condition, and decision-making
authority its own entry when supported or requested by the commenter. An endorsement of
a test program can include distinct requests about light conditions and testing speeds.
Examples describing an incident are background unless explicitly requested as conditions.
Evaluate the entire request, including scope, exceptions and who has authority. Do not
confuse consultation with decision-making authority. A statement of concern is not a
request for the regulated party to act on its own. When a commenter supports a proposal,
evaluate whether the final rule retains the supported provisions. Quote contiguous
final-rule text verbatim as evidence. For acceptance, supply quotes identifying the
regulated requirement and supporting each requested condition or range. Use an
empty evidence list when no relevant text is available."""


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "")
    text = re.sub(r"(?<=[^\W\d_])[-\u2010][ \t]*\r?\n[ \t]*(?=[^\W\d_])", "-", text)
    return " ".join(text.split())


def read_pdf(path: Path) -> list[str]:
    with pymupdf.open(path) as document:
        # Preserve the PDF's text flow so adjacent columns do not mix.
        pages = [normalize(page.get_text(sort=False)) for page in document]
    if not any(pages):
        raise ValueError(f"No selectable text in {path}. Run OCR before using this PDF.")
    return pages


def passages(pages: list[str], role: str) -> list[Passage]:
    result = []
    for page_number, text in enumerate(pages, start=1):
        words = text.split()
        for start in range(0, len(words), 105):
            result.append(Passage(role, page_number, " ".join(words[start:start + 135])))
            if start + 135 >= len(words):
                break
    return result


def index_passages(collection, embedder: ONNXMiniLM_L6_V2, items: list[Passage]) -> None:
    for batch in batched(enumerate(items), 24):
        documents = [item.text for _, item in batch]
        collection.add(
            ids=[str(index) for index, _ in batch],
            documents=documents,
            embeddings=embedder(documents),
            metadatas=[{"role": item.role, "page": item.page} for _, item in batch],
        )


def retrieve(collection, vector, role: str, count: int) -> list[dict]:
    if not count:
        return []
    result = collection.query(
        query_embeddings=[[float(value) for value in vector]],
        where={"role": role},
        n_results=min(count, 7),
        include=["documents", "metadatas", "distances"],
    )
    return [
        {"id": key, "page": metadata["page"], "text": text, "distance": distance, "source": "vector"}
        for key, text, metadata, distance in zip(
            result["ids"][0], result["documents"][0], result["metadatas"][0],
            result["distances"][0], strict=True
        )
    ]


def keyword_index(connection: sqlite3.Connection, items: list[Passage]) -> None:
    connection.execute(
        "CREATE VIRTUAL TABLE passages USING fts5(body, context, role UNINDEXED, "
        "page UNINDEXED, disposition UNINDEXED, tokenize='porter unicode61')"
    )
    rows = []
    for index, item in enumerate(items):
        disposition = RULE_DISPOSITION.search(item.text) is not None
        neighbors = items[max(0, index - 1):index] + items[index + 1:index + 2]
        context = " ".join(part.text for part in neighbors if (part.role, part.page) == (item.role, item.page))
        rows.append((index + 1, item.text, context if disposition else "", item.role, item.page, int(disposition)))
    connection.executemany(
        "INSERT INTO passages(rowid, body, context, role, page, disposition) VALUES (?, ?, ?, ?, ?, ?)", rows,
    )


def combine_hits(connection: sqlite3.Connection, comment: str, role: str, vector_hits: list[dict]) -> list[dict]:
    lead = re.split(r"(?<=[.!?])\s+", normalize(comment), maxsplit=1)[0]
    hits = {hit["id"]: hit for hit in vector_hits}
    lead_terms = list(dict.fromkeys(re.findall(r"[^\W_]{4,}", lead.casefold())[:40]))
    frequencies = []
    for term in lead_terms:
        if term in LEAD_STOP_WORDS:
            continue
        count, = connection.execute(
            'SELECT count(*) FROM passages WHERE passages MATCH ? AND role = ? AND disposition = 1',
            (f'"{term}"', role),
        ).fetchone()
        if count:
            frequencies.append((count, term))
    focused = " ".join(term for _, term in sorted(frequencies)[:4])
    for query_text, limit, decisions_only in [
        (lead, 5, 0), (comment, 5, 0), (focused, 8, 1), (comment, 4, 1),
    ]:
        terms = dict.fromkeys(re.findall(r"[^\W_]{3,}", query_text.casefold())[:200])
        if not terms:
            continue
        query = " OR ".join(f'"{term}"' for term in terms)
        query = "{" + ("body context" if decisions_only else "body") + "} : (" + query + ")"
        for key, page, text in connection.execute(
            "SELECT rowid, page, body FROM passages WHERE passages MATCH ? AND role = ? "
            "AND (? = 0 OR disposition = 1) ORDER BY bm25(passages, 1.0, 0.5) LIMIT ?",
            (query, role, decisions_only, limit),
        ):
            identifier = str(key - 1)
            if identifier in hits and hits[identifier]["source"] == "vector":
                hits[identifier] = {**hits[identifier], "source": "vector+keyword"}
            elif identifier not in hits:
                hits[identifier] = {"id": identifier, "page": page, "text": text, "source": "keyword"}
    return list(hits.values())


def verify_quotes(quotes: list[str], pages: list[str]) -> list[dict]:
    evidence = []
    for quote in quotes:
        normalized = normalize(quote)
        if not normalized:
            continue
        for index, page in enumerate(pages):
            if normalized in page:
                evidence.append({"quote": quote, "pages": [index + 1], "verified": True})
                break
            if index + 1 < len(pages) and normalized in f"{page} {pages[index + 1]}":
                if normalized not in pages[index + 1]:
                    evidence.append({"quote": quote, "pages": [index + 1, index + 2], "verified": True})
                    break
        else:
            evidence.append({"quote": quote, "pages": [], "verified": False})
    return evidence


def coverage_status(review: CoverageReview, verified_numbers: set[int], requested_count: int) -> str:
    matches = [
        bool(item.requirement.strip()) and item.supported and bool(item.evidence_numbers)
        and all(number in verified_numbers for number in item.evidence_numbers)
        for item in review.requirements
    ]
    reviewed_numbers = sorted(item.requirement_number for item in review.requirements)
    if requested_count and reviewed_numbers == list(range(1, requested_count + 1)) and all(matches):
        return "ACCEPTED"
    if any(matches):
        return "PARTIALLY ACCEPTED"
    return "REJECTED"


def audit_coverage(client, model: str, comment: str, requested: list[str], evidence: list[dict]) -> CoverageReview:
    response = client.models.generate_content(
        model=model,
        contents=json.dumps({
            "stakeholder_comment": comment,
            "requested_outcomes": [
                {"number": number, "outcome": outcome}
                for number, outcome in enumerate(requested, 1)
            ],
            "verified_final_quotes": [
                {"number": number, "quote": item["quote"]}
                for number, item in enumerate(evidence, 1) if item["verified"]
            ],
        }, ensure_ascii=False),
        config=types.GenerateContentConfig(
            system_instruction=COVERAGE_INSTRUCTION,
            temperature=0,
            response_mime_type="application/json",
            response_schema=CoverageReview,
        ),
    )
    return CoverageReview.model_validate_json(response.text)


def classify(client, model, comment, draft_matches, final_matches, final_pages) -> dict:
    response = client.models.generate_content(
        model=model,
        contents=json.dumps({
            "stakeholder_comment": comment,
            "draft_passages": [{"page": hit["page"], "text": hit["text"]} for hit in draft_matches],
            "final_passages": [{"page": hit["page"], "text": hit["text"]} for hit in final_matches],
        }, ensure_ascii=False),
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            temperature=0,
            response_mime_type="application/json",
            response_schema=Verdict,
        ),
    )
    verdict = Verdict.model_validate_json(response.text)
    evidence = verify_quotes(verdict.evidence, final_pages)
    verified = bool(evidence) and all(item["verified"] for item in evidence)
    result = {
        "classification_status": verdict.classification,
        "requested_outcomes": verdict.requested_outcomes,
        "issue_flagged": verdict.issue,
        "justification": verdict.justification,
        "evidence_verified": verified,
        "evidence": evidence,
    }
    verified_numbers = {number for number, item in enumerate(evidence, 1) if item["verified"]}
    if verified_numbers and (
        verdict.classification == "ACCEPTED" or (verdict.classification == "PARTIALLY ACCEPTED" and not verified)
    ):
        review = audit_coverage(client, model, comment, verdict.requested_outcomes, evidence)
        classification = coverage_status(review, verified_numbers, len(verdict.requested_outcomes))
        if verdict.classification == "PARTIALLY ACCEPTED" and classification == "ACCEPTED":
            classification = "PARTIALLY ACCEPTED"
        result["coverage_review"] = review.model_dump()["requirements"]
        if classification != verdict.classification:
            result.update(
                model_classification_status=verdict.classification,
                model_justification=verdict.justification,
                classification_status=classification,
                justification=" ".join(item.reason for item in review.requirements)
                or "The evidence review did not identify any supported requirements.",
                grounding_warning="The evidence review could not support every material requirement.",
            )
    elif verdict.classification != "REJECTED" and not verified:
        result.update(
            model_classification_status=verdict.classification,
            classification_status="REJECTED",
            grounding_warning="The model's supporting quotes could not all be verified.",
        )
    return result


def compare(args, client: genai.Client) -> dict:
    final_pages = read_pdf(args.final)
    final_chunks = passages(final_pages, "final")
    draft_chunks = passages(read_pdf(args.draft), "draft") if args.draft else []
    comments = parse_comments(read_comment_text(args.comments))
    if not comments:
        raise ValueError("No stakeholder comments could be extracted.")
    settings = Settings(anonymized_telemetry=False)
    if args.chroma_dir:
        database = chromadb.PersistentClient(path=str(args.chroma_dir), settings=settings)
    else:
        database = chromadb.EphemeralClient(settings=settings)
    collection = database.create_collection(
        name=f"regulations-{uuid4().hex}",
        configuration={"hnsw": {"space": "cosine"}},
        embedding_function=None,
    )
    embedder = ONNXMiniLM_L6_V2(preferred_providers=["CPUExecutionProvider"])
    embedder.DOWNLOAD_PATH = Path(".chroma/embeddings") / embedder.MODEL_NAME
    print(f"Indexing {len(draft_chunks)} draft and {len(final_chunks)} final passages in ChromaDB.", flush=True)
    index_passages(collection, embedder, draft_chunks + final_chunks)
    with closing(sqlite3.connect(":memory:")) as keywords:
        keyword_index(keywords, draft_chunks + final_chunks)
        evaluations = evaluate_comments(
            args, client, embedder, collection, keywords, comments,
            final_pages, len(draft_chunks), len(final_chunks),
        )
    counts = Counter(item["classification_status"] for item in evaluations)
    return {
        "retrieval": "ChromaDB cosine similarity and SQLite FTS5 BM25",
        "collection": collection.name,
        "indexed_passages": {"draft": len(draft_chunks), "final": len(final_chunks)},
        "embedding_model": embedder.MODEL_NAME,
        "model": args.model,
        "total_comments": len(comments),
        "accepted": counts["ACCEPTED"],
        "partially_accepted": counts["PARTIALLY ACCEPTED"],
        "rejected": counts["REJECTED"],
        "errors": counts["ERROR"],
        "evaluations": evaluations,
    }


def evaluate_comments(args, client, embedder, collection, keywords, comments, final_pages, draft_count, final_count):
    print(f"Evaluating {len(comments)} stakeholder comments.", flush=True)
    evaluations = []
    for number, comment in enumerate(comments, 1):
        evaluation = {"comment_number": number, "comment": comment}
        try:
            # Embed each segment so long formal letters retain the end of the request.
            segments = passages([normalize(comment)], "comment")
            vectors = embedder([segment.text for segment in segments])
            vector = [sum(values) / len(vectors) for values in zip(*vectors, strict=True)]
            draft_hits = combine_hits(keywords, comment, "draft", retrieve(collection, vector, "draft", draft_count))
            final_hits = combine_hits(keywords, comment, "final", retrieve(collection, vector, "final", final_count))
            evaluation["retrieved_passages"] = {
                "draft": draft_hits,
                "final": final_hits,
            }
            evaluation.update(classify(client, args.model, comment, draft_hits, final_hits, final_pages))
        except (errors.APIError, ValueError) as error:
            evaluation.update(
                classification_status="ERROR",
                error=f"Gemini API HTTP {error.code}" if isinstance(error, errors.APIError) else str(error)[:400],
            )
        evaluations.append(evaluation)
        print(f"  {number}/{len(comments)} {evaluation['classification_status']}", flush=True)

    return evaluations


def main() -> int:
    load_dotenv(Path.cwd() / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--comments", type=Path, required=True)
    parser.add_argument("--final", type=Path, required=True)
    parser.add_argument("--draft", type=Path)
    parser.add_argument("--output", type=Path, default=Path("comparison.json"))
    parser.add_argument("--chroma-dir", type=Path, help="Keep a separate Chroma collection for each run.")
    parser.add_argument("--model", default="gemini-2.5-flash")
    args = parser.parse_args()
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        parser.error("Set GEMINI_API_KEY in the environment or a local .env file.")
    try:
        with genai.Client(
            api_key=key,
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(
                attempts=4, initial_delay=2, http_status_codes=[429, 500, 502, 503, 504]
            )),
        ) as client:
            result = compare(args, client)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, pymupdf.FileDataError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"Report: {args.output}")
    return int(result["errors"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
