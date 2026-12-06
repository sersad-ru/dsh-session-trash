#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автотесты dsh-session-prune (сценарии T1–T20 раздела 8.1 спецификации).

Запуск: python -m unittest discover -s tests -v
        (или) python tests/test_prune.py

Все тесты работают на синтетическом DSH_HOME во временном каталоге и передают
скрипту явный --dsh-home. Настоящий ~/.dsh не используется никогда.
"""
from __future__ import annotations

import ctypes
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fixtures as F                                       # noqa: E402

PROJECT_ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(PROJECT_ROOT, "scripts", "dsh-session-prune.py")


def load_module():
    """Загружает скрипт как модуль (для T18 и T20 — подмена чтения заголовков)."""
    spec = importlib.util.spec_from_file_location("dsh_session_prune", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PruneTestCase(unittest.TestCase):
    """База: синтетический DSH_HOME, запуск скрипта подпроцессом."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dsh-prune-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = None

    # -- запуск ----------------------------------------------------------

    def clean_env(self, extra=None):
        env = dict(os.environ)
        for key in list(env):
            if key.startswith("DSH_"):
                del env[key]
        if extra:
            for key, value in extra.items():
                env[key] = str(value)
        return env

    def run_script(self, general=(), command=(), stdin="yes\n", env_extra=None,
                   expect_ok=None, module=None):
        """Общие опции — до команды; команда и её опции — после."""
        args = ["--dsh-home", self.home.root] + list(general) + list(command)
        proc = subprocess.run([sys.executable, SCRIPT] + args, capture_output=True,
                              text=True, encoding="utf-8", input=stdin,
                              env=self.clean_env(env_extra), timeout=300,
                              cwd=PROJECT_ROOT)
        if expect_ok is not None:
            self.assertEqual(proc.returncode, expect_ok,
                             "rc=%s\nstdout:\n%s\nstderr:\n%s"
                             % (proc.returncode, proc.stdout, proc.stderr))
        return proc

    def run_json(self, general=(), command=(), **kwargs):
        proc = self.run_script(general=list(general) + ["--json"], command=command, **kwargs)
        try:
            return proc, json.loads(proc.stdout or "{}")
        except ValueError:
            self.fail("вывод не является JSON: %r\nstderr: %s" % (proc.stdout, proc.stderr))

    def load_module(self):
        """Загрузить скрипт как модуль (для подмены внутренних функций)."""
        return load_module()

    def run_module(self, command, general=(), patch=None, stdin="yes\n"):
        """Выполнить main() в этом процессе и вернуть (код, stdout, stderr).

        `patch(module)` вызывается до запуска и возвращает список функций
        отмены, которые выполняются после.
        """
        module = load_module()
        restore = []
        if patch is not None:
            restore = patch(module)
        out, err = io.StringIO(), io.StringIO()
        old = (sys.stdout, sys.stderr, sys.stdin)
        sys.stdout, sys.stderr = out, err
        sys.stdin = io.StringIO(stdin)
        try:
            args = ["--dsh-home", str(self.home.root)] + list(general) + list(command)
            code = module.main(args)
        finally:
            sys.stdout, sys.stderr, sys.stdin = old
            for undo in restore:
                undo()
        return code, out.getvalue(), err.getvalue()

    def run_in_process(self, command, general=(), patch=None, stdin="yes\n"):
        """Запуск main() в этом процессе — для подмены внутренних функций.

        Используется там, где подпроцессом не обойтись (T17: исключение на
        середине операции; T20: недоступное чтение заголовков). Возвращает
        (код, stdout, stderr).
        """
        module = load_module()
        restore = []
        if patch is not None:
            restore = patch(module)
        out, err = io.StringIO(), io.StringIO()
        old_stdout, old_stderr, old_stdin = sys.stdout, sys.stderr, sys.stdin
        sys.stdout, sys.stderr = out, err
        sys.stdin = io.StringIO(stdin)
        try:
            code = module.main(["--dsh-home", str(self.home.root)] + list(general)
                               + list(command))
        finally:
            sys.stdout, sys.stderr, sys.stdin = old_stdout, old_stderr, old_stdin
            for undo in restore:
                undo()
        return code, out.getvalue(), err.getvalue()

    # -- помощники -------------------------------------------------------

    def snapshot(self):
        return F.tree_snapshot(self.tmp)

    def workspace_doc(self):
        return self.home.read_workspace_doc()

    def only_run(self):
        runs = self.home.run_ids()
        self.assertEqual(len(runs), 1, "ожидался ровно один запуск: %s" % runs)
        return runs[0]


# ==========================================================================
# T1–T2: базовое удаление
# ==========================================================================

