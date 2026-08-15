# Security and privacy boundary

- Biometric templates live only in the encrypted vault; SQLite contains opaque references.
- Public chunks and tree PDFs never contain templates, anonymous cluster IDs, candidates or audit records.
- Every candidate, review, revocation and public identity view is audited without template values.
- Authorization evidence is mandatory before a person can enter the closed-set registry as authorized.
- A page update invalidates its face observations and sends links back to an inactive candidate state.
- Revocation removes identity links from public results and deletes referenced templates.
- There is no bulk face export and no public stranger-identification interface.

Operators remain responsible for documented consent/authorization, retention policy, encryption key management, access control, deletion requests and legal review.
