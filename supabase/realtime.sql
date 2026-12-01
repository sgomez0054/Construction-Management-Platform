
-- Membership predicate, isolated in a SECURITY DEFINER function so it bypasses
-- the (self-referential) RLS on org_members / organizations. auth.uid() still
-- resolves to the calling user from the request JWT.
CREATE OR REPLACE FUNCTION public.rt_can_access_org_topic(topic text)
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path = public
STABLE
AS $$
  SELECT topic LIKE 'org:%'
    AND (
      EXISTS (
        SELECT 1 FROM organizations o
        WHERE ('org:' || o.id::text) = topic
          AND o.owner_user_id = auth.uid()
      )
      OR EXISTS (
        SELECT 1 FROM org_members m
        WHERE ('org:' || m.org_id::text) = topic
          AND m.user_id = auth.uid()
          AND m.invite_status = 'accepted'
      )
    );
$$;

-- Only the authenticated role needs to call it (and the channel policies below).
REVOKE ALL ON FUNCTION public.rt_can_access_org_topic(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.rt_can_access_org_topic(text) TO authenticated;

-- realtime.messages authorizes private-channel traffic (Broadcast + Presence).
-- RLS is already enabled on it by the Realtime extension; we only add policies.

-- Receive on an org channel (Broadcast payloads + Presence state sync).
DROP POLICY IF EXISTS "org members can read org channel" ON realtime.messages;
CREATE POLICY "org members can read org channel"
  ON realtime.messages
  FOR SELECT
  TO authenticated
  USING ( public.rt_can_access_org_topic( realtime.topic() ) );

-- Send on an org channel. Clients only ever WRITE Presence (track who is
-- editing); data-change Broadcasts come from the backend service key, which
-- bypasses RLS. Same membership predicate as read.
DROP POLICY IF EXISTS "org members can write org channel" ON realtime.messages;
CREATE POLICY "org members can write org channel"
  ON realtime.messages
  FOR INSERT
  TO authenticated
  WITH CHECK ( public.rt_can_access_org_topic( realtime.topic() ) );