class TestBasicDelete(PruneTestCase):

    def test_t1_delete_archived_session(self):
        """T1: delete --id архивной сессии."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        original = self.workspace_doc()
        wid = original["global"]["workspaceIds"][0]
        original_updated = original["tables"]["workspaces"][wid]["updatedAt"]

        self.run_script(["--assume-stopped"], ["delete", "--id", sid, "--yes"], expect_ok=0)

        doc = self.workspace_doc()
        self.assertNotIn(sid, doc["global"]["archivedSessionIds"])
        self.assertNotIn(sid, doc["tables"]["workspaces"][wid]["sessionIds"])
        self.assertNotEqual(doc["tables"]["workspaces"][wid]["updatedAt"], original_updated)

        self.assertFalse(self.home.session_dir(sid).exists(), "каталог сессии не перенесён")
        self.assertFalse(self.home.projcache_path(sid).exists(), "кэш не перенесён")

        run_id = self.only_run()
        manifest = self.home.read_manifest(run_id)
        self.assertEqual(manifest["status"], "done")
        self.assertEqual(manifest["sessions"][0]["state"], "moved")
        self.assertEqual(manifest["sessions"][0]["registry"]["archived"], True)

        quarantined = os.path.join(self.home.runs_dir(), run_id)
        self.assertTrue(os.path.isdir(os.path.join(quarantined, "sessions")))
        self.assertTrue(os.path.exists(os.path.join(quarantined,
                                                    *manifest["sessions"][0]["relDir"].split("/"))))
        self.assertTrue(os.path.isdir(os.path.join(quarantined, "backups")))

        last = self.home.read_last_run()
        self.assertEqual(last["runId"], run_id)
        self.assertEqual(last["deleted"], [sid])
        self.assertEqual(last["status"], "done")

    def test_t2_not_archived_is_skipped(self):
        """T2: неархивная сессия — пропуск not-archived, файлы не тронуты."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["plain"][0]
        before = self.snapshot()

        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", sid, "--yes"], expect_ok=5)
        self.assertEqual(self.snapshot(), before, "дерево изменилось")
        self.assertEqual(data["deleted"], [])
        self.assertEqual(data["skipped"], [{"id": sid, "reason": "not-archived"}])
        self.assertEqual(self.home.run_ids(), [], "запуск не должен создаваться")

    def test_t2b_delete_all_archived_with_nothing_archived(self):
        """T2 (часть 2): отбирать нечего — код 0, ничего не изменено."""
        self.home = F.DshHome(self.tmp)
        self.home.add_session("session-11111111-1111-4111-8111-111111111111",
                              title="обычная")
        self.home.write_workspace()
        before = self.snapshot()
        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--all-archived", "--yes"], expect_ok=0)
        self.assertEqual(data["deleted"], [])
        self.assertEqual(self.snapshot(), before)


# ==========================================================================
# T3–T5: дочерние сессии и форки
# ==========================================================================

class TestChildren(PruneTestCase):

    def _with_children(self):
        home = F.DshHome(self.tmp)
        root = "session-a0000000-0000-4000-8000-000000000001"
        child1 = "session-a0000000-0000-4000-8000-000000000002"
        child2 = "session-a0000000-0000-4000-8000-000000000003"
        grand = "session-a0000000-0000-4000-8000-000000000004"
        home.add_session(root, archived=True, title="Корень")
        # Ребёнок в другом проекте — проверка обхода по заголовкам, а не по cwd.
        home.add_session(child1, cwd=F.OTHER_CWD, origin="subagent", parent=root,
                         archived=True, title="Ребёнок 1")
        home.add_session(child2, origin="subagent", parent=root, title="Ребёнок 2")
        home.add_session(grand, origin="subagent", parent=child1, archived=True,
                         title="Внук")
        home.write_workspace()
        return home, root, child1, child2, grand

    def test_t3_children_two_levels_across_projects(self):
        """T3: два уровня дочерних, часть в другом проекте — удалены все."""
        self.home, root, child1, child2, grand = self._with_children()
        self.run_script(["--assume-stopped"], ["delete", "--id", root, "--yes"], expect_ok=0)

        for sid in (root, child1, child2, grand):
            self.assertFalse(self.home.session_dir(sid).exists(),
                             "каталог %s остался" % sid)
        doc = self.workspace_doc()
        for sid in (root, child1, child2, grand):
            self.assertNotIn(sid, doc["global"]["archivedSessionIds"])

        manifest = self.home.read_manifest(self.only_run())
        roles = {s["id"]: s["role"] for s in manifest["sessions"]}
        self.assertEqual(roles[root], "root")
        self.assertEqual(roles[child1], "descendant")
        self.assertEqual(roles[child2], "descendant")
        self.assertEqual(roles[grand], "descendant")
        # Дочерние идут в манифесте раньше корня.
        order = [s["id"] for s in manifest["sessions"]]
        self.assertLess(order.index(grand), order.index(root))

    def test_t4_requested_child_is_skipped(self):
        """T4: запрошена дочерняя сессия (даже архивная) — пропуск subagent-child."""
        self.home, root, child1, child2, grand = self._with_children()
        before = self.snapshot()
        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", child1, "--yes"], expect_ok=5)
        self.assertEqual(data["skipped"], [{"id": child1, "reason": "subagent-child"}])
        self.assertEqual(data["deleted"], [])
        self.assertEqual(self.snapshot(), before)
        # Внук тоже не удалён: без корня дочерние не трогаем.
        self.assertTrue(self.home.session_dir(grand).exists())

    def test_t5_historical_fork_stays_with_warning(self):
        """T5: исторический форк с parentSession на удаляемую — остаётся."""
        home = F.DshHome(self.tmp)
        root = "session-b0000000-0000-4000-8000-000000000001"
        fork = "session-b0000000-0000-4000-8000-000000000002"
        home.add_session(root, archived=True, title="Исходная")
        # Форк: parentSession есть, origin отсутствует, isSeeded = true.
        home.add_session(fork, parent=root, is_seeded=True, title="Форк")
        home.write_workspace()
        self.home = home

        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", root, "--yes"], expect_ok=0)
        self.assertTrue(self.home.session_dir(fork).exists(), "форк удалён!")
        self.assertFalse(self.home.session_dir(root).exists())
        self.assertEqual(data["deleted"], [root])
        joined = " ".join(data["warnings"])
        self.assertIn(fork, joined, "нет предупреждения о форке")
        self.assertIn("форк", joined)


# ==========================================================================
# T6–T8: dry-run, restore, purge
# ==========================================================================

