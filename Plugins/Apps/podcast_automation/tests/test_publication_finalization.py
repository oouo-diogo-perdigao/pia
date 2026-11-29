"""A failed feed is not a completed publication and must remain retryable."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
from podcast_automation import main


class PublicationFinalizationTests(unittest.TestCase):
    def test_failed_or_missing_campaign_preserves_source_and_local_files(self):
        for result in (
            {"success": False, "errors": [{"erro": "storage failed"}]},
            {"success": True, "folders": []},
            None,
        ):
            with self.subTest(result=result):
                drive = Mock()
                storage = Mock()
                updater = Mock()
                updater.updateRssTranscriptionFiles.return_value = result
                item = {"rss_key": "campaign/rss.xml"}
                processed = []
                with (
                    patch.object(main, "limpar_temporarios") as cleanup,
                    patch.object(main, "emit"),
                    patch.object(main, "stage"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "preservados"):
                        main.finalizar_publicacao(
                            item, drive, storage, updater, processed, {}
                        )
                    cleanup.assert_not_called()
                drive.rename_processed.assert_not_called()
                self.assertEqual(processed, [])

    def test_success_including_unchanged_feed_finalizes_once(self):
        drive = Mock()
        storage = Mock()
        storage.public_url.side_effect = lambda key: f"https://exemplo.test/{key}"
        updater = Mock()
        updater.updateRssTranscriptionFiles.return_value = {
            "success": True,
            "folders": [
                {
                    "folder": "campaign",
                    "rss_updated": False,
                    "transcripts_updated": False,
                }
            ],
        }
        item = dict(
            rss_key="campaign/rss.xml",
            id="id",
            name="source.zip",
            pasta_extraida="extracted",
            local_zip="source.zip",
            nome_sessao="Episode",
            campanha="Campaign",
            season=1,
            episode=2,
            publication_destination="bucket/campaign",
            publication_links={"MP3": "https://exemplo.test/campaign/episode.mp3"},
        )
        processed = []
        with (
            patch.object(main, "limpar_temporarios") as cleanup,
            patch.object(main, "emit") as emit,
            patch.object(main, "stage"),
            patch.object(main, "announce_publication"),
            patch.object(main, "record_processed_session") as record,
        ):
            main.finalizar_publicacao(
                item, drive, storage, updater, processed, {"id": 1}
            )
            cleanup.assert_called_once_with("extracted", "source.zip")
            record.assert_called_once()
            entry = record.call_args.args[0]
            self.assertEqual(entry["title"], "Episode")
            self.assertEqual(entry["destination"], "bucket/campaign")
            self.assertEqual(entry["links"]["MP3"], item["publication_links"]["MP3"])
            self.assertEqual(entry["links"]["RSS"], "https://exemplo.test/campaign/rss.xml")
            emit.assert_any_call("session_processed", session=entry)
        drive.rename_processed.assert_called_once_with("id", "source.zip")
        self.assertEqual(processed, [{"id": 1}])

    def test_history_write_failure_still_finishes_published_session(self):
        errors = [
            json.JSONDecodeError("prefixo privado", "dados privados", 0),
            PermissionError("prefixo privado"),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                drive = Mock()
                storage = Mock(public_url=lambda key: f"https://exemplo.test/{key}")
                updater = Mock()
                updater.updateRssTranscriptionFiles.return_value = {
                    "success": True,
                    "folders": [{"folder": "campaign"}],
                }
                item = dict(
                    rss_key="campaign/rss.xml",
                    id="id",
                    name="source.zip",
                    pasta_extraida="extracted",
                    local_zip="source.zip",
                    nome_sessao="Episode",
                    campanha="Campaign",
                )
                output = io.StringIO()
                processed = []
                signature = {"id": "id"}
                with (
                    patch.object(main, "limpar_temporarios") as cleanup,
                    patch.object(main, "emit") as emit,
                    patch.object(main, "stage"),
                    patch.object(main, "announce_publication") as announce,
                    patch.object(main, "record_processed_session", side_effect=error),
                    redirect_stdout(output),
                ):
                    main.finalizar_publicacao(item, drive, storage, updater, processed, signature)
                drive.rename_processed.assert_called_once_with("id", "source.zip")
                cleanup.assert_called_once_with("extracted", "source.zip")
                announce.assert_called_once()
                emit.assert_any_call("complete")
                published = [
                    call.kwargs["session"]
                    for call in emit.call_args_list
                    if call.args == ("session_processed",)
                ]
                self.assertEqual([entry["title"] for entry in published], ["Episode"])
                self.assertEqual(processed, [signature])
                self.assertIn("Sessão publicada. Não foi possível gravar o histórico local.", output.getvalue())
                self.assertNotIn("prefixo privado", output.getvalue())
