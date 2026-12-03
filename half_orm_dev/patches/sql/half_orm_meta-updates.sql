-- Updates of half_orm_meta, idempotent: half_orm_dev runs them after every
-- restore of a published schema (whose dump carries the half_orm_meta of
-- its time), on a new database, and before `upgrade` in production.

-- #68: a hotfix X.Y.Z.postN is recorded with pre_release = 'post'
-- (pre_release is read as "the extension of X.Y.Z").
ALTER TABLE half_orm_meta.hop_release
    DROP CONSTRAINT IF EXISTS hop_release_pre_release_check;
ALTER TABLE half_orm_meta.hop_release
    ADD CONSTRAINT hop_release_pre_release_check
    CHECK (pre_release = ANY (ARRAY['alpha'::text, 'beta'::text, 'rc'::text, 'post'::text, ''::text]));

-- #68: X.Y.Z-alphaN < -betaN < -rcN < X.Y.Z < X.Y.Z.postN, numbers
-- compared as numbers (post10 after post9).
CREATE OR REPLACE VIEW "half_orm_meta.view".hop_last_release AS
 SELECT hop_release.major,
    hop_release.minor,
    hop_release.patch,
    hop_release.pre_release,
    hop_release.pre_release_num,
    hop_release.date,
    hop_release."time",
    hop_release.changelog,
    hop_release.commit
   FROM half_orm_meta.hop_release
  ORDER BY hop_release.major DESC, hop_release.minor DESC, hop_release.patch DESC,
    CASE hop_release.pre_release WHEN 'post' THEN 2 WHEN '' THEN 1 ELSE 0 END DESC,
    hop_release.pre_release DESC,
    NULLIF(hop_release.pre_release_num, '')::integer DESC NULLS LAST
 LIMIT 1;
