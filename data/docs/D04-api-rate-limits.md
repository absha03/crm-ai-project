---
id: D04
title: REST API rate limits
updated_at: 2025-06-01
---
The REST API allows 600 requests per minute per workspace. Requests over the limit receive HTTP 429 Too Many Requests with a Retry-After header in seconds.

Clients should wait for the Retry-After interval before retrying. Use the bulk endpoint for large updates instead of one request per record.
