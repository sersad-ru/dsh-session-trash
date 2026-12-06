#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dsh-session-prune — удаление сессий DeepSeek Harness при выключенном DSH.

Скрипт работает только со стандартной библиотекой (Python 3.9+) и рассчитан
на запуск из командной строки, когда DSH полностью выключен. Он переносит
выбранные архивные сессии в карантин внутри DSH_HOME, приводит
``storages/workspace.json`` и служебные файлы в согласованное состояние и
пишет журнал запуска.

Главный принцип: при любом сомнении — ничего не менять и объяснить причину.
Скрипт отказывается работать, если есть признаки запущенного DSH, если
формат данных не поддерживается или если его запустили изнутри самого DSH.

Полное описание поведения — в спецификации проекта (разделы 4–5).
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import hashlib
import json
import os
import re
import shutil
import stat as statmod
import subprocess
import sys
import tempfile
import uuid

TOOL_NAME = "dsh-session-prune"
TOOL_VERSION = "1.0.0"
SCHEMA_VERSION = 1

# Коды возврата (раздел 5.3 спецификации).
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ARGS = 2
EXIT_RUNNING = 3
EXIT_FORMAT = 4
EXIT_PARTIAL = 5
EXIT_CANCELLED = 6

# Имя файла аренды записи внутри каталога сессии (DSH).
LEASE_FILENAME = "session.lock"

# Кодирование имён каталогов.
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9._-]")
_LOG_NAME = re.compile(r"^session(?:\.v([1-9][0-9]*))?\.jsonl(\.zstd)?$")

_IS_WINDOWS = os.name == "nt"


# ==========================================================================
# Ошибки и вывод
# ==========================================================================

class PruneError(Exception):
    """Ошибка, которую скрипт объясняет пользователю и завершает с кодом."""

    code = EXIT_ERROR

    def __init__(self, message, *, detail=None):
        super().__init__(message)
        self.message = message
        self.detail = detail


class FormatError(PruneError):
    """Формат данных не поддерживается (код 4)."""
    code = EXIT_FORMAT


class DshRunningError(PruneError):
    """DSH работает или это нельзя исключить (код 3)."""
    code = EXIT_RUNNING


class PartialError(PruneError):
    """Выполнено частично: часть сессий пропущена (код 5)."""
    code = EXIT_PARTIAL


class CancelledError(PruneError):
    """Отменено пользователем (код 6)."""
    code = EXIT_CANCELLED


class Ctx:
    """Общие параметры запуска и вывод."""

    def __init__(self, args):
        self.args = args
        self.json = bool(getattr(args, "json", False))
        self.verbose = bool(getattr(args, "verbose", False))
        self.assume_stopped = bool(getattr(args, "assume_stopped", False))
        self.warnings = []
        self.dsh_home = resolve_dsh_home(getattr(args, "dsh_home", None))
        self.sessions_root = os.path.abspath(getattr(args, "sessions_root", None)
                                             or os.path.join(self.dsh_home, "sessions"))
        self.storages_root = os.path.abspath(getattr(args, "storages_root", None)
                                             or os.path.join(self.dsh_home, "storages"))
        self.trash_dir = os.path.join(self.dsh_home, "session-trash")
        self._chosen_running = None
        self._checked_running = False

    # -- вывод -----------------------------------------------------------

    def say(self, text=""):
        if not self.json:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()

    def warn(self, text):
        self.warnings.append(text)
        if self.json:
            return
        sys.stderr.write("предупреждение: " + text + "\n")
        sys.stderr.flush()

    def note(self, text):
        if self.verbose and not self.json:
            sys.stderr.write("  " + text + "\n")
            sys.stderr.flush()

    def fail(self, message, code=EXIT_ERROR):
        raise PruneError(message) if code == EXIT_ERROR else _error_with(code, message)


def _error_with(code, message):
    err = PruneError(message)
    err.code = code
    return err


# ==========================================================================
# Пути: DSH_HOME, длинные пути Windows
# ==========================================================================

def _norm_case(path):
    return os.path.normcase(path) if _IS_WINDOWS else path


def _real(path):
    """Абсолютный путь со снятием ссылок, как это делает Node path.resolve+realpath."""
    if path is None:
        return None
    try:
        return os.path.realpath(os.path.abspath(path))
    except OSError:
        return os.path.abspath(path)


def same_path(left, right):
    """Сравнение путей: realpath + нормализация регистра на Windows."""
    if left is None or right is None:
        return False
    return _norm_case(_real(left)) == _norm_case(_real(right))


def resolve_dsh_home(explicit=None):
    """Явная настройка -> $DSH_HOME (непустой) -> ~/.dsh."""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    env = os.environ.get("DSH_HOME")
    if env is not None and env.strip() != "":
        return os.path.abspath(os.path.expanduser(env.strip()))
    return os.path.abspath(os.path.join(os.path.expanduser("~"), ".dsh"))


def env_dsh_home():
    """DSH_HOME, как его видит процесс (для проверки R0)."""
    env = os.environ.get("DSH_HOME")
    if env is not None and env.strip() != "":
        return os.path.abspath(os.path.expanduser(env.strip()))
    return os.path.abspath(os.path.join(os.path.expanduser("~"), ".dsh"))


def fs_path(path):
    r"""Путь для файловых операций: на Windows с префиксом \\?\ для длинных путей.

    Имя семафора блокировки считается от пути БЕЗ префикса, поэтому этот
    хелпер применяется только на границе файловых вызовов.
    """
    if not _IS_WINDOWS:
        return path
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):           # UNC: \\server\share -> \\?\UNC\server\share
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


# ==========================================================================
# JSON: чтение и запись в точном формате DSH
# ==========================================================================

def now_iso_ms_z():
    """Канонический UTC-момент вида 2026-12-06T13:41:03.715Z."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)


def read_json(path, *, allow_bom=True):
    """Читает JSON-документ из байтов; возвращает (документ, (mtime_ns, size))."""
    try:
        with open(fs_path(path), "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        raise PruneError("не удалось прочитать %s: %s" % (path, exc))
    text = raw.decode("utf-8-sig" if allow_bom else "utf-8")
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise FormatError("%s не является корректным JSON: %s" % (path, exc))
    st = os.stat(fs_path(path))
    return doc, (st.st_mtime_ns, st.st_size)


def _escape_lone_surrogates(text):
    """Одиночные суррогаты — в \\uXXXX, как это делает JSON.stringify."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        code = ord(ch)
        if 0xD800 <= code <= 0xDBFF and i + 1 < n and 0xDC00 <= ord(text[i + 1]) <= 0xDFFF:
            out.append(ch)
            out.append(text[i + 1])
            i += 2
            continue
        if 0xD800 <= code <= 0xDFFF:
            out.append("\\u%04x" % code)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def encode_json_document(doc):
    """UTF-8 без BOM, LF, отступ 2, завершающий перевод строки, кириллица как есть."""
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return _escape_lone_surrogates(text).encode("utf-8")


