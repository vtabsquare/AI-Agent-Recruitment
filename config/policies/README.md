# Company policy documents

Put your company policy documents in this folder (PDF, DOC, DOCX, TXT, RTF or ODT). Every one of them is
attached to the Document Verification email that a selected candidate receives, and the candidate is asked to
reply `YES, I AM INTERESTED` or `NO, I AM NOT INTERESTED`.

- To use another folder, set `POLICY_DOCUMENTS_DIR` in `.env`.
- To attach specific files only, set `POLICY_DOCUMENTS` to a comma-separated list of paths
  (relative to the project root or absolute).
- `REQUIRE_POLICY_ACCEPTANCE=true` (default) blocks final onboarding until the candidate has accepted.

This README itself is never attached. If the folder holds no policy document, the email still asks for the
YES/NO reply and tells the candidate that HR will share the policy separately; a warning is logged.
