-- Meetings booked by guests, and their reminders (docs/step9-schedule.md).
-- Written by the agent (booking tools), read and marked by token-server (reminders).
-- user_id is owned by token-server (step 5); robot_id is the robot whose key booked it.

CREATE TABLE meeting (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            text        NOT NULL,          -- guest who booked; the one reminded
    robot_id           text        NOT NULL,          -- robot that booked it; the one that reminds
    guest_name         text        NOT NULL,          -- how the reminder names the guest
    title              text        NOT NULL,          -- topic, announced in the reminder
    with_whom          text        NOT NULL,          -- person or company
    location           text,                          -- stored, not announced
    starts_at          timestamptz NOT NULL,
    remind_at          timestamptz,                   -- NULL = no reminder (booked < 15 min ahead)
    status             text        NOT NULL DEFAULT 'pending'
                                   CHECK (status IN ('pending', 'reminded', 'missed', 'cancelled')),
    reminded_at        timestamptz,
    source_session_id  text        NOT NULL,          -- LiveKit room name of the booking session
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);

-- GET /schedule/due: this robot's pending meetings whose reminder time has come.
CREATE INDEX meeting_due_idx ON meeting (robot_id, status, remind_at);
-- list_my_meetings, forget_guest.
CREATE INDEX meeting_user_idx ON meeting (user_id, starts_at);