def write_json_atomic(path, doc, *, race_check=None):
    """Временный файл в том же каталоге -> fsync -> проверка гонки -> os.replace."""
    data = encode_json_document(doc)
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(fs_path(directory), exist_ok=True)
    tmp = os.path.join(directory, "." + uuid.uuid4().hex + ".tmp")
    try:
        with open(fs_path(tmp), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if race_check is not None:
            race_check()
        os.replace(fs_path(tmp), fs_path(path))
    except BaseException:
        try:
            os.unlink(fs_path(tmp))
        except OSError:
            pass
        raise
    return len(data)


# ==========================================================================
# Кодирование имён (порт encodeSegment и projectKey из DSH)
# ==========================================================================

def encode_segment(raw):
    """Одна безопасная единица пути для любой строки (порт из DSH format.ts)."""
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
        out.append(ch if unit < 0x80 and _SAFE_SEGMENT.fullmatch(ch) else "~%04X" % unit)
    return "".join(out)


def project_key(cwd):
    """Человекочитаемое имя каталога проекта (порт projectKey, с обрезкой до 251)."""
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
        elif unit < 0x80 and _SAFE_SEGMENT.fullmatch(ch):
            readable += ch
            separator_run = False
        else:
            readable += "~%04X" % unit
            separator_run = False
    slug = re.sub(r"^-+", "", readable) or "root"
    return "--%s--" % slug[:251]


# ==========================================================================
# Чтение заголовка лога сессии
# ==========================================================================

HEADER_SCAN_LIMIT = 1 << 20


class HeaderReader:
    """Чтение первой JSONL-записи лога: заголовка сессии.

    Способы распаковки .zstd по убыванию приоритета: compression.zstd
    (Python >= 3.14) -> модуль zstandard -> утилита zstd -dc -> недоступно.
    """

    def __init__(self):
        self._mode = None
        self._zstd_module = None
        self._available = None

    @property
    def zstd_available(self):
        if self._available is None:
            self._detect()
        return self._available

    def _detect(self):
        try:
            from compression import zstd as _czstd
            self._mode = "compression.zstd"
            self._zstd_module = _czstd
            self._available = True
            return
        except ImportError:
            pass
        try:
            import zstandard as _zs
            self._mode = "zstandard"
            self._zstd_module = _zs
            self._available = True
            return
        except ImportError:
            pass
        if shutil.which("zstd"):
            self._mode = "cli"
            self._available = True
            return
        self._mode = None
        self._available = False

    # -- низкий уровень --------------------------------------------------

    def _read_head(self, path, size):
        with open(fs_path(path), "rb") as f:
            return f.read(size)

    def _decompress(self, data):
        if self._mode == "compression.zstd":
            reader = self._zstd_module.ZstdDecompressor()
            return reader.decompress(data, max_length=HEADER_SCAN_LIMIT)
        if self._mode == "zstandard":
            reader = self._zstd_module.ZstdDecompressor()
            return reader.decompress(data, max_output_size=HEADER_SCAN_LIMIT)
        if self._mode == "cli":
            return self._decompress_cli(data)
        raise PruneError("распаковка .zstd недоступна")

    def _decompress_cli(self, data):
        proc = subprocess.Popen(["zstd", "-dc", "-q"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            proc.stdin.write(data)
            proc.stdin.close()
            out = proc.stdout.read(HEADER_SCAN_LIMIT)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()
        return out

    # -- заголовок -------------------------------------------------------

    def read_header(self, path):
        """Заголовок сессии из файла лога, либо None, если он не читается."""
        try:
            if path.endswith(".zstd"):
                if not self.zstd_available:
                    return None
                data = self._read_head(path, 65536)
                out = self._decompress(data)
                if not out:
                    data = self._read_head(path, HEADER_SCAN_LIMIT)
                    out = self._decompress(data)
            else:
                with open(fs_path(path), "rb") as f:
                    out = f.readline(HEADER_SCAN_LIMIT)
        except (OSError, ValueError, EOFError):
            return None
        except Exception as exc:                      # noqa: BLE001 — распаковщик может бросить своё
            if isinstance(exc, PruneError):
                raise
            return None
        if not out:
            return None
        line = out.split(b"\n", 1)[0]
        try:
            header = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(header, dict) or header.get("type") != "session" \
                or not isinstance(header.get("id"), str):
            return None
        return header


# ==========================================================================
# Блокировки записи сессии
# ==========================================================================

def _lock_name(session_dir):
    r"""Имя семафора: Local\dsh-session-lock-<sha256(путь session.lock в нижнем регистре)>."""
    path = os.path.abspath(os.path.join(session_dir, LEASE_FILENAME))
    if _IS_WINDOWS:
        path = path.lower()
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()
    return "Local\\dsh-session-lock-" + digest


if _IS_WINDOWS:
    from ctypes import wintypes

    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _K32.OpenSemaphoreW.restype = wintypes.HANDLE
    _K32.OpenSemaphoreW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _K32.CreateSemaphoreW.restype = wintypes.HANDLE
    _K32.CreateSemaphoreW.argtypes = [wintypes.LPVOID, wintypes.LONG, wintypes.LONG,
                                      wintypes.LPCWSTR]
    _K32.WaitForSingleObject.restype = wintypes.DWORD
    _K32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _K32.ReleaseSemaphore.restype = wintypes.BOOL
    _K32.ReleaseSemaphore.argtypes = [wintypes.HANDLE, wintypes.LONG, wintypes.LPVOID]
    _K32.CloseHandle.restype = wintypes.BOOL
    _K32.CloseHandle.argtypes = [wintypes.HANDLE]
    _K32.CreateFileW.restype = wintypes.HANDLE
    _K32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.HANDLE]
    _K32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _K32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _K32.Process32First.restype = wintypes.BOOL
    _K32.Process32First.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _K32.Process32Next.restype = wintypes.BOOL
    _K32.Process32Next.argtypes = [wintypes.HANDLE, wintypes.LPVOID]

    SYNCHRONIZE = 0x00100000
    WAIT_OBJECT_0 = 0


class WriteLock:
    """Захваченная блокировка сессии, освобождаемая контекстным менеджером."""

    def __init__(self, handle=None, fd=None):
        self._handle = handle
        self._fd = fd

    def release(self):
        if self._handle is not None:
            _K32.ReleaseSemaphore(self._handle, 1, None)
            _K32.CloseHandle(self._handle)
            self._handle = None
        if self._fd is not None:
            try:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def is_session_write_locked(session_dir):
    """Держит ли кто-то блокировку записи этой сессии."""
    if not os.path.isdir(fs_path(session_dir)):
        return False
    if _IS_WINDOWS:
        handle = _K32.OpenSemaphoreW(SYNCHRONIZE, False, _lock_name(session_dir))
        if handle:
            _K32.CloseHandle(handle)
            return True
        return False
    lock_file = os.path.join(session_dir, LEASE_FILENAME)
    if not os.path.exists(fs_path(lock_file)):
        return False
    import fcntl
    fd = os.open(fs_path(lock_file), os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def try_acquire_write_lock(session_dir):
    """Пытается взять блокировку сессии на время операции. None — занята."""
    if _IS_WINDOWS:
        handle = _K32.CreateSemaphoreW(None, 1, 1, _lock_name(session_dir))
        if not handle:
            return None
        if _K32.WaitForSingleObject(handle, 0) == WAIT_OBJECT_0:
            return WriteLock(handle=handle)
        _K32.CloseHandle(handle)
        return None
    lock_file = os.path.join(session_dir, LEASE_FILENAME)
    if not os.path.exists(fs_path(lock_file)):
        return None
    import fcntl
    fd = os.open(fs_path(lock_file), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return WriteLock(fd=fd)


# ==========================================================================
# Проверки «DSH выключен» (R0–R3)
# ==========================================================================

def check_not_from_inside_dsh(ctx):
    """R0: запуск изнутри DSH. Обход запрещён, --assume-stopped не помогает."""
    markers = [k for k in ("DSH_SHELL", "DSH_SESSION_ID") if os.environ.get(k)]
    if not markers:
        return
    if same_path(ctx.dsh_home, env_dsh_home()):
        raise DshRunningError(
            "скрипт запущен изнутри DSH (переменные %s) и целевой каталог данных — "
            "тот же самый (%s). Это запрещено: удаление при работающем DSH повредит "
            "его состояние. Запустите скрипт из обычной консоли, после полного выхода "
            "из DSH." % (", ".join(markers), ctx.dsh_home))


def _desktop_profile_dirs():
    """Каталоги профиля Electron: Windows и macOS."""
    out = []
    if _IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        if appdata:
            out.append(os.path.join(appdata, "@deepseek-ai", "dsh-desktop"))
    elif sys.platform == "darwin":
        out.append(os.path.expanduser("~/Library/Application Support/@deepseek-ai/dsh-desktop"))
    return out


def _lockfile_held(path):
    """Занят ли файл другим процессом (Windows: эксклюзивное открытие)."""
    if _IS_WINDOWS:
        GENERIC_READ = 0x80000000
        GENERIC_WRITE = 0x40000000
        OPEN_EXISTING = 3
        INVALID = ctypes.c_void_p(-1).value
        handle = _K32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, 0, None,
                                  OPEN_EXISTING, 0x80, None)
        if handle == INVALID:
            err = ctypes.get_last_error()
            return err in (5, 32)      # ACCESS_DENIED / SHARING_VIOLATION
        _K32.CloseHandle(handle)
        return False
    return False


def check_single_desktop(ctx):
    """R2: работающий одиночный экземпляр Desktop.

    Признак — файл блокировки профиля существует И занят процессом. Оставшийся
    после падения файл отказа не даёт. На POSIX разбирается SingletonLock.
    """
    for profile in _desktop_profile_dirs():
        lock = os.path.join(profile, "lockfile")
        if os.path.exists(fs_path(lock)) and _lockfile_held(lock):
            raise DshRunningError(
                "работает Desktop-версия DSH (занят файл %s). В Desktop выберите «Выйти» "
                "в меню приложения или значка в трее: закрытие окна оставляет DSH работать "
                "в фоне." % lock)
        singleton = os.path.join(profile, "SingletonLock")
        if os.path.islink(fs_path(singleton)) and _singleton_lock_alive(singleton):
            raise DshRunningError(
                "работает Desktop-версия DSH (живая ссылка %s). Выйдите из приложения "
                "полностью." % singleton)


def _singleton_lock_alive(link):
    """Разбирает SingletonLock вида <hostname>-<pid> и проверяет живой процесс."""
    try:
        target = os.readlink(fs_path(link))
    except OSError:
        return False
    host, _, pid_text = target.rpartition("-")
    if host and host != os.uname().nodename:
        return False
    try:
        pid = int(pid_text)
    except ValueError:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _ancestor_pids():
    """Собственный pid и его предки — их нельзя считать признаком DSH."""
    pids = {os.getpid()}
    if not _IS_WINDOWS:
        pid = os.getpid()
        for _ in range(32):
            try:
                with open("/proc/%d/stat" % pid, "r") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                pid = int(fields[1])
            except (OSError, ValueError, IndexError):
                break
            if pid <= 0 or pid in pids:
                break
            pids.add(pid)
        return pids
    try:
        import ctypes.wintypes as wt
        TH32CS_SNAPPROCESS = 0x2

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                        ("th32ProcessID", wt.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                        ("th32ParentProcessID", wt.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                        ("szExeFile", ctypes.c_char * 260)]

        snap = _K32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == ctypes.c_void_p(-1).value:
            return pids
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        parents = {}
        if _K32.Process32First(snap, ctypes.byref(entry)):
            while True:
                parents[entry.th32ProcessID] = entry.th32ParentProcessID
                if not _K32.Process32Next(snap, ctypes.byref(entry)):
                    break
        _K32.CloseHandle(snap)
        pid = os.getpid()
        for _ in range(32):
            pid = parents.get(pid, 0)
            if pid <= 0 or pid in pids:
                break
            pids.add(pid)
    except Exception:                                  # noqa: BLE001 — эвристика, не критично
        pass
    return pids


def _iter_windows_processes():
    """(pid, name, commandline) через tasklist и, если выйдет, Win32_Process."""
    rows = []
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True,
                             text=True, timeout=30)
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2:
                    rows.append((int(parts[1]) if parts[1].isdigit() else 0, parts[0], ""))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        ps = ("Get-CimInstance Win32_Process | "
              "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=45)
        if out.returncode == 0 and out.stdout.strip():
            data = json.loads(out.stdout)
            if isinstance(data, dict):
                data = [data]
            for item in data:
                rows.append((int(item.get("ProcessId") or 0), item.get("Name") or "",
                             item.get("CommandLine") or ""))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return rows


def _iter_posix_processes():
    rows = []
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True,
                                 text=True, timeout=30)
            for line in out.stdout.splitlines():
                text = line.strip()
                if not text:
                    continue
                pid_text, _, command = text.partition(" ")
                rows.append((int(pid_text) if pid_text.isdigit() else 0,
                             os.path.basename(command.split(" ")[0]), command))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return rows
    proc = "/proc"
    try:
        names = os.listdir(proc)
    except OSError:
        return rows
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, "cmdline"), "rb") as f:
                raw = f.read()
        except OSError:
            continue
        command = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        rows.append((int(name), os.path.basename(command.split(" ")[0]) if command else "", command))
    return rows


def _looks_like_dsh(name, command):
    lowered = ("%s %s" % (name, command)).lower()
    if "deepseek harness" in lowered:
        return True
    if "@deepseek-ai/dsh" in lowered or "deepseek-ai\\dsh" in lowered or "deepseek-ai/dsh" in lowered:
        return True
    if re.search(r"(^|[\\/\s])dsh(\.exe|\.cmd|\.js)?(\s|$)", lowered):
        return True
    return False


def check_no_dsh_process(ctx):
    """R3 (эвристика): процессы DSH. Сбой опроса — предупреждение, не отказ."""
    own = _ancestor_pids()
    try:
        rows = _iter_windows_processes() if _IS_WINDOWS else _iter_posix_processes()
    except Exception as exc:                           # noqa: BLE001
        ctx.warn("не удалось получить список процессов: %s" % exc)
        return
    if not rows:
        ctx.warn("список процессов получить не удалось — проверка R3 пропущена")
        return
    found = sorted({pid for pid, name, command in rows
                    if pid not in own and _looks_like_dsh(name, command)})
    if found:
        raise DshRunningError(
            "обнаружены процессы DeepSeek Harness (pid: %s). Полностью выйдите из DSH: "
            "в Desktop выберите «Выйти» в меню приложения или значка в трее."
            % ", ".join(str(p) for p in found))


def ensure_dsh_stopped(ctx):
    """Полная проверка «DSH выключен» с кэшированием результата."""
    if ctx._checked_running:
        if ctx._chosen_running is not None:
            raise ctx._chosen_running
        return
    check_not_from_inside_dsh(ctx)
    errors = []
    for check in (check_no_session_locks, check_single_desktop, check_no_dsh_process):
        if check is check_single_desktop and ctx.assume_stopped:
            continue
        if check is check_no_dsh_process and ctx.assume_stopped:
            continue
        try:
            check(ctx)
        except DshRunningError as exc:
            errors.append(exc)
        except PruneError:
            raise
    ctx._checked_running = True
    if errors:
        message = "\n".join(e.message for e in errors)
        err = DshRunningError(message)
        ctx._chosen_running = err
        raise err


def check_no_session_locks(ctx):
    """R1: блокировка записи хотя бы одной сессии означает живой DSH."""
    locked = []
    for session in iter_session_dirs(ctx.sessions_root):
        if is_session_write_locked(session.path):
            locked.append(session.display_id)
    if locked:
        raise DshRunningError(
            "открыты на запись сессии DSH (%s). Это значит, что DSH работает. "
            "В Desktop выберите «Выйти» в меню приложения или значка в трее: закрытие "
            "окна оставляет DSH работать в фоне." % ", ".join(locked[:5]))


# ==========================================================================
# Инвентаризация каталога сессий
# ==========================================================================

class SessionDir:
    """Каталог одной сессии, найденный обходом sessions-root."""

    __slots__ = ("path", "project", "dir_name", "log_path", "generation", "header",
                 "header_error", "size_bytes", "mtime")

    def __init__(self, path, project, dir_name):
        self.path = path
        self.project = project
        self.dir_name = dir_name
        self.log_path = None
        self.generation = None
        self.header = None
        self.header_error = None
        self.size_bytes = 0
        self.mtime = 0.0

    @property
    def session_id(self):
        if self.header is not None:
            return self.header.get("id")
        return None

    @property
    def display_id(self):
        return self.session_id or self.dir_name

    @property
    def title(self):
        return None

    def children_of(self):
        return self.header.get("parentSession") if self.header else None


def pick_log_file(session_dir):
    """Файл старшего поколения: session.vN.jsonl[.zstd], наибольший N."""
    best = None
    try:
        names = os.listdir(fs_path(session_dir))
    except OSError:
        return None
    for name in names:
        match = _LOG_NAME.match(name)
        if match is None:
            continue
        generation = int(match.group(1)) if match.group(1) else 0
        compressed = match.group(2) is not None
        candidate = (generation, 1 if compressed else 0, name)
        if best is None or candidate > best:
            best = candidate
    if best is None:
        return None
    return os.path.join(session_dir, best[2]), best[0]


def iter_session_dirs(sessions_root):
    """Обход sessions-root: подкаталог проекта -> подкаталог сессии."""
    if not os.path.isdir(fs_path(sessions_root)):
        return
    try:
        projects = sorted(os.listdir(fs_path(sessions_root)))
    except OSError:
        return
    for project in projects:
        project_path = os.path.join(sessions_root, project)
        if not os.path.isdir(fs_path(project_path)):
            continue
        try:
            entries = sorted(os.listdir(fs_path(project_path)))
        except OSError:
            continue
        for name in entries:
            path = os.path.join(project_path, name)
            if os.path.isdir(fs_path(path)):
                yield SessionDir(path, project, name)


def dir_size(path):
    """Суммарный размер всех файлов каталога (без раскрытия ссылок)."""
    total = 0
    for root, dirs, files in os.walk(fs_path(path)):
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            if statmod.S_ISLNK(st.st_mode):
                continue
            total += st.st_size
    return total


def index_sessions(ctx, reader, *, with_headers=True):
    """Читает все каталоги сессий, их заголовки и размеры.

    Возвращает (by_id, all_dirs, duplicates). ``by_id`` содержит только сессии
    с прочитанным заголовком; ``duplicates`` — id, найденные в двух каталогах.
    """
    by_id = {}
    all_dirs = []
    duplicates = {}
    for session in iter_session_dirs(ctx.sessions_root):
        all_dirs.append(session)
        picked = pick_log_file(session.path)
        if picked is not None:
            session.log_path, session.generation = picked
            try:
                session.mtime = os.stat(fs_path(picked[0])).st_mtime
            except OSError:
                session.mtime = 0.0
        session.size_bytes = dir_size(session.path)
        if not with_headers:
            continue
        if session.log_path is None:
            session.header_error = "no-log"
            continue
        header = reader.read_header(session.log_path)
        if header is None:
            session.header_error = "unreadable" if reader.zstd_available \
                or not session.log_path.endswith(".zstd") else "no-zstd"
            continue
        session.header = header
        sid = header.get("id")
        if sid in by_id:
            duplicates.setdefault(sid, [by_id[sid]]).append(session)
            continue
        by_id[sid] = session
    return by_id, all_dirs, duplicates


# ==========================================================================
# storages/workspace.json
# ==========================================================================

WORKSPACE_UNIT_NAME = "workspace"
WORKSPACE_UNIT_VERSION = 2


class Registry:
    """Реестр workspace: чтение, проверка инвариантов, правка, запись."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.path = os.path.join(ctx.storages_root, WORKSPACE_UNIT_NAME + ".json")
        self.doc = None
        self.stamp = None
        self.raw_bytes = None

    def load(self):
        if not os.path.exists(fs_path(self.path)):
            raise FormatError("не найден реестр workspace: %s" % self.path)
        self.doc, self.stamp = read_json(self.path)
        with open(fs_path(self.path), "rb") as f:
            self.raw_bytes = f.read()
        self.validate()
        return self

    def validate(self):
        doc = self.doc
        if not isinstance(doc, dict):
            raise FormatError("реестр workspace: документ не является объектом")
        unit = doc.get("unit")
        if not isinstance(unit, dict) or unit.get("name") != WORKSPACE_UNIT_NAME:
            raise FormatError("реестр workspace: неизвестный заголовок unit")
        version = unit.get("version")
        if version != WORKSPACE_UNIT_VERSION:
            raise FormatError(
                "формат реестра workspace версии %s не поддерживается этой версией "
                "скрипта (поддерживается версия %d)" % (version, WORKSPACE_UNIT_VERSION))
        g = doc.get("global")
        tables = doc.get("tables")
        if not isinstance(g, dict) or not isinstance(tables, dict):
            raise FormatError("реестр workspace: global или tables не объект")
        workspaces = tables.get("workspaces")
        if not isinstance(workspaces, dict):
            raise FormatError("реестр workspace: tables.workspaces не объект")
        ids = g.get("workspaceIds")
        if not isinstance(ids, list):
            raise FormatError("реестр workspace: global.workspaceIds не массив")
        seen = set()
        for wid in ids:
            if wid in seen:
                raise FormatError("нарушен инвариант: workspace '%s' повторяется в "
                                  "global.workspaceIds" % wid)
            seen.add(wid)
            if wid not in workspaces:
                raise FormatError("нарушен инвариант: workspace '%s' отсутствует в "
                                  "таблице workspaces" % wid)
        for key in ("archivedSessionIds", "pinnedSessionIds"):
            value = g.get(key)
            if value is not None and not isinstance(value, list):
                raise FormatError("реестр workspace: global.%s не массив" % key)
        owner = {}
        for wid, rec in workspaces.items():
            if not isinstance(rec, dict):
                raise FormatError("реестр workspace: запись '%s' не объект" % wid)
            session_ids = rec.get("sessionIds")
            if not isinstance(session_ids, list):
                raise FormatError("реестр workspace: sessionIds записи '%s' не массив" % wid)
            for sid in session_ids:
                if sid in owner:
                    raise FormatError(
                        "нарушен инвариант: сессия '%s' числится и в workspace '%s', "
                        "и в '%s'" % (sid, owner[sid], wid))
                owner[sid] = wid
        return self

    # -- выборки ---------------------------------------------------------

    @property
    def archived(self):
        return list(self.doc["global"].get("archivedSessionIds") or [])

    @property
    def pinned(self):
        return list(self.doc["global"].get("pinnedSessionIds") or [])

    @property
    def workspaces(self):
        return self.doc["tables"]["workspaces"]

    def owner_of(self, sid):
        for wid, rec in self.workspaces.items():
            if sid in rec.get("sessionIds", []):
                return wid
        return None

    def index_of(self, sid):
        wid = self.owner_of(sid)
        if wid is None:
            return None, None
        return wid, self.workspaces[wid]["sessionIds"].index(sid)

    # -- правка ----------------------------------------------------------

    def remove_sessions(self, ids):
        """Убирает id из archivedSessionIds, pinnedSessionIds и sessionIds."""
        removed = set(ids)
        g = self.doc["global"]
        for key in ("archivedSessionIds", "pinnedSessionIds"):
            if key in g and isinstance(g[key], list):
                g[key] = [x for x in g[key] if x not in removed]
        now = now_iso_ms_z()
        for rec in self.workspaces.values():
            kept = [x for x in rec.get("sessionIds", []) if x not in removed]
            if kept != rec.get("sessionIds"):
                rec["sessionIds"] = kept
                rec["updatedAt"] = now

    def add_back(self, items):
        """Возвращает сессии в реестр слиянием (для restore).

        items — список (sid, archived, workspace_id, index), обрабатывается по
        возрастанию index.
        """
        g = self.doc["global"]
        archived = g.get("archivedSessionIds")
        archived_list = archived if isinstance(archived, list) else None
        ordered = sorted([it for it in items if it[1]], key=lambda it: (it[2] or "", it[3] or 0))
        for sid, is_archived, wid, index in ordered:
            if archived_list is not None and sid not in archived_list:
                archived_list.append(sid)
        accounted = set()
        for rec in self.workspaces.values():
            accounted.update(rec.get("sessionIds", []))
        now = now_iso_ms_z()
        for sid, _is_archived, wid, index in sorted(
                [it for it in items if it[2]], key=lambda it: (it[2], it[3] or 0)):
            if sid in accounted or wid not in self.workspaces:
                continue
            rec = self.workspaces[wid]
            ids = rec.setdefault("sessionIds", [])
            position = min(index if index is not None else len(ids), len(ids))
            ids.insert(position, sid)
            rec["updatedAt"] = now
            accounted.add(sid)

    def save(self):
        """Запись с проверкой гонки: файл не должен измениться с момента чтения."""
        def race_check():
            try:
                st = os.stat(fs_path(self.path))
            except OSError:
                raise DshRunningError(
                    "реестр workspace исчез во время работы скрипта — изменения не записаны")
            if (st.st_mtime_ns, st.st_size) != self.stamp:
                raise DshRunningError(
                    "реестр workspace изменился во время работы скрипта (возможно, DSH "
                    "запустился). Ничего не записано; повторите после полного выхода из DSH.")
        write_json_atomic(self.path, self.doc, race_check=race_check)
        check, _ = read_json(self.path)
        probe = Registry.__new__(Registry)
        probe.ctx = self.ctx
        probe.path = self.path
        probe.doc = check
        probe.stamp = None
        probe.raw_bytes = None
        probe.validate()
        return self.doc


# ==========================================================================
# Метки (session-trash/marks.json)
# ==========================================================================

def marks_path(ctx):
    return os.path.join(ctx.trash_dir, "marks.json")


def read_marks(ctx):
    """Метки плагина. Отсутствие файла — меток нет; чужой schema — отказ."""
    path = marks_path(ctx)
    if not os.path.exists(fs_path(path)):
        return {}
    doc, _stamp = read_json(path)
    if not isinstance(doc, dict):
        raise FormatError("marks.json: документ не является объектом")
    schema = doc.get("schema")
    if schema != SCHEMA_VERSION:
        raise FormatError(
            "marks.json: неизвестная версия схемы %s (поддерживается %d). Метки "
            "созданы другой версией плагина." % (schema, SCHEMA_VERSION))
    marks = doc.get("marks")
    if not isinstance(marks, dict):
        raise FormatError("marks.json: поле marks не объект")
    return marks


def write_marks(ctx, marks):
    path = marks_path(ctx)
    os.makedirs(fs_path(ctx.trash_dir), exist_ok=True)
    doc = {"schema": SCHEMA_VERSION, "updatedAt": now_iso_ms_z(), "marks": marks}
    write_json_atomic(path, doc)


# ==========================================================================
# Заголовок, размер и дата активности для вывода
# ==========================================================================

def projcache_file(ctx, sid):
    return os.path.join(ctx.storages_root, "session_projcache", "sessions", sid + ".json")


def read_projcache_rows(ctx, sid):
    """Строки кэша проекций; любое отсутствие поля — не ошибка."""
    path = projcache_file(ctx, sid)
    if not os.path.exists(fs_path(path)):
        return {}
    try:
        doc, _stamp = read_json(path)
    except PruneError:
        return {}
    if not isinstance(doc, dict):
        return {}
    record = doc.get("record")
    if not isinstance(record, dict):
        return {}
    rows = record.get("rows")
    return rows if isinstance(rows, dict) else {}


def _row_value(rows, key):
    row = rows.get(key)
    if isinstance(row, dict) and "val" in row:
        return row["val"]
    return None


def session_title(ctx, session, marks):
    rows = read_projcache_rows(ctx, session.session_id) if session.session_id else {}
    title = _row_value(rows, "title")
    if isinstance(title, str) and title.strip():
        return title, "projcache"
    mark = marks.get(session.session_id) if session.session_id else None
    if isinstance(mark, dict) and isinstance(mark.get("title"), str):
        return mark["title"], "marks"
    return None, None


def session_last_activity(ctx, session):
    rows = read_projcache_rows(ctx, session.session_id) if session.session_id else {}
    meta = _row_value(rows, "sessionListMetadata")
    if isinstance(meta, dict) and isinstance(meta.get("lastPromptAt"), (int, float)):
        return float(meta["lastPromptAt"]) / 1000.0
    return session.mtime


def session_turns(ctx, session):
    rows = read_projcache_rows(ctx, session.session_id) if session.session_id else {}
    stats = _row_value(rows, "sessionStats")
    if isinstance(stats, dict) and isinstance(stats.get("turns"), int):
        return stats["turns"]
    return None


def build_children_index(by_id):
    """Рёбра parentSession -> дочерние субагенты (только origin == subagent)."""
    children = {}
    forks = {}
    for sid, session in by_id.items():
        header = session.header or {}
        parent = header.get("parentSession")
        if not parent:
            continue
        if header.get("origin") == "subagent":
            children.setdefault(parent, []).append(sid)
        else:
            forks.setdefault(parent, []).append(sid)
    return children, forks


def descendants_of(sid, children, seen=None):
    """Вся цепочка дочерних субагентов вниз, в порядке обхода."""
    seen = seen if seen is not None else set()
    out = []
    for child in children.get(sid, []):
        if child in seen:
            continue
        seen.add(child)
        out.append(child)
        out.extend(descendants_of(child, children, seen))
    return out


def is_archived_subagent(by_id, sid):
    header = (by_id.get(sid).header if by_id.get(sid) else None) or {}
    return header.get("origin") == "subagent"


# ==========================================================================
# Команда list
# ==========================================================================

def collect_rows(ctx):
    """Общая выборка: сессии с заголовками, реестр, метки, дочерние.

    Ошибка реестра не глотается: без реестра нельзя определить архив, а его
    точное сообщение (например, о неподдерживаемой версии) важно пользователю.
    """
    reader = HeaderReader()
    by_id, all_dirs, duplicates = index_sessions(ctx, reader)
    registry = Registry(ctx).load()
    marks = read_marks(ctx)
    children, forks = build_children_index(by_id)
    return {
        "reader": reader, "by_id": by_id, "all_dirs": all_dirs,
        "duplicates": duplicates, "registry": registry, "marks": marks,
        "children": children, "forks": forks,
    }


def row_for(ctx, session, data, marks):
    sid = session.session_id
    title, source = session_title(ctx, session, marks)
    last = session_last_activity(ctx, session)
    archived = bool(data["registry"] and sid in data["registry"].archived)
    mark = marks.get(sid)
    return {
        "id": sid,
        "dirId": session.display_id,
        "title": title,
        "titleSource": source,
        "project": session.project,
        "cwd": (session.header or {}).get("cwd"),
        "sizeBytes": session.size_bytes,
        "lastActivityAt": datetime.datetime.fromtimestamp(
            last, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z") if last else None,
        "turns": session_turns(ctx, session),
        "archived": archived,
        "pinned": bool(data["registry"] and sid in data["registry"].pinned),
        "marked": mark is not None,
        "markedAt": mark.get("markedAt") if isinstance(mark, dict) else None,
        "children": len(descendants_of(sid, data["children"])) if sid else 0,
        "origin": (session.header or {}).get("origin"),
        "parent": (session.header or {}).get("parentSession"),
        "generation": session.generation,
        "headerRead": session.header is not None,
    }


def cmd_list(ctx):
    args = ctx.args
    data = collect_rows(ctx)
    rows = []
    for sid, session in data["by_id"].items():
        row = row_for(ctx, session, data, data["marks"])
        if args.marked and not row["marked"]:
            continue
        if not args.marked and not args.all and not row["archived"]:
            continue
        rows.append(row)
    rows.sort(key=lambda r: (r["lastActivityAt"] or "", r["id"] or ""))

    result = {
        "ok": True, "command": "list", "dshHome": ctx.dsh_home,
        "sessionsRoot": ctx.sessions_root, "storagesRoot": ctx.storages_root,
        "zstdAvailable": data["reader"].zstd_available,
        "count": len(rows), "sessions": rows,
        "unreadableDirs": [s.display_id for s in data["all_dirs"]
                           if s.header is None and s.header_error],
        "duplicateIds": {k: [s.path for s in v] for k, v in data["duplicates"].items()},
        "warnings": ctx.warnings,
    }
    if ctx.json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK
    if not rows:
        ctx.say("Сессий по заданному отбору нет.")
    else:
        ctx.say("%-46s %-9s %-19s %6s %6s  %s"
                % ("ID", "РАЗМЕР", "АКТИВНОСТЬ", "ХОДЫ", "ДЕТИ", "ЗАГОЛОВОК"))
        for row in rows:
            size = "%6.1f КБ" % (row["sizeBytes"] / 1024.0) if row["sizeBytes"] < (1 << 20) \
                else "%6.1f МБ" % (row["sizeBytes"] / (1 << 20))
            marks = ""
            if row["marked"]:
                marks += "[метка]"
            if row["archived"]:
                marks += "[архив]"
            ctx.say("%-46s %s %-19s %6s %6s  %s %s"
                    % (row["id"], size, (row["lastActivityAt"] or "")[:19],
                       row["turns"] if row["turns"] is not None else "-",
                       row["children"], row["title"] or "(без заголовка)", marks))
        ctx.say("")
        ctx.say("Всего: %d" % len(rows))
    if data["duplicates"]:
        ctx.warn("id найден более чем в одном каталоге: %s"
                 % ", ".join(data["duplicates"]))
    for session in data["all_dirs"]:
        if session.header is None and session.header_error:
            ctx.note("нечитаемый заголовок: %s (%s)" % (session.path, session.header_error))
    return EXIT_OK


# ==========================================================================
# Подтверждение и журнал запуска
# ==========================================================================

def ask_confirmation(ctx, message, *, force=False):
    """Ждёт слово yes. При --yes пропускает, если не требуется force.

    В режиме --json запрос идёт в stderr, чтобы stdout оставался чистым JSON.
    """
    if getattr(ctx.args, "dry_run", False):
        return True
    if getattr(ctx.args, "yes", False) and not force:
        return True
    prompt = message + "\nВведите yes для продолжения: "
    if ctx.json:
        sys.stderr.write(prompt)
        sys.stderr.flush()
    else:
        sys.stdout.write(prompt)
        sys.stdout.flush()
    try:
        answer = sys.stdin.readline()
    except (OSError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() != "yes":
        raise CancelledError("отменено пользователем")
    return True


def new_run_id():
    now = datetime.datetime.now()
    return "%s-%s" % (now.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4])


def run_dir(ctx, run_id):
    return os.path.join(ctx.trash_dir, "runs", run_id)


def manifest_path(ctx, run_id):
    return os.path.join(run_dir(ctx, run_id), "manifest.json")


def write_manifest(ctx, manifest, run_id):
    path = manifest_path(ctx, run_id)
    os.makedirs(fs_path(os.path.dirname(path)), exist_ok=True)
    write_json_atomic(path, manifest)


def read_manifest(ctx, run_id):
    path = manifest_path(ctx, run_id)
    if not os.path.exists(fs_path(path)):
        raise PruneError("не найден журнал запуска %s" % run_id)
    doc, _stamp = read_json(path)
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_VERSION:
        raise FormatError("журнал запуска %s: неподдерживаемый формат" % run_id)
    return doc


def strip_fs_prefix(path):
    """Снимает префикс \\\\?\\ (или \\\\?\\UNC\\), добавленный для длинных путей."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[len("\\\\?\\UNC\\"):]
    if path.startswith("\\\\?\\"):
        return path[len("\\\\?\\"):]
    return path


def rel_to_home(ctx, path):
    """Путь относительно DSH_HOME с прямыми слэшами."""
    return os.path.relpath(strip_fs_prefix(path), strip_fs_prefix(ctx.dsh_home)) \
        .replace(os.sep, "/")


def list_runs(ctx):
    base = os.path.join(ctx.trash_dir, "runs")
    if not os.path.isdir(fs_path(base)):
        return []
    out = []
    for name in sorted(os.listdir(fs_path(base))):
        path = os.path.join(base, name)
        if os.path.isdir(fs_path(path)):
            out.append(name)
    return out


# ==========================================================================
# Отбор сессий и план (п. 5.5)
# ==========================================================================

NOT_ARCHIVED = "not-archived"
MISSING = "missing"
AMBIGUOUS = "ambiguous"
SUBAGENT_CHILD = "subagent-child"
ID_MISMATCH = "id-mismatch"


class PlanEntry:
    """Одна сессия в плане удаления."""

    def __init__(self, sid, session=None):
        self.id = sid
        self.session = session
        self.role = "root"
        self.parent = None
        self.state = "planned"
        self.reason = None
        self.title = None
        self.cwd = None
        self.size_bytes = 0
        self.files = []
        self.projcache = []
        self.registry = {"archived": False, "pinned": False, "workspaceId": None, "index": None}
        self.children = []

    def as_manifest(self, ctx):
        session = self.session
        return {
            "id": self.id,
            "role": self.role,
            "parent": self.parent,
            "title": self.title,
            "cwd": self.cwd,
            "relDir": rel_to_home(ctx, session.path) if session else None,
            "files": list(self.files),
            "bytes": self.size_bytes,
            "projcache": list(self.projcache),
            "registry": dict(self.registry),
            "state": self.state,
        }


class Plan:
    """Итог отбора: что удаляем, что пропускаем и почему."""

    def __init__(self):
        self.entries = []          # в порядке удаления: дочерние, затем корень
        self.roots = []
        self.skipped = []          # {"id", "reason"}
        self.warnings = []
        self.extra_registry_ids = set()   # missing: вычищаются из реестра без переноса

    def skip(self, sid, reason):
        self.skipped.append({"id": sid, "reason": reason})

    @property
    def total_bytes(self):
        return sum(e.size_bytes + sum(_file_size(p) for p in e.projcache) for e in self.entries)


def _file_size(path):
    try:
        return os.path.getsize(fs_path(path))
    except OSError:
        return 0


def projcache_files(ctx, sid):
    """Файлы кэша проекций сессии: <id>.json и <id>.json.bak.*."""
    directory = os.path.join(ctx.storages_root, "session_projcache", "sessions")
    if not os.path.isdir(fs_path(directory)):
        return []
    out = []
    for name in sorted(os.listdir(fs_path(directory))):
        if name == sid + ".json" or name.startswith(sid + ".json.bak."):
            out.append(os.path.join(directory, name))
    return out


def headers_unavailable(data):
    """Чтение заголовков невозможно: есть .zstd-логи, но распаковщика нет."""
    logs = [s for s in data["all_dirs"] if s.log_path and s.log_path.endswith(".zstd")]
    return bool(logs) and not data["reader"].zstd_available


def select_sessions(ctx, data, requested, *, ignore_schedules=False,
                    skip_children_check=False, from_marked=False):
    """Строит план удаления по запрошенным id (п. 5.5)."""
    registry = data["registry"]
    archived = set(registry.archived)
    plan = Plan()
    children = data["children"]
    headers_ok = not headers_unavailable(data)

    # 1. Чтение заголовков недоступно: дочерние берём из меток либо отказываем.
    if not headers_ok:
        if from_marked:
            plan.warnings.append(
                "логи сессий сжаты .zstd, а распаковщик недоступен: список дочерних "
                "сессий взят из marks.json (снимок на момент пометки).")
        elif not skip_children_check:
            raise FormatError(
                "логи сессий сжаты .zstd, а распаковщик недоступен: невозможно найти "
                "дочерние сессии субагентов. Установите модуль zstandard или утилиту "
                "zstd, либо повторите с --skip-children-check, приняв, что дочерние "
                "сессии останутся на диске невидимыми.")
        else:
            plan.warnings.append(
                "ВНИМАНИЕ: чтение заголовков недоступно; дочерние сессии субагентов, "
                "если они есть, останутся на диске и будут невидимы в списке.")

    # 2. Одиночные проверки запрошенных id. Каталог ищем по заголовку, а если он
    # не прочитан — по имени каталога, равному encode_segment(id).
    by_name = {}
    for session in data["all_dirs"]:
        by_name.setdefault(session.dir_name, []).append(session)

    roots = []
    for sid in requested:
        if sid not in archived:
            plan.skip(sid, NOT_ARCHIVED)
            continue
        if sid in data["duplicates"]:
            plan.skip(sid, AMBIGUOUS)
            continue
        session = data["by_id"].get(sid)
        if session is None:
            candidates = by_name.get(encode_segment(sid), [])
            if len(candidates) > 1:
                plan.skip(sid, AMBIGUOUS)
                continue
            if len(candidates) == 1:
                session = candidates[0]
        if session is None:
            plan.skip(sid, MISSING)
            plan.extra_registry_ids.add(sid)
            continue
        header = session.header or {}
        if header and header.get("origin") == "subagent":
            plan.skip(sid, SUBAGENT_CHILD)
            continue
        if session.header is not None and header.get("id") != sid:
            plan.skip(sid, ID_MISMATCH)
            continue
        if session.header is None and headers_ok:
            # Заголовок этого лога не читается, хотя распаковщик есть: подтвердить,
            # что каталог принадлежит запрошенной сессии, нечем.
            plan.skip(sid, "unreadable-header")
            continue
        roots.append((sid, session))

    # 3. Рекурсивный сбор дочерних субагентов.
    seen = set()
    if headers_ok:
        for sid, _session in roots:
            chain = descendants_of(sid, children, seen)
            for child in reversed(chain):
                child_session = data["by_id"].get(child)
                if child_session is None:
                    continue
                entry = PlanEntry(child, child_session)
                entry.role = "descendant"
                entry.parent = (child_session.header or {}).get("parentSession")
                plan.entries.append(entry)
    else:
        known = set()
        for sid, _session in roots:
            mark = data["marks"].get(sid) or {}
            for child in mark.get("descendants") or []:
                if not isinstance(child, str) or child in known:
                    continue
                child_session = data["by_id"].get(child)
                if child_session is None:
                    plan.skip(child, MISSING)
                    plan.extra_registry_ids.add(child)
                    known.add(child)
                    continue
                entry = PlanEntry(child, child_session)
                entry.role = "descendant"
                entry.parent = sid
                plan.entries.append(entry)
                known.add(child)
                plan.warnings.append(
                    "сессия %s: дочерняя %s взята из marks.json" % (sid, child))

    for sid, session in roots:
        entry = PlanEntry(sid, session)
        entry.role = "root"
        plan.entries.append(entry)
        plan.roots.append(entry)

    # 4. Исторические форки: не удаляем, но предупреждаем.
    if headers_ok:
        for entry in plan.entries:
            for fork in data["forks"].get(entry.id, []):
                plan.warnings.append(
                    "сессия %s — исторический форк (parentSession указывает на удаляемую "
                    "%s, но origin не subagent): она останется на диске" % (fork, entry.id))

    # 5. Заполнение справочных полей.
    for entry in plan.entries:
        session = entry.session
        title, _source = session_title(ctx, session, data["marks"])
        entry.title = title
        entry.cwd = (session.header or {}).get("cwd")
        entry.size_bytes = session.size_bytes
        entry.files = sorted(os.listdir(fs_path(session.path))) if os.path.isdir(
            fs_path(session.path)) else []
        wid, index = registry.index_of(entry.id)
        entry.registry = {
            "archived": entry.id in archived,
            "pinned": entry.id in set(registry.pinned),
            "workspaceId": wid,
            "index": index,
        }
        entry.projcache = [rel_to_home(ctx, p) for p in projcache_files(ctx, entry.id)]

    # 6. Расписания. С --ignore-schedules ссылки лишь фиксируются предупреждением
    # (его выдаёт scan_schedules), но удаление не блокируют.
    doomed = {e.id for e in plan.entries}
    schedule_hits = scan_schedules(ctx, doomed, ignore_schedules=ignore_schedules)
    if schedule_hits and not ignore_schedules:
        blocked = set()
        for root_entry in plan.roots:
            chain = {root_entry.id} | set(descendants_of(root_entry.id, children))
            for sid in chain:
                if sid in schedule_hits:
                    blocked.add(root_entry.id)
                    plan.skip(root_entry.id, "scheduled-task:%s" % schedule_hits[sid])
                    break
        if blocked:
            plan.entries = _prune_blocked(plan.entries, blocked)
            plan.roots = [e for e in plan.roots if e.id not in blocked]
            tasks = sorted({schedule_hits[sid] for sid in schedule_hits})
            plan.warnings.append(
                "удаление отложено: на удаляемые сессии ссылаются задачи расписаний (%s). "
                "Удалите эти задачи в DSH или повторите с --ignore-schedules."
                % ", ".join(tasks))
    return plan


def _prune_blocked(entries, blocked):
    """Убирает из плана корни с блокировкой и всю их цепочку дочерних."""
    by_parent = {}
    for entry in entries:
        by_parent.setdefault(entry.parent, []).append(entry)
    keep = []
    drop = set(blocked)
    changed = True
    while changed:
        changed = False
        for entry in entries:
            if entry.id not in drop and entry.parent in drop:
                drop.add(entry.id)
                changed = True
    for entry in entries:
        if entry.id not in drop:
            keep.append(entry)
    return keep


# ==========================================================================
# Расписания (п. 5.6)
# ==========================================================================

def _iter_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item)


