from contextlib import closing
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import uuid4

import chromadb
from chromadb.config import Settings
import numpy as np

from comment_parser import parse_comments
from main import (
    CoverageReview, Passage, ReviewedRequirement, Verdict, classify, combine_hits,
    coverage_status, keyword_index, passages, retrieve, verify_quotes,
)


class ComparatorTests(unittest.TestCase):
    def test_parses_numbered_requests_and_discards_cover_note(self):
        self.assertEqual(
            parse_comments("Cover note\n1. Revise the deadline.\n2. Add an exemption."),
            ["1. Revise the deadline.", "2. Add an exemption."],
        )

    def test_parses_ordered_requests_in_a_formal_letter(self):
        self.assertEqual(parse_comments(
            "Dear Commissioners:\n\nWe welcome this proposal.\n\n"
            "Exceptions for Emergency Reporting\n\nWe request two changes.\n\n"
            "First, include public safety.\n\nSecond, let local officials decide.\n\n"
            "Conclusion\n\nThank you.\n\nSincerely,\nA Stakeholder"
        ), ["First, include public safety.", "Second, let local officials decide."])

    def test_keeps_page_numbers_and_overlap_in_long_passages(self):
        pages = ["", " ".join(f"word{i}" for i in range(200))]
        first, second = passages(pages, "final")
        self.assertEqual((first.page, second.page), (2, 2))
        self.assertEqual(first.text.split()[-30:], second.text.split()[:30])

    def test_verifies_exact_quotes_across_page_breaks(self):
        results = verify_quotes(["report the incident", "fabricated evidence"], ["They must report", "the incident."])
        self.assertEqual(results[0]["pages"], [1, 2])
        self.assertFalse(results[1]["verified"])

    def test_chroma_vector_search_filters_by_document_role(self):
        collection = chromadb.EphemeralClient(settings=Settings(anonymized_telemetry=False)).create_collection(
            f"test-{uuid4().hex}", embedding_function=None,
            configuration={"hnsw": {"space": "cosine"}},
        )
        collection.add(
            ids=["draft", "responsive", "unrelated"],
            embeddings=[[1, 0], [0.98, 0.02], [0, 1]],
            documents=["Draft text", "A relevant final clause", "Unrelated text"],
            metadatas=[{"role": role, "page": page} for role, page in [("draft", 1), ("final", 3), ("final", 9)]],
        )
        query = np.array([1, 0], dtype=np.float32)
        self.assertEqual([hit["page"] for hit in retrieve(collection, query, "final", 2)], [3, 9])

    def test_keyword_search_retrieves_a_decision_using_its_adjacent_passage(self):
        change = "We are not adopting proposed Item 3, in response to draft concerns."
        items = [
            Passage("draft", 3, "We are adopting a proposed aggregation requirement for immaterial incidents."),
            Passage("final", 3, change),
            Passage("final", 3, "Commenters asked for limits on aggregating immaterial incidents."),
        ]
        with closing(sqlite3.connect(":memory:")) as db:
            keyword_index(db, items)
            hits = combine_hits(db, "Please limit aggregation of immaterial incidents.", "final", [])
        self.assertTrue(any(hit["text"] == change and hit["source"] == "keyword" for hit in hits))

    def test_coverage_requires_every_requirement_to_reference_verified_evidence(self):
        covered = ReviewedRequirement(requirement="One", supported=True, evidence_numbers=[1], reason="Shown.")
        invalid = ReviewedRequirement(requirement="Two", supported=True, evidence_numbers=[2], reason="Missing quote.")
        self.assertEqual(coverage_status(CoverageReview(requirements=[covered, invalid]), 1), "PARTIALLY ACCEPTED")
        self.assertEqual(coverage_status(CoverageReview(requirements=[covered]), 1), "ACCEPTED")
        self.assertEqual(coverage_status(CoverageReview(requirements=[]), 1), "REJECTED")

    def test_full_acceptance_is_downgraded_if_real_quote_covers_only_one_element(self):
        quote = "The final rule provides an exception for public safety."
        initial = Verdict(classification="ACCEPTED", issue="Scope", justification="Adopted.", evidence=[quote])
        audit = CoverageReview(requirements=[
            ReviewedRequirement(requirement="Public safety", supported=True, evidence_numbers=[1], reason="Covered."),
            ReviewedRequirement(requirement="Other important interests", supported=False, evidence_numbers=[], reason="Omitted."),
        ])
        client = Mock()
        client.models.generate_content.side_effect = [
            SimpleNamespace(text=initial.model_dump_json()), SimpleNamespace(text=audit.model_dump_json()),
        ]
        result = classify(client, "test", "Include public safety and other important interests.", [], [], [quote])
        self.assertEqual(result["classification_status"], "PARTIALLY ACCEPTED")
        self.assertTrue(result["evidence_verified"])
        self.assertEqual(client.models.generate_content.call_count, 2)
