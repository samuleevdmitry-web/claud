"""Настройки из переменных окружения и файла .env (переменные окружения важнее)."""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

DEFAULT_DATABASE_URL = "postgresql://analytics:analytics@localhost:5433/analytics"


@dataclass(frozen=True)
class Settings:
    yandex_token: str
    metrika_counters: tuple[int, ...]  # счётчики сайтов
    metrika_lead_goals: frozenset[int]  # ID целей уникальны во всей Метрике, поэтому список общий для всех сайтов
    metrika_attribution: str
    metrika_maps_counters: tuple[int, ...]
    webmaster_hosts: tuple[str, ...]
    wordstat_api_key: str
    wordstat_folder_id: str
    wordstat_keywords_path: str
    rabbit_guest_url: str
    database_url: str
    reports_dir: str = "reports"  # куда сборщик сохраняет ежемесячные отчёты
    imports_dir: str = "imports"  # куда кладутся выгрузки из Битрикс24 и 1С (Excel)
    semantics_url: str = ""  # ссылка на Google Таблицу семантики: скачивается раз в неделю
    unisender_api_key: str = ""  # ключ API UniSender: рассылки, статистика, база (отпечатки)
    site_search_param: str = "q"  # параметр адреса с запросом поиска по сайту (oldos.ru: /catalog/?q=…)
    not_found_title: str = "Страница не найдена"  # заголовок страницы 404 на сайте
    # Хранить адреса получателей рассылок и имена сотрудников — для списков «кто открыл, кто нет» в разделе E-mail.
    # Выключено: в базе только отпечатки адресов, списки показывают только количество.
    email_lists: bool = False
    # Arsenkin Tools (arsenkin.ru): выдача Яндекса и Google, подсветки, кластеризация. Токен — в профиле arsenkin.ru.
    arsenkin_token: str = ""
    arsenkin_keys: int = 50          # сколько ключей снимать в выдаче раз в неделю (каждый ключ — платный запрос)
    arsenkin_depth: int = 20         # глубина выдачи: 10, 20, 30, 50, 100
    arsenkin_region_yandex: int = 213        # регион Яндекса (213 — Москва)
    arsenkin_region_google: int = 1011969    # регион Google (1011969 — Москва); 0 — Google не снимать
    arsenkin_schedule: str = "manual"        # manual — выдача только по кнопке; monthly — ещё и сборщиком 3-го числа
    # WEEEK (app.weeek.net): задачи разработчика по сайтам — проект и доска.
    weeek_token: str = ""
    weeek_project: str = "Разработка"
    weeek_board: str = "Олдос"
    # SMM: аккаунты в соцсетях. Telegram и Дзен — без ключей (публичные страницы); MAX — токен бота-администратора
    # канала; ВКонтакте — ключ доступа; YouTube — ключ YouTube Data API.
    telegram_channels: tuple[str, ...] = ()
    telegram_proxy: str = ""  # http://… или socks5h://… — если t.me недоступен напрямую
    max_token: str = ""
    max_channels: tuple[str, ...] = ()
    vk_token: str = ""
    vk_groups: tuple[str, ...] = ()
    youtube_api_key: str = ""
    youtube_channels: tuple[str, ...] = ()
    dzen_channels: tuple[str, ...] = ()
    dzen_metrika_counter: int | None = None  # счётчик Метрики, привязанный к каналу Дзена


def _list(name: str) -> tuple[str, ...]:
    """Список через запятую; порядок сохраняется (первый сайт — основной в дашборде)."""
    return tuple(part.strip() for part in os.environ.get(name, "").split(",") if part.strip())


