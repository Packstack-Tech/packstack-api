-- Emails are stored lowercase and unique ignoring case. Login lowercases what
-- the user types, so a row stored with capitals could not be logged in to, and
-- signing up again created a second account.
--
-- Run AFTER the API that lowercases every email write is deployed.
-- Stops without changing anything if two accounts share an email ignoring
-- case. List them, and resolve each by hand, with:
--   SELECT lower(btrim(email)), array_agg(id ORDER BY id)
--   FROM "user" GROUP BY 1 HAVING count(*) > 1;

BEGIN;

DO $$
DECLARE
  v_dupes integer;
BEGIN
  SELECT count(*) INTO v_dupes FROM (
    SELECT 1 FROM "user" GROUP BY lower(btrim(email)) HAVING count(*) > 1
  ) d;
  IF v_dupes > 0 THEN
    RAISE EXCEPTION '% email(s) belong to more than one account; resolve those first', v_dupes;
  END IF;
END $$;

UPDATE "user" SET email = lower(btrim(email)) WHERE email <> lower(btrim(email));

CREATE UNIQUE INDEX IF NOT EXISTS uq_user_email_lower ON "user" (lower(email));

COMMIT;
