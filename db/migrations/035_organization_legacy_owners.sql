-- Preserve existing user-scoped resource ownership while introducing accounts.
-- Each legacy account becomes a separate organization; email domains alone
-- must never merge existing data belonging to different users.
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS resource_owner_user_id TEXT REFERENCES users(id);

INSERT INTO organizations (id, name, resource_owner_user_id)
SELECT 'legacy-' || md5(u.id), COALESCE(NULLIF(trim(u.name), ''), u.email), u.id
FROM users u
WHERE NOT EXISTS (SELECT 1 FROM organization_memberships m WHERE m.user_id = u.id)
ON CONFLICT (id) DO NOTHING;

INSERT INTO organization_memberships (organization_id, user_id, role)
SELECT o.id, u.id, 'owner'
FROM users u
JOIN organizations o ON o.id = 'legacy-' || md5(u.id) AND o.resource_owner_user_id = u.id
WHERE NOT EXISTS (SELECT 1 FROM organization_memberships m WHERE m.user_id = u.id)
ON CONFLICT (organization_id, user_id) DO NOTHING;

-- Existing organizations created before this migration can acquire an owner
-- only when exactly one owner is recorded; ambiguous rows stay unassigned.
UPDATE organizations o SET resource_owner_user_id = owners.user_id
FROM (
    SELECT organization_id, min(user_id) AS user_id
    FROM organization_memberships WHERE role = 'owner'
    GROUP BY organization_id HAVING count(*) = 1
) owners
WHERE o.id = owners.organization_id AND o.resource_owner_user_id IS NULL;