def scan_schedules(ctx, ids, *, ignore_schedules=False):
    """taskId -> id удаляемой сессии, если задача ссылается на неё."""
    path = os.path.join(ctx.storages_root, "schedule.json")
    if not os.path.exists(fs_path(path)):
        return {}
    try:
        doc, _stamp = read_json(path)
    except PruneError as exc:
        if ignore_schedules:
            ctx.warn("schedule.json не читается (%s); ссылки в расписаниях не проверены"
                     % exc.message)
            return {}
        raise FormatError(
            "файл расписаний не читается как JSON (%s). Удаление возможно только с "
            "--ignore-schedules, иначе ссылки в задачах останутся на удалённые сессии."
            % exc.message)
    if not isinstance(doc, dict):
        if ignore_schedules:
            return {}
        raise FormatError("schedule.json: документ не является объектом; повторите с "
                          "--ignore-schedules")
    tables = doc.get("tables")
    tasks = tables.get("tasks") if isinstance(tables, dict) else None
    if not isinstance(tasks, dict):
        return {}
    wanted = set(ids)
    hits = {}
    for task_id, task in tasks.items():
        for text in _iter_strings(task):
            if text in wanted and text not in hits:
                hits[text] = task_id
    if hits and ignore_schedules:
        ctx.warn("на удаляемые сессии ссылаются задачи расписаний (%s); ссылки останутся "
                 "(--ignore-schedules)" % ", ".join(sorted(set(hits.values()))))
    return hits


