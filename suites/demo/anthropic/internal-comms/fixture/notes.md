Platform team, raw notes for the week of Dec 1 to 5

- deploy pipeline: moved the last 4 services to the new runner, median deploy time went from 14 min to 6 min
- on-call: 2 pages this week (9 the week before), both from the queue consumer lag alert
- closed 23 tickets, 11 of them from the storage migration backlog
- storage migration is at 80 percent of buckets, was 62 percent last Friday
- next week: finish the storage migration, start the regional failover drill on Wednesday, write the runbook for the new runner
- hiring: second SRE offer was declined, we are back to sourcing, so the on-call rotation stays at 4 people
- the vendor has not fixed the metrics agent memory leak yet, we restart it nightly as a workaround
- Maria is out Dec 8 to 12
