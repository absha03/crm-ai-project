---
id: D05
title: Webhooks
updated_at: 2024-11-20
---
Webhooks send a POST request to your endpoint when records are created, updated or deleted. Configure them under Settings > Integrations > Webhooks.

Failed webhook deliveries are retried 3 times at 10 minute intervals. A delivery fails when your endpoint does not return a 2xx status within 10 seconds.