# ==========================================================================
# Карантин: перенос и возврат
# ==========================================================================

def move_into_quarantine(ctx, entry, run_id):
    """Переносит каталог сессии и её кэш проекций в карантин запуска."""
    session = entry.session
    destination = os.path.join(run_dir(ctx, run_id), "sessions", session.project,
                               session.dir_name)
    os.makedirs(fs_path(os.path.dirname(destination)), exist_ok=True)
    lock = try_acquire_write_lock(session.path)
    if lock is None:
        raise PruneError("сессия занята (блокировка записи удерживается)")
    try:
        os.rename(fs_path(session.path), fs_path(destination))
    finally:
        lock.release()
    entry.state = "moved"

    projcache_dir = os.path.join(run_dir(ctx, run_id), "projcache")
    for source in list(entry.projcache):
        source_path = os.path.join(ctx.dsh_home, source)
        if not os.path.exists(fs_path(source_path)):
            continue
        os.makedirs(fs_path(projcache_dir), exist_ok=True)
        os.rename(fs_path(source_path), fs_path(os.path.join(projcache_dir,
                                                             os.path.basename(source_path))))
    # Каталог проекта: убрать, если опустел (без рекурсии).
    project_dir = os.path.dirname(session.path)
    try:
        if not os.listdir(fs_path(project_dir)):
            os.rmdir(fs_path(project_dir))
    except OSError:
        pass


def quarantine_rel_dir(entry):
    """Путь каталога сессии внутри runs/<runId>/sessions (проект/имя)."""
    return "%s/%s" % (entry.session.project, entry.session.dir_name)


def restore_from_quarantine(ctx, manifest, run_id, only_ids=None):
    """Возвращает сессии из карантина и правит реестр слиянием."""
    registry = Registry(ctx).load()
    restored = []
    skipped = []
    items = manifest.get("sessions", [])
    selected = None
    if only_ids is not None:
        selected = set(only_ids)
        for sid in list(selected):
            selected |= descendants_of_ids(manifest, sid)
    for item in items:
        sid = item.get("id")
        if item.get("state") != "moved":
            continue
        if selected is not None and sid not in selected:
            continue
        rel_dir = item.get("relDir") or ""
        # relDir задан относительно DSH_HOME, а карантин повторяет эту раскладку
        # внутри runs/<runId>/ (sessions/<проект>/<сессия>).
        source = os.path.join(run_dir(ctx, run_id), *rel_dir.split("/"))
        original = os.path.join(ctx.dsh_home, *rel_dir.split("/"))
        if not os.path.exists(fs_path(source)):
            skipped.append({"id": sid, "reason": "quarantine-missing"})
            item["state"] = "skipped"
            continue
        if os.path.exists(fs_path(original)):
            skipped.append({"id": sid, "reason": "destination-occupied"})
            item["state"] = "skipped"
            continue
        os.makedirs(fs_path(os.path.dirname(original)), exist_ok=True)
        os.rename(fs_path(source), fs_path(original))
        for rel in item.get("projcache") or []:
            name = os.path.basename(rel)
            quarantined = os.path.join(run_dir(ctx, run_id), "projcache", name)
            target = os.path.join(ctx.dsh_home, rel)
            if os.path.exists(fs_path(quarantined)) and not os.path.exists(fs_path(target)):
                os.makedirs(fs_path(os.path.dirname(target)), exist_ok=True)
                os.rename(fs_path(quarantined), fs_path(target))
        registry.add_back([(sid, bool((item.get("registry") or {}).get("archived")),
                            (item.get("registry") or {}).get("workspaceId"),
                            (item.get("registry") or {}).get("index"))])
        item["state"] = "restored"
        restored.append(sid)
    if restored:
        registry.save()
        _remove_empty_tree(os.path.join(run_dir(ctx, run_id), "sessions"))
        _remove_empty_tree(os.path.join(run_dir(ctx, run_id), "projcache"))
    return restored, skipped


def _remove_empty_tree(path):
    """Убирает опустевшие каталоги карантина (только пустые, без рекурсии в файлы)."""
    if not os.path.isdir(fs_path(path)):
        return
    for root, dirs, files in os.walk(fs_path(path), topdown=False):
        if files:
            continue
        try:
            os.rmdir(root)
        except OSError:
            pass


def descendants_of_ids(manifest, parent_id):
    out = set()
    changed = True
    while changed:
        changed = False
        for item in manifest.get("sessions", []):
            if item.get("parent") in ({parent_id} | out) and item.get("id") not in out:
                out.add(item.get("id"))
                changed = True
    return out


# ==========================================================================
# Spill-файлы и посторонние ссылки (п. 5.9–5.10)
# ==========================================================================

SPILL_PREFIX = "dsh-spill-"


def spill_hash(sid):
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()[:12]


