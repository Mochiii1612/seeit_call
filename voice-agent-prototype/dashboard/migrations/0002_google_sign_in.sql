-- "Continue with Google" beside the phone code (dashboard/google.py).
--
--   phone          now optional: a user who signed up with Google has none until they sign in
--                  with a code. Still verified, and still the only number a code signs in to.
--   email          verified: Google said so (email_verified), or an admin set it (seed
--                  --owner-email). A Google sign-in with the same address is linked to this
--                  user, once; case is ignored.
--   google_sub     Google's stable id for the account, once linked.
--   contact_phone  the mobile number asked for once after a Google sign-up. NOT verified, so
--                  it signs in to nothing and links to nothing: a typo must not hand anyone's
--                  workspace to the owner of that number.

ALTER TABLE users ALTER COLUMN phone DROP NOT NULL;

ALTER TABLE users
    ADD COLUMN email          text CHECK (email ~ '^[^@\s]+@[^@\s]+$' AND length(email) <= 254),
    ADD COLUMN google_sub     text UNIQUE CHECK (google_sub ~ '^[0-9A-Za-z_-]{1,255}$'),
    ADD COLUMN contact_phone  text CHECK (contact_phone ~ '^\+[1-9][0-9]{7,14}$'),
    ADD CONSTRAINT users_can_sign_in CHECK (phone IS NOT NULL OR email IS NOT NULL);

CREATE UNIQUE INDEX users_email_key ON users (lower(email));
