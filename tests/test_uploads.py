"""Загрузка выгрузок через дашборд: имя файла, запись без обрыва, повторная загрузка того же файла."""

import io

import pytest

from analytics import uploads


def test_safe_name():
    assert uploads.safe_name("C:\\Users\\me\\Заказы ноября.XLSX") == "Заказы ноября.xlsx"
    assert uploads.safe_name("../../etc/~$Лиды.xls") == "Лиды.xls"
    assert uploads.safe_name("a<b>:c.csv") == "abc.csv"
    for bad in ("отчёт.pdf", "без расширения", "", None):
        with pytest.raises(uploads.UploadError, match="Excel"):
            uploads.safe_name(bad)


def test_save_dedup_and_limits(tmp_path):
    first = uploads.save(tmp_path, "Заказы.xlsx", io.BytesIO(b"one"))
    assert first.name == "Заказы.xlsx" and first.read_bytes() == b"one"
    assert uploads.save(tmp_path, "копия.xlsx", io.BytesIO(b"one")) == first  # тот же файл — не копируется
    second = uploads.save(tmp_path, "Заказы.xlsx", io.BytesIO(b"two"))
    assert second.name == "Заказы (2).xlsx"
    with pytest.raises(uploads.UploadError, match="больше"):
        uploads.save(tmp_path, "big.xlsx", io.BytesIO(b"x" * 10), limit=5)
    with pytest.raises(uploads.UploadError, match="пустой"):
        uploads.save(tmp_path, "empty.xlsx", io.BytesIO(b""))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Заказы (2).xlsx", "Заказы.xlsx"]  # без «~$…» хвостов
