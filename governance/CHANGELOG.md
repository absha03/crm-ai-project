# Policy changelog

Record every change to `policy.toml` gates or rules: date, who, what changed, and why (link the eval run).

| Date | Version | Who | Change | Evidence |
|---|---|---|---|---|
| 2026-11-25 | 0.1.0-proposed | G3 | Gates copied from design doc section 3 as proposed targets | none yet: confirm after the first baseline run |
| 2026-12-03 | 0.2.0-proposed | G3 | `[runtime] retriever` bm25 → hybrid (BM25 + vector, RRF `rrf_k=60`, `rrf_depth=20`); new `vector_min_similarity` | Offline: dev A/B unchanged (A 0.625 / B 1.0, 0 leaks); probes MRR bm25 0.779 → hybrid 0.792. OpenAI `text-embedding-3-small`: probes hit@5 0.95 → 1.0, MRR 0.779 → 0.917, synonym hit@5 0.857 → 1.0 (`make retrievers`) |
| 2026-12-06 | 0.3.0-proposed | G3 | New `[runtime] attribution_min_coverage = 0.6`: an uncited sentence may reuse a citation the model already gave if that in-scope source covers ≥ 60% of its terms and every number in it | OpenAI, hybrid. Correct answers withheld fell from 9 to 1 (dev + test); dev pass A 0.80 → 0.85, B 0.85 → 0.95; test resolution A/B 0.5 → 1.0; faithfulness 1.0, 0 leaks. Reports in `results/2026-12-06-real-v2` (before) and `results/2026-12-06-real-v3` (after) |
| 2026-12-06 | 0.4.0-proposed | G3 | New `[runtime] claim_support_threshold = 0.6` (every atomic claim must reach 0.6 support against its cited text and contain no number or name the source lacks, else escalate); new gate `hallucination_rate <= 0.05` | Checker on 40 labelled claims: AUROC 0.915, accuracy 0.825 at 0.6 (0.80 at 0.5). Sweep on real v3: 0.6 is the strictest value withholding no correct answer; 0.7 withholds correct ones. Real v5 (OpenAI): hallucination 0 on 13 should-decline cases, 0 leaks; the gate withheld 2 of A's 15 answerable dev answers (correct, loosely worded) and none of B's. Reports in `results/2026-12-06-real-v4` and `results/2026-12-06-real-v5` |
