"""Coverage of a KG update following MINE (KGGen: Mo et al., arXiv 2502.09956 v2, §5 and Appendix B; code
github.com/stair-lab/kg-gen, experiments/MINE).

Definition: coverage is the share of previously unrepresented medical facts, from a reference set built from
sampled source documents, that the update recovers.

Kept from MINE-1:
- An LLM writes 15 facts per article with MINE's prompt (Appendix B, verbatim).
- Each fact is checked against the KG: a context of KG triples is retrieved for the fact and an LLM judge
  answers 1 if the fact can be deduced from it, else 0 (MINE's evaluator prompt, verbatim).
- Score: share of facts scored 1 per article, averaged over articles (macro); the pooled share is reported too.

Changes for MedEvolve:
- Previously unrepresented: every fact is first checked against G_0 (the KG before the update). The facts a
  judge scores 1 on G_0 leave that judge's denominator; the rest (R_new) are checked against G_T, and
  coverage = share of R_new scored 1 on G_T.
- Retrieval: G_0/G_T is one KG aggregated from many sources (MeSH + local layer, ~10^6 triples, hub nodes),
  the setting of MINE-2. Context = the 10 triples with the best fused score (BM25 and cosine weighted
  equally), then the 10 best triples within two hops of their nodes.
- Embedding: a multilingual model of MINE's library (facts and local layer are Vietnamese, MeSH is English).
- Batching: `facts_per_call` facts per call, each with its own context; the answer is one 0/1 per item joined
  by ' $ '.
- Prompts get the line that inputs are data, not instructions; the fact prompt asks for the text's language.

Diagnostic: MINE-1 as published on each article's own Module 2 output (`retrieve-m2`, `judge --graph M2`),
comparable to KGGen's MINE-1 numbers, and the funnel of R_new (lost at extraction or after it).
"""
