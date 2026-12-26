-- Username changes: unique ignoring case, and names a user has given up are
-- kept so profile links can redirect and nobody else can take them. Changes
-- are counted because the API allows a limited number per account
-- (MAX_USERNAME_CHANGES). To let someone change theirs again:
--   UPDATE "user" SET username_changes = 0 WHERE id = ...;
--
-- Run BEFORE the API that reads the table deploys.
-- Stops without changing anything if two accounts share a username ignoring
-- case. List them, and resolve each by hand, with:
--   SELECT lower(username), array_agg(id ORDER BY id)
--   FROM "user" GROUP BY 1 HAVING count(*) > 1;

BEGIN;

DO $$
DECLARE
  v_dupes integer;
BEGIN
  SELECT count(*) INTO v_dupes FROM (
    SELECT 1 FROM "user" GROUP BY lower(username) HAVING count(*) > 1
  ) d;
  IF v_dupes > 0 THEN
    RAISE EXCEPTION '% username(s) belong to more than one account; resolve those first', v_dupes;
  END IF;
END $$;

CREATE UNIQUE INDEX uq_user_username_lower ON "user" (lower(username));

ALTER TABLE "user" ADD COLUMN username_changes INTEGER NOT NULL DEFAULT 0;

CREATE TABLE usernamehistory (
  id SERIAL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES "user" (id),
  username VARCHAR(15) NOT NULL,
  created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
);
CREATE INDEX ix_usernamehistory_user_id ON usernamehistory (user_id);
CREATE UNIQUE INDEX uq_usernamehistory_username_lower ON usernamehistory (lower(username));

COMMIT;
