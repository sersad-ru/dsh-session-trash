#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Генератор синтетического DSH_HOME для тестов dsh-session-prune.

Кодирование имён каталогов (``encode_segment``/``project_key``) реализовано
здесь независимым портом из DSH: если бы фикстура импортировала проверяемый
скрипт, ошибка в кодировании маскировалась бы с обеих сторон.

Только стандартная библиотека.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path

_SAFE = re.compile(r"[A-Za-z0-9._-]")

DEFAULT_CWD = r"D:\Users\tester\Documents\deepseek-harness\default-workspace"
OTHER_CWD = r"D:\Users\tester\Documents\other-project"

SESSION_FORMAT_VERSION = 4
PROJCACHE_VERSION = 7


# --------------------------------------------------------------------------
# Кодирование имён (порт encodeSegment / projectKey из DSH)
# --------------------------------------------------------------------------

def encode_segment(raw: str) -> str:
    """Порт encodeSegment: одна безопасная единица пути на любую строку."""
    if raw == "":
        raise ValueError("empty segment")
    if raw == ".":
        return "~002E"
    if raw == "..":
        return "~002E~002E"
    data = raw.encode("utf-16-le", "surrogatepass")
    out = []
    for i in range(0, len(data), 2):
        unit = data[i] | (data[i + 1] << 8)
        ch = chr(unit)
        out.append(ch if unit < 0x80 and _SAFE.fullmatch(ch) else "~%04X" % unit)
    return "".join(out)


def project_key(cwd: str) -> str:
    """Порт projectKey: человекочитаемое имя каталога проекта (с обрезкой)."""
    if cwd == "":
        raise ValueError("empty project path")
    data = cwd.encode("utf-16-le", "surrogatepass")
    readable = ""
    separator_run = False
    for i in range(0, len(data), 2):
        unit = data[i] | (data[i + 1] << 8)
        ch = chr(unit)
        if ch in "/\\:":
            if not separator_run:
                readable += "-"
            separator_run = True
        elif unit < 0x80 and _SAFE.fullmatch(ch):
            readable += ch
            separator_run = False
        else:
            readable += "~%04X" % unit
            separator_run = False
    slug = re.sub(r"^-+", "", readable) or "root"
    return "--%s--" % slug[:251]


def has_zstd() -> bool:
    """Есть ли в этой сборке Python модуль compression.zstd (Python >= 3.14)."""
    try:
        from compression import zstd  # noqa: F401
        return True
    except ImportError:
        return False


def _zstd_two_frames(header_line: bytes, event_line: bytes) -> bytes:
    """Два отдельных кадра Zstandard: заголовок, затем событие."""
    from compression import zstd
    return zstd.compress(header_line) + zstd.compress(event_line)


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def tree_snapshot(root) -> dict:
    """Снимок дерева: относительные пути -> sha256 файлов, каталоги -> 'dir'."""
    root = Path(root)
    out = {}
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        rel = os.path.relpath(dirpath, root)
        if rel != ".":
            out[rel.replace(os.sep, "/") + "/"] = "dir"
        for name in filenames:
            p = Path(dirpath) / name
            out[os.path.relpath(p, root).replace(os.sep, "/")] = sha256_file(p)
    return out


# --------------------------------------------------------------------------
# Синтетический DSH_HOME
# --------------------------------------------------------------------------