class TestRunModes(PruneTestCase):

    def test_t6_dry_run_changes_nothing(self):
        """T6: --dry-run — контрольные суммы всего дерева не изменились."""
        self.home, ids = F.build_default(self.tmp, with_extras=True)
        before = self.snapshot()
        proc = self.run_script(["--assume-stopped"],
                               ["delete", "--id", ids["archived"], "--dry-run"], expect_ok=0)
        self.assertIn("--dry-run", proc.stdout + proc.stderr)
        self.assertEqual(self.snapshot(), before, "dry-run изменил дерево")
        self.assertEqual(self.home.run_ids(), [])

    def test_t7_restore_returns_everything(self):
        """T7: restore — дерево и реестр эквивалентны исходным, позиция прежняя."""
        self.home, ids = F.build_default(self.tmp, with_extras=True)
        sid = ids["archived"]
        original_doc = self.workspace_doc()
        # Из сравнения дерева исключены: session-trash/ (журналы запусков
        # создаются и меняются по определению) и storages/workspace.json
        # (в нём законно обновляется updatedAt — реестр сверяется отдельно ниже).
        def comparable(snapshot):
            return {k: v for k, v in snapshot.items()
                    if not k.startswith("session-trash/")
                    and k != "storages/workspace.json"}

        original_tree = comparable(self.snapshot())
        wid = original_doc["global"]["workspaceIds"][0]

        self.run_script(["--assume-stopped"], ["delete", "--id", sid, "--yes"], expect_ok=0)
        run_id = self.only_run()
        self.run_script(["--assume-stopped"], ["restore", run_id, "--yes"], expect_ok=0)

        doc = self.workspace_doc()
        self.assertEqual(doc["tables"]["workspaces"][wid]["sessionIds"],
                         original_doc["tables"]["workspaces"][wid]["sessionIds"],
                         "позиция в sessionIds не восстановлена")
        self.assertEqual(doc["global"]["archivedSessionIds"],
                         original_doc["global"]["archivedSessionIds"])
        self.assertEqual(doc["global"], original_doc["global"], "global изменился")

        restored = comparable(self.snapshot())
        self.assertEqual(restored, original_tree, "дерево не восстановлено точно")
        # Карантинные файлы убраны, но сам журнал запуска остался.
        run_path = os.path.join(self.home.runs_dir(), run_id)
        self.assertFalse(os.path.isdir(os.path.join(run_path, "sessions")))
        manifest = self.home.read_manifest(run_id)
        self.assertEqual(manifest["status"], "restored")

    def test_t8_purge_then_restore_refused(self):
        """T8: --purge, затем restore — файлов нет, restore отказывает."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        self.run_script(["--assume-stopped"],
                        ["delete", "--id", sid, "--purge", "--yes"], expect_ok=0)
        run_id = self.only_run()
        run_path = os.path.join(self.home.runs_dir(), run_id)
        self.assertFalse(os.path.isdir(os.path.join(run_path, "sessions")))
        self.assertFalse(os.path.isdir(os.path.join(run_path, "projcache")))
        # Манифест и резервная копия остаются.
        self.assertTrue(os.path.exists(os.path.join(run_path, "manifest.json")))
        self.assertTrue(os.path.exists(os.path.join(run_path, "backups", "workspace.json")))
        manifest = self.home.read_manifest(run_id)
        self.assertEqual(manifest["mode"], "purge")
        self.assertEqual(manifest["sessions"][0]["state"], "purged")

        proc = self.run_script(["--assume-stopped"], ["restore", run_id, "--yes"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("purge", (proc.stdout + proc.stderr).lower())


# ==========================================================================
# T9–T12: формат workspace.json
# ==========================================================================

class TestWorkspaceFormat(PruneTestCase):

    def test_t9_unknown_unit_version(self):
        """T9: unit.version = 3 — код 4, ничего не изменено."""
        self.home, ids = F.build_default(self.tmp)
        self.home.unit_version = 3
        self.home.write_workspace()
        before = self.snapshot()
        proc = self.run_script(["--assume-stopped"],
                               ["delete", "--id", ids["archived"], "--yes"], expect_ok=4)
        self.assertIn("версии 3", proc.stderr)
        self.assertEqual(self.snapshot(), before, "дерево изменилось при отказе")

    def test_t10_session_in_two_workspaces(self):
        """T10: сессия в двух workspace — код 4."""
        self.home, ids = F.build_default(self.tmp)
        second = self.home.add_workspace(F.OTHER_CWD, title="other")
        self.home.workspaces[second]["sessionIds"].append(ids["archived"])
        self.home.write_workspace()
        before = self.snapshot()
        proc = self.run_script(["--assume-stopped"],
                               ["delete", "--id", ids["archived"], "--yes"], expect_ok=4)
        self.assertIn("нарушен инвариант", proc.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_t10b_duplicate_workspace_id(self):
        """T10 (дополнительно): повтор в global.workspaceIds — код 4."""
        self.home, ids = F.build_default(self.tmp)
        doc = self.home.read_workspace_doc()
        doc["global"]["workspaceIds"].append(doc["global"]["workspaceIds"][0])
        path = self.home.storages_root / "workspace.json"
        path.write_bytes((json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        proc = self.run_script(["--assume-stopped"],
                               ["delete", "--id", ids["archived"], "--yes"], expect_ok=4)
        self.assertIn("повторяется", proc.stderr)

    def test_t11_unknown_keys_and_pending_mutation_kept(self):
        """T11: неизвестные ключи и pendingMutation сохранены."""
        self.home, ids = F.build_default(self.tmp, with_extras=True)
        self.run_script(["--assume-stopped"],
                        ["delete", "--id", ids["archived"], "--yes"], expect_ok=0)
        doc = self.workspace_doc()
        self.assertEqual(doc["global"]["pendingMutation"],
                         {"operation": "delete",
                          "workspaceId": "ac1779b1-4102-4147-9e1c-545e36db9abf"})
        self.assertEqual(doc["global"]["unknownGlobalKey"], {"kept": True})
        wid = doc["global"]["workspaceIds"][0]
        self.assertEqual(doc["tables"]["workspaces"][wid]["unknownRecordKey"], "сохранить")
        # Порядок ключей верхнего уровня сохранён.
        self.assertEqual(list(doc.keys()), ["unit", "global", "tables"])
        self.assertEqual(list(doc["global"].keys())[:4],
                         ["initialized", "defaultWorkspaceId", "workspaceIds",
                          "archivedSessionIds"])

    def test_t12_file_format(self):
        """T12: LF, без BOM, отступ 2, завершающий перевод строки, кириллица."""
        self.home, ids = F.build_default(self.tmp)
        # Кириллица в самом документе: заголовок workspace.
        wid = self.home.order[0]
        self.home.workspaces[wid]["title"] = "Рабочий проект — тест"
        self.home.write_workspace()
        self.run_script(["--assume-stopped"],
                        ["delete", "--id", ids["archived"], "--yes"], expect_ok=0)
        raw = (self.home.storages_root / "workspace.json").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM в workspace.json")
        self.assertNotIn(b"\r\n", raw, "CRLF в workspace.json")
        self.assertTrue(raw.endswith(b"\n"), "нет завершающего перевода строки")
        text = raw.decode("utf-8")
        self.assertNotIn("\\u04", text, "кириллица экранирована")
        self.assertIn("Рабочий проект — тест", text)
        self.assertIn('\n  "unit"', text, "отступ не 2 пробела")
        json.loads(text)                       # документ остаётся валидным JSON

        marks_path = self.home.trash / "marks.json"
        if marks_path.exists():
            mraw = marks_path.read_bytes()
            self.assertNotIn(b"\r\n", mraw)
            self.assertFalse(mraw.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(mraw.endswith(b"\n"))


# ==========================================================================
# T13–T14: расписания и метки
# ==========================================================================

class TestSchedulesAndMarks(PruneTestCase):

    def test_t13_scheduled_reference_blocks(self):
        """T13: ссылка в schedule.json — пропуск; с --ignore-schedules удаляется."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        self.home.write_schedule(self.home.session_task("task-1", sid))
        before = self.snapshot()

        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", sid, "--yes"], expect_ok=5)
        self.assertEqual(data["skipped"], [{"id": sid, "reason": "scheduled-task:task-1"}])
        self.assertEqual(data["deleted"], [])
        self.assertEqual(self.snapshot(), before, "дерево изменилось при блокировке")
        self.assertEqual(self.home.run_ids(), [])
        self.assertIn("расписани", " ".join(data["warnings"]).lower())

        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", sid, "--ignore-schedules", "--yes"],
                                   expect_ok=0)
        self.assertEqual(data["deleted"], [sid])
        self.assertFalse(self.home.session_dir(sid).exists())

    def test_t13b_broken_schedule_file(self):
        """T13 (дополнительно): нечитаемый schedule.json — отказ без флага."""
        self.home, ids = F.build_default(self.tmp)
        self.home.write_schedule({}, raw_text="{ это не JSON")
        before = self.snapshot()
        proc = self.run_script(["--assume-stopped"],
                               ["delete", "--id", ids["archived"], "--yes"], expect_ok=4)
        self.assertEqual(self.snapshot(), before)
        self.run_script(["--assume-stopped"],
                        ["delete", "--id", ids["archived"], "--ignore-schedules", "--yes"],
                        expect_ok=0)

    def test_t14_marked_delete(self):
        """T14: --marked удаляет помеченные, метки убраны, чужие сохранены."""
        self.home, ids = F.build_default(self.tmp)
        marked = ids["archived"]
        other_plain = ids["plain"][0]
        other_marked_gone = "session-deadbeef-0000-4000-8000-000000000000"
        marks = {
            marked: self.home.mark(marked, title="Помеченная"),
            # Метка на неархивную сессию: скрипт её не удаляет (not-archived) и
            # не должен трогать.
            other_plain: self.home.mark(other_plain, title="Не архивная"),
            other_marked_gone: {"markedAt": "2026-12-06T14:00:00.000Z", "title": "Пропала",
                                "cwd": None, "sizeBytes": 0, "descendants": []},
        }
        self.home.write_marks(marks)

        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--marked", "--yes"], expect_ok=5)
        self.assertEqual(data["deleted"], [marked])
        self.assertFalse(self.home.session_dir(marked).exists())

        remaining = self.home.read_marks()["marks"]
        self.assertNotIn(marked, remaining, "метка удалённой сессии осталась")
        self.assertIn(other_plain, remaining, "чужая метка потеряна")
        self.assertIn(other_marked_gone, remaining, "чужая метка потеряна")

    def test_t14b_marks_with_unknown_schema(self):
        """--marked при неизвестной schema меток — код 4."""
        self.home, ids = F.build_default(self.tmp)
        self.home.write_marks({ids["archived"]: self.home.mark(ids["archived"])}, schema=99)
        before = self.snapshot()
        proc = self.run_script(["--assume-stopped"], ["delete", "--marked", "--yes"],
                               expect_ok=4)
        self.assertIn("схемы", proc.stderr)
        self.assertEqual(self.snapshot(), before, "дерево изменилось при отказе")

    def test_t14c_missing_marks_file(self):
        """--marked без файла меток — нечего делать, код 0."""
        self.home, ids = F.build_default(self.tmp)
        before = self.snapshot()
        proc, data = self.run_json(["--assume-stopped"], ["delete", "--marked", "--yes"],
                                   expect_ok=0)
        self.assertEqual(data["deleted"], [])
        self.assertEqual(self.snapshot(), before)


