# -*- coding: utf-8 -*-
"""Автотесты этапа 3: сборка мусора вложений и чистка данных сторонних плагинов.

Запуск вместе с основным набором:
    python -m unittest discover -s tests -v

Все тесты работают на синтетическом DSH_HOME во временном каталоге.
"""
from __future__ import annotations

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fixtures as F                                       # noqa: E402
from test_prune import PruneTestCase                        # noqa: E402


class TestGcAttachments(PruneTestCase):
    """Пункт 7.1: объект убирается, только если на него нет ссылок."""

    def test_gc_keeps_referenced_object(self):
        """Объект, на который ссылается живой лог, не трогается."""
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"image-bytes")
        self.home.add_attachment_ref_to_log(ids["plain"][0], digest)

        proc, data = self.run_json(["--assume-stopped"], ["gc-attachments"], expect_ok=0)
        self.assertEqual(data["objects"], 1)
        self.assertEqual(data["orphans"], [])
        self.assertTrue(self.home.attachment_object_path(digest).exists(),
                        "используемый объект удалён")

    def test_gc_moves_orphan_to_quarantine(self):
        """Объект без ссылок переносится в карантин, а не стирается."""
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"orphan-bytes")

        proc, data = self.run_json(["--assume-stopped"],
                                   ["gc-attachments", "--yes"], expect_ok=0)
        self.assertEqual(len(data["moved"]), 1)
        self.assertEqual(data["moved"][0]["digest"], digest)
        self.assertFalse(self.home.attachment_object_path(digest).exists(),
                         "объект остался на месте")

        run_id = self.only_run()
        manifest = self.home.read_manifest(run_id)
        self.assertEqual(manifest["kind"], "gc-attachments")
        self.assertEqual(manifest["status"], "done")
        quarantined = os.path.join(self.home.runs_dir(), run_id, "attachments",
                                   "objects", digest[:2], digest)
        self.assertTrue(os.path.exists(quarantined), "объект не в карантине")

    def test_gc_restore_returns_object(self):
        """restore возвращает объект вложений на прежнее место."""
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"orphan-bytes")
        self.run_script(["--assume-stopped"], ["gc-attachments", "--yes"], expect_ok=0)
        run_id = self.only_run()
        self.assertFalse(self.home.attachment_object_path(digest).exists())

        self.run_script(["--assume-stopped"], ["restore", run_id, "--yes"], expect_ok=0)
        self.assertTrue(self.home.attachment_object_path(digest).exists(),
                        "объект не восстановлен")

    def test_gc_purge_erases_object(self):
        """--purge-gc стирает объект, не оставляя карантина."""
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"orphan-bytes")

        proc, data = self.run_json(["--assume-stopped"],
                                   ["gc-attachments", "--purge-gc", "--yes"], expect_ok=0)
        self.assertEqual(data["freedBytes"], len(b"orphan-bytes"))
        self.assertFalse(self.home.attachment_object_path(digest).exists())
        run_id = self.only_run()
        self.assertFalse(os.path.isdir(os.path.join(self.home.runs_dir(), run_id,
                                                    "attachments")),
                         "карантин вложений остался при --purge-gc")

    def test_gc_sees_reference_in_quarantine(self):
        """Ссылка в логе карантина тоже защищает объект.

        Это ключевое требование спецификации: объект общий для сессий и
        форков, поэтому лог в карантине учитывается наравне с живым.
        """
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"shared-bytes")
        # Ссылку кладём в лог архивной сессии, затем удаляем её (лог уедет в карантин).
        self.home.add_attachment_ref_to_log(ids["archived"], digest)
        self.run_script(["--assume-stopped"],
                        ["delete", "--id", ids["archived"], "--yes"], expect_ok=0)
        self.assertFalse(self.home.session_dir(ids["archived"]).exists())

        proc, data = self.run_json(["--assume-stopped"], ["gc-attachments"], expect_ok=0)
        self.assertEqual(data["orphans"], [], "объект из карантинного лога счтан мусором")
        self.assertTrue(self.home.attachment_object_path(digest).exists())

    def test_gc_deduplicates_object_reference(self):
        """Один объект, на который ссылаются два лога, остаётся."""
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"two-refs")
        self.home.add_attachment_ref_to_log(ids["plain"][0], digest)
        self.home.add_attachment_ref_to_log(ids["archived"], digest)

        proc, data = self.run_json(["--assume-stopped"], ["gc-attachments"], expect_ok=0)
        self.assertEqual(data["objects"], 1)
        self.assertEqual(data["orphans"], [])
        self.assertTrue(self.home.attachment_object_path(digest).exists())

    def test_gc_handles_file_objects_and_aliases(self):
        """Объект generic-файла и его жёсткая ссылка переносятся вместе."""
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"file-bytes", kind="file-objects")
        alias = self.home.add_attachment_alias(digest, "report.pdf")

        proc, data = self.run_json(["--assume-stopped"],
                                   ["gc-attachments", "--yes"], expect_ok=0)
        self.assertEqual(len(data["moved"]), 1)
        self.assertEqual(data["moved"][0]["kind"], "file-objects")
        self.assertEqual(data["moved"][0]["aliases"], ["report.pdf"])
        self.assertFalse(alias.exists(), "жёсткая ссылка осталась")

        run_id = self.only_run()
        base = os.path.join(self.home.runs_dir(), run_id, "attachments")
        self.assertTrue(os.path.exists(os.path.join(base, "file-objects",
                                                    digest[:2], digest)))
        self.assertTrue(os.path.exists(os.path.join(base, "files", digest[:2], digest,
                                                    "report.pdf")))

    def test_gc_ignores_foreign_files(self):
        """Посторонний файл в дереве вложений не считается объектом."""
        self.home, ids = F.build_default(self.tmp)
        digest = self.home.add_attachment_object(b"real-object")
        stray = self.home.root / "attachments" / "v1" / "objects" / "readme.txt"
        stray.write_text("не объект", encoding="utf-8")
        # Имя, похожее на хэш, но неверной длины.
        fake = self.home.root / "attachments" / "v1" / "objects" / ("a" * 63)
        fake.write_text("почти хэш", encoding="utf-8")

        proc, data = self.run_json(["--assume-stopped"], ["gc-attachments"], expect_ok=0)
        self.assertEqual(data["objects"], 1, "посторонние файлы приняты за объекты")
        self.assertTrue(stray.exists())
        self.assertTrue(fake.exists())

    def test_gc_refuses_without_reader(self):
        """Без распаковщика .zstd сборка мусора отказывает (риск удалить живое)."""
        self.home, ids = F.build_default(self.tmp)
        if not F.has_zstd():
            self.skipTest("нет compression.zstd: сжатых логов не создать")
        digest = self.home.add_attachment_object(b"checked-bytes")
        self.home.add_attachment_ref_to_log(ids["plain"][0], digest)

        # Подмена идёт в тот же модуль, из которого вызывается main: признак
        # доступности вычисляется при первом обращении.
        def patch(module):
            original = module.HeaderReader.zstd_available
            module.HeaderReader.zstd_available = property(lambda self: False)
            return [lambda: setattr(module.HeaderReader, "zstd_available", original)]

        code, out, err = self.run_in_process(
            ["gc-attachments", "--yes"], general=["--assume-stopped"], patch=patch)
        self.assertEqual(code, 4, "ожидался отказ\nstdout:%s\nstderr:%s" % (out, err))
        self.assertIn("распаковщик", err)
        self.assertTrue(self.home.attachment_object_path(digest).exists(),
                        "объект тронут при отказе")

    def test_gc_refuses_on_damaged_log(self):
        """Повреждённый лог отменяет сборку мусора: ссылки в нём не проверены."""
        self.home, ids = F.build_default(self.tmp)
        if not F.has_zstd():
            self.skipTest("нет compression.zstd: сжатых логов не создать")
        digest = self.home.add_attachment_object(b"checked-bytes")
        # Лог архивной сессии портим: распаковать его не удастся, значит
        # проверить ссылки внутри невозможно.
        damaged = self.home.session_dir(ids["archived"]) / "session.v4.jsonl.zstd"
        damaged.write_bytes(b"\x28\xb5\x2f\xfd" + b"\x00" * 32)

        proc = self.run_script(["--assume-stopped"], ["gc-attachments", "--yes"],
                               expect_ok=4)
        self.assertIn("Сборка мусора отменена", proc.stderr)
        self.assertTrue(self.home.attachment_object_path(digest).exists(),
                        "объект тронут при отказе")

    def test_usage_reports_quarantine_size(self):
        """usage показывает объём карантина, не читая логи."""
        self.home, ids = F.build_default(self.tmp)
        self.run_script(["--assume-stopped"],
                        ["delete", "--id", ids["archived"], "--yes"], expect_ok=0)

        proc, data = self.run_json(["--assume-stopped"], ["usage"], expect_ok=0)
        self.assertEqual(len(data["quarantine"]["runs"]), 1)
        self.assertGreater(data["quarantine"]["totalBytes"], 0)
        self.assertNotIn("attachments", data, "без --deep вложения не считаются")

        proc, data = self.run_json(["--assume-stopped"], ["usage", "--deep"], expect_ok=0)
        self.assertIn("attachments", data)