class DshHome:
    """Строит каталог, повторяющий раскладку настоящего DSH_HOME."""

    def __init__(self, root):
        self.root = Path(root)
        self.sessions_root = self.root / "sessions"
        self.storages_root = self.root / "storages"
        self.trash = self.root / "session-trash"
        self.sessions_root.mkdir(parents=True, exist_ok=True)
        self.storages_root.mkdir(parents=True, exist_ok=True)

        self.workspaces = {}          # wid -> record
        self.order = []               # workspaceIds
        self.archived = []            # archivedSessionIds
        self.pinned = []              # pinnedSessionIds
        self.entries = {}             # sid -> {"dir", "project", "cwd", "files"}
        self.raw_workspace_text = None
        self.unit_version = 2
        self.unit_name = "workspace"
        self.global_extra = {}
        self.workspace_path = None    # переопределить путь workspace.json

    # ---- реестр workspace ----

    def add_workspace(self, path, title=None, wid=None):
        wid = wid or str(uuid.uuid4())
        name = title
        if name is None:
            name = Path(path.replace("\\", "/")).name or "root"
        self.workspaces[wid] = {
            "path": path,
            "title": name,
            "sessionIds": [],
            "createdAt": "2026-12-03T11:13:08.661Z",
            "updatedAt": "2026-12-03T11:13:08.661Z",
        }
        self.order.append(wid)
        return wid

    def workspace_for_cwd(self, cwd):
        for wid, rec in self.workspaces.items():
            if rec["path"] == cwd:
                return wid
        return self.add_workspace(cwd)

    def _workspace_json_path(self):
        if self.workspace_path is not None:
            return Path(self.workspace_path)
        return self.storages_root / "workspace.json"

    def write_workspace(self):
        """Записывает storages/workspace.json в точном формате DSH."""
        path = self._workspace_json_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.raw_workspace_text is not None:
            path.write_bytes(self.raw_workspace_text.encode("utf-8"))
            return path
        g = {"initialized": True}
        if self.order:
            g["defaultWorkspaceId"] = self.order[0]
        g["workspaceIds"] = list(self.order)
        g["archivedSessionIds"] = list(self.archived)
        g["pinnedSessionIds"] = list(self.pinned)
        g.update(self.global_extra)
        doc = {
            "unit": {"name": self.unit_name, "version": self.unit_version},
            "global": g,
            "tables": {
                "workspaces": {wid: dict(rec) for wid, rec in self.workspaces.items()},
            },
        }
        path.write_bytes((json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        return path

    def read_workspace_doc(self):
        return json.loads(self._workspace_json_path().read_text(encoding="utf-8"))

    # ---- сессии ----

    def add_session(self, sid, cwd=DEFAULT_CWD, *, archived=False, pinned=False,
                    origin=None, parent=None, is_seeded=False, generation=4,
                    compression=None, registered=True, projcache=True,
                    title=None, last_prompt_at=None, turns=None,
                    agent_preset="standard", created_at=1796303393333,
                    extra_header=None, workspace=None, event='{"type":"turn/end"}'):
        """Создаёт каталог сессии с логом и (по умолчанию) файл кэша проекций."""
        project = "_no-cwd" if cwd is None else project_key(cwd)
        sdir = self.sessions_root / project / encode_segment(sid)
        sdir.mkdir(parents=True, exist_ok=True)

        header = {"type": "session", "version": SESSION_FORMAT_VERSION, "id": sid,
                  "createdAt": created_at}
        if cwd is not None:
            header["cwd"] = cwd
        if parent is not None:
            header["parentSession"] = parent
        header["isSeeded"] = is_seeded
        if origin is not None:
            header["origin"] = origin
        header["delegationDepth"] = 0
        if agent_preset is not None:
            header["agentPreset"] = agent_preset
        if extra_header:
            header.update(extra_header)

        if compression is None:
            compression = "zstd" if has_zstd() else "none"
        base = "session.jsonl" if generation == 0 else "session.v%d.jsonl" % generation
        filename = base + (".zstd" if compression == "zstd" else "")
        header_line = (json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        event_line = (event + "\n").encode("utf-8")
        target = sdir / filename
        if compression == "zstd":
            target.write_bytes(_zstd_two_frames(header_line, event_line))
        else:
            target.write_bytes(header_line + event_line)

        if projcache:
            self.add_projcache(sid, title=title, last_prompt_at=last_prompt_at,
                               turns=turns, cwd=cwd, created_at=created_at,
                               is_seeded=is_seeded)

        if registered:
            wid = workspace
            if wid is None and cwd is not None:
                wid = self.workspace_for_cwd(cwd)
            if wid is not None:
                self.workspaces[wid]["sessionIds"].append(sid)
        if archived:
            self.archived.append(sid)
        if pinned:
            self.pinned.append(sid)
        self.entries[sid] = {"dir": sdir, "project": project, "cwd": cwd, "files": [filename]}
        return sdir

    def session_dir(self, sid):
        return self.entries[sid]["dir"]

    def remove_session_dir(self, sid):
        import shutil
        shutil.rmtree(self.entries[sid]["dir"])

    # ---- кэш проекций ----

    def projcache_path(self, sid):
        return self.storages_root / "session_projcache" / "sessions" / (sid + ".json")

    def add_projcache(self, sid, *, title=None, last_prompt_at=None, turns=None,
                      version=PROJCACHE_VERSION, cwd=None, created_at=None,
                      is_seeded=False, rows_extra=None, raw_text=None):
        path = self.projcache_path(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        if raw_text is not None:
            path.write_bytes(raw_text.encode("utf-8"))
            return path
        if last_prompt_at is None:
            last_prompt_at = created_at if created_at is not None else 1796303393333
        if turns is None:
            turns = 1
        rows = {}
        if title is not None:
            rows["title"] = {"ver": 1, "seq": 315, "val": title}
        rows["sessionStats"] = {"ver": 1, "seq": 315, "val": {"turns": turns}}
        rows["sessionListMetadata"] = {"ver": 1, "seq": 315,
                                       "val": {"blank": False, "lastPromptAt": last_prompt_at}}
        if rows_extra:
            rows.update(rows_extra)
        doc = {"version": version,
               "record": {"identity": {"formatVersion": SESSION_FORMAT_VERSION,
                                       "createdAt": created_at, "cwd": cwd,
                                       "isSeeded": is_seeded},
                          "rows": rows}}
        path.write_bytes((json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        return path

    # ---- расписания, метки, spill ----

    def write_schedule(self, tasks, version=2, raw_text=None):
        path = self.storages_root / "schedule.json"
        if raw_text is not None:
            path.write_bytes(raw_text.encode("utf-8"))
            return path
        doc = {"unit": {"name": "schedule", "version": version},
               "global": None, "tables": {"tasks": tasks}}
        path.write_bytes((json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        return path

    def session_task(self, task_id, sid, status="active"):
        return {task_id: {"record": {"id": task_id}, "target": {"kind": "session", "sessionId": sid},
                          "involvedSessionIds": [sid], "status": status}}

    def write_marks(self, marks, schema=1, raw_text=None):
        path = self.trash / "marks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if raw_text is not None:
            path.write_bytes(raw_text.encode("utf-8"))
            return path
        doc = {"schema": schema, "updatedAt": "2026-12-06T14:00:00.000Z", "marks": marks}
        path.write_bytes((json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        return path

    def read_marks(self):
        return json.loads((self.trash / "marks.json").read_text(encoding="utf-8"))

    def mark(self, sid, *, title=None, cwd=None, size_bytes=0, descendants=None):
        entry = self.entries.get(sid)
        if entry is None:
            raise KeyError(sid)
        return {"markedAt": "2026-12-06T14:00:00.000Z",
                "title": title, "cwd": cwd if cwd is not None else entry["cwd"],
                "sizeBytes": size_bytes, "descendants": descendants or []}

    def add_spill(self, sid, temp_root):
        """Каталог spill-файлов сессии: <temp_root>/dsh-spill-XXXXXX/session-<h>."""
        h = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:12]
        root = Path(temp_root) / "dsh-spill-Ab12Cd"
        target = root / ("session-" + h)
        target.mkdir(parents=True, exist_ok=True)
        (target / "blob.txt").write_text("spill", encoding="utf-8")
        return target

    # ---- вложения (attachments/v1) ----

    def add_attachment_object(self, content, *, kind="objects"):
        """Положить объект вложения и вернуть его sha256.

        Раскладка DSH: <kind>/<2 hex>/<sha256>. Для `files` дополнительно
        создаётся жёсткая ссылка с заданным именем.
        """
        data = content if isinstance(content, bytes) else content.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        target = self.root / "attachments" / "v1" / kind / digest[:2] / digest
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return digest

    def add_attachment_alias(self, digest, name, *, kind="file-objects"):
        """Жёсткая ссылка files/<pp>/<sha256>/<имя> на объект."""
        source = self.root / "attachments" / "v1" / kind / digest[:2] / digest
        target = self.root / "attachments" / "v1" / "files" / digest[:2] / digest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, target)
        except OSError:
            target.write_bytes(source.read_bytes())
        return target

    def attachment_object_path(self, digest, *, kind="objects"):
        return self.root / "attachments" / "v1" / kind / digest[:2] / digest

    def add_attachment_ref_to_log(self, sid, digest, *, event="tool/result"):
        """Дописать в лог сессии строку со ссылкой на вложение."""
        session_dir = self.session_dir(sid)
        log = next(p for p in session_dir.iterdir() if p.name.startswith("session."))
        payload = json.dumps({
            "type": event,
            "attachment": {"attachmentId": "sha256:" + digest, "mediaType": "image/png"},
        }, ensure_ascii=False).encode("utf-8") + b"\n"
        existing = log.read_bytes()
        if log.name.endswith(".zstd"):
            if not has_zstd():
                raise RuntimeError("нужен compression.zstd для записи сжатого лога")
            from compression import zstd
            with zstd.ZstdFile(log, "rb") as handle:
                plain = handle.read()
            log.write_bytes(zstd.compress(plain + payload))
        else:
            log.write_bytes(existing + payload)
        return log

    # ---- данные сторонних плагинов ----

    def write_routerai_costs(self, entries, raw_text=None):
        """Файл routerai/costs.json: ключ = id сессии."""
        path = self.root / "routerai" / "costs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if raw_text is not None:
            path.write_bytes(raw_text.encode("utf-8"))
            return path
        path.write_bytes((json.dumps(entries, indent=2, ensure_ascii=False) + "\n")
                         .encode("utf-8"))
        return path

    def read_routerai_costs(self):
        return json.loads((self.root / "routerai" / "costs.json").read_text(encoding="utf-8"))

    # ---- прочее ----

    def trash_file(self, name):
        return self.trash / name

    def runs_dir(self):
        return self.trash / "runs"

    def run_ids(self):
        d = self.runs_dir()
        if not d.exists():
            return []
        return sorted(p.name for p in d.iterdir() if p.is_dir())

    def read_manifest(self, run_id):
        return json.loads((self.runs_dir() / run_id / "manifest.json").read_text(encoding="utf-8"))

    def read_last_run(self):
        return json.loads((self.trash / "last-run.json").read_text(encoding="utf-8"))


def build_default(root, *, with_extras=False):
    """Готовый набор: одна архивная сессия, несколько обычных.

    Возвращает (DshHome, {"archived": <id>, "plain": [<id>, ...]}).
    """
    home = DshHome(root)
    plain_a = "session-11111111-1111-4111-8111-111111111111"
    plain_b = "session-22222222-2222-4222-8222-222222222222"
    archived = "session-aaaa1111-2222-4333-8444-555566667777"
    home.add_session(plain_a, title="Обычная сессия", last_prompt_at=1796300000000, turns=3)
    home.add_session(plain_b, title="Вторая обычная", last_prompt_at=1796301000000, turns=5)
    home.add_session(archived, archived=True, title="Правка протокола и замена ФИО",
                     last_prompt_at=1796303861828, turns=2)
    if with_extras:
        home.global_extra["pendingMutation"] = {"operation": "delete",
                                                "workspaceId": "ac1779b1-4102-4147-9e1c-545e36db9abf"}
        home.global_extra["unknownGlobalKey"] = {"kept": True}
        home.workspaces[home.order[0]]["unknownRecordKey"] = "сохранить"
    home.write_workspace()
    return home, {"archived": archived, "plain": [plain_a, plain_b]}
