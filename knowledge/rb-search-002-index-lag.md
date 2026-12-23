# RB-SEARCH-002 Search index lag

Owner: search team.

## Symptoms

- New products do not appear in search results for more than 15 minutes.
- The indexer queue depth metric keeps growing.

## Mitigation

1. Check the indexer consumer group lag.
2. Scale the indexer deployment from 4 to 8 replicas.
3. If lag does not drop within 20 minutes, open a `medium` ticket for the `search` service.
