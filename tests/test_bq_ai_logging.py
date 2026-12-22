"""Unit tests for centralized BigQuery AI logging guarantees across all AI invocation paths."""

import asyncio
from datetime import datetime
import unittest
from unittest.mock import Mock, patch

import ai_service


class BigQueryAiLoggingGuaranteeTests(unittest.TestCase):
    def test_save_to_permanent_logs_enforces_schema(self) -> None:
        mock_bq_client = Mock()
        mock_job = Mock()
        mock_bq_client.load_table_from_json.return_value = mock_job

        records = [
            {
                "custom_id": "TEST_001",
                "created_at": datetime.now().isoformat(),
                "call_mode": "ONLINE_GEMINI",
                "task_type": "UNIT_TEST",
                "stock_id": "2330",
                "model_name": "gemini-3.8-flash",
                "duration_sec": 1.23,
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "thought_tokens": 25,
                "total_tokens": 175,
                "prompt_text": "hello",
                "response_text": "world",
                "response_raw": "{}",
            }
        ]

        dur = ai_service.save_to_permanent_logs(mock_bq_client, "test-proj", records)
        self.assertGreaterEqual(dur, 0.0)
        mock_bq_client.load_table_from_json.assert_called_once()
        args, kwargs = mock_bq_client.load_table_from_json.call_args
        job_config = kwargs.get("job_config")
        self.assertIsNotNone(job_config)
        from google.cloud import bigquery

        self.assertEqual(len(job_config.schema), 15)
        schema_by_name = {field.name: field for field in job_config.schema}
        self.assertIn("custom_id", schema_by_name)
        self.assertIn("task_type", schema_by_name)
        self.assertIn("stock_id", schema_by_name)
        self.assertIn("thought_tokens", schema_by_name)
        self.assertIn("system_instruction", schema_by_name)
        self.assertEqual(schema_by_name["thought_tokens"].field_type, "INTEGER")
        self.assertEqual(schema_by_name["system_instruction"].field_type, "STRING")
        self.assertEqual(schema_by_name["created_at"].field_type, "TIMESTAMP")
        self.assertTrue(all(field.mode == "NULLABLE" for field in job_config.schema))
        self.assertIn(bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION, job_config.schema_update_options)

    def test_ask_gemini_generates_and_archives(self) -> None:
        fake_meta = ai_service.AIResponse(
            text="Gemini Answer",
            provider="google_ai_studio",
            requested_model="gemini-flash-lite-latest",
            model_version="gemini-flash-lite-latest",
            prompt_tokens=10,
            output_tokens=5,
        )
        with (
            patch.object(ai_service, "_generate_ai_response", return_value="Gemini Answer"),
            patch.object(ai_service, "_pop_last_ai_meta", return_value=fake_meta),
            patch.object(ai_service, "_archive_online_call") as mock_archive,
        ):
            res = asyncio.run(ai_service.ask_gemini("test prompt"))
            self.assertEqual(res, "Gemini Answer")
            mock_archive.assert_called_once()
            _, kwargs = mock_archive.call_args
            self.assertEqual(kwargs["tag"], "ask_gemini")
            self.assertEqual(kwargs["task_type"], "GENERAL_QA")

    def test_ask_vertex_ai_generates_and_archives(self) -> None:
        fake_meta = ai_service.AIResponse(
            text="Vertex Answer",
            provider="vertex_ai",
            requested_model="gemini-4-argon",
            model_version="gemini-4-argon",
            prompt_tokens=20,
            output_tokens=10,
        )
        with (
            patch.object(ai_service, "_generate_vertex_ai_response", return_value="Vertex Answer"),
            patch.object(ai_service, "_pop_last_ai_meta", return_value=fake_meta),
            patch.object(ai_service, "_archive_online_call") as mock_archive,
        ):
            res = asyncio.run(ai_service.ask_vertex_ai("test vertex prompt"))
            self.assertEqual(res, "Vertex Answer")
            mock_archive.assert_called_once()
            _, kwargs = mock_archive.call_args
            self.assertEqual(kwargs["tag"], "ask_vertex_ai")
            self.assertEqual(kwargs["task_type"], "GENERAL_QA")

    def test_archive_online_call_preserves_thought_tokens_in_total_and_raw(self) -> None:
        import json

        fake_meta = ai_service.AIResponse(
            text="Strategic brief",
            provider="vertex_ai",
            requested_model="gemini-4-neon",
            model_version="gemini-4-neon",
            prompt_tokens=1000,
            output_tokens=400,
            thought_tokens=1200,
            total_tokens=2600,
        )
        captured: list[dict] = []

        def _fake_save(_client, _project_id, records):
            captured.extend(records)
            return 0.01

        with (
            patch.dict("os.environ", {"GOOGLE_CLOUD_PROJECT_ID": "test-proj"}, clear=False),
            patch("google.cloud.bigquery.Client", return_value=Mock()),
            patch.object(ai_service, "save_to_permanent_logs", side_effect=_fake_save),
        ):
            ai_service._archive_online_call_sync(
                prompt="hello",
                meta=fake_meta,
                elapsed_sec=2.5,
                tag="taishin_morning_strategy",
                task_type="MORNING_BRIEF_STRATEGY",
                stock_id="PORTFOLIO",
                custom_id="MORNING_BRIEF_TEST_S1",
            )

        self.assertEqual(len(captured), 1)
        rec = captured[0]
        self.assertEqual(rec["prompt_tokens"], 1000)
        self.assertEqual(rec["completion_tokens"], 400)
        self.assertEqual(rec["thought_tokens"], 1200)
        self.assertEqual(rec["total_tokens"], 2600)
        raw_usage = json.loads(rec["response_raw"])["usageMetadata"]
        self.assertEqual(raw_usage["thoughtsTokenCount"], 1200)
        self.assertEqual(raw_usage["totalTokenCount"], 2600)
        self.assertIsNone(rec["system_instruction"])

    def test_system_instruction_archived_and_parsed_to_md(self) -> None:
        import json
        from pathlib import Path
        import tempfile
        from scripts.parser_ai_prompt import convert_json_to_txt

        # 1) Online structured call forwards system_instruction to _archive_online_call
        fake_meta = ai_service.AIResponse(
            text='{"core_drivers": []}',
            provider="google_ai_studio",
            requested_model="gemini-flash-lite-latest",
            model_version="gemini-3.5-flash-lite",
            prompt_tokens=100,
            output_tokens=20,
        )
        with (
            patch.object(ai_service, "_call_google_ai_once", return_value=fake_meta),
            patch.object(ai_service, "_append_ai_log"),
            patch.object(ai_service, "_archive_online_call") as mock_archive,
        ):
            ai_service.call_google_ai_structured(
                "新聞原文",
                system_instruction="你是專業財經新聞事實編輯。",
                task_type="NEWS_INTEL_MACRO",
                stock_id="MACRO",
                log_prompts=True,
            )
            mock_archive.assert_called_once()
            self.assertEqual(mock_archive.call_args.kwargs["system_instruction"], "你是專業財經新聞事實編輯。")

        # 2) _archive_online_call_sync persists system_instruction into BQ record
        captured: list[dict] = []
        with (
            patch.dict("os.environ", {"GOOGLE_CLOUD_PROJECT_ID": "test-proj"}, clear=False),
            patch("google.cloud.bigquery.Client", return_value=Mock()),
            patch.object(ai_service, "save_to_permanent_logs", side_effect=lambda _c, _p, recs: captured.extend(recs) or 0.01),
        ):
            ai_service._archive_online_call_sync(
                prompt="新聞原文",
                meta=fake_meta,
                elapsed_sec=1.0,
                tag="news_intel_macro",
                task_type="NEWS_INTEL_MACRO",
                stock_id="MACRO",
                custom_id="ONLINE_SYS_TEST",
                system_instruction="你是專業財經新聞事實編輯。",
            )
        self.assertEqual(captured[0]["system_instruction"], "你是專業財經新聞事實編輯。")

        # 3) Batch extract_prompt_log_record extracts systemInstruction from request JSON
        batch_rec = ai_service.extract_prompt_log_record(
            {
                "custom_id": "B1",
                "request": {
                    "systemInstruction": {"parts": [{"text": "系統指令內容"}]},
                    "contents": [{"parts": [{"text": "使用者提示"}]}],
                },
                "response": {},
            },
            duration_sec=1.0,
            created_at=datetime(2026, 12, 22),
            default_model="m",
        )
        self.assertEqual(batch_rec["system_instruction"], "系統指令內容")

        # 4) parser_ai_prompt.py renders SYSTEM_INSTRUCTION at top (present vs blank)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_p = Path(tmpdir)
            in_json = tmp_p / "bq_export.json"
            out_dir = tmp_p / "out"
            in_json.write_text(
                json.dumps(
                    [
                        {
                            "task_type": "NEWS_INTEL_MACRO",
                            "stock_id": "MACRO",
                            "created_at_tw": "2026/12/22 07:31:00",
                            "model_name": "gemini-3.5-flash-lite",
                            "system_instruction": "你是專業財經新聞事實編輯。",
                            "prompt_text": "新聞正文",
                            "response_text": '{"ok": true}',
                        },
                        {
                            "task_type": "MORNING_BRIEF_STRATEGY",
                            "stock_id": "PORTFOLIO",
                            "created_at_tw": "2026/12/22 07:36:11",
                            "model_name": "gemini-4-neon",
                            "system_instruction": None,
                            "prompt_text": "晨報正文",
                            "response_text": "## 晨報",
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            convert_json_to_txt(in_json, out_dir)
            macro_md = (out_dir / "20261222-073100_news_intel_macro___MACRO.md").read_text(encoding="utf-8")
            brief_md = (out_dir / "20261222-073611_morning_brief_strategy___PORTFOLIO.md").read_text(encoding="utf-8")
            self.assertIn("SYSTEM_INSTRUCTION:\n你是專業財經新聞事實編輯。\n\n", macro_md)
            self.assertLess(macro_md.index("SYSTEM_INSTRUCTION:"), macro_md.index("PROMPT:"))
            self.assertIn("SYSTEM_INSTRUCTION:\n\n\n", brief_md)


if __name__ == "__main__":
    unittest.main()