def cleanup_spill(ctx, ids):
    """Удаляет <temp>/dsh-spill-XXXXXX/session-<h> для удалённых id."""
    targets = {"session-" + spill_hash(sid) for sid in ids}
    if not targets:
        return []
    roots = []
    temp = tempfile.gettempdir()
    roots.append(temp)
    parent = os.path.dirname(temp.rstrip("\\/"))
    if parent and parent != temp:
        roots.append(parent)
    removed = []
    seen = set()
    for root in roots:
        if not os.path.isdir(fs_path(root)):
            continue
        try:
            names = os.listdir(fs_path(root))
        except OSError:
            continue
        for name in names:
            if not name.startswith(SPILL_PREFIX) or len(name) != len(SPILL_PREFIX) + 6:
                continue
            spill_root = os.path.join(root, name)
            if os.path.islink(fs_path(spill_root)) or not os.path.isdir(fs_path(spill_root)):
                continue
            for session_name in targets:
                target = os.path.join(spill_root, session_name)
                if target in seen or not os.path.isdir(fs_path(target)):
                    continue
                if os.path.islink(fs_path(target)):
                    continue
                seen.add(target)
                try:
                    shutil.rmtree(fs_path(target))
                    removed.append(target)
                except OSError as exc:
                    ctx.warn("не удалось удалить spill-каталог %s: %s" % (target, exc))
    return removed


TEXT_SUFFIXES = (".json", ".jsonl", ".yml", ".yaml", ".log", ".txt")
SKIP_DIRS = {"sessions", "attachments", "session-trash", "cache", "node_modules"}
MAX_SCAN_BYTES = 5 * 1024 * 1024


def find_foreign_references(ctx, ids):
    """Файлы под DSH_HOME, где встречаются удалённые id (ничего не меняем)."""
    if not ids:
        return []
    needles = [sid.encode("utf-8") for sid in ids]
    hits = []
    for root, dirs, files in os.walk(fs_path(ctx.dsh_home)):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if not name.lower().endswith(TEXT_SUFFIXES):
                continue
            path = os.path.join(root, name)
            try:
                if os.path.islink(path) or os.path.getsize(path) > MAX_SCAN_BYTES:
                    continue
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            if any(needle in data for needle in needles):
                hits.append(rel_to_home(ctx, path))
    return sorted(hits)


# ==========================================================================
# Команда delete
# ==========================================================================

def requested_ids_for_delete(ctx, data):
    """Список id по опциям команды delete."""
    args = ctx.args
    chosen = []
    if args.marked:
        chosen.extend(sorted(data["marks"].keys()))
    if args.id:
        chosen.extend(args.id)
    if args.all_archived:
        chosen.extend(data["registry"].archived)
    if args.interactive:
        archived = [sid for sid in data["registry"].archived if sid in data["by_id"]]
        if not archived:
            ctx.say("Архивных сессий нет.")
            return []
        for index, sid in enumerate(archived, 1):
            session = data["by_id"][sid]
            title, _src = session_title(ctx, session, data["marks"])
            ctx.say("%3d. %s  %s" % (index, sid, title or "(без заголовка)"))
        sys.stdout.write("Номера для удаления (через пробел или запятую): ")
        sys.stdout.flush()
        raw = sys.stdin.readline()
        for token in re.split(r"[,\s]+", raw.strip()):
            if token.isdigit() and 1 <= int(token) <= len(archived):
                chosen.append(archived[int(token) - 1])
    # Убираем повторы, сохраняя порядок.
    out = []
    seen = set()
    for sid in chosen:
        if sid in seen:
            continue
        seen.add(sid)
        out.append(sid)
    return out


def print_plan(ctx, plan, mode):
    ctx.say("План удаления (%s)" % ("стирание" if mode == "purge" else "карантин"))
    ctx.say("")
    if not plan.entries:
        ctx.say("  Нечего удалять.")
    for entry in plan.entries:
        ctx.say("  %-46s %8.1f КБ  %-7s %s"
                % (entry.id, entry.size_bytes / 1024.0, entry.role,
                   entry.title or "(без заголовка)"))
        ctx.say("      проект: %s" % entry.session.project)
    ctx.say("")
    ctx.say("Сессий к удалению: %d, объём: %.1f КБ"
            % (len(plan.entries), plan.total_bytes / 1024.0))
    if mode == "quarantine":
        ctx.say("Карантин: %s"
                % os.path.join(ctx.trash_dir, "runs", "<runId>"))
    else:
        ctx.say("Режим --purge: данные будут стёрты сразу, восстановление невозможно.")
    if plan.skipped:
        ctx.say("")
        ctx.say("Пропущено:")
        for item in plan.skipped:
            ctx.say("  %s — %s" % (item["id"], item["reason"]))
    for warning in plan.warnings:
        ctx.warn(warning)


def has_blocking_skips(skipped):
    """Есть ли пропуски, из-за которых сессия осталась на диске.

    ``missing`` — не неудача, а доделка: каталога и так нет, id вычищен из
    реестра, цель достигнута. Остальные причины означают, что сессия осталась.
    """
    return any(item.get("reason") != MISSING for item in skipped)


def cmd_delete(ctx):
    args = ctx.args
    data = collect_rows(ctx)
    requested = requested_ids_for_delete(ctx, data)
    if not requested:
        if ctx.json:
            sys.stdout.write(json.dumps({
                "ok": True, "command": "delete", "deleted": [], "skipped": [],
                "freedBytes": 0, "foreignReferences": [], "spillRemoved": [],
                "runId": None, "mode": "purge" if args.purge else "quarantine",
                "status": "done", "warnings": ctx.warnings,
            }, ensure_ascii=False, indent=2) + "\n")
        else:
            ctx.say("Нечего удалять: не выбрано ни одной сессии.")
        return EXIT_OK

    plan = select_sessions(ctx, data, requested,
                           ignore_schedules=args.ignore_schedules,
                           skip_children_check=args.skip_children_check,
                           from_marked=args.marked)
    mode = "purge" if args.purge else "quarantine"

    if not plan.entries and not plan.extra_registry_ids:
        print_plan(ctx, plan, mode)
        if ctx.json:
            sys.stdout.write(json.dumps({
                "ok": True, "command": "delete", "runId": None, "mode": mode,
                "status": "done", "deleted": [], "skipped": plan.skipped,
                "freedBytes": 0, "foreignReferences": [], "spillRemoved": [],
                "warnings": ctx.warnings,
            }, ensure_ascii=False, indent=2) + "\n")
        else:
            ctx.say("")
            ctx.say("Все запрошенные сессии пропущены — изменения не требуются.")
        return EXIT_PARTIAL if has_blocking_skips(plan.skipped) else EXIT_OK

    if not args.dry_run:
        ensure_dsh_stopped(ctx)
    print_plan(ctx, plan, mode)

    if args.dry_run:
        if ctx.json:
            sys.stdout.write(json.dumps({
                "ok": True, "command": "delete", "dryRun": True, "runId": None,
                "mode": mode, "status": "planned",
                "wouldDelete": sorted(e.id for e in plan.entries),
                "skipped": plan.skipped,
                "bytes": plan.total_bytes, "warnings": ctx.warnings,
            }, ensure_ascii=False, indent=2) + "\n")
        else:
            ctx.say("")
            ctx.say("--dry-run: ничего не изменено.")
        return EXIT_OK

    extra_confirmation = ctx.assume_stopped
    ask_confirmation(ctx, "Будут изменены данные DSH.", force=extra_confirmation)

    run_id = new_run_id()
    manifest = {
        "schema": SCHEMA_VERSION,
        "runId": run_id,
        "tool": {"name": TOOL_NAME, "version": TOOL_VERSION},
        "dshHome": ctx.dsh_home,
        "mode": mode,
        "status": "planned",
        "startedAt": now_iso_ms_z(),
        "finishedAt": None,
        "sessions": [entry.as_manifest(ctx) for entry in plan.entries],
        "skipped": list(plan.skipped),
        "freedBytes": 0,
        "extraRegistryIds": sorted(plan.extra_registry_ids),
        "foreignReferences": [],
        "spillRemoved": [],
    }
    base = run_dir(ctx, run_id)
    os.makedirs(fs_path(os.path.join(base, "backups")), exist_ok=True)
    registry_source = os.path.join(ctx.storages_root, "workspace.json")
    shutil.copyfile(fs_path(registry_source),
                    fs_path(os.path.join(base, "backups", "workspace.json")))
    write_manifest(ctx, manifest, run_id)

    return execute_deletion(ctx, manifest, run_id, plan)


def execute_deletion(ctx, manifest, run_id, plan):
    """Шаги 3–9 п. 5.7: перенос, реестр, метки, отчёты."""
    by_id = {entry.id: entry for entry in plan.entries}
    failed_roots = set()

    # Шаг 3: перенос по одной сессии (сначала дочерние, затем корень).
    for entry in plan.entries:
        if entry.role == "descendant" and entry.parent in failed_roots:
            entry.state = "skipped"
            continue
        try:
            move_into_quarantine(ctx, entry, run_id)
        except (OSError, PruneError) as exc:
            entry.state = "skipped"
            detail = getattr(exc, "message", str(exc))
            ctx.warn("не удалось перенести %s: %s" % (entry.id, detail))
            if entry.role == "root":
                failed_roots.add(entry.id)
            else:
                failed_roots.add(entry.parent)
                _rollback_children(ctx, manifest, run_id, entry.parent)
            manifest["skipped"].append({"id": entry.id, "reason": "move-failed"})
        manifest["sessions"] = [e.as_manifest(ctx) for e in plan.entries]
        write_manifest(ctx, manifest, run_id)

    manifest["status"] = "sessions-moved"
    manifest["sessions"] = [e.as_manifest(ctx) for e in plan.entries]
    write_manifest(ctx, manifest, run_id)

    # Шаг 5: реестр — для перенесённых и для missing.
    doomed = {e.id for e in plan.entries if e.state == "moved"} | plan.extra_registry_ids
    if doomed:
        registry = Registry(ctx).load()
        registry.remove_sessions(doomed)
        registry.save()
    manifest["status"] = "registry-updated"
    write_manifest(ctx, manifest, run_id)

    # Шаг 6: метки.
    removed_roots = [e.id for e in plan.entries if e.role == "root" and e.state == "moved"]
    if removed_roots and os.path.exists(fs_path(marks_path(ctx))):
        marks = read_marks(ctx)
        for sid in removed_roots:
            marks.pop(sid, None)
        write_marks(ctx, marks)

    # Шаг 7: spill и посторонние ссылки.
    manifest["spillRemoved"] = [rel_to_home(ctx, p) if p.startswith(ctx.dsh_home) else p
                               for p in cleanup_spill(ctx, doomed)]
    manifest["foreignReferences"] = find_foreign_references(ctx, doomed)

    # Шаг 8: --purge.
    if manifest["mode"] == "purge":
        for sub in ("sessions", "projcache"):
            target = os.path.join(run_dir(ctx, run_id), sub)
            if os.path.isdir(fs_path(target)):
                shutil.rmtree(fs_path(target))
        for entry in plan.entries:
            if entry.state == "moved":
                entry.state = "purged"

    # Шаг 9: итог.
    manifest["status"] = "done"
    manifest["finishedAt"] = now_iso_ms_z()
    manifest["sessions"] = [e.as_manifest(ctx) for e in plan.entries]
    manifest["freedBytes"] = sum(e.size_bytes for e in plan.entries if e.state != "skipped")
    write_manifest(ctx, manifest, run_id)

    deleted = sorted(doomed)
    last_run = {
        "schema": SCHEMA_VERSION,
        "runId": run_id,
        "finishedAt": manifest["finishedAt"],
        "status": "done",
        "mode": manifest["mode"],
        "deleted": deleted,
        "skipped": [item for item in manifest["skipped"]],
        "freedBytes": manifest["freedBytes"],
    }
    os.makedirs(fs_path(ctx.trash_dir), exist_ok=True)
    write_json_atomic(os.path.join(ctx.trash_dir, "last-run.json"), last_run)

    report_deletion(ctx, manifest, plan, run_id)
    if has_blocking_skips(manifest["skipped"]) or failed_roots:
        return EXIT_PARTIAL
    return EXIT_OK


def _rollback_children(ctx, manifest, run_id, root_id):
    """Возвращает уже перенесённые дочерние сессии корня обратно."""
    for item in manifest.get("sessions", []):
        if item.get("state") != "moved" or item.get("role") != "descendant":
            continue
        rel_dir = item.get("relDir") or ""
        source = os.path.join(run_dir(ctx, run_id), *rel_dir.split("/"))
        original = os.path.join(ctx.dsh_home, *rel_dir.split("/"))
        if not os.path.exists(fs_path(source)) or os.path.exists(fs_path(original)):
            continue
        try:
            os.makedirs(fs_path(os.path.dirname(original)), exist_ok=True)
            os.rename(fs_path(source), fs_path(original))
            item["state"] = "planned"
        except OSError as exc:
            ctx.warn("не удалось вернуть %s: %s" % (item.get("id"), exc))


def report_deletion(ctx, manifest, plan, run_id):
    # deleted включает и перенесённые, и вычищенные из реестра missing (п. 4.3).
    deleted_all = sorted(e.id for e in plan.entries if e.state != "skipped") \
        + sorted(plan.extra_registry_ids)
    if ctx.json:
        sys.stdout.write(json.dumps({
            "ok": True, "command": "delete", "runId": run_id, "mode": manifest["mode"],
            "status": manifest["status"],
            "deleted": deleted_all,
            "skipped": manifest["skipped"], "freedBytes": manifest["freedBytes"],
            "foreignReferences": manifest["foreignReferences"],
            "spillRemoved": manifest["spillRemoved"], "warnings": ctx.warnings,
        }, ensure_ascii=False, indent=2) + "\n")
        return
    ctx.say("")
    ctx.say("Готово. Запуск: %s" % run_id)
    ctx.say("Удалено сессий: %d, освобождено: %.1f КБ"
            % (len(deleted_all), manifest["freedBytes"] / 1024.0))
    if manifest["mode"] == "quarantine":
        ctx.say("Данные в карантине: %s" % os.path.join(run_dir(ctx, run_id)))
        ctx.say("Восстановить: python dsh-session-prune.py restore %s" % run_id)
        ctx.say("Стереть окончательно: python dsh-session-prune.py purge %s" % run_id)
    else:
        ctx.say("Режим --purge: данные стёрты окончательно.")
    if manifest["foreignReferences"]:
        ctx.say("")
        ctx.say("Ссылки на удалённые id остались в файлах (не изменялись):")
        for path in manifest["foreignReferences"]:
            ctx.say("  " + path)
    if plan.skipped:
        ctx.say("")
        ctx.say("Пропущено: %d (см. отчёт)" % len(plan.skipped))


# ==========================================================================
# Команда restore
# ==========================================================================