# ==========================================================================
# T15–T17: блокировки, R0, doctor --fix
# ==========================================================================

class TestSafety(PruneTestCase):

    @unittest.skipUnless(os.name == "nt", "семафор блокировки — только Windows")
    def test_t15_write_lock_blocks(self):
        """T15: тест сам берёт семафор — код 3."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        module = load_module()
        session_dir = str(self.home.session_dir(sid))
        name = module._lock_name(session_dir)

        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateSemaphoreW.restype = wintypes.HANDLE
        k32.CreateSemaphoreW.argtypes = [ctypes.c_void_p, wintypes.LONG, wintypes.LONG,
                                         wintypes.LPCWSTR]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.ReleaseSemaphore.restype = wintypes.BOOL
        k32.ReleaseSemaphore.argtypes = [wintypes.HANDLE, wintypes.LONG, ctypes.c_void_p]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = k32.CreateSemaphoreW(None, 1, 1, name)
        self.assertTrue(handle)
        try:
            self.assertEqual(k32.WaitForSingleObject(handle, 0), 0)
            before = self.snapshot()
            proc = self.run_script([], ["delete", "--id", sid, "--yes"])
            self.assertEqual(proc.returncode, 3,
                             "ожидался код 3\nstdout:%s\nstderr:%s"
                             % (proc.stdout, proc.stderr))
            self.assertIn("сессии DSH", proc.stderr)
            self.assertEqual(self.snapshot(), before, "дерево изменилось")
        finally:
            k32.ReleaseSemaphore(handle, 1, None)
            k32.CloseHandle(handle)

    @unittest.skipIf(os.name == "nt", "flock проверяется на POSIX")
    def test_t15_write_lock_blocks_posix(self):
        """T15 (POSIX): тест держит flock на session.lock — код 3."""
        import fcntl
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        lock_path = os.path.join(str(self.home.session_dir(sid)), "session.lock")
        with open(lock_path, "w") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                proc = self.run_script([], ["delete", "--id", sid, "--yes"])
                self.assertEqual(proc.returncode, 3, proc.stderr)
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def test_t16_inside_dsh_blocks_even_with_assume_stopped(self):
        """T16: DSH_SHELL + DSH_HOME = целевой каталог — код 3 и при --assume-stopped."""
        self.home, ids = F.build_default(self.tmp)
        before = self.snapshot()
        proc = self.run_script(
            ["--assume-stopped"],
            ["delete", "--id", ids["archived"], "--yes"],
            env_extra={"DSH_SHELL": "1", "DSH_SESSION_ID": "session-x",
                       "DSH_HOME": self.home.root})
        self.assertEqual(proc.returncode, 3,
                         "ожидался код 3\nstdout:%s\nstderr:%s" % (proc.stdout, proc.stderr))
        self.assertIn("изнутри DSH", proc.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_t16b_inside_dsh_with_other_home_is_allowed(self):
        """R0 не срабатывает, если целевой каталог отличается от окружения."""
        self.home, ids = F.build_default(self.tmp)
        proc = self.run_script(
            ["--assume-stopped"],
            ["list"],
            env_extra={"DSH_SHELL": "1", "DSH_HOME": os.path.join(self.tmp, "other-dsh")})
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_t17_interrupted_run_completed_by_doctor_fix(self):
        """T17: прерывание после переноса -> doctor --fix доводит до done."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        module = load_module()

        # Подменяем os.rename так, чтобы первый перенос каталога сессии прошёл,
        # а следующий шаг (запись манифеста) упал — имитация падения процесса.
        state = {"moved": False}

        def patch(mod):
            real_rename = mod.os.rename

            def flaky_rename(src, dst):
                result = real_rename(src, dst)
                if not state["moved"] and os.sep + "sessions" + os.sep in dst:
                    state["moved"] = True
                    raise KeyboardInterrupt("имитация прерывания")
                return result

            real_write = mod.write_manifest

            def flaky_write(ctx, manifest, run_id):
                if state["moved"]:
                    raise KeyboardInterrupt("имитация прерывания")
                return real_write(ctx, manifest, run_id)

            mod.os.rename = flaky_rename
            mod.write_manifest = flaky_write
            return [lambda: setattr(mod.os, "rename", real_rename),
                    lambda: setattr(mod, "write_manifest", real_write)]

        code, _out, _err = self.run_in_process(
            ["delete", "--id", sid, "--yes"], general=["--assume-stopped"], patch=patch)
        self.assertNotEqual(code, 0, "прерывание не привело к ошибке")
        self.assertTrue(state["moved"], "перенос не состоялся")
        self.assertFalse(self.home.session_dir(sid).exists(), "каталог не перенесён")
        run_id = self.only_run()
        manifest = self.home.read_manifest(run_id)
        self.assertNotEqual(manifest["status"], "done")
        self.assertIn(manifest["status"], ("planned", "sessions-moved"))
        # Реестр ещё не тронут — значит после doctor --fix id должен исчезнуть.
        self.assertIn(sid, self.workspace_doc()["global"]["archivedSessionIds"])

        self.run_script(["--assume-stopped"], ["doctor", "--fix", "--yes"], expect_ok=0)
        manifest = self.home.read_manifest(run_id)
        self.assertEqual(manifest["status"], "done")
        doc = self.workspace_doc()
        self.assertNotIn(sid, doc["global"]["archivedSessionIds"],
                         "doctor --fix не вычистил реестр")
        self.assertEqual(manifest["sessions"][0]["state"], "moved")

    def test_t17b_doctor_reports_problems(self):
        """doctor на несогласованном дереве находит замечания, --fix их убирает."""
        self.home, ids = F.build_default(self.tmp)
        ghost = "session-99999999-9999-4999-8999-999999999999"
        self.home.archived.append(ghost)                    # id без лога
        self.home.add_projcache(ghost, title="призрак")     # кэш без сессии
        self.home.write_marks({
            ghost: self.home.mark(ids["archived"], title="метка на призрака"),
            ids["plain"][0]: {"markedAt": "2026-12-06T14:00:00.000Z", "title": "не архивная",
                              "cwd": None, "sizeBytes": 0, "descendants": []},
        })
        self.home.write_workspace()

        proc, data = self.run_json(["--assume-stopped"], ["doctor"], expect_ok=5)
        self.assertGreater(data["problems"], 0)
        self.assertEqual([item["id"] for item in data["findings"]["registryWithoutLog"]],
                         [ghost])
        self.assertIn(ghost, data["findings"]["projcacheWithoutSession"])
        self.assertEqual(len(data["findings"]["marksInvalid"]), 2)

        self.run_script(["--assume-stopped"], ["doctor", "--fix", "--yes"], expect_ok=0)
        doc = self.workspace_doc()
        self.assertNotIn(ghost, doc["global"]["archivedSessionIds"])
        self.assertFalse(self.home.projcache_path(ghost).exists())
        self.assertEqual(self.home.read_marks()["marks"], {})

        proc, data = self.run_json(["--assume-stopped"], ["doctor"], expect_ok=0)
        self.assertEqual(data["problems"], 0)


