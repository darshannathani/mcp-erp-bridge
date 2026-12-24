-- Proposed changes and the audit log. Runs once, when the database is first created.
-- The rules of a change's life are enforced here, so that no code of the bridge can
-- approve its own proposal.

CREATE TABLE changes (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    order_number   text NOT NULL,
    line           INTEGER NOT NULL,
    kind           text NOT NULL CHECK (kind IN ('delivery_date', 'quantity')),
    before         text NOT NULL,
    after          text NOT NULL,
    change_counter INTEGER NOT NULL,
    reason         text NOT NULL,
    agent          text NOT NULL,
    state          text NOT NULL DEFAULT 'pending' CHECK (state IN (
                       'pending', 'approved', 'saving', 'checking', 'saved', 'rejected',
                       'expired', 'conflict', 'failed', 'needs_attention')),
    detail         text,
    resend_count   INTEGER NOT NULL DEFAULT 0,
    checking_since timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    expires_at     timestamptz NOT NULL,
    decided_by     text,
    decided_at     timestamptz,
    finished_at    timestamptz,
    -- What the approval page shows about the line. Text from the ERP.
    description    text NOT NULL,
    supplier_name  text NOT NULL,
    unit           text NOT NULL
);

CREATE UNIQUE INDEX changes_one_unfinished_per_line ON changes (order_number, line)
    WHERE state IN ('pending', 'approved', 'saving', 'checking');

CREATE TABLE audit_log (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    actor_kind text NOT NULL CHECK (actor_kind IN ('agent', 'person', 'worker')),
    actor      text NOT NULL,
    action     text NOT NULL,
    change_id  uuid,
    request    jsonb,
    result     jsonb
);

CREATE FUNCTION guard_change() RETURNS TRIGGER
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'pending' OR NEW.decided_by IS NOT NULL
                OR NEW.decided_at IS NOT NULL OR NEW.finished_at IS NOT NULL THEN
            RAISE EXCEPTION 'A change starts pending and undecided'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.state NOT IN ('pending', 'approved', 'saving', 'checking') THEN
        RAISE EXCEPTION 'A finished change can not be altered'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.state = OLD.state THEN
        RETURN NEW;
    END IF;
    IF (OLD.state, NEW.state) NOT IN (
            ('pending', 'approved'), ('pending', 'rejected'), ('pending', 'expired'),
            ('approved', 'saving'),
            ('saving', 'saved'), ('saving', 'conflict'), ('saving', 'failed'),
            ('saving', 'checking'),
            ('checking', 'saved'), ('checking', 'saving'), ('checking', 'needs_attention'),
            -- A resend repeats the checks made before saving.
            ('checking', 'conflict'), ('checking', 'failed')) THEN
        RAISE EXCEPTION 'A change can not go from % to %', OLD.state, NEW.state
            USING ERRCODE = 'check_violation';
    END IF;
    -- Inside decide_change the current user is the owner of the table.
    IF NEW.state IN ('approved', 'rejected') AND current_user <>
            (SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = TG_RELID) THEN
        RAISE EXCEPTION 'Only decide_change approves or rejects'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER guard_change BEFORE INSERT OR UPDATE ON changes
    FOR EACH ROW EXECUTE FUNCTION guard_change();

-- A person's decision. FALSE if there was nothing to decide.
CREATE FUNCTION decide_change(p_id uuid, p_decision text, p_who text) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF p_decision IS NULL OR p_decision NOT IN ('approved', 'rejected') THEN
        RAISE EXCEPTION 'The decision must be approved or rejected';
    END IF;
    IF p_who IS NULL OR btrim(p_who) = '' THEN
        RAISE EXCEPTION 'A decision needs the name of who made it';
    END IF;

    -- clock_timestamp, not now: a long transaction must not approve an expired change.
    UPDATE changes
       SET state = p_decision,
           decided_by = p_who,
           decided_at = clock_timestamp(),
           finished_at = CASE WHEN p_decision = 'rejected' THEN clock_timestamp() END
     WHERE id = p_id AND state = 'pending' AND expires_at > clock_timestamp();
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    INSERT INTO audit_log (actor_kind, actor, action, change_id, request, result)
    VALUES ('person', p_who, 'decide_change', p_id,
            jsonb_build_object('decision', p_decision),
            jsonb_build_object('state', p_decision));
    RETURN TRUE;
END
$$;

-- Functions are executable by everyone unless that is taken away.
REVOKE ALL ON FUNCTION decide_change(uuid, text, text) FROM PUBLIC;
