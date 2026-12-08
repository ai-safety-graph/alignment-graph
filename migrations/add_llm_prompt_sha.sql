-- Prompt version behind each LLM verdict, written by llm_classify.py
-- (PROMPT_SHA: a short sha256 over SYSTEM_PROMPT plus the response schema).
-- Mirrors the _ensure_columns entry in db.py; `aisafety-pipeline init-db`
-- applies the same change. Nullable with no default, so this is a
-- metadata-only change; rows classified before it stay NULL.
--
-- Apply to prod BEFORE the code that writes it deploys: _UPDATE_LLM fails
-- on a database without this column.

ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS llm_prompt_sha TEXT;
