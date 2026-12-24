# The check workflow

Generated from the code. To update it: `company-check graph > docs/graph.md`.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	company(company)
	financials(financials)
	courts(courts)
	registry(registry)
	vies(vies)
	flags(flags)
	summarize(summarize)
	verify(verify)
	compose(compose)
	__end__([<p>__end__</p>]):::last
	__start__ --> company;
	company -.-> __end__;
	company -.-> courts;
	company -.-> financials;
	company -.-> registry;
	company -.-> vies;
	courts --> flags;
	financials --> flags;
	flags --> summarize;
	registry --> flags;
	summarize -.-> compose;
	summarize -.-> verify;
	verify -.-> compose;
	verify -.-> summarize;
	vies --> flags;
	compose --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