def cmd_restore(ctx):
    args = ctx.args
    run_id = args.run_id
    manifest = read_manifest(ctx, run_id)
    if manifest.get("mode") != "quarantine":
        raise PruneError("запуск %s выполнен в режиме %s: восстановление невозможно"
                         % (run_id, manifest.get("mode")))
    ensure_dsh_stopped(ctx)
    only = set(args.id) if args.id else None
    ask_confirmation(ctx, "Сессии запуска %s будут возвращены на прежние места." % run_id)

    restored, skipped = restore_from_quarantine(ctx, manifest, run_id, only)
    attachments_back = restore_attachments(ctx, manifest, run_id)
    pending = [item for item in manifest.get("sessions", [])
               if item.get("state") == "moved"]
    manifest["status"] = "restored" if not pending and not skipped else \
        ("partially-restored" if restored or pending else "restored")
    if not restored and not pending:
        pass
    manifest["finishedAt"] = now_iso_ms_z()
    write_manifest(ctx, manifest, run_id)

    if ctx.json:
        sys.stdout.write(json.dumps({"ok": True, "command": "restore", "runId": run_id,
                                     "restored": restored, "skipped": skipped,
                                     "attachmentsRestored": attachments_back,
                                     "status": manifest["status"],
                                     "warnings": ctx.warnings},
                                    ensure_ascii=False, indent=2) + "\n")
    else:
        ctx.say("Восстановлено сессий: %d" % len(restored))
        if attachments_back:
            ctx.say("Восстановлено объектов вложений: %d" % attachments_back)
        for item in skipped:
            ctx.say("  пропущено %s — %s" % (item["id"], item["reason"]))
        if pending:
            ctx.say("Осталось в карантине: %d" % len(pending))
    return EXIT_PARTIAL if skipped else EXIT_OK


def restore_attachments(ctx, manifest, run_id):
    """Вернуть объекты вложений, перенесённые `gc-attachments`.

    Возвращает число восстановленных объектов. Запуски удаления сессий
    вложений не трогают, поэтому для них это ничего не делает.
    """
    entries = manifest.get("attachments") or []
    if not entries:
        return 0
    base = os.path.join(run_dir(ctx, run_id), "attachments")
    if not os.path.isdir(fs_path(base)):
        return 0
    restored = 0
    for item in entries:
        if item.get("state") != "moved":
            continue
        kind = item.get("kind")
        digest = item.get("digest")
        if kind not in ATTACHMENT_OBJECT_KINDS or not isinstance(digest, str):
            continue
        source = os.path.join(base, kind, digest[:2], digest)
        target = os.path.join(attachments_root(ctx), "v1", kind, digest[:2], digest)
        if not os.path.exists(fs_path(source)) or os.path.exists(fs_path(target)):
            continue
        try:
            os.makedirs(fs_path(os.path.dirname(target)), exist_ok=True)
            os.rename(fs_path(source), fs_path(target))
        except OSError as exc:
            ctx.warn("не удалось вернуть вложение %s: %s" % (digest[:16], exc))
            continue
        for name in item.get("aliases") or []:
            alias_source = os.path.join(base, "files", digest[:2], digest, name)
            alias_target = os.path.join(attachments_root(ctx), "v1", "files",
                                        digest[:2], digest, name)
            if not os.path.exists(fs_path(alias_source)) or os.path.exists(fs_path(alias_target)):
                continue
            try:
                os.makedirs(fs_path(os.path.dirname(alias_target)), exist_ok=True)
                os.rename(fs_path(alias_source), fs_path(alias_target))
            except OSError as exc:
                ctx.warn("не удалось вернуть ссылку %s: %s" % (name, exc))
        item["state"] = "restored"
        restored += 1
    return restored


# ==========================================================================
# Команды purge и runs
# ==========================================================================

