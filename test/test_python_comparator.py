import unittest
from uuid import uuid4

import chromadb
from chromadb.config import Settings
import numpy as np

from comment_parser import parse_comments
from main import passages, retrieve, verify_quotes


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
