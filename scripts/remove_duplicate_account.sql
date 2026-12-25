-- Permanently delete a duplicate account that differs from the user's real one
-- only by email capitalization. THIS CANNOT BE UNDONE once it succeeds.
--
-- Set v_user_id to the DUPLICATE, not the account being kept, and run the
-- whole block. It is one statement: any error undoes everything.
--
-- It refuses to run when:
--   * no other account has the same email ignoring case
--   * the account has a purchase or a Google/Apple login
--   * the account holds gear, trips, packs, kits or posts
--     (look at them first; set v_delete_content to true if they can go)
--
-- To preview what is on both accounts first:
--   SELECT u.id, u.email, u.created_at, u.is_subscribed,
--          (SELECT count(*) FROM item i WHERE i.user_id = u.id) AS items,
--          (SELECT count(*) FROM trip t WHERE t.user_id = u.id) AS trips
--   FROM "user" u
--   WHERE lower(u.email) = (SELECT lower(email) FROM "user" WHERE id = 4130);

DO $$
DECLARE
  v_user_id        integer := 4130;
  v_delete_content boolean := false;
  v_user           "user"%ROWTYPE;
  v_kept_id        integer;
  v_content        integer;
BEGIN
  SELECT * INTO v_user FROM "user" WHERE id = v_user_id FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'User % does not exist', v_user_id;
  END IF;

  SELECT id INTO v_kept_id FROM "user"
   WHERE lower(email) = lower(v_user.email) AND id <> v_user_id
   ORDER BY id LIMIT 1;
  IF v_kept_id IS NULL THEN
    RAISE EXCEPTION 'User % has no other account with the same email; not a duplicate', v_user_id;
  END IF;
  IF v_kept_id > v_user_id THEN
    RAISE EXCEPTION 'User % is older than user %; check which one is the duplicate', v_user_id, v_kept_id;
  END IF;

  IF v_user.is_subscribed OR v_user.subscription_status IS NOT NULL
     OR v_user.stripe_sub_id IS NOT NULL THEN
    RAISE EXCEPTION 'User % has a purchase; sort that out first', v_user_id;
  END IF;
  IF v_user.google_id IS NOT NULL OR v_user.apple_id IS NOT NULL THEN
    RAISE EXCEPTION 'User % has a Google or Apple login; sort that out first', v_user_id;
  END IF;

  SELECT (SELECT count(*) FROM item WHERE user_id = v_user_id)
       + (SELECT count(*) FROM trip WHERE user_id = v_user_id)
       + (SELECT count(*) FROM pack WHERE user_id = v_user_id)
       + (SELECT count(*) FROM kit  WHERE user_id = v_user_id)
       + (SELECT count(*) FROM post WHERE user_id = v_user_id)
    INTO v_content;
  IF v_content > 0 AND NOT v_delete_content THEN
    RAISE EXCEPTION 'User % has % items/trips/packs/kits/posts; review them, then set v_delete_content to true',
      v_user_id, v_content;
  END IF;

  -- Likes, reports, follows, comments (theirs, and others' on their content)
  DELETE FROM likecomment WHERE user_id = v_user_id OR comment_id IN (
    SELECT id FROM comment WHERE user_id = v_user_id
       OR post_id IN (SELECT id FROM post WHERE user_id = v_user_id)
       OR trip_id IN (SELECT id FROM trip WHERE user_id = v_user_id));
  DELETE FROM likepost  WHERE user_id = v_user_id OR post_id  IN (SELECT id FROM post  WHERE user_id = v_user_id);
  DELETE FROM liketrip  WHERE user_id = v_user_id OR trip_id  IN (SELECT id FROM trip  WHERE user_id = v_user_id);
  DELETE FROM likeimage WHERE user_id = v_user_id OR image_id IN (SELECT id FROM image WHERE user_id = v_user_id);
  DELETE FROM reported  WHERE user_id = v_user_id
     OR post_id IN (SELECT id FROM post WHERE user_id = v_user_id)
     OR trip_id IN (SELECT id FROM trip WHERE user_id = v_user_id);
  DELETE FROM follow    WHERE user_id = v_user_id OR following_id = v_user_id;
  DELETE FROM comment   WHERE user_id = v_user_id
     OR post_id IN (SELECT id FROM post WHERE user_id = v_user_id)
     OR trip_id IN (SELECT id FROM trip WHERE user_id = v_user_id);

  -- Gear, packs, trips
  DELETE FROM kititem  WHERE kit_id  IN (SELECT id FROM kit  WHERE user_id = v_user_id)
                          OR item_id IN (SELECT id FROM item WHERE user_id = v_user_id);
  DELETE FROM packitem WHERE pack_id IN (SELECT id FROM pack WHERE user_id = v_user_id)
                          OR item_id IN (SELECT id FROM item WHERE user_id = v_user_id);
  DELETE FROM kit          WHERE user_id = v_user_id;
  DELETE FROM pack         WHERE user_id = v_user_id;
  DELETE FROM packsnapshot WHERE user_id = v_user_id;
  DELETE FROM tripcondition WHERE trip_id IN (SELECT id FROM trip WHERE user_id = v_user_id);
  DELETE FROM tripgeography WHERE trip_id IN (SELECT id FROM trip WHERE user_id = v_user_id);
  DELETE FROM image        WHERE user_id = v_user_id;
  DELETE FROM post         WHERE user_id = v_user_id;
  DELETE FROM trip         WHERE user_id = v_user_id;
  DELETE FROM itemlog      WHERE user_id = v_user_id
                              OR item_id IN (SELECT id FROM item WHERE user_id = v_user_id);
  DELETE FROM item         WHERE user_id = v_user_id;
  DELETE FROM itemcategory WHERE user_id = v_user_id;
  DELETE FROM category     WHERE user_id = v_user_id;
  DELETE FROM categorybenchmark WHERE user_id = v_user_id;

  -- Profile, attribution, auth
  DELETE FROM hikerprofile      WHERE user_id = v_user_id;
  DELETE FROM adconversion      WHERE user_id = v_user_id;
  DELETE FROM userattribution   WHERE user_id = v_user_id;
  DELETE FROM emailverification WHERE user_id = v_user_id;
  DELETE FROM oauth_token              WHERE grant_id IN (SELECT id FROM oauth_grant WHERE user_id = v_user_id);
  DELETE FROM oauth_authorization_code WHERE grant_id IN (SELECT id FROM oauth_grant WHERE user_id = v_user_id);
  DELETE FROM oauth_grant       WHERE user_id = v_user_id;
  DELETE FROM authotp           WHERE lower(email) = lower(v_user.email);

  DELETE FROM "user" WHERE id = v_user_id;

  RAISE NOTICE 'Deleted user %. Kept user %.', v_user_id, v_kept_id;
END $$;