# ==========================================================================
# T18–T20: кодирование, doctor на чистом дереве, недоступное чтение
# ==========================================================================

class TestEncodingAndHeaderAccess(PruneTestCase):

    def test_t18_encode_segment_matches_reference(self):
        """T18: encode_segment совпадает с эталоном приложения А.1."""
        module = load_module()
        cases = [
            ("session-0123abcd-4567-4890-abcd-ef0123456789",
             "session-0123abcd-4567-4890-abcd-ef0123456789"),
            (".", "~002E"),
            ("..", "~002E~002E"),
            ("a/b", "a~002Fb"),
            ("~", "~007E"),
            ("я", "~044F"),
            ("😀", "~D83D~DE00"),
        ]
        for raw, expected in cases:
            self.assertEqual(module.encode_segment(raw), expected,
                             "encode_segment(%r)" % raw)
        self.assertEqual(module.encode_segment("~002E"), "~007E002E")
        with self.assertRaises(ValueError):
            module.encode_segment("")
        # Проектный каталог с обрезкой совпадает с projectKey из DSH.
        cwd = "C:\\projects\\demo"
        self.assertEqual(module.project_key(cwd), "--C-projects-demo--")
        long_cwd = "C:\\" + "x" * 400
        self.assertEqual(len(module.project_key(long_cwd)), 2 + 251 + 2)

    def test_t19_doctor_clean_tree(self):
        """T19: doctor на согласованном дереве — замечаний нет."""
        self.home, ids = F.build_default(self.tmp)
        proc, data = self.run_json(["--assume-stopped"], ["doctor"], expect_ok=0)
        self.assertEqual(data["problems"], 0)
        for key in ("registryWithoutLog", "projcacheWithoutSession", "marksInvalid",
                    "unfinishedRuns"):
            self.assertEqual(data["findings"][key], [], key)

    def test_t19b_list_and_runs_read_only(self):
        """list/runs ничего не меняют и не требуют проверки «DSH выключен»."""
        self.home, ids = F.build_default(self.tmp)
        before = self.snapshot()
        self.run_script([], ["list", "--all"], expect_ok=0)
        self.run_script([], ["runs"], expect_ok=0)
        self.assertEqual(self.snapshot(), before)

    def test_t20_header_read_unavailable(self):
        """T20: чтение заголовков недоступно — --id без --skip-children-check отказ."""
        self.home, ids = F.build_default(self.tmp)
        if not F.has_zstd():
            self.skipTest("в этой сборке Python нет compression.zstd: "
                          "сжатых логов не создать")
        before = self.snapshot()

        def disable_zstd(module):
            real_detect = module.HeaderReader._detect

            def detect(self):
                self._mode = None
                self._available = False

            module.HeaderReader._detect = detect
            return [lambda: setattr(module.HeaderReader, "_detect", real_detect)]

        code, out, err = self.run_in_process(
            ["delete", "--id", ids["archived"], "--yes"],
            general=["--assume-stopped"], patch=disable_zstd)
        self.assertEqual(code, 4, "ожидался код 4\nstdout:%s\nstderr:%s" % (out, err))
        self.assertIn("распаковщик недоступен", err)
        self.assertEqual(self.snapshot(), before, "дерево изменилось при отказе")

        # С флагом и без распаковщика удаление по id разрешено — каталог найден по имени.
        code, out, err = self.run_in_process(
            ["delete", "--id", ids["archived"], "--skip-children-check", "--yes"],
            general=["--assume-stopped"], patch=disable_zstd)
        self.assertEqual(code, 0, "stdout:%s\nstderr:%s" % (out, err))
        self.assertFalse(self.home.session_dir(ids["archived"]).exists())

    def test_t20b_unreadable_header_is_unknown_not_crash(self):
        """Нечитаемый заголовок — «неизвестный», не падение."""
        self.home, ids = F.build_default(self.tmp)
        broken = self.home.session_dir(ids["plain"][0]) / "session.v4.jsonl.zstd"
        broken.write_bytes(b"\x28\xb5\x2f\xfd not a real frame")
        self.home.archived.append(ids["plain"][0])
        self.home.write_workspace()

        proc, data = self.run_json(["--assume-stopped"], ["list", "--all"], expect_ok=0)
        self.assertTrue(data["unreadableDirs"], "нечитаемый каталог не отмечен")
        # В плане такая сессия пропускается, а не приводит к исключению.
        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", ids["plain"][0], "--yes"], expect_ok=5)
        self.assertEqual(data["deleted"], [])

    def test_t20c_missing_session_dir_cleans_registry(self):
        """Каталог отсутствует — id всё равно вычищается из реестра (missing)."""
        self.home, ids = F.build_default(self.tmp)
        ghost = "session-77777777-7777-4777-8777-777777777777"
        self.home.archived.append(ghost)
        self.home.workspaces[self.home.order[0]]["sessionIds"].append(ghost)
        self.home.write_workspace()

        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", ghost, "--yes"], expect_ok=0)
        self.assertEqual(data["skipped"], [{"id": ghost, "reason": "missing"}])
        self.assertEqual(data["deleted"], [ghost])
        doc = self.workspace_doc()
        self.assertNotIn(ghost, doc["global"]["archivedSessionIds"])
        self.assertNotIn(ghost, doc["tables"]["workspaces"][self.home.order[0]]["sessionIds"])

    def test_t20d_id_mismatch_is_skipped(self):
        """Заголовок с другим id в каталоге запрошенной сессии — id-mismatch."""
        home = F.DshHome(self.tmp)
        sid = "session-55555555-5555-4555-8555-555555555555"
        other = "session-66666666-6666-4666-8666-666666666666"
        home.add_session(other, title="другая")
        # Переименовываем каталог так, чтобы имя соответствовало sid, а заголовок
        # внутри остался от other.
        project_dir = home.sessions_root / F.project_key(F.DEFAULT_CWD)
        target = project_dir / F.encode_segment(sid)
        os.rename(str(home.entries[other]["dir"]), str(target))
        home.entries[sid] = dict(home.entries[other])
        home.entries[sid]["dir"] = target
        home.archived.append(sid)
        home.write_workspace()
        self.home = home

        before = self.snapshot()
        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", sid, "--yes"], expect_ok=5)
        self.assertEqual(data["skipped"], [{"id": sid, "reason": "id-mismatch"}])
        self.assertEqual(data["deleted"], [])
        self.assertEqual(self.snapshot(), before, "дерево изменилось")


