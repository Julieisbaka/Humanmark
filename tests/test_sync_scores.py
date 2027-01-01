import io
import json
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import IncompleteRead
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = pathlib.Path(__file__).resolve().parents[1]
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sync_scores import (
    DEFAULT_SOURCE_URL, OPENROUTER_URL, _extract_snapshot, _load_json_from_url,
    _load_openrouter_scores, _merge_openrouter_scores, main, sync_scores,
)


class SyncScoresTests(unittest.TestCase):
    def test_openrouter_request_uses_bearer_auth_and_disallows_redirects(self):
        from scripts.sync_scores import _NoRedirect

        with patch("scripts.sync_scores.build_opener") as build:
            build.return_value.open.return_value = io.BytesIO(b'{"data":[]}')
            _load_openrouter_scores("example-key")
        self.assertIsInstance(build.call_args.args[0], _NoRedirect)
        request = build.return_value.open.call_args.args[0]
        self.assertEqual(OPENROUTER_URL, request.full_url)
        self.assertEqual("Bearer " + "example-key", request.get_header("Authorization"))
        self.assertIsNone(_NoRedirect().redirect_request(request, None, 302, "", {}, "https://example.com"))

    def test_openrouter_replaces_only_gpqa_and_records_source(self):
        cached = {"generatedAt": "unknown", "benchmarks": {
            "gpqa_diamond": {"benchmarkId": "gpqa_diamond", "models": [{"model": "Old"}]},
            "aime": {"models": [{"model": "Cached"}]},
        }}
        payload = {"meta": {"as_of": "2026-11-20T00:00:00Z"}, "data": [
            {"source": "openrouter", "benchmark_type": "gpqa_diamond", "model_permaslug": "a",
             "display_name": "A", "accuracy": 0.4, "total_tasks": 200},
            {"source": "openrouter", "benchmark_type": "gpqa_diamond", "model_permaslug": "b",
             "display_name": "B", "accuracy": 0.8, "total_tasks": 300},
            {"source": "openrouter", "benchmark_type": "search_hle"},
        ]}
        result = _merge_openrouter_scores(cached, payload)
        gpqa = result["benchmarks"]["gpqa_diamond"]
        self.assertEqual(["B", "A"], [model["model"] for model in gpqa["models"]])
        self.assertEqual([1, 2], [model["rank"] for model in gpqa["models"]])
        self.assertEqual(300, gpqa["models"][0]["sampleSize"])
        self.assertEqual("OpenRouter", gpqa["scoreSource"])
        self.assertEqual(payload["meta"]["as_of"], gpqa["scoresAsOf"])
        self.assertEqual(cached["benchmarks"]["aime"], result["benchmarks"]["aime"])
        self.assertEqual("Old", cached["benchmarks"]["gpqa_diamond"]["models"][0]["model"])
        self.assertEqual("unknown", result["generatedAt"])

    def test_openrouter_rejects_empty_or_invalid_results(self):
        cached = {"benchmarks": {"gpqa_diamond": {}}}
        row = {"source": "openrouter", "benchmark_type": "gpqa_diamond", "model_permaslug": "a",
               "display_name": "A", "accuracy": 0.8, "total_tasks": 5}
        for rows in ([], [{**row, "accuracy": 80}], [{**row, "accuracy": float("nan")}],
                     [{**row, "total_tasks": 0}], [row, row]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                _merge_openrouter_scores(cached, {"data": rows, "meta": {"as_of": "now"}})

    def test_main_preserves_cache_on_missing_key_failed_refresh_and_empty_scores(self):
        cached = {"benchmarks": {
            name: {"models": [{"model": "cached"}]}
            for name in ("gpqa_diamond", "aime", "humanitys_last_exam", "mmlu_pro")
        }}
        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "current.json"
            original = json.dumps(cached)
            path.write_text(original, encoding="utf-8")
            args = argparse.Namespace(source_url=None, current_file=path, api_key=None)
            with patch("scripts.sync_scores._parse_args", return_value=args):
                with patch.dict("os.environ", {}, clear=True), patch("scripts.sync_scores.build_opener") as opener:
                    with self.assertRaisesRegex(ValueError, "ARTIFICIAL_ANALYSIS_API_KEY"):
                        main()
                    opener.assert_not_called()
                with patch.dict("os.environ", {"ARTIFICIAL_ANALYSIS_API_KEY": "example-key"}):
                    for response in (HTTPError(DEFAULT_SOURCE_URL, 401, "Unauthorized", {}, None),
                                     IncompleteRead(b"partial"), {"data": []}):
                        with self.subTest(response=response):
                            with patch("scripts.sync_scores._load_json_from_url") as fetch:
                                if isinstance(response, Exception):
                                    fetch.side_effect = response
                                    with self.assertRaises(type(response)):
                                        main()
                                else:
                                    fetch.return_value = response
                                    with self.assertRaisesRegex(ValueError, "no requested benchmark scores"):
                                        main()
                                fetch.assert_called_once_with(DEFAULT_SOURCE_URL, "example-key")
            self.assertEqual(original, path.read_text(encoding="utf-8"))

    def test_main_refreshes_model_scores_and_preserves_missing_cached_scores(self):
        cached = {"benchmarks": {
            name: {"models": [{"model": "cached"}]}
            for name in ("gpqa_diamond", "aime", "humanitys_last_exam", "mmlu_pro")
        }}
        payload = {"data": [{"id": "a", "name": "A", "evaluations": {"gpqa": 0.75}}]}
        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "current.json"
            path.write_text(json.dumps(cached), encoding="utf-8")
            args = argparse.Namespace(source_url=None, current_file=path, api_key="cli-key")
            with patch("scripts.sync_scores._parse_args", return_value=args):
                with patch.dict("os.environ", {}, clear=True):
                    with patch("scripts.sync_scores._load_json_from_url", return_value=payload) as fetch:
                        main()
                        fetch.assert_called_once_with(DEFAULT_SOURCE_URL, "cli-key")
            result = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual("A", result["benchmarks"]["gpqa_diamond"]["models"][0]["model"])
            self.assertEqual(cached["benchmarks"]["aime"], result["benchmarks"]["aime"])
            self.assertEqual(cached["benchmarks"]["humanitys_last_exam"], result["benchmarks"]["humanitys_last_exam"])
            self.assertEqual(cached["benchmarks"]["mmlu_pro"], result["benchmarks"]["mmlu_pro"])

    def test_load_model_pages_with_api_key_and_existing_query(self):
        pages = [
            {"pagination": {"page": 1, "total_pages": 2}, "data": [
                {"id": "a", "name": "A", "evaluations": {"gpqa": 0.4}}
            ]},
            {"pagination": {"page": 2, "total_pages": 2}, "data": [
                {"id": "b", "name": "B", "evaluations": {"gpqa": 0.8}}
            ]},
        ]
        responses = [io.BytesIO(json.dumps(page).encode()) for page in pages]
        with patch("scripts.sync_scores.build_opener") as opener:
            urlopen = opener.return_value.open
            urlopen.side_effect = responses
            payload = _load_json_from_url(DEFAULT_SOURCE_URL + "?filter=test", "test-key")

        self.assertEqual(DEFAULT_SOURCE_URL + "?filter=test&page=2", urlopen.call_args_list[1].args[0].full_url)
        for call in urlopen.call_args_list:
            self.assertEqual("test-key", call.args[0].get_header("X-api-key"))
            self.assertEqual(60, call.kwargs["timeout"])
        snapshot = _extract_snapshot(payload)
        self.assertEqual(["B", "A"], [model["model"] for model in snapshot["benchmarks"]["gpqa_diamond"]["models"]])

    def test_load_model_pages_rejects_invalid_pagination(self):
        page = {"pagination": {"page": 2, "total_pages": 2}, "data": []}
        with patch("scripts.sync_scores.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(page).encode())
            with self.assertRaises(ValueError):
                _load_json_from_url(DEFAULT_SOURCE_URL, "test-key")

    def test_main_fetches_all_pages_before_writing(self):
        first = {"pagination": {"page": 1, "total_pages": 2}, "data": [
            {"id": "a", "name": "A", "evaluations": {"aime": 0.4, "gpqa": 0.4}}
        ]}
        second = {"pagination": {"page": 2, "total_pages": 2}, "data": [
            {"id": "b", "name": "B", "evaluations": {"hle": 0.8, "mmlu_pro": 0.8}}
        ]}
        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "current.json"
            args = argparse.Namespace(source_url=None, current_file=path, api_key="cli-key")
            with patch("scripts.sync_scores._parse_args", return_value=args), \
                 patch("scripts.sync_scores.build_opener") as opener:
                opener.return_value.open.side_effect = [
                    io.BytesIO(json.dumps(page).encode()) for page in (first, second)
                ]
                main()
                self.assertEqual(2, opener.return_value.open.call_count)
                self.assertEqual(DEFAULT_SOURCE_URL + "?page=2", opener.return_value.open.call_args.args[0].full_url)
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual("B", snapshot["benchmarks"]["humanitys_last_exam"]["models"][0]["model"])
            self.assertEqual("B", snapshot["benchmarks"]["mmlu_pro"]["models"][0]["model"])

    def test_main_preserves_snapshot_when_later_page_fails(self):
        first = {"pagination": {"page": 1, "total_pages": 2}, "data": []}
        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "current.json"
            path.write_text('{"original": true}', encoding="utf-8")
            args = argparse.Namespace(source_url=None, current_file=path, api_key="cli-key")
            with patch("scripts.sync_scores._parse_args", return_value=args), \
                 patch("scripts.sync_scores.build_opener") as opener:
                opener.return_value.open.side_effect = [
                    io.BytesIO(json.dumps(first).encode()), HTTPError(DEFAULT_SOURCE_URL, 403, "Forbidden", {}, None)
                ]
                with self.assertRaises(HTTPError):
                    main()
            self.assertEqual('{"original": true}', path.read_text(encoding="utf-8"))

    def test_later_page_rejects_non_integer_pagination(self):
        first = {"pagination": {"page": 1, "total_pages": 2}, "data": []}
        second = {"pagination": {"page": 2, "total_pages": 2.0}, "data": []}
        with patch("scripts.sync_scores.build_opener") as opener:
            opener.return_value.open.side_effect = [io.BytesIO(json.dumps(page).encode()) for page in (first, second)]
            with self.assertRaisesRegex(ValueError, "pagination"):
                _load_json_from_url(DEFAULT_SOURCE_URL, "test-key")

    def test_load_model_pages_propagates_later_page_failure(self):
        first = {"pagination": {"page": 1, "total_pages": 2}, "data": []}
        error = HTTPError(DEFAULT_SOURCE_URL, 403, "Forbidden", {}, None)
        with patch("scripts.sync_scores.build_opener") as opener:
            opener.return_value.open.side_effect = [io.BytesIO(json.dumps(first).encode()), error]
            with self.assertRaises(HTTPError):
                _load_json_from_url(DEFAULT_SOURCE_URL, "test-key")

    def test_load_custom_url_does_not_follow_pagination(self):
        payload = {"pagination": {"page": 1, "total_pages": 2}, "data": []}
        with patch("scripts.sync_scores.build_opener") as opener:
            urlopen = opener.return_value.open
            urlopen.return_value = io.BytesIO(json.dumps(payload).encode())
            self.assertEqual(payload, _load_json_from_url("https://example.com/scores", None))
        urlopen.assert_called_once()

    def test_key_is_not_sent_to_redirect_target(self):
        requests = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("x-api-key")))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/target")
                self.end_headers()

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with self.assertRaises(HTTPError):
                _load_json_from_url(f"http://127.0.0.1:{server.server_port}/source", "test-key")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        self.assertEqual([("/source", "test-key")], requests)

    def test_custom_source_does_not_receive_environment_key(self):
        args = argparse.Namespace(source_url="https://example.com/scores", current_file=pathlib.Path("unused"), api_key=None)
        with patch("scripts.sync_scores._parse_args", return_value=args), \
             patch.dict("os.environ", {"ARTIFICIAL_ANALYSIS_API_KEY": "example-key"}), \
             patch("scripts.sync_scores._load_json_from_url", return_value={}) as fetch, \
             patch("scripts.sync_scores.sync_scores"):
            main()
        fetch.assert_called_once_with(args.source_url, None)

    def test_extract_snapshot_accepts_direct_shape(self):
        payload = {
            "generatedAt": "2026-01-01T00:00:00Z",
            "methodologyUrl": "https://example.com",
            "benchmarks": {},
        }

        extracted = _extract_snapshot(payload)
        self.assertEqual(payload, extracted)

    def test_extract_snapshot_accepts_nested_current(self):
        payload = {
            "data": {
                "current": {
                    "generatedAt": "x",
                    "methodologyUrl": "y",
                    "benchmarks": {"mmlu_pro": {"models": []}},
                }
            }
        }

        extracted = _extract_snapshot(payload)
        self.assertEqual("x", extracted["generatedAt"])
        self.assertIn("mmlu_pro", extracted["benchmarks"])

    def test_extract_snapshot_builds_from_model_list(self):
        payload = {
            "timestamp": "2026-01-02T00:00:00Z",
            "data": [
                {
                    "id": "model-a",
                    "name": "Model A",
                    "evaluations": {
                        "gpqa": 0.3,
                        "humanitys_last_exam": 0.2,
                        "mmlu_pro": 0.8,
                    },
                },
                {
                    "id": "model-b",
                    "name": "Model B",
                    "evaluations": {
                        "gpqa_diamond": 0.9,
                        "hle": 0.4,
                        "mmlu_pro": 0.7,
                    },
                },
            ],
        }

        extracted = _extract_snapshot(payload)
        self.assertEqual("2026-01-02T00:00:00Z", extracted["generatedAt"])
        self.assertIn("gpqa_diamond", extracted["benchmarks"])

        gpqa_models = extracted["benchmarks"]["gpqa_diamond"]["models"]
        self.assertEqual("Model B", gpqa_models[0]["model"])
        self.assertEqual(1, gpqa_models[0]["rank"])

    def test_extract_snapshot_raises_for_unknown_shape(self):
        with self.assertRaises(ValueError):
            _extract_snapshot({"unexpected": True})

    def test_sync_scores_writes_snapshot_file(self):
        source = {
            "generatedAt": "2026-01-01T00:00:00Z",
            "methodologyUrl": "https://example.com",
            "benchmarks": {"mmlu_pro": {"models": []}},
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = pathlib.Path(temp_dir) / "scores" / "current.json"
            written = sync_scores(source, output_path)

            self.assertEqual(output_path, written)
            self.assertTrue(output_path.exists())

            content = output_path.read_text(encoding="utf-8")
            self.assertIn("generatedAt", content)
            self.assertIn("mmlu_pro", content)


if __name__ == "__main__":
    unittest.main()
