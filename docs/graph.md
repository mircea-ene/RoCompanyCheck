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
	contracts(contracts)
	tenders(tenders)
	eu_funds(eu_funds)
	sanctions(sanctions)
	flags(flags)
	summarize(summarize)
	verify(verify)
	compose(compose)
	__end__([<p>__end__</p>]):::last
	__start__ --> company;
	company -.-> __end__;
	company -.-> contracts;
	company -.-> courts;
	company -.-> eu_funds;
	company -.-> financials;
	company -.-> registry;
	company -.-> sanctions;
	company -.-> tenders;
	company -.-> vies;
	contracts --> flags;
	courts --> flags;
	eu_funds --> flags;
	financials --> flags;
	flags --> summarize;
	registry --> flags;
	sanctions --> flags;
	summarize -.-> compose;
	summarize -.-> verify;
	tenders --> flags;
	verify -.-> compose;
	verify -.-> summarize;
	vies --> flags;
	compose --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
