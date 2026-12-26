-- Trip visibility: private | unlisted | public.
--
-- Run BEFORE the API that reads it deploys. The old API never touches the
-- column; its inserts get the default.
--
-- Every existing trip becomes 'unlisted' (opens by its link, listed nowhere),
-- which is how all of them behave today. That includes trips with
-- published = true: nothing goes public without the owner choosing it.
-- `published` is left as it is and no longer read.
--
-- "user".default_trip_visibility is the account setting for new trips. It
-- starts as 'unlisted' for everyone, so new trips behave as before.

BEGIN;

ALTER TABLE trip ADD COLUMN visibility VARCHAR(10) NOT NULL DEFAULT 'unlisted';
ALTER TABLE trip ADD CONSTRAINT ck_trip_visibility
  CHECK (visibility IN ('private', 'unlisted', 'public'));

-- Until April 2026 a cloned trip kept its source's uuid, so two trips could
-- answer to one link. With visibility per trip that is unsafe: making one
-- private would open the other at the same link, or close the other's link.
--
-- Each shared uuid stays with the trip its link opens today (the oldest one
-- not removed), so no link changes what it shows. The rest get their own.
WITH ranked AS (
  SELECT id, row_number() OVER (
    PARTITION BY uuid ORDER BY (removed IS TRUE), id) AS n
  FROM trip WHERE uuid IS NOT NULL
)
UPDATE trip SET uuid = gen_random_uuid()
FROM ranked WHERE ranked.id = trip.id AND ranked.n > 1;

CREATE UNIQUE INDEX uq_trip_uuid ON trip (uuid);

ALTER TABLE "user" ADD COLUMN default_trip_visibility VARCHAR(10) NOT NULL DEFAULT 'unlisted';
ALTER TABLE "user" ADD CONSTRAINT ck_user_default_trip_visibility
  CHECK (default_trip_visibility IN ('private', 'unlisted', 'public'));

COMMIT;
