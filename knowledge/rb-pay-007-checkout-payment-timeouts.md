# RB-PAY-007 Checkout payment timeouts

Owner: payments team. Last reviewed: 2026-11-02.

## Symptoms

- Checkout requests fail with `PSP_TIMEOUT` after 30 seconds.
- The payment-gateway p95 latency dashboard shows the primary payment service provider (PSP) above 8 s.
- Failures are often limited to one region because each region routes to its own primary PSP.

## Diagnosis

1. Open the payment-gateway latency dashboard and filter by region.
2. Compare primary and secondary PSP latency. If only the primary is slow, the PSP is degraded.
3. Check the PSP status page linked from the payments on-call wiki.

## Mitigation

1. Fail over the affected region to the secondary PSP with the `psp-failover` job (payments on-call only).
2. Watch the checkout success rate for 10 minutes after failover.

## Severity and escalation

- **High**: more than 5% of checkouts in a region fail for 10 minutes or longer.
- **Critical**: more than 25% of all checkouts fail, or payments are double-charged.
- Open a ticket for the `payments` service and post a summary to the `incidents` channel.
