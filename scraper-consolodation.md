• 1. Camoufox REST client — low–medium. Share requests, result decoding, backend checks, proxy verification, native input, screenshots, and cleanup. Extend the existing shared client to
     replace both local implementations.

  2. Artifact and checkpoint storage — medium. Share atomic JSON writes, hashed artifact references, schema validation, file locking, and damaged-checkpoint handling. Keep platform-
     specific receipt validation.

  3. Persistent detail queues — medium. Share batch resumption, exclusion of successful captures, deferral of disappeared items, per-category sampling, and progress reporting.
  4. Interaction helpers — medium. Share bounded polling, native scrolling into view, verified blocker dismissal, and cleanup of scraper-owned dialogs. Keep selectors and modal
     recognition platform-specific.

  5. Pacing and retry control — medium. Share configurable delays, bounded retries, checkpoint-before-recovery, and attempt diagnostics. Keep failure classification and context
     restoration platform-specific.

  6. Virtualized-menu discovery — medium–high. Share the scrolling and accumulation loop, stall detection, stable-bottom checks, progress snapshots, and stop reasons. Keep item
     extraction, category handling, and completeness checks platform-specific.
