-- Параметры запроса выдачи по кнопке: сколько ключей, какие, глубина, снимать ли Google.
ALTER TABLE arsenkin_requests ADD COLUMN IF NOT EXISTS params jsonb NOT NULL DEFAULT '{}';
