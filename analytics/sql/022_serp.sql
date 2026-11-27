-- Выдача Яндекса и Google (Arsenkin Tools): ТОП по ключам на дату съёма, подсветки, кластеры по выдаче, запросы по кнопке.

-- ТОП выдачи: позиция → адрес и домен. Место своего сайта считается по домену.
CREATE TABLE IF NOT EXISTS serp_results (
    engine     text     NOT NULL,  -- yandex | google
    region     integer  NOT NULL,
    checked_on date     NOT NULL,
    norm       text     NOT NULL,  -- запрос в нижнем регистре, «ё» → «е», без лишних пробелов
    query      text     NOT NULL,
    position   smallint NOT NULL,
    url        text     NOT NULL,
    domain     text     NOT NULL,
    depth      smallint NOT NULL,  -- глубина съёма: сайта нет в выдаче — значит, нет в ТОП-depth
    PRIMARY KEY (engine, region, checked_on, norm, position)
);
CREATE INDEX IF NOT EXISTS serp_results_norm ON serp_results (norm, engine, checked_on);
CREATE INDEX IF NOT EXISTS serp_results_domain ON serp_results (domain, engine, checked_on);

-- Ключи, снятые в выдаче (в том числе те, где выдача пустая), — чтобы «нет в ТОПе» отличать от «не проверяли».
CREATE TABLE IF NOT EXISTS serp_checked (
    engine     text    NOT NULL,
    region     integer NOT NULL,
    checked_on date    NOT NULL,
    norm       text    NOT NULL,
    query      text    NOT NULL,
    depth      smallint NOT NULL,
    PRIMARY KEY (engine, region, checked_on, norm)
);

-- Подсветки Яндекса в сниппетах: слова и фразы, которые поиск считает ответом на запрос.
CREATE TABLE IF NOT EXISTS serp_highlights (
    region     integer NOT NULL,
    checked_on date    NOT NULL,
    norm       text    NOT NULL,
    query      text    NOT NULL,
    words      text[]  NOT NULL DEFAULT '{}',
    PRIMARY KEY (region, norm, checked_on)
);

-- Кластеризация семантики по выдаче: запросы с общими страницами в ТОПе — одна группа (одна страница на группу).
CREATE TABLE IF NOT EXISTS serp_cluster_runs (
    run_id     bigserial   PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    region     integer     NOT NULL,
    queries    integer     NOT NULL,
    clusters   integer     NOT NULL
);
CREATE TABLE IF NOT EXISTS serp_clusters (
    run_id  bigint  NOT NULL,
    cluster text    NOT NULL,
    norm    text    NOT NULL,
    phrase  text    NOT NULL,
    ws      integer,
    is_main boolean NOT NULL DEFAULT false,
    topurl  text,
    PRIMARY KEY (run_id, norm)
);

-- Запросы по кнопкам дашборда (подсветки, кластеризация, выдача сейчас): сборщик выполняет в течение 15 минут.
CREATE TABLE IF NOT EXISTS arsenkin_requests (
    request_id bigserial   PRIMARY KEY,
    kind       text        NOT NULL,  -- top | highlights | clustering
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    done_at    timestamptz,
    result     text,
    error      text
);
