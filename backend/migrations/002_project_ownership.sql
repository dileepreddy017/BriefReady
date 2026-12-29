ALTER TABLE projects ADD COLUMN IF NOT EXISTS owner_id TEXT;
CREATE INDEX IF NOT EXISTS idx_projects_owner_updated_at
  ON projects(owner_id, updated_at DESC);