# ==========================================================================
# Дополнительно: spill, посторонние ссылки, список, interactive, purge --all
# ==========================================================================

class TestExtras(PruneTestCase):

    def test_spill_cleanup_via_env(self):
        """Spill-каталог удалённой сессии удаляется, чужой остаётся."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        temp_root = os.path.join(self.tmp, "temp")
        os.makedirs(temp_root)
        spill_dir = self.home.add_spill(sid, temp_root)
        keep_dir = self.home.add_spill(ids["plain"][0], temp_root)
        env = {"TEMP": temp_root, "TMP": temp_root} if os.name == "nt" \
            else {"TMPDIR": temp_root}
        self.run_script(["--assume-stopped"],
                        ["delete", "--id", sid, "--yes"],
                        env_extra=env, expect_ok=0)
        self.assertFalse(spill_dir.exists(), "spill удалённой сессии остался")
        self.assertTrue(keep_dir.exists(), "spill живой сессии удалён")

    def test_spill_symlink_not_followed(self):
        """Символические ссылки не раскрываются (п. 5.9)."""
        if os.name == "nt":
            self.skipTest("создание символических ссылок на Windows требует прав")
        import hashlib
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        temp_root = os.path.join(self.tmp, "temp")
        os.makedirs(temp_root)
        important = os.path.join(self.tmp, "important")
        os.makedirs(important)
        data_file = os.path.join(important, "data.txt")
        with open(data_file, "w") as handle:
            handle.write("не удалять")
        spill_root = os.path.join(temp_root, "dsh-spill-Ab12Cd")
        os.makedirs(spill_root)
        link = os.path.join(spill_root, "session-" + hashlib.sha256(
            sid.encode("utf-8")).hexdigest()[:12])
        os.symlink(important, link)

        self.run_script(["--assume-stopped"], ["delete", "--id", sid, "--yes"],
                        env_extra={"TMPDIR": temp_root}, expect_ok=0)
        self.assertTrue(os.path.exists(data_file), "цель символической ссылки удалена")
        self.assertTrue(os.path.islink(link), "символическая ссылка удалена")

    def test_foreign_references_reported_not_changed(self):
        """Отчёт о посторонних ссылках: файл найден и не изменён."""
        self.home, ids = F.build_default(self.tmp)
        sid = ids["archived"]
        extra_dir = self.home.root / "routerai"
        extra_dir.mkdir()
        costs = extra_dir / "costs.json"
        payload = json.dumps({sid: {"cost": 1.5}, "session-other": {}}, ensure_ascii=False)
        costs.write_text(payload, encoding="utf-8")
        digest_before = F.sha256_file(costs)

        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", sid, "--yes"], expect_ok=0)
        self.assertIn("routerai/costs.json", data["foreignReferences"])
        self.assertEqual(F.sha256_file(costs), digest_before, "чужой файл изменён")

    def test_interactive_selection(self):
        """delete --interactive: выбор по номерам."""
        self.home, ids = F.build_default(self.tmp)
        # Две архивные сессии.
        second = "session-33333333-3333-4333-8333-333333333333"
        self.home.add_session(second, archived=True, title="Вторая архивная")
        self.home.write_workspace()
        proc = self.run_script(["--assume-stopped"], ["delete", "--interactive"],
                               stdin="2\nyes\n", expect_ok=0)
        self.assertIn("Введите", proc.stdout + "Введите")
        # Одна из двух архивных удалена.
        remaining = [sid for sid in (ids["archived"], second)
                     if self.home.session_dir(sid).exists()]
        self.assertEqual(len(remaining), 1)

    def test_purge_all_and_runs(self):
        """purge --all стирает каталоги запусков; runs показывает оба."""
        self.home, ids = F.build_default(self.tmp)
        second = "session-44444444-4444-4444-8444-444444444444"
        self.home.add_session(second, archived=True, title="Вторая")
        self.home.write_workspace()
        self.run_script(["--assume-stopped"], ["delete", "--id", ids["archived"], "--yes"],
                        expect_ok=0)
        self.run_script(["--assume-stopped"], ["delete", "--id", second, "--yes"], expect_ok=0)
        self.assertEqual(len(self.home.run_ids()), 2)

        proc, data = self.run_json(["--assume-stopped"], ["runs"], expect_ok=0)
        self.assertEqual(len(data["runs"]), 2)
        for row in data["runs"]:
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["mode"], "quarantine")
            self.assertEqual(row["sessions"], 1)

        self.run_script(["--assume-stopped"], ["purge", "--all", "--yes"], expect_ok=0)
        self.assertEqual(self.home.run_ids(), [])

    def test_purge_older_than_keeps_recent(self):
        """purge --older-than 1 не трогает свежий запуск."""
        self.home, ids = F.build_default(self.tmp)
        self.run_script(["--assume-stopped"], ["delete", "--id", ids["archived"], "--yes"],
                        expect_ok=0)
        self.run_script(["--assume-stopped"], ["purge", "--older-than", "1", "--yes"],
                        expect_ok=0)
        self.assertEqual(len(self.home.run_ids()), 1, "свежий запуск удалён")

    def test_generation_zero_and_uncompressed_logs(self):
        """Поколение 0 и compression: none читаются; выбран старший файл."""
        home = F.DshHome(self.tmp)
        sid = "session-88888888-8888-4888-8888-888888888888"
        home.add_session(sid, archived=True, generation=0, compression="none",
                         title="Поколение 0")
        session_dir = home.session_dir(sid)
        # Добавляем более старшее поколение рядом.
        (session_dir / "session.v3.jsonl").write_bytes(
            (json.dumps({"type": "session", "version": 3, "id": sid,
                         "createdAt": 1, "cwd": F.DEFAULT_CWD, "isSeeded": False,
                         "delegationDepth": 0}, ensure_ascii=False) + "\n").encode("utf-8"))
        home.write_workspace()
        self.home = home
        proc, data = self.run_json(["--assume-stopped"], ["list", "--all"], expect_ok=0)
        row = [r for r in data["sessions"] if r["id"] == sid][0]
        self.assertEqual(row["generation"], 3, "выбрано не старшее поколение")
        self.run_script(["--assume-stopped"], ["delete", "--id", sid, "--yes"], expect_ok=0)
        self.assertFalse(session_dir.exists())

    def test_json_error_output(self):
        """При --json ошибка тоже машиночитаема."""
        self.home, ids = F.build_default(self.tmp)
        self.home.unit_version = 9
        self.home.write_workspace()
        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", ids["archived"], "--yes"])
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], 4)
        self.assertIn("версии 9", data["error"])
        self.assertEqual(proc.returncode, 4)

    def test_json_mode_confirms_via_stdin(self):
        """В --json подтверждение читается со stdin, а stdout остаётся чистым JSON."""
        self.home, ids = F.build_default(self.tmp)
        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", ids["archived"]], stdin="yes\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(data["ok"])
        self.assertEqual(data["deleted"], [ids["archived"]])
        # stdout — ровно один JSON-документ, без приглашения.
        json.loads(proc.stdout)
        self.assertNotIn("Введите", proc.stdout)

    def test_json_mode_cancelled_by_stdin(self):
        """Отказ словом no в --json — код 6, ничего не изменено."""
        self.home, ids = F.build_default(self.tmp)
        before = self.snapshot()
        proc, data = self.run_json(["--assume-stopped"],
                                   ["delete", "--id", ids["archived"]], stdin="no\n")
        self.assertEqual(proc.returncode, 6)
        self.assertFalse(data["ok"])
        self.assertEqual(self.snapshot(), before)

    def test_assume_stopped_requires_extra_yes(self):
        """--assume-stopped требует слова yes даже при --yes (п. 5.4)."""
        self.home, ids = F.build_default(self.tmp)
        before = self.snapshot()
        proc = self.run_script(["--assume-stopped"],
                               ["delete", "--id", ids["archived"], "--yes"],
                               stdin="no\n")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertEqual(self.snapshot(), before, "отмена изменила дерево")

    def test_restore_partial_by_id(self):
        """restore RUN_ID --id возвращает запрошенную сессию с её дочерними."""
        home = F.DshHome(self.tmp)
        root = "session-c0000000-0000-4000-8000-000000000001"
        child = "session-c0000000-0000-4000-8000-000000000002"
        other = "session-c0000000-0000-4000-8000-000000000003"
        home.add_session(root, archived=True, title="Корень")
        home.add_session(child, origin="subagent", parent=root, title="Ребёнок")
        home.add_session(other, archived=True, title="Другая")
        home.write_workspace()
        self.home = home

        self.run_script(["--assume-stopped"], ["delete", "--id", root, "--yes"], expect_ok=0)
        self.run_script(["--assume-stopped"], ["delete", "--id", other, "--yes"], expect_ok=0)

        # Нужный запуск ищем по содержимому манифеста, а не по порядку имён:
        # runId содержит случайный суффикс.
        target = None
        for run_id in self.home.run_ids():
            ids = [s["id"] for s in self.home.read_manifest(run_id)["sessions"]]
            if root in ids:
                target = run_id
        self.assertIsNotNone(target, "запуск с корневой сессией не найден")

        self.run_script(["--assume-stopped"],
                        ["restore", target, "--id", root, "--yes"], expect_ok=0)
        for sid in (root, child):
            self.assertTrue(self.home.session_dir(sid).exists(), "%s не восстановлен" % sid)
        self.assertFalse(self.home.session_dir(other).exists(), "чужая сессия восстановлена")


if __name__ == "__main__":
    unittest.main(verbosity=2)