def dir_usage(path):
    total = 0
    for root, _dirs, files in os.walk(fs_path(path)):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def cmd_runs(ctx):
    runs = []
    for run_id in list_runs(ctx):
        try:
            manifest = read_manifest(ctx, run_id)
        except PruneError as exc:
            runs.append({"runId": run_id, "status": "unreadable", "error": exc.message})
            continue
        sessions = manifest.get("sessions", [])
        runs.append({
            "runId": run_id,
            "startedAt": manifest.get("startedAt"),
            "finishedAt": manifest.get("finishedAt"),
            "mode": manifest.get("mode"),
            "status": manifest.get("status"),
            "sessions": len(sessions),
            "bytes": dir_usage(run_dir(ctx, run_id)),
        })
    if ctx.json:
        sys.stdout.write(json.dumps({"ok": True, "command": "runs", "runs": runs},
                                    ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK
    if not runs:
        ctx.say("Запусков нет.")
        return EXIT_OK
    ctx.say("%-24s %-20s %-10s %-16s %4s %10s" %
            ("ЗАПУСК", "ЗАВЕРШЁН", "РЕЖИМ", "СТАТУС", "СЕСС", "РАЗМЕР"))
    for row in runs:
        ctx.say("%-24s %-20s %-10s %-16s %4s %9.1f КБ" %
                (row["runId"], (row.get("finishedAt") or "-")[:19], row.get("mode") or "-",
                 row.get("status") or "-", row.get("sessions", "-"),
                 (row.get("bytes") or 0) / 1024.0))
    return EXIT_OK


def cmd_usage(ctx):
    """Сколько занимают карантин и вложения (только чтение).

    Карантин считается всегда — это собственные каталоги функции. Вложения
    считаются только с `--deep`: для них нужно прочитать все логи целиком.
    """
    runs = []
    total = 0
    for run_id in list_runs(ctx):
        size = dir_usage(run_dir(ctx, run_id))
        try:
            manifest = read_manifest(ctx, run_id)
        except PruneError:
            manifest = None
        runs.append({
            "runId": run_id,
            "status": (manifest or {}).get("status") or "unreadable",
            "kind": (manifest or {}).get("kind") or "delete",
            "sessions": len((manifest or {}).get("sessions") or []),
            "bytes": size,
        })
        total += size

    result = {"ok": True, "command": "usage",
              "quarantine": {"runs": runs, "totalBytes": total}}
    if getattr(ctx.args, "deep", False):
        usage = attachment_usage(ctx)
        result["attachments"] = {
            "objects": usage["objects"],
            "orphanObjects": len(usage["orphans"]),
            "totalBytes": usage["totalBytes"],
            "orphanBytes": usage["orphanBytes"],
            "scannedFiles": usage["scannedFiles"],
            "errors": [{"path": p, "error": e} for p, e in usage["errors"]],
        }
    if ctx.json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK
    ctx.say("Карантин: запусков %d, объём %.1f КБ" % (len(runs), total / 1024.0))
    if not runs:
        ctx.say("  (пусто)")
    for row in runs:
        ctx.say("  %-24s %-16s %4s  %9.1f КБ"
                % (row["runId"], row["status"], row["sessions"], row["bytes"] / 1024.0))
    if "attachments" in result:
        info = result["attachments"]
        ctx.say("Вложения: объектов %d, из них без ссылок %d, объём %.1f КБ"
                % (info["objects"], info["orphanObjects"], info["totalBytes"] / 1024.0))
    return EXIT_OK


def cmd_purge(ctx):
    args = ctx.args
    targets = []
    if args.all:
        targets = list_runs(ctx)
    elif args.older_than is not None:
        cutoff = datetime.datetime.now(datetime.timezone.utc) - \
            datetime.timedelta(days=args.older_than)
        for run_id in list_runs(ctx):
            try:
                manifest = read_manifest(ctx, run_id)
            except PruneError:
                continue
            stamp = manifest.get("finishedAt") or manifest.get("startedAt")
            if not stamp:
                continue
            try:
                when = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ")
            except ValueError:
                try:
                    when = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
                except ValueError:
                    continue
            if when.replace(tzinfo=datetime.timezone.utc) < cutoff:
                targets.append(run_id)
    elif args.run_id:
        targets = [args.run_id]
    else:
        raise _error_with(EXIT_ARGS, "укажите RUN_ID, --all или --older-than DAYS")

    if not targets:
        ctx.say("Нечего удалять.")
        return EXIT_OK
    ctx.say("Будут стёрты каталоги запусков:")
    for run_id in targets:
        ctx.say("  %s (%.1f КБ)" % (run_id, dir_usage(run_dir(ctx, run_id)) / 1024.0))
    ask_confirmation(ctx, "Это действие необратимо.")
    removed = []
    for run_id in targets:
        path = run_dir(ctx, run_id)
        if not os.path.isdir(fs_path(path)):
            ctx.warn("каталог запуска %s не найден" % run_id)
            continue
        shutil.rmtree(fs_path(path))
        removed.append(run_id)
    if ctx.json:
        sys.stdout.write(json.dumps({"ok": True, "command": "purge",
                                     "removed": removed, "warnings": ctx.warnings},
                                    ensure_ascii=False, indent=2) + "\n")
    else:
        ctx.say("Стёрто запусков: %d" % len(removed))
    return EXIT_OK


# ==========================================================================
# Команда doctor
# ==========================================================================

def doctor_findings(ctx, data):
    """Расхождения, которые видит doctor (только чтение)."""
    findings = {
        "registryWithoutLog": [],
        "projcacheWithoutSession": [],
        "marksInvalid": [],
        "unfinishedRuns": [],
        "unaccountedDirs": [],
    }
    registry = data["registry"]
    if registry is None:
        raise FormatError("не удалось прочитать реестр workspace: %s"
                          % os.path.join(ctx.storages_root, "workspace.json"))
    known = set(data["by_id"])
    for sid in registry.archived:
        if sid not in known:
            findings["registryWithoutLog"].append({"id": sid, "where": "archivedSessionIds"})
    for wid, rec in registry.workspaces.items():
        for sid in rec.get("sessionIds", []):
            if sid not in known:
                findings["registryWithoutLog"].append({"id": sid, "where": wid})

    projcache_dir = os.path.join(ctx.storages_root, "session_projcache", "sessions")
    if os.path.isdir(fs_path(projcache_dir)):
        for name in sorted(os.listdir(fs_path(projcache_dir))):
            if not name.endswith(".json"):
                continue
            sid = name[:-len(".json")]
            if sid not in known:
                findings["projcacheWithoutSession"].append(sid)
            base = sid + ".json."
            if name.startswith(base):
                findings["projcacheWithoutSession"].append(sid)

    archived = set(registry.archived)
    for sid, mark in data["marks"].items():
        if sid not in known:
            findings["marksInvalid"].append({"id": sid, "reason": "no-session"})
        elif sid not in archived:
            findings["marksInvalid"].append({"id": sid, "reason": "not-archived"})

    for run_id in list_runs(ctx):
        try:
            manifest = read_manifest(ctx, run_id)
        except PruneError:
            findings["unfinishedRuns"].append({"runId": run_id, "status": "unreadable"})
            continue
        if manifest.get("status") not in ("done", "restored"):
            findings["unfinishedRuns"].append({"runId": run_id,
                                               "status": manifest.get("status")})

    accounted = set()
    for rec in registry.workspaces.values():
        accounted.update(rec.get("sessionIds", []))
    for sid, session in data["by_id"].items():
        if sid not in accounted:
            findings["unaccountedDirs"].append({"id": sid,
                                                "project": session.project})
    return findings


def cmd_doctor(ctx):
    args = ctx.args
    data = collect_rows(ctx)
    findings = doctor_findings(ctx, data)

    problems = (len(findings["registryWithoutLog"]) + len(findings["projcacheWithoutSession"])
                + len(findings["marksInvalid"]) + len(findings["unfinishedRuns"]))
    if ctx.json and not args.fix:
        sys.stdout.write(json.dumps({"ok": True, "command": "doctor",
                                     "problems": problems, "findings": findings,
                                     "warnings": ctx.warnings},
                                    ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK if problems == 0 else EXIT_PARTIAL

    if not args.fix:
        if problems == 0:
            ctx.say("Замечаний нет.")
        else:
            ctx.say("Найдено замечаний: %d" % problems)
            _print_findings(ctx, findings)
        if findings["unaccountedDirs"]:
            ctx.say("")
            ctx.say("Каталоги сессий, не числящиеся ни в одном workspace "
                    "(это может быть нормой): %d" % len(findings["unaccountedDirs"]))
            for item in findings["unaccountedDirs"][:20]:
                ctx.say("  %s  (%s)" % (item["id"], item["project"]))
        return EXIT_OK if problems == 0 else EXIT_PARTIAL

    # doctor --fix
    ensure_dsh_stopped(ctx)
    if problems == 0:
        completed = finish_interrupted_runs(ctx, findings["unfinishedRuns"])
        ctx.say("Замечаний, требующих правки, нет. Доведено запусков: %d" % completed)
        return EXIT_OK
    _print_findings(ctx, findings)
    ask_confirmation(ctx, "doctor --fix приведёт служебные файлы в согласованное состояние.")
    return doctor_apply_fixes(ctx, data, findings)


def _print_findings(ctx, findings):
    sections = (
        ("registryWithoutLog", "id в workspace.json без каталога сессии"),
        ("projcacheWithoutSession", "файлы кэша проекций без сессии"),
        ("marksInvalid", "метки на несуществующие или неархивные сессии"),
        ("unfinishedRuns", "незавершённые запуски"),
    )
    for key, title in sections:
        items = findings[key]
        if not items:
            continue
        ctx.say("")
        ctx.say("%s: %d" % (title, len(items)))
        for item in items[:20]:
            if isinstance(item, dict):
                ctx.say("  %s %s" % (item.get("id") or item.get("runId"),
                                     item.get("reason") or item.get("where")
                                     or item.get("status") or ""))
            else:
                ctx.say("  %s" % item)


def doctor_apply_fixes(ctx, data, findings):
    """Вычищает первые три категории и доводит прерванные запуски."""
    registry = Registry(ctx).load()
    removed_ids = sorted({item["id"] for item in findings["registryWithoutLog"]})
    projcache_ids = sorted(set(findings["projcacheWithoutSession"]))
    mark_ids = sorted({item["id"] for item in findings["marksInvalid"]})

    run_id = new_run_id()
    manifest = {
        "schema": SCHEMA_VERSION,
        "runId": run_id,
        "tool": {"name": TOOL_NAME, "version": TOOL_VERSION},
        "dshHome": ctx.dsh_home,
        "mode": "quarantine",
        "status": "planned",
        "startedAt": now_iso_ms_z(),
        "finishedAt": None,
        "sessions": [],
        "skipped": [],
        "freedBytes": 0,
        "extraRegistryIds": removed_ids,
        "foreignReferences": [],
        "spillRemoved": [],
    }
    base = run_dir(ctx, run_id)
    os.makedirs(fs_path(os.path.join(base, "backups")), exist_ok=True)
    shutil.copyfile(fs_path(os.path.join(ctx.storages_root, "workspace.json")),
                    fs_path(os.path.join(base, "backups", "workspace.json")))

    if removed_ids:
        registry.remove_sessions(removed_ids)
        registry.save()

    projcache_dir = os.path.join(base, "projcache")
    for sid in projcache_ids:
        source = projcache_file(ctx, sid)
        if not os.path.exists(fs_path(source)):
            continue
        os.makedirs(fs_path(projcache_dir), exist_ok=True)
        os.rename(fs_path(source), fs_path(os.path.join(projcache_dir,
                                                        os.path.basename(source))))
    if mark_ids and os.path.exists(fs_path(marks_path(ctx))):
        marks = read_marks(ctx)
        for sid in mark_ids:
            marks.pop(sid, None)
        write_marks(ctx, marks)

    manifest["status"] = "done"
    manifest["finishedAt"] = now_iso_ms_z()
    manifest["registryFixed"] = removed_ids
    manifest["projcacheMoved"] = projcache_ids
    manifest["marksRemoved"] = mark_ids
    write_manifest(ctx, manifest, run_id)

    completed = finish_interrupted_runs(ctx, findings["unfinishedRuns"])
    if ctx.json:
        sys.stdout.write(json.dumps({"ok": True, "command": "doctor", "fixed": True,
                                     "runId": run_id, "registryFixed": removed_ids,
                                     "projcacheMoved": projcache_ids,
                                     "marksRemoved": mark_ids,
                                     "runsCompleted": completed,
                                     "warnings": ctx.warnings},
                                    ensure_ascii=False, indent=2) + "\n")
    else:
        ctx.say("Исправлено: реестр %d, кэш проекций %d, метки %d, запусков доведено %d"
                % (len(removed_ids), len(projcache_ids), len(mark_ids), completed))
    return EXIT_OK


def actually_moved(ctx, run_id, item):
    """Перенесён ли каталог сессии на самом деле (для прерванных запусков).

    Запуск мог прерваться между os.rename и записью манифеста, поэтому одного
    поля state недостаточно: проверяем карантин и исходное место.
    """
    rel_dir = item.get("relDir")
    if not rel_dir:
        return False
    quarantined = os.path.join(run_dir(ctx, run_id), *rel_dir.split("/"))
    original = os.path.join(ctx.dsh_home, *rel_dir.split("/"))
    return os.path.isdir(fs_path(quarantined)) and not os.path.exists(fs_path(original))


def finish_interrupted_runs(ctx, runs):
    """Доводит прерванные запуски по журналу (шаги 5–9 п. 5.7)."""
    completed = 0
    for item in runs:
        run_id = item.get("runId")
        if not run_id or item.get("status") == "unreadable":
            continue
        try:
            manifest = read_manifest(ctx, run_id)
        except PruneError:
            continue
        if manifest.get("status") in ("done", "restored", "partially-restored"):
            continue
        moved = []
        for entry in manifest.get("sessions", []):
            if entry.get("state") == "moved":
                moved.append(entry)
                continue
            if entry.get("state") == "planned" and actually_moved(ctx, run_id, entry):
                entry["state"] = "moved"
                moved.append(entry)
        doomed = {s.get("id") for s in moved if s.get("id")}
        doomed |= set(manifest.get("extraRegistryIds") or [])
        if doomed:
            registry = Registry(ctx).load()
            registry.remove_sessions(doomed)
            registry.save()
        roots = [s.get("id") for s in moved if s.get("role") == "root"]
        if roots and os.path.exists(fs_path(marks_path(ctx))):
            marks = read_marks(ctx)
            for sid in roots:
                marks.pop(sid, None)
            write_marks(ctx, marks)
        manifest["spillRemoved"] = cleanup_spill(ctx, doomed)
        manifest["foreignReferences"] = find_foreign_references(ctx, doomed)
        if manifest.get("mode") == "purge":
            for sub in ("sessions", "projcache"):
                target = os.path.join(run_dir(ctx, run_id), sub)
                if os.path.isdir(fs_path(target)):
                    shutil.rmtree(fs_path(target))
            for item_entry in manifest.get("sessions", []):
                if item_entry.get("state") == "moved":
                    item_entry["state"] = "purged"
        manifest["status"] = "done"
        manifest["finishedAt"] = now_iso_ms_z()
        manifest["freedBytes"] = sum(s.get("bytes") or 0 for s in manifest.get("sessions", [])
                                     if s.get("state") != "skipped")
        write_manifest(ctx, manifest, run_id)
        ctx.warn("запуск %s доведён до состояния done (был прерван)" % run_id)
        completed += 1
    return completed


# ==========================================================================
# Вложения: сборка мусора (этап 3, п. 7.1)
# ==========================================================================

# Объекты адресуются по содержимому: `sha256:<64 hex>`. Один объект общий для
# всех сессий и форков, поэтому объект можно убрать только тогда, когда его
# идентификатор не встречается НИГДЕ в оставшихся данных, включая карантин.
ATTACHMENT_ID = re.compile(rb"sha256:([0-9a-f]{64})")

# Раскладка хранения вложений (dsh-attachment-local, v1):
#   objects/<pp>/<sha256>              изображения: один объект на содержимое
#   file-objects/<pp>/<sha256>         обычные файлы: канонический объект
#   files/<pp>/<sha256>/<имя>          жёсткая ссылка на тот же объект
#   tmp/                               незавершённые записи
ATTACHMENT_OBJECT_KINDS = ("objects", "file-objects", "files")


def attachments_root(ctx):
    return os.path.join(ctx.dsh_home, "attachments")


def scan_attachment_references(ctx, *, extra_roots=()):
    """Собрать все идентификаторы вложений, на которые есть ссылки.

    Консервативно: распаковываются и читаются целиком все логи сессий
    (включая карантин), кэш проекций и служебные JSON. Идентификатор —
    ровно `sha256:<64 hex>`; совпадение ищется в байтах, поэтому не зависит
    от схемы событий.

    Возвращает (ссылки, прочитано_файлов, список_ошибок).
    """
    referenced = set()
    read_files = 0
    errors = []
    roots = [
        ctx.sessions_root,
        os.path.join(ctx.trash_dir, "runs"),
        ctx.storages_root,
    ] + [r for r in extra_roots if r]
    for root in roots:
        if not os.path.isdir(fs_path(root)):
            continue
        for dirpath, _dirnames, filenames in os.walk(fs_path(root)):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    if os.path.islink(path):
                        continue
                    if name.endswith(".zstd"):
                        data, problem = decompress_log_file(path)
                        if data is None:
                            errors.append((path, problem))
                            continue
                    else:
                        with open(path, "rb") as handle:
                            data = handle.read()
                except OSError as exc:
                    errors.append((path, str(exc)))
                    continue
                read_files += 1
                for match in ATTACHMENT_ID.findall(data):
                    referenced.add(match.decode("ascii"))
    return referenced, read_files, errors


def decompress_log_file(path):
    """Прочитать .zstd целиком.

    @returns (данные, ошибка): данные — bytes при успехе, иначе None, а во
        втором элементе причина. Отсутствие распаковщика и повреждённый файл
        различаются: в обоих случаях сборка мусора запрещена, но сообщение
        должно объяснять, что именно случилось.
    """
    reader = HeaderReader()
    if not reader.zstd_available:
        return None, "распаковщик .zstd недоступен"
    try:
        if reader._mode == "compression.zstd":
            with open(fs_path(path), "rb") as handle:
                return reader._zstd_module.ZstdFile(handle).read(), None
        if reader._mode == "zstandard":
            with open(fs_path(path), "rb") as handle:
                return reader._zstd_module.ZstdDecompressor().stream_reader(handle).read(), None
        with open(fs_path(path), "rb") as handle:
            proc = subprocess.Popen(["zstd", "-dc", "-q"], stdin=handle,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            out, _ = proc.communicate()
            return out, None
    except Exception as exc:                           # noqa: BLE001 — распаковщик может бросить своё
        return None, "не удалось распаковать: %s" % exc


def iter_attachment_objects(ctx):
    """Объекты вложений: (вид, sha256, путь, размер).

    `files/` пропускается: это жёсткие ссылки на объекты `file-objects/`,
    и удалять их отдельно значило бы считать один объект дважды.
    """
    root = attachments_root(ctx)
    found = []
    for kind in ("objects", "file-objects"):
        base = os.path.join(root, "v1", kind)
        if not os.path.isdir(fs_path(base)):
            continue
        for dirpath, _dirnames, filenames in os.walk(fs_path(base)):
            for name in filenames:
                if not re.fullmatch(r"[0-9a-f]{64}", name):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                found.append((kind, name, path, size))
    return found


def attachment_alias_paths(ctx, digest):
    """Жёсткие ссылки `files/<pp>/<sha256>/<имя>` для одного объекта."""
    base = os.path.join(attachments_root(ctx), "v1", "files", digest[:2], digest)
    if not os.path.isdir(fs_path(base)):
        return []
    try:
        return [os.path.join(base, name) for name in sorted(os.listdir(fs_path(base)))]
    except OSError:
        return []


def attachment_usage(ctx):
    """Сводка по вложениям для `list` и для страницы плагина."""
    objects = iter_attachment_objects(ctx)
    referenced, read_files, errors = scan_attachment_references(ctx)
    total_bytes = sum(size for _kind, _digest, _path, size in objects)
    orphans = [(kind, digest, path, size) for kind, digest, path, size in objects
               if digest not in referenced]
    return {
        "objects": len(objects),
        "referenced": len(referenced),
        "orphans": orphans,
        "totalBytes": total_bytes,
        "orphanBytes": sum(size for _k, _d, _p, size in orphans),
        "scannedFiles": read_files,
        "errors": errors,
        "zstdAvailable": HeaderReader().zstd_available,
    }


def cmd_gc_attachments(ctx):
    args = ctx.args
    usage = attachment_usage(ctx)
    orphans = usage["orphans"]

    # В режиме --json подсказать подтверждение нельзя, поэтому без --yes
    # команда только показывает находки и выходит.
    if ctx.json and not args.yes:
        sys.stdout.write(json.dumps({
            "ok": True, "command": "gc-attachments",
            "objects": usage["objects"], "referenced": usage["referenced"],
            "orphans": [{"digest": d, "bytes": s, "kind": k} for k, d, _p, s in orphans],
            "totalBytes": usage["totalBytes"], "orphanBytes": usage["orphanBytes"],
            "scannedFiles": usage["scannedFiles"],
            "errors": [{"path": p, "error": e} for p, e in usage["errors"]],
            "warnings": ctx.warnings,
        }, ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK

    if not ctx.json:
        ctx.say("Вложения DSH: объектов %d, из них без ссылок %d"
                % (usage["objects"], len(orphans)))
        ctx.say("Объём: %.1f КБ, из них без ссылок %.1f КБ"
                % (usage["totalBytes"] / 1024.0, usage["orphanBytes"] / 1024.0))
        ctx.say("Просмотрено файлов со ссылками: %d" % usage["scannedFiles"])
        if not usage["zstdAvailable"]:
            ctx.warn("распаковщик .zstd недоступен: часть логов не проверена, "
                     "сборка мусора запрещена")
        for path, error in usage["errors"][:10]:
            ctx.warn("не прочитан %s: %s" % (path, error))

    # Безопасность важнее полноты: при недоступном распаковщике или ошибках
    # чтения часть ссылок не увидена, и объект может показаться мусором.
    if not usage["zstdAvailable"]:
        raise FormatError(
            "распаковщик .zstd недоступен, поэтому не все логи проверены на ссылки. "
            "Сборка мусора отменена: объект, который кажется ненужным, может "
            "использоваться в непрочитанном логе.")
    if usage["errors"]:
        raise FormatError(
            "не удалось прочитать %d файл(ов) со ссылками. Сборка мусора отменена, "
            "чтобы не удалить используемый объект. Подробности — с --json."
            % len(usage["errors"]))

    if not orphans:
        if ctx.json:
            sys.stdout.write(json.dumps({"ok": True, "command": "gc-attachments",
                                         "moved": [], "removed": [],
                                         "freedBytes": 0, "runId": None,
                                         "warnings": ctx.warnings},
                                        ensure_ascii=False, indent=2) + "\n")
        else:
            ctx.say("Мусора нет: на каждый объект есть ссылка.")
        return EXIT_OK

    for kind, digest, path, size in orphans:
        ctx.say("  лишний %-12s %s  %.1f КБ" % (kind, digest[:16] + "…", size / 1024.0))
    ask_confirmation(ctx, "Объекты будут перенесены в карантин (не стёрты).")

    run_id = new_run_id()
    manifest = {
        "schema": SCHEMA_VERSION,
        "runId": run_id,
        "tool": {"name": TOOL_NAME, "version": TOOL_VERSION},
        "dshHome": ctx.dsh_home,
        "mode": "quarantine",
        "kind": "gc-attachments",
        "status": "planned",
        "startedAt": now_iso_ms_z(),
        "finishedAt": None,
        "sessions": [],
        "skipped": [],
        "freedBytes": 0,
        "attachments": [],
        "foreignReferences": [],
        "spillRemoved": [],
    }
    base = run_dir(ctx, run_id)
    # Карантинный каталог нужен только в режиме карантина: при --purge-gc
    # объекты стираются сразу, и пустой каталог остался бы мусором.
    if not args.purge_gc:
        os.makedirs(fs_path(os.path.join(base, "attachments")), exist_ok=True)

    moved = []
    freed = 0
    for kind, digest, path, size in orphans:
        if args.purge_gc:
            try:
                for alias in attachment_alias_paths(ctx, digest):
                    if os.path.isfile(fs_path(alias)):
                        os.unlink(fs_path(alias))
                os.unlink(fs_path(path))
                _remove_empty_dirs(os.path.dirname(path), os.path.join(
                    attachments_root(ctx), "v1", kind))
                moved.append({"kind": kind, "digest": digest, "bytes": size,
                              "state": "purged"})
                freed += size
            except OSError as exc:
                ctx.warn("не удалось стереть %s: %s" % (digest[:16], exc))
                manifest["skipped"].append({"id": digest, "reason": "purge-failed"})
            continue
        target = os.path.join(base, "attachments", kind, digest[:2], digest)
        try:
            os.makedirs(fs_path(os.path.dirname(target)), exist_ok=True)
            os.rename(fs_path(path), fs_path(target))
            aliases = []
            for alias in attachment_alias_paths(ctx, digest):
                name = os.path.basename(alias)
                alias_target = os.path.join(base, "attachments", "files",
                                            digest[:2], digest, name)
                os.makedirs(fs_path(os.path.dirname(alias_target)), exist_ok=True)
                os.rename(fs_path(alias), fs_path(alias_target))
                aliases.append(name)
            _remove_empty_dirs(os.path.dirname(path),
                               os.path.join(attachments_root(ctx), "v1", kind))
            moved.append({"kind": kind, "digest": digest, "bytes": size,
                          "aliases": aliases, "state": "moved"})
            freed += size
        except OSError as exc:
            ctx.warn("не удалось перенести %s: %s" % (digest[:16], exc))
            manifest["skipped"].append({"id": digest, "reason": "move-failed"})

    manifest["attachments"] = moved
    manifest["freedBytes"] = freed
    manifest["status"] = "done"
    manifest["finishedAt"] = now_iso_ms_z()
    write_manifest(ctx, manifest, run_id)

    last_run = {
        "schema": SCHEMA_VERSION, "runId": run_id, "finishedAt": manifest["finishedAt"],
        "status": "done", "mode": manifest["mode"], "kind": "gc-attachments",
        "deleted": [item["digest"] for item in moved], "skipped": manifest["skipped"],
        "freedBytes": freed,
    }
    os.makedirs(fs_path(ctx.trash_dir), exist_ok=True)
    write_json_atomic(os.path.join(ctx.trash_dir, "last-run.json"), last_run)

    if ctx.json:
        sys.stdout.write(json.dumps({
            "ok": True, "command": "gc-attachments", "runId": run_id,
            "moved": moved, "freedBytes": freed, "warnings": ctx.warnings,
        }, ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK
    ctx.say("")
    ctx.say("Перенесено объектов: %d, освобождено: %.1f КБ" % (len(moved), freed / 1024.0))
    if args.purge_gc:
        ctx.say("Режим --purge-gc: объекты стёрты окончательно.")
    else:
        ctx.say("Данные в карантине: %s" % base)
        ctx.say("Восстановить: python dsh-session-prune.py restore %s" % run_id)
    return EXIT_OK if not manifest["skipped"] else EXIT_PARTIAL


def _remove_empty_dirs(start, stop):
    """Убрать опустевшие каталоги от start вверх до stop (не включая stop)."""
    current = os.path.abspath(start)
    limit = os.path.abspath(stop)
    while current.startswith(limit) and current != limit:
        try:
            if os.listdir(fs_path(current)):
                return
            os.rmdir(fs_path(current))
        except OSError:
            return
        current = os.path.dirname(current)


# ==========================================================================
# Данные сторонних плагинов (этап 3, п. 7.2)
# ==========================================================================

# Реестр правил: как убрать запись об удалённой сессии из чужого файла.
# Правило применяется только по явному согласию пользователя (--clean --yes).
#
# `keyPattern` описывает, как выглядит ключ-идентификатор сессии в этом файле.
# Удалённой считается запись, чей ключ подходит под образец, но самой сессии
# нет ни в реестре, ни на диске: удаление убирает id из реестра, поэтому
# «вычислить пропавшие» из реестра нельзя — образец ключа и есть источник.
THIRD_PARTY_RULES = (
    {
        "id": "routerai-costs",
        "plugin": "@router-ai/dsh-plugin-routerai",
        "path": ("routerai", "costs.json"),
        "kind": "top-level-key",
        "keyPattern": r"^session-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        "note": "стоимость по сессиям: ключ верхнего уровня = id сессии",
    },
)


def third_party_targets(ctx):
    """Файлы сторонних плагинов, где могут остаться id удалённых сессий."""
    out = []
    for rule in THIRD_PARTY_RULES:
        path = os.path.join(ctx.dsh_home, *rule["path"])
        out.append({"rule": rule, "path": path, "exists": os.path.exists(fs_path(path))})
    return out


def clean_third_party(ctx, live_ids, *, apply_changes):
    """Найти (и при apply_changes убрать) записи об удалённых id в файлах плагинов.

    @param live_ids - идентификаторы существующих сессий: всё, что подходит под
        образец ключа, но сюда не входит, считается следом удаления.
    @param apply_changes - False только показывает, True убирает записи.
    @returns список отчётов по каждому правилу.
    """
    live = set(live_ids)
    reports = []
    for target in third_party_targets(ctx):
        rule = target["rule"]
        report = {"id": rule["id"], "plugin": rule["plugin"], "path": target["path"],
                  "exists": target["exists"], "found": [], "removed": [],
                  "error": None}
        if not target["exists"]:
            reports.append(report)
            continue
        try:
            doc, stamp = read_json(target["path"])
        except PruneError as exc:
            report["error"] = exc.message
            reports.append(report)
            continue
        if not isinstance(doc, dict):
            report["error"] = "верхний уровень не объект"
            reports.append(report)
            continue
        pattern = re.compile(rule["keyPattern"])
        found = sorted(key for key in doc
                       if isinstance(key, str) and pattern.match(key) and key not in live)
        report["found"] = found
        if apply_changes and found:
            def race_check():
                try:
                    st = os.stat(fs_path(target["path"]))
                except OSError:
                    raise DshRunningError(
                        "файл %s исчез во время работы скрипта" % target["path"])
                if (st.st_mtime_ns, st.st_size) != stamp:
                    raise DshRunningError(
                        "файл %s изменился во время работы скрипта; не записан"
                        % target["path"])
            for key in found:
                del doc[key]
            write_json_atomic(target["path"], doc, race_check=race_check)
            report["removed"] = found
        reports.append(report)
    return reports


def cmd_plugins(ctx):
    args = ctx.args
    data = collect_rows(ctx)
    registry = data["registry"]
    # Живыми считаются сессии, которые есть в реестре ИЛИ лежат на диске:
    # подчищать нужно только следы тех, которых больше нет.
    live = set(data["by_id"])
    live.update(registry.archived)
    for rec in registry.workspaces.values():
        live.update(rec.get("sessionIds", []))

    reports = clean_third_party(ctx, live, apply_changes=False)
    if ctx.json and not args.clean:
        sys.stdout.write(json.dumps({
            "ok": True, "command": "plugins", "liveIds": len(live), "rules": reports,
            "warnings": ctx.warnings,
        }, ensure_ascii=False, indent=2) + "\n")
        return EXIT_OK

    if not ctx.json:
        ctx.say("Правил чистки: %d" % len(THIRD_PARTY_RULES))
        for report in reports:
            if not report["exists"]:
                ctx.say("  %-18s файла нет (%s)" % (report["id"], report["path"]))
                continue
            if report["error"]:
                ctx.say("  %-18s ошибка: %s" % (report["id"], report["error"]))
                continue
            ctx.say("  %-18s записей об удалённых сессиях: %d"
                    % (report["id"], len(report["found"])))
            for key in report["found"][:10]:
                ctx.say("      %s" % key)

    total = sum(len(r["found"]) for r in reports)
    if not args.clean:
        if not ctx.json:
            ctx.say("")
            if total == 0:
                ctx.say("Чистить нечего.")
            else:
                ctx.say("Запустите с --clean --yes, чтобы убрать эти записи.")
        return EXIT_OK

    if total == 0:
        if ctx.json:
            sys.stdout.write(json.dumps({"ok": True, "command": "plugins",
                                         "removed": 0, "rules": reports,
                                         "warnings": ctx.warnings},
                                        ensure_ascii=False, indent=2) + "\n")
        else:
            ctx.say("")
            ctx.say("Чистить нечего.")
        return EXIT_OK
    ask_confirmation(ctx, "Записи об удалённых сессиях будут убраны из файлов плагинов.")
    reports = clean_third_party(ctx, live, apply_changes=True)
    removed = sum(len(r["removed"]) for r in reports)
    if ctx.json:
        sys.stdout.write(json.dumps({"ok": True, "command": "plugins",
                                     "removed": removed, "rules": reports,
                                     "warnings": ctx.warnings},
                                    ensure_ascii=False, indent=2) + "\n")
    else:
        ctx.say("Убрано записей: %d" % removed)
    return EXIT_OK


# ==========================================================================
# Разбор аргументов
# ==========================================================================

def build_common_parser():
    """Общие опции (п. 5.2): их можно указывать до команды или после неё.

    Разбираются отдельным проходом (parse_known_args), потому что argparse при
    parents= перезаписывает значения, заданные до имени подкоманды.
    """
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dsh-home", dest="dsh_home", metavar="PATH",
                        help="каталог данных DSH (по умолчанию $DSH_HOME, иначе ~/.dsh)")
    common.add_argument("--sessions-root", dest="sessions_root", metavar="PATH",
                        help="каталог логов сессий (по умолчанию <dsh-home>/sessions)")
    common.add_argument("--storages-root", dest="storages_root", metavar="PATH",
                        help="каталог хранилищ (по умолчанию <dsh-home>/storages)")
    common.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    common.add_argument("--assume-stopped", dest="assume_stopped", action="store_true",
                        help="не выполнять эвристические проверки R2–R3")
    common.add_argument("-v", "--verbose", action="store_true", help="подробный вывод")
    common.add_argument("--version", action="version",
                        version="%s %s" % (TOOL_NAME, TOOL_VERSION))
    return common


def build_parser():
    parser = argparse.ArgumentParser(
        prog=TOOL_NAME,
        description="Удаление сессий DeepSeek Harness при выключенном DSH. "
                    "Общие опции (--dsh-home, --json, --assume-stopped и другие) "
                    "показаны в справке верхнего уровня: %s --help" % TOOL_NAME)
    sub = parser.add_subparsers(dest="command", metavar="КОМАНДА")

    p_list = sub.add_parser("list", help="показать сессии (только чтение)")
    p_list.add_argument("--marked", action="store_true", help="только помеченные")
    p_list.add_argument("--archived", action="store_true", help="только архивные (по умолчанию)")
    p_list.add_argument("--all", action="store_true", help="все сессии")
    p_list.set_defaults(func=cmd_list)

    p_delete = sub.add_parser("delete",
                              help="перенести выбранные архивные сессии в карантин")
    group = p_delete.add_mutually_exclusive_group(required=True)
    group.add_argument("--marked", action="store_true", help="сессии, помеченные плагином")
    group.add_argument("--id", action="append", metavar="ID", help="id сессии (можно повторять)")
    group.add_argument("--all-archived", dest="all_archived", action="store_true",
                       help="все архивные сессии")
    group.add_argument("--interactive", action="store_true", help="выбрать из списка")
    p_delete.add_argument("--dry-run", dest="dry_run", action="store_true",
                          help="показать план и выйти, ничего не меняя")
    p_delete.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")
    p_delete.add_argument("--purge", action="store_true",
                          help="стереть данные сразу, без карантина")
    p_delete.add_argument("--ignore-schedules", dest="ignore_schedules", action="store_true",
                          help="не блокировать удаление ссылками в расписаниях")
    p_delete.add_argument("--skip-children-check", dest="skip_children_check",
                          action="store_true",
                          help="не искать дочерние сессии, если заголовки не читаются")
    p_delete.set_defaults(func=cmd_delete)

    p_restore = sub.add_parser("restore", help="вернуть сессии запуска из карантина")
    p_restore.add_argument("run_id", metavar="RUN_ID")
    p_restore.add_argument("--id", action="append", metavar="ID",
                           help="вернуть только эти сессии (с их дочерними)")
    p_restore.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")
    p_restore.set_defaults(func=cmd_restore)

    p_purge = sub.add_parser("purge", help="стереть каталоги запусков")
    p_purge.add_argument("run_id", metavar="RUN_ID", nargs="?")
    p_purge.add_argument("--all", action="store_true", help="все запуски")
    p_purge.add_argument("--older-than", dest="older_than", type=int, metavar="DAYS",
                         help="запуски старше N дней")
    p_purge.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")
    p_purge.set_defaults(func=cmd_purge)

    p_runs = sub.add_parser("runs", help="список запусков (только чтение)")
    p_runs.set_defaults(func=cmd_runs)

    p_doctor = sub.add_parser("doctor",
                              help="проверить согласованность служебных файлов")
    p_doctor.add_argument("--fix", action="store_true", help="исправить найденное")
    p_doctor.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")
    p_doctor.set_defaults(func=cmd_doctor)

    p_gc = sub.add_parser("gc-attachments",
                          help="убрать объекты вложений, на которые нет ссылок")
    p_gc.add_argument("--purge-gc", dest="purge_gc", action="store_true",
                      help="стереть сразу, без карантина")
    p_gc.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")
    p_gc.set_defaults(func=cmd_gc_attachments)

    p_plugins = sub.add_parser("plugins",
                               help="показать и убрать записи об удалённых сессиях "
                                    "в данных сторонних плагинов")
    p_plugins.add_argument("--clean", action="store_true",
                           help="убрать найденные записи (без флага — только показать)")
    p_plugins.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")
    p_plugins.set_defaults(func=cmd_plugins)

    p_usage = sub.add_parser("usage",
                             help="сколько занимают карантин и вложения (только чтение)")
    p_usage.add_argument("--deep", action="store_true",
                         help="посчитать ещё и вложения (читает все логи целиком)")
    p_usage.set_defaults(func=cmd_usage)

    return parser


ARGPARSE_DEFAULTS = {
    "dsh_home": None, "sessions_root": None, "storages_root": None,
    "json": False, "assume_stopped": False, "verbose": False,
    "marked": False, "all": False, "archived": False, "id": None,
    "all_archived": False, "interactive": False, "dry_run": False, "yes": False,
    "purge": False, "ignore_schedules": False, "skip_children_check": False,
    "run_id": None, "older_than": None, "fix": False,
    "purge_gc": False, "clean": False, "deep": False,
}


def parse_args(argv):
    """Общие опции — отдельным проходом, затем команда с её опциями."""
    common = build_common_parser()
    parser = build_parser()
    try:
        pre, rest = common.parse_known_args(argv)
    except SystemExit as exc:                     # --version или ошибка общих опций
        raise
    args = parser.parse_args(rest)
    for name, value in vars(pre).items():
        setattr(args, name, value)
    if not getattr(args, "command", None):
        parser.print_help()
        raise CancelledError("команда не указана")
    for name, value in ARGPARSE_DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, value)
    return args


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = parse_args(argv)
    except CancelledError as exc:
        sys.stderr.write(exc.message + "\n")
        return EXIT_ARGS
    except SystemExit as exc:
        return int(exc.code or 0)
    ctx = Ctx(args)
    try:
        return args.func(ctx)
    except PruneError as exc:
        if ctx.json:
            sys.stdout.write(json.dumps({"ok": False, "command": args.command,
                                         "error": exc.message, "code": exc.code,
                                         "warnings": ctx.warnings},
                                        ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stderr.write("ошибка: " + exc.message + "\n")
        return exc.code
    except KeyboardInterrupt:
        sys.stderr.write("прервано пользователем\n")
        return EXIT_CANCELLED
    except BrokenPipeError:
        return EXIT_ERROR
    except Exception as exc:                           # noqa: BLE001 — последний рубеж
        if ctx.verbose:
            import traceback
            traceback.print_exc()
        sys.stderr.write("непредвиденная ошибка: %s: %s\n" % (type(exc).__name__, exc))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
