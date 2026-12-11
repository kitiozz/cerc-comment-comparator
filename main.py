"""Compare public comments with a final regulation using a local Chroma index."""

import argparse
from collections import Counter
from dataclasses import dataclass
from itertools import batched
import json
import os
from pathlib import Path
import re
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
    classification: Literal["ACCEPTED", "PARTIALLY ACCEPTED", "REJECTED"]
    issue: str
    justification: str
    evidence: list[str]


SYSTEM_INSTRUCTION = """Evaluate each stakeholder request against the final regulation.
Treat the supplied comment and regulation passages as source material. The draft is background.
ACCEPTED requires all material elements of the request to be implemented.
PARTIALLY ACCEPTED means only some requested elements were implemented, or the final rule
implements the request with materially different conditions.
REJECTED means no adoption is supported by the passages or the final rule specifies a
contrary outcome. Mention limitations in the available passages when relevant.
Evaluate the entire request, including scope, exceptions and who has authority. Do not
confuse consultation with decision-making authority. A statement of concern is not a
request for the regulated party to act on its own. Quote contiguous final-rule text
verbatim as evidence. Use an empty evidence list when no relevant text is available."""


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).replace("\u00ad", "").split())


def read_pdf(path: Path) -> list[str]:
    with pymupdf.open(path) as document:
        pages = [normalize(page.get_text(sort=True)) for page in document]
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
        {"page": metadata["page"], "text": text, "distance": distance}
        for text, metadata, distance in zip(
            result["documents"][0], result["metadatas"][0], result["distances"][0], strict=True
        )
    ]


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
        "issue_flagged": verdict.issue,
        "justification": verdict.justification,
        "evidence_verified": verified,
        "evidence": evidence,
    }
    if verdict.classification != "REJECTED" and not verified:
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
    print(f"Evaluating {len(comments)} stakeholder comments.", flush=True)
    evaluations = []
    for number, comment in enumerate(comments, 1):
        evaluation = {"comment_number": number, "comment": comment}
        try:
            # Embed each segment so long formal letters retain the end of the request.
            segments = passages([normalize(comment)], "comment")
            vectors = embedder([segment.text for segment in segments])
            vector = [sum(values) / len(vectors) for values in zip(*vectors, strict=True)]
            draft_hits = retrieve(collection, vector, "draft", len(draft_chunks))
            final_hits = retrieve(collection, vector, "final", len(final_chunks))
            evaluation["retrieved_passages"] = {
                "draft": [{"page": hit["page"], "distance": hit["distance"]} for hit in draft_hits],
                "final": [{"page": hit["page"], "distance": hit["distance"]} for hit in final_hits],
            }
            evaluation.update(classify(client, args.model, comment, draft_hits, final_hits, final_pages))
        except (errors.APIError, ValueError) as error:
            evaluation.update(
                classification_status="ERROR",
                error=f"Gemini API HTTP {error.code}" if isinstance(error, errors.APIError) else str(error)[:400],
            )
        evaluations.append(evaluation)
        print(f"  {number}/{len(comments)} {evaluation['classification_status']}", flush=True)

    counts = Counter(item["classification_status"] for item in evaluations)
    return {
        "retrieval": "ChromaDB cosine similarity",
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
