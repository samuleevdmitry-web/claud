-- Загрузки файлов на странице «Загрузка файлов»: какие файлы (имя, куда положен, отпечаток содержимого) и ошибка
-- разбора, если была. Итог по каждому файлу — в crm_imports (как у файлов, положенных в папку руками).
CREATE TABLE IF NOT EXISTS upload_runs (
    run_id     bigserial   PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    files      jsonb       NOT NULL DEFAULT '[]',
    error      text
);
