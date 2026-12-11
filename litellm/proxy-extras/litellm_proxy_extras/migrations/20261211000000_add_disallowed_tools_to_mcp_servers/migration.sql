SET LOCAL lock_timeout = '10s';

ALTER TABLE "LiteLLM_MCPServerTable" ADD COLUMN IF NOT EXISTS "disallowed_tools" TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[];
