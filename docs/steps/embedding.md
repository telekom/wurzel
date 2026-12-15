---
name: Embedding

---


The embedding client waits up to 60 seconds for response data, including time
spent waiting in the server queue. Set `EMBEDDINGSTEP__READ_TIMEOUT_SECONDS`
to adjust this for `EmbeddingStep`. Use the corresponding prefix for other
embedding steps. The server may still be computing the embedding after a read
timeout or HTTP 504, so the client reports these failures immediately.

Connection timeouts and HTTP 429, 502, and 503 responses allow up to two
retries with exponential backoff and jitter. Other connection errors are
reported immediately because they can occur after the server receives the
request. The client honors a valid `Retry-After` header when it can start the
retry within 15 seconds of the original attempt. Each retry uses the configured
read timeout.

::: wurzel.steps.embedding.step
    handler: python

::: wurzel.steps.embedding.step_multivector
    handler: python

::: wurzel.steps.embedding.settings
    handler: python
