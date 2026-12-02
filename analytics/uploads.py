"""Загрузка выгрузок через дашборд: файл сохраняется в папку imports (или её подпапку) и сразу разбирается — так же,
как сборщик разбирает папку раз в 15 минут, только без ожидания.

Файл пишется во временный «~$…» (такие сборщик пропускает) и переименовывается, когда записан целиком, — сборщик
никогда не прочтёт его наполовину. Тот же файл, загруженный второй раз, не копируется: берётся уже лежащий.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import date
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from analytics.sources import excel

# куда класть: подпапка imports и подпись в форме
TARGETS = {
    "crm": ("", "1С и Битрикс24: заказы, лиды, звонки, компании, позиции рассылок; таблица семантики"),
    "arsenkin": ("arsenkin", "Arsenkin Tools: позиции, ТОП выдачи, история позиций"),
    "dzen": ("dzen", "Дзен Студия: статистика публикаций и канала"),
}
MAX_FILE = 80 * 1024 * 1024
MAX_FILES = 20
CHUNK = 1024 * 1024


class UploadError(Exception):
    pass


def safe_name(name: str | None) -> str:
    """Имя файла без пути и служебных символов; расширение — только Excel или CSV."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = re.sub(r"[\x00-\x1f<>:\"|?*]", "", base).strip().lstrip(".~$ ")
    stem, dot, ext = base.rpartition(".")
    if not dot or f".{ext.lower()}" not in excel.EXTENSIONS:
        raise UploadError("нужен файл Excel (.xlsx, .xls) или CSV")
    stem = stem.strip()[:150] or "выгрузка"
    return f"{stem}.{ext.lower()}"


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def save(folder: Path, name: str | None, stream, limit: int = MAX_FILE) -> Path:
    """Сохраняет загруженный файл в папку; возвращает путь (уже лежащий там такой же файл — его путь)."""
    clean = safe_name(name)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"~$upload-{uuid.uuid4().hex}.part"
    size = 0
    try:
        with tmp.open("wb") as out:
            while chunk := stream.read(CHUNK):
                size += len(chunk)
                if size > limit:
                    raise UploadError(f"файл больше {limit // 1024 // 1024} МБ")
                out.write(chunk)
        if size == 0:
            raise UploadError("файл пустой")
        sha = _sha(tmp)
        for existing in folder.iterdir():
            if existing.is_file() and not existing.name.startswith("~$") and existing.stat().st_size == size \
                    and _sha(existing) == sha:
                tmp.unlink()
                return existing
        target = folder / clean
        n = 2
        while target.exists():
            stem, _, ext = clean.rpartition(".")
            target = folder / f"{stem} ({n}).{ext}"
            n += 1
        tmp.rename(target)
        return target
    finally:
        if tmp.exists():
            tmp.unlink()


def process(settings, today: date) -> None:
    """Разбор папки imports сразу — то же, что делает сборщик (заказы, лиды, компании, семантика, Arsenkin, Дзен;
    воронка месяца и пересборка отчёта за закрытый месяц)."""
    from analytics.cli import import_crm

    import_crm(settings, today)


# ----- журнал загрузок: что загрузили и что из этого вышло -----

def save_run(conn: psycopg.Connection, files: list[dict], error: str | None) -> int:
    return conn.execute("INSERT INTO upload_runs (files, error) VALUES (%s, %s) RETURNING run_id",
                        (Jsonb(files), error)).fetchone()[0]


def run_result(conn: psycopg.Connection, run_id: int) -> dict | None:
    """Загрузка и итог разбора каждого её файла (со страницы «Данные»)."""
    row = conn.execute("SELECT run_id, created_at, files, error FROM upload_runs WHERE run_id = %s", (run_id,)).fetchone()
    if not row:
        return None
    files = row[2] or []
    shas = [f["sha"] for f in files if f.get("sha")]
    info = {sha: {"kind": kind, "rows": rows, "message": message} for sha, kind, rows, message in conn.execute(
        "SELECT sha256, kind, rows_loaded, message FROM crm_imports WHERE sha256 = ANY (%s)", (shas,)).fetchall()}
    for f in files:
        f.update(info.get(f.get("sha"), {}))
    return {"run_id": row[0], "created_at": row[1], "files": files, "error": row[3]}