class TestThirdPartyData(PruneTestCase):
    """Пункт 7.2: чистка записей об удалённых сессиях в данных плагинов."""

    def test_plugins_reports_and_cleans(self):
        """Показ находит след удалённой сессии, --clean его убирает."""
        self.home, ids = F.build_default(self.tmp)
        live = ids["plain"][0]
        gone = "session-deadbeef-0000-4000-8000-000000000000"
        self.home.write_routerai_costs({live: {"total": 1.5}, gone: {"total": 9.9}})

        proc, data = self.run_json(["--assume-stopped"], ["plugins"], expect_ok=0)
        found = data["rules"][0]["found"]
        self.assertEqual(found, [gone], "найден не тот id")
        self.assertEqual(data["rules"][0]["removed"], [], "показ не должен менять файл")
        self.assertIn(gone, self.home.read_routerai_costs())

        proc, data = self.run_json(["--assume-stopped"],
                                   ["plugins", "--clean", "--yes"], expect_ok=0)
        self.assertEqual(data["removed"], 1)
        after = self.home.read_routerai_costs()
        self.assertNotIn(gone, after, "след удалённой сессии остался")
        self.assertIn(live, after, "живая сессия потеряна")

    def test_plugins_keeps_live_sessions(self):
        """Записи живых сессий не трогаются, даже если id похож на удалённый."""
        self.home, ids = F.build_default(self.tmp)
        entries = {sid: {"total": 1.0} for sid in ids["plain"]}
        entries[ids["archived"]] = {"total": 2.0}
        self.home.write_routerai_costs(entries)

        proc, data = self.run_json(["--assume-stopped"],
                                   ["plugins", "--clean", "--yes"], expect_ok=0)
        self.assertEqual(data["removed"], 0)
        self.assertEqual(self.home.read_routerai_costs(), entries)

    def test_plugins_ignores_non_session_keys(self):
        """Ключи, не похожие на id сессии, не считаются следами."""
        self.home, ids = F.build_default(self.tmp)
        entries = {"version": 2, "updatedAt": "x", "some-key": {"total": 1}}
        self.home.write_routerai_costs(entries)

        proc, data = self.run_json(["--assume-stopped"],
                                   ["plugins", "--clean", "--yes"], expect_ok=0)
        self.assertEqual(data["removed"], 0)
        self.assertEqual(self.home.read_routerai_costs(), entries)

    def test_plugins_missing_file_is_not_an_error(self):
        """Отсутствие файла плагина — не ошибка: правило просто пропускается."""
        self.home, ids = F.build_default(self.tmp)
        proc, data = self.run_json(["--assume-stopped"], ["plugins"], expect_ok=0)
        self.assertEqual(data["rules"][0]["exists"], False)
        self.assertEqual(data["rules"][0]["found"], [])

    def test_plugins_broken_json_is_reported(self):
        """Нечитаемый файл плагина — ошибка в отчёте, а не падение."""
        self.home, ids = F.build_default(self.tmp)
        self.home.write_routerai_costs({}, raw_text="{ не JSON")
        proc, data = self.run_json(["--assume-stopped"], ["plugins"], expect_ok=0)
        self.assertIsNotNone(data["rules"][0]["error"])

    def test_plugins_preserves_file_format(self):
        """Перезапись файла плагина сохраняет LF, отсутствие BOM и отступ."""
        self.home, ids = F.build_default(self.tmp)
        gone = "session-deadbeef-0000-4000-8000-000000000000"
        self.home.write_routerai_costs({ids["plain"][0]: {"total": 1.5},
                                        gone: {"total": 9.9}})
        self.run_script(["--assume-stopped"], ["plugins", "--clean", "--yes"], expect_ok=0)
        raw = (self.home.root / "routerai" / "costs.json").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM появился")
        self.assertNotIn(b"\r\n", raw, "CRLF появился")
        self.assertTrue(raw.endswith(b"\n"), "нет завершающего перевода строки")
        json.loads(raw.decode("utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