def load_settings() -> Settings:
    load_dotenv()
    return Settings(
        yandex_token=os.environ.get("YANDEX_OAUTH_TOKEN", "").strip(),
        metrika_counters=tuple(int(v) for v in _list("METRIKA_COUNTERS")),
        metrika_lead_goals=frozenset(int(v) for v in _list("METRIKA_LEAD_GOALS")),
        metrika_attribution=os.environ.get("METRIKA_ATTRIBUTION", "").strip() or "lastsign",
        metrika_maps_counters=tuple(int(v) for v in _list("METRIKA_MAPS_COUNTERS")),
        webmaster_hosts=_list("WEBMASTER_HOSTS"),
        wordstat_api_key=os.environ.get("WORDSTAT_API_KEY", "").strip(),
        wordstat_folder_id=os.environ.get("WORDSTAT_FOLDER_ID", "").strip(),
        wordstat_keywords_path=os.environ.get("WORDSTAT_KEYWORDS", "").strip() or "wordstat.toml",
        rabbit_guest_url=os.environ.get("RABBIT_GUEST_URL", "").strip(),
        database_url=os.environ.get("DATABASE_URL", "").strip() or DEFAULT_DATABASE_URL,
        reports_dir=os.environ.get("REPORTS_DIR", "").strip() or "reports",
        imports_dir=os.environ.get("IMPORTS_DIR", "").strip() or "imports",
        semantics_url=os.environ.get("SEMANTICS_URL", "").strip(),
        unisender_api_key=os.environ.get("UNISENDER_API_KEY", "").strip(),
        site_search_param=os.environ.get("SITE_SEARCH_PARAM", "").strip() or "q",
        not_found_title=os.environ.get("NOT_FOUND_TITLE", "").strip() or "Страница не найдена",
        email_lists=os.environ.get("EMAIL_LISTS", "").strip().lower() in ("1", "on", "true", "yes", "да"),
        arsenkin_token=os.environ.get("ARSENKIN_TOKEN", "").strip(),
        arsenkin_keys=_int("ARSENKIN_KEYS", 50),
        arsenkin_depth=_int("ARSENKIN_DEPTH", 20),
        arsenkin_region_yandex=_int("ARSENKIN_REGION_YANDEX", 213),
        arsenkin_region_google=_int("ARSENKIN_REGION_GOOGLE", 1011969),
        arsenkin_schedule="monthly" if os.environ.get("ARSENKIN_SCHEDULE", "").strip().lower() in ("monthly", "month", "3")
        else "manual",
        weeek_token=os.environ.get("WEEEK_TOKEN", "").strip(),
        weeek_project=os.environ.get("WEEEK_PROJECT", "").strip() or "Разработка",
        weeek_board=os.environ.get("WEEEK_BOARD", "").strip() or "Олдос",
        # аккаунты Олдоса из подвала oldos.ru; пустая строка в .env — сеть не собирать
        telegram_channels=_list_or("TELEGRAM_CHANNELS", ("oldostextile",)),
        telegram_proxy=os.environ.get("TELEGRAM_PROXY", "").strip(),
        max_token=os.environ.get("MAX_TOKEN", "").strip(),
        max_channels=_list("MAX_CHANNELS"),
        vk_token=os.environ.get("VK_TOKEN", "").strip(),
        vk_groups=_list_or("VK_GROUPS", ("oldostextile",)),
        youtube_api_key=os.environ.get("YOUTUBE_API_KEY", "").strip(),
        youtube_channels=_list_or("YOUTUBE_CHANNELS", ("@osoldos6388",)),
        dzen_channels=_list_or("DZEN_CHANNELS", ("oldos_textile",)),
        dzen_metrika_counter=_counter_or("DZEN_METRIKA_COUNTER", 93731401),
    )


def _counter_or(name: str, default: int) -> int | None:
    """Номер счётчика; переменной нет — default, пустая — нет счётчика."""
    if name not in os.environ:
        return default
    value = os.environ[name].strip()
    return int(value) if value.isdigit() else None


def _list_or(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Список через запятую; переменной нет — default, пустая — пустой список."""
    return _list(name) if name in os.environ else default


def _int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value.lstrip("-").isdigit() else default
