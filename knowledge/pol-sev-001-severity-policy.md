# POL-SEV-001 Incident severity policy

| Severity | Definition | Response |
| --- | --- | --- |
| critical | Revenue-impacting outage for most customers, data loss, or double charging | Page on-call immediately, post to `incidents` |
| high | A core flow (checkout, login, search) is failing for one region or customer segment | Ticket for the owning team within 15 minutes, post to `incidents` |
| medium | Degraded performance with a workaround | Ticket for the owning team the same day |
| low | Cosmetic issues or internal tooling problems | Ticket in the team backlog |

Every incident ticket names the owning service: `checkout`, `payments`, `search`, `accounts` or `platform`.
Customer-facing messages go through the `support` channel, never directly from automation.
