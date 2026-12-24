# GO-KGC Evaluation

## Setup

GO-KGC (commit 55aea70) was evaluated independently using
Qwen3-8B-GO-KGC-joint, Q4_K_M quantization, Ollama,
and an NVIDIA RTX 4060 Laptop GPU with 8 GB VRAM.

## Results

| Metric | Airport | Maria–Atlas |
|---|---:|---:|
| Ontology classes | 54 | 17 |
| Ontology relationships | 32 | 42 |
| Estimated schema tokens | 486 | 454 |
| Extraction windows | 16 | 26 |
| Extracted triplets | 22 | 76 |
| Written triplets | 18 | 76 |
| Entity mentions | 29 | 82 |
| Wikidata IDs selected | 24 | 24 |
| Domain/range violations reported | 0 | 48 |

The initial Airport experiment took approximately 10 minutes.
The Maria–Atlas experiment took approximately 20 minutes.

GO-KGC successfully demonstrated extraction, Wikidata entity
linking and provenance generation. However, selected Wikidata
identifiers are not necessarily correct semantic matches.

## Findings

The Airport example produced more coherent results than the
Maria–Atlas scenario, although extraction errors remained.

Maria–Atlas exposed problems with entity identity, relationship
selection, ontology compliance, task executions and hypotheses.

The HI ontology requires richer contextual reasoning and more
complex structural representations. Vocabulary size alone does
not explain these difficulties.

Maria–Atlas is a useful diagnostic case because it covers agents,
goals, tasks, capabilities, executions, interactions and evaluation.
It is not sufficient to establish general model performance.

## Comparison with Nebula

Nebula (FAST.gpt-oss:120b) produced a more coherent scenario
structure, identifying two agents, five tasks and three executions
in approximately 21 seconds of API inference.

However, its proposal remained technically invalid due to missing
or unresolved fields and other validation errors.

The experiments used different models, infrastructure, prompts
and output representations. Therefore, their execution times and
extraction quality are not directly comparable benchmarks.

## Future work

Investigate a hybrid interpretation approach:

1. Nebula extracts the overall scenario structure.
2. GO-KGC processes selected concepts and their local context.
3. Wikidata provides external vocabulary candidates.
4. The canonical JSON representation and validation remain
   authoritative.

## Conclusion

Retain Nebula as the current Pillar 1 interpretation solution.
Defer GO-KGC integration until the core researcher workflow
is established. Larger models and additional GPU resources
remain options for future investigation.