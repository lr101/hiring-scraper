"""Matching requests must satisfy the semantic worker's batch input contract."""
import io
import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from hiring_scraper.app import job_analysis_worker as client
from hiring_scraper.app import semantic_search_worker as service


class LengthEmbedder:
    def encode(self, texts):
        return [[float(len(text)), float(index)] for index, text in enumerate(texts)]


class EmbeddingContractTests(unittest.TestCase):
    @staticmethod
    def dispatch(request, *, timeout):
        payload = service.embed_batch(service.EmbedBatchRequest.model_validate_json(request.data))
        return io.BytesIO(json.dumps(payload).encode())

    def test_matching_requests_preserve_profile_context_within_batch_limit(self):
        # Profile queries contain up to 1,800 characters. The old 900-character
        # endpoint limit rejected the whole batch before inference could run.
        texts = ['ü' * size for size in (900, 901, 1800, 2400, 2401, 5000)] + ['   ']
        with patch.object(service, '_embedder', LengthEmbedder()), \
                patch.object(client, 'urlopen', side_effect=self.dispatch):
            for kind, prefix_length in (('query', 7), ('passage', 9)):
                with self.subTest(kind=kind):
                    vectors = client.embed(texts, kind)
                    self.assertEqual(vectors, [
                        [900 + prefix_length, 0], [901 + prefix_length, 1],
                        [1800 + prefix_length, 2], [2400 + prefix_length, 3],
                        [2400 + prefix_length, 4], [2400 + prefix_length, 5],
                        [1 + prefix_length, 6],
                    ])

    def test_batch_endpoint_rejects_empty_or_oversized_sections(self):
        with patch.object(service, '_embedder', LengthEmbedder()):
            for text in ('', '   ', 'x' * 2401):
                with self.subTest(text_length=len(text)):
                    request = service.EmbedBatchRequest(texts=['valid', text], kind='passage')
                    with self.assertRaises(HTTPException) as raised:
                        service.embed_batch(request)
                    self.assertEqual(raised.exception.status_code, 422)
