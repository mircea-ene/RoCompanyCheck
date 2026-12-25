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
	courts(courts)
	registry(registry)
	vies(vies)
	contracts(contracts)
	tenders(tenders)
	eu_funds(eu_funds)
	sanctions(sanctions)
	industry(industry)
	flags(flags)
	compose(compose)
	__end__([<p>__end__</p>]):::last
	__start__ --> company;
	company -.-> __end__;
	company -.-> contracts;
	company -.-> courts;
	company -.-> eu_funds;
	company -.-> figures\3afinancials;
	company -.-> industry;
	company -.-> registry;
	company -.-> sanctions;
	company -.-> tenders;
	company -.-> vies;
	contracts --> flags;
	courts --> flags;
	eu_funds --> flags;
	figures\3a__end__ --> flags;
	flags --> compose;
	industry --> flags;
	registry --> flags;
	sanctions --> flags;
	tenders --> flags;
	vies --> flags;
	compose --> __end__;
	subgraph figures
	figures\3afinancials(financials)
	figures\3asummarize(summarize)
	figures\3averify(verify)
	figures\3a__end__(<p>__end__</p>)
	figures\3afinancials --> figures\3asummarize;
	figures\3asummarize -. &nbsp;compose&nbsp; .-> figures\3a__end__;
	figures\3asummarize -.-> figures\3averify;
	figures\3averify -. &nbsp;compose&nbsp; .-> figures\3a__end__;
	figures\3averify -.-> figures\3asummarize;
	end
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
