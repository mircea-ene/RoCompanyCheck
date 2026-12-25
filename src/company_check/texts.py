"""User-facing texts in Romanian and English, and the helpers that fit values into them."""

import unicodedata
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, NamedTuple

Lang = Literal["ro", "en"]

# The texts `bot.*` that have line breaks are HTML for Telegram; all others are plain.
# `flag.<code>.title` and `flag.<code>.explanation` describe a flag. `summary.<code>` states it about one company.
# Balance sheet values are filled in with their unit and year.
# `status.one` is about a source whose name is singular, `status.many` about one whose name is plural.
TEXTS: dict[Lang, dict[str, str]] = {
    "en": {
        "flag.inactive_anaf.title": "Inactive at ANAF",
        "flag.inactive_anaf.explanation": "The tax authority ANAF lists the company as inactive for tax purposes.",
        "flag.deregistered.title": "Deregistered",
        "flag.deregistered.explanation": "The trade registry or ANAF shows the company as deregistered.",
        "flag.not_vat_payer.title": "Not registered for VAT",
        "flag.not_vat_payer.explanation": "ANAF does not list the company as registered for VAT. "
        "This is normal for many small companies.",
        "flag.insolvency_status.title": "Insolvency-related registry status",
        "flag.insolvency_status.explanation": "The trade registry lists a status related to insolvency.",
        "flag.dissolution_status.title": "Dissolution or liquidation status",
        "flag.dissolution_status.explanation": "The trade registry lists a status of dissolution or liquidation.",
        "flag.insolvency_case.title": "Insolvency case on record",
        "flag.insolvency_case.explanation": "Court records, matched by name, list an insolvency case with the company "
        "as debtor. They do not show whether it is still open: closed and rejected cases look the same.",
        "flag.similar_name_insolvency.title": "Insolvency case under a similar name",
        "flag.similar_name_insolvency.explanation": "Court records list an insolvency case for a debtor with a similar "
        "name. It may be a different company.",
        "flag.negative_equity.title": "Negative equity",
        "flag.negative_equity.explanation": "The newest balance sheet found shows total equity below zero.",
        "flag.net_loss.title": "Net loss",
        "flag.net_loss.explanation": "The newest balance sheet found shows a net loss.",
        "flag.revenue_drop.title": "Revenue down by more than 30%",
        "flag.revenue_drop.explanation": "Net revenue fell by more than 30% from one year to the next, "
        "in the newest balance sheets found.",
        "flag.no_recent_balance_sheet.title": "No recent balance sheet",
        "flag.no_recent_balance_sheet.explanation": "ANAF has no balance sheet for the latest year "
        "that should be available by now.",
        "flag.sanctions_name_match.title": "Same name as an organisation on the EU sanctions list, may be another "
        "company",
        "flag.sanctions_name_match.explanation": "The company's name is the same as that of an organisation on the EU "
        "sanctions list. It may be another company: compare the address and the registration number with the official "
        "list before deciding.",
        "summary.inactive_anaf": "ANAF lists the company as inactive.",
        "summary.inactive_anaf.since": "ANAF lists the company as inactive since {inactive_since}.",
        "summary.deregistered": "{source} shows the company as deregistered.",
        "summary.not_vat_payer": "The company is not registered for VAT.",
        "summary.insolvency_status": "The trade registry lists an insolvency-related status: “{status}”.",
        "summary.dissolution_status": "The trade registry lists a dissolution or liquidation status: “{status}”.",
        "summary.insolvency_case": "Insolvency cases on record with the company as debtor, matched by name: "
        "{own_insolvency_count}. Cases on record may already be closed or rejected.",
        "summary.insolvency_case.newest": "Insolvency cases on record with the company as debtor, matched by name: "
        "{own_insolvency_count}. The newest is case {case_number}, filed on {case_date}. "
        "Cases on record may already be closed or rejected.",
        "summary.similar_name_insolvency": "Insolvency cases on record for debtors with a similar name: "
        "{unclear_insolvency_count}. They may concern a different company.",
        "summary.negative_equity": "Total equity was negative: {total_equity}.",
        "summary.net_loss": "The company reported a net loss of {net_loss}.",
        "summary.revenue_drop": "Net revenue fell from {before} to {after}.",
        "summary.no_recent_balance_sheet": "No recent balance sheet was found at ANAF.",
        "summary.no_recent_balance_sheet.year": "The newest balance sheet found at ANAF is for {year}, "
        "older than expected by now.",
        "summary.sanctions_name_match": "The company's name is the same as that of an organisation on the EU sanctions "
        "list. It may be another company: compare the address and the registration number with the official list "
        "before deciding.",
        # Stored reports have these words, and `presentation.summary_texts` finds them there. If they change, it must
        # know the old ones too.
        "summary.no_flags": "None of the automatic checks raised a warning flag.",
        "summary.no_flags.gaps": "The checks that could be made raised no warning flag, but not everything could be "
        "checked.",
        "summary.other_statuses": "The trade registry also lists the following, which did not raise a warning flag: "
        "{statuses}.",
        "summary.moved": "The trade registry lists both “{operating}” and “{deregistered}”. "
        "The data does not show why.",
        "summary.operating": "The trade registry lists the status “{operating}”.",
        "summary.not_in_registry": "The company was not found in the trade registry file.",
        "summary.not_in_registry.dated": "The company was not found in the trade registry file of {date}.",
        "summary.failed": "These sources could not be checked: {sources}.",
        "summary.partial": "These sources were checked only in part: {sources}.",
        "summary.revenue.rose": "Net revenue rose from {first} to {last}{highest}.",
        "summary.revenue.fell": "Net revenue fell from {first} to {last}{highest}.",
        "summary.revenue.same": "Net revenue was the same in both years: {first} and {last}{highest}.",
        "summary.revenue.highest": ", with its highest value in {year}",
        "summary.losses": "{losses} of the {total} yearly balance sheets found show a net loss.",
        "summary.losses.one": "{losses} of the {total} yearly balance sheets found shows a net loss.",
        "summary.losses.none": "None of the {total} yearly balance sheets found shows a net loss.",
        "summary.unchecked": "The balance sheets of {years} could not be checked.",
        "summary.unchecked.one": "The balance sheet of {years} could not be checked.",
        "summary.unchecked.and": " and ",
        "name.anaf_company": "ANAF",
        "name.registry": "The trade registry",
        "quoted": "“{text}”",
        "source.anaf_company": "ANAF company status",
        "source.anaf_financials": "ANAF balance sheets",
        "source.courts": "court cases",
        "source.registry": "trade registry statuses",
        "source.vies": "VAT number in VIES",
        "source.contracts": "public contracts in SEAP",
        "source.tenders": "EU tenders in TED",
        "source.eu_funds": "EU-funded projects",
        "source.sanctions": "EU sanctions list",
        "financial.net_revenue": "Net revenue was {value}.",
        "financial.net_profit": "Net profit was {value}.",
        "financial.net_loss": "Net loss was {value}.",
        "financial.total_equity": "Total equity was {value}.",
        "financial.total_debt": "Total debt was {value}.",
        "financial.employees": "The company had an average of {value}.",
        "employee": "employee",
        "employees": "employees",
        "report.summary": "Summary",
        "report.flags": "Warning flags",
        "report.pending.courts": "Court cases are still being checked",
        "report.no_flags": "none",
        "report.no_flags.gaps": "none in what could be checked",
        "report.sources": "Sources",
        "report.retrieved": "retrieved {date}",
        "report.file_date": "data of {date}",
        "report.disclaimer": "Informational only. Based on public data; verify before deciding.",
        "report.matched_by_name": "Matched by name.",
        "registry.old": "The trade registry data is more than 60 days old, of {date}. Later changes are missing.",
        "report.checked_on": "Checked on {date}",
        "report.page": "Page {page}",
        "severity.serious": "serious",
        "severity.warning": "warning",
        "severity.info": "note",
        "yes": "yes",
        "no": "no",
        "fact.name": "Name",
        "fact.registration_number": "Registration number",
        "fact.registration_status": "Registration status",
        "fact.registration_date": "Registration date",
        "fact.legal_form": "Legal form",
        "fact.vat_payer": "VAT payer",
        "fact.vat_since": "VAT payer since",
        "fact.vat_cash": "VAT on collection (cash accounting)",
        "fact.vat_split": "Split VAT",
        "fact.e_invoice": "Listed in the RO e-Factura (e-invoicing) register",
        "fact.valid": "VAT number valid for trade in the EU (VIES)",
        "fact.inactive": "Inactive at ANAF",
        "fact.inactive_since": "Inactive since",
        "fact.reactivated_on": "Reactivated on",
        "fact.deregistered_on": "Deregistered on",
        "fact.matches": "Organisations with this name on the EU sanctions list",
        "fact.reference": "EU reference",
        "fact.address": "Address",
        "fact.caen_code": "CAEN activity code",
        "fact.net_revenue": "Net revenue",
        "fact.net_profit": "Net profit",
        "fact.net_loss": "Net loss",
        "fact.total_equity": "Total equity",
        "fact.total_debt": "Total debt",
        "fact.employees": "Average number of employees",
        "fact.case_count": "Cases found",
        "fact.own_insolvency_count": "Insolvency cases with the company as debtor",
        "fact.unclear_match_count": "Cases under a similar name, not included",
        "fact.unclear_insolvency_count": "Insolvency cases of debtors with a similar name, not included",
        "fact.searched_from": "Searched from",
        "fact.status": "Status",
        "fact.status_code": "Status code",
        "case.number": "Number",
        "case.court": "Court",
        "case.date": "Date",
        "figures.header": "Figure (lei; employees: average number)",
        "figures.note": "Amounts in lei; employees: average number.",
        "case.shown": "Shown below: {shown} of {total} cases, insolvency cases of the company first, then the newest.",
        "case.category": "Category",
        "case.stage": "Stage",
        "case.role": "Role",
        "case.own": "Insolvency case with the company as debtor",
        "case.other": "Insolvency case, the company is not shown as the debtor",
        "fact.total_income": "Total income",
        "fact.total_expenses": "Total expenses",
        "fact.fixed_assets": "Fixed assets",
        "fact.current_assets": "Current assets",
        "fact.inventories": "Stock",
        "fact.receivables": "Receivables",
        "fact.cash": "Cash",
        "details.balance": "Balance sheets",
        "details.ratios": "Ratios",
        "details.overview": "Court cases in short",
        "details.overview_note": "Besides the cases of the period, this counts the company's own insolvency cases of "
        "any age. A case at two courts, such as after an appeal, counts twice.",
        "details.courts_partial": "The courts were checked only in part, so there may be more than these numbers show.",
        "details.suing": "Parties suing the company",
        "details.suing_note": "Those with a claim in cases against the company or in its own insolvency. A lawsuit "
        "does not prove a debt. Different people with the same name are counted together.",
        "details.creditors": "Creditors in the company's insolvency",
        "details.creditors_note": "As listed by the court. The amounts, and whether the claims were accepted, are not "
        "known.",
        "details.appeal_note": "A case and its appeal at another court count as two cases.",
        "details.people": "Legal representatives",
        "details.taxes": "Tax debts",
        "details.taxes_note": "The bot does not check tax debts. ANAF publishes a list of companies that have them, "
        "where you can look the company up:",
        "details.pledges": "Security over movable assets",
        "details.pledges_note": "The bot does not check pledges and other security over the company's movable assets. "
        "They are in the public register RNPM, where you must search yourself, because the site has an anti-robot "
        "check:",
        "details.tenders": "EU tenders",
        "details.eu_funds": "EU-funded projects",
        # `one` and `many` as for `status`, and `people` for creditors and representatives.
        "details.not_in_report.one": "Not in this report. Check the company again to see it.",
        "details.not_in_report.many": "Not in this report. Check the company again to see it.",
        "details.not_in_report.people": "Not in this report. Check the company again to see it.",
        "ratio.header": "Ratio",
        "ratio.debt_to_equity": "Total debt to equity (total debt divided by total equity)",
        "ratio.assets_to_debt": "Current assets to total debt (current assets divided by total debt)",
        "ratio.negative_equity": "no ratio, because equity is negative",
        "ratio.zero_equity": "no ratio, because equity is zero",
        "ratio.no_debt": "no ratio, because no debt is reported",
        "ratio.none": "The balance sheets do not have the figures for them.",
        "overview.started": "Started by the company",
        "overview.against": "Brought against the company",
        "overview.own_insolvency": "Insolvency cases of the company itself",
        "overview.creditor": "Insolvency cases of others, with the company as a creditor",
        "overview.criminal": "Criminal cases",
        "overview.other": "Neither, or not clear",
        "overview.categories": "By category",
        "overview.no_category": "without a category",
        "parties.name": "Name",
        "parties.count": "Cases",
        "parties.date": "Latest filed on",
        "parties.cases": "cases: {count}",
        "parties.latest": "latest filed on {date}",
        "parties.more": "More parties, not listed here: {count}",
        "parties.unknown": "The parties could not be told from the court's data.",
        "parties.left_out": "Parties left out, because the name may be the company's own: {count}",
        "suing.only_insolvency": "None, besides those in the company's own insolvency, listed below.",
        "suing.only_insolvency.gaps": "None in what could be checked, besides those in the company's own insolvency, "
        "listed below.",
        "suing.unnamed": "Cases in which the court's data names no such party: {count}",
        "creditors.unnamed": "Insolvency cases in which the court's data names no creditor: {count}",
        "people.more": "More, not listed here: {count}",
        "people.none": "The trade registry file names nobody.",
        "people.partial": "There may be others: one of the company's registration numbers belongs to several companies "
        "in the file.",
        "people.unavailable": "Not known: the company is not in the trade registry file, or its registration number "
        "belongs to several companies there.",
        "people.failed": "Could not be checked.",
        "people.not_imported": "Not known yet: the trade registry file must be imported again.",
        "people.file_date": "From the trade registry file, data of {date}.",
        "contracts.quarters": "Quarters covered: {first} to {last}",
        "contracts.quarter": "Quarter covered: {first}",
        "contracts.missing": "Missing or incomplete: {quarters}. There may be more contracts.",
        "contracts.none": "No contract under this CUI in the quarters covered.",
        "contracts.none.gaps": "No contract under this CUI in the quarters that could be checked.",
        "contracts.total": "Contracts found: {count}",
        "contracts.contracts": "Without a framework agreement: {count}",
        "contracts.frameworks": "Framework agreements: {count}",
        "contracts.call_offs": "Under a framework agreement: {count}",
        "contracts.buyers": "Different buyers: {count}",
        "contracts.values_note": "Values are as published, for the whole contract, also when several companies share "
        "it, so they cannot be added up. For a framework agreement, the value is a maximum.",
        "contracts.match_note": "Contracts are matched by the company's CUI, as published. Small direct purchases are "
        "not included.",
        "tenders.total": "Award notices with the company as a winner: {count}",
        "tenders.none": "No award notice with this CUI as a winner.",
        "tenders.none.gaps": "No award notice with this CUI as a winner in what could be checked.",
        "tenders.none.unmatched": "No award notice could be matched to the company with certainty.",
        "tenders.unmatched": "Notices that may be about the company, but could not be matched with certainty: {count}. "
        "They are not counted or listed.",
        "tenders.overlap_note": "TED is the EU's journal of large public tenders. The same contract can be here and "
        "among the public contracts in SEAP.",
        "tenders.values_note": "A notice is about a whole tender, which can have several winners and several notices, "
        "so no value is shown.",
        "tenders.match_note": "Older notices, mostly from before the end of 2023, may lack the winner's CUI and may "
        "then not be found.",
        "awards.at_least": "at least {count}",
        "awards.newest": "Newest first:",
        "awards.more": "More, not listed here: {count}",
        "awards.no_buyer": "buyer not named",
        "awards.no_value": "no value published",
        "awards.framework": "framework agreement",
        "awards.call_off": "under a framework agreement",
        "awards.notice": "notice {number} of {date}",
        "funds.covered": "Programmes checked, by the date the publisher gives each list: {lists}",
        "funds.missing": "List missing or not readable: {programmes}. There may be more projects.",
        "funds.unclear": "Projects that may be another company's: {count}. Another company has or had the same name, "
        "or the list gives a different legal form.",
        "funds.unlisted": "Could not be matched: the trade registry file does not have the company under this name, "
        "and only names in that file can be matched.",
        "funds.none": "No project under the company's name in these programmes.",
        "funds.none.gaps": "No project under the company's name in the programmes that could be checked.",
        "funds.total": "Projects found: {count}",
        "funds.no_title": "no title published",
        "funds.started": "started on {date}",
        "funds.values_note": "The value is that of the whole project, as published, not what the company received.",
        "funds.match_note": "Only the EU programmes of 2014-2020 are covered, not those of 2021-2027 or the recovery "
        "plan (PNRR). Projects are matched by the company's exact name and, where given, its legal form (SRL, SA), "
        "and only if it is the main beneficiary. Those under an earlier name are not found.",
        "programme.POIM": "POIM (large infrastructure)",
        "programme.POR": "POR (regional)",
        "programme.POCU": "POCU (human capital)",
        "programme.POC": "POC (competitiveness)",
        "programme.POCA": "POCA (administrative capacity)",
        "programme.POAT": "POAT (technical assistance)",
        "programme.POAD": "POAD (aid to the most deprived)",
        "stage.finished": "finished",
        "stage.running": "in progress",
        "stage.unfinished": "not finished",
        "stage.phased": "split into phases",
        "stage.terminated": "contract terminated",
        "stage.terminating": "contract being terminated",
        "stage.nonfunctional": "not functional",
        "stage.unknown": "stage not clear",
        # What only the chat says, short enough for a phone.
        "key.compared": "{year} compared with {before}",
        "key.year": "Balance sheet for {year}",
        "key.net_revenue": "Revenue",
        "key.profit_before": "profit in {year}",
        "key.loss_before": "loss in {year}",
        "key.cases": "Court cases",
        "key.matched": "matched by name, since {date}",
        "key.against": "Against the company",
        "key.started": "Started by it",
        "key.contracts": "Public contracts",
        "key.published": "published since {quarter}",
        "key.frameworks": "framework agreements: {count}",
        "gaps.failed": "Could not be checked: {sources}",
        "gaps.partial": "Checked only in part: {sources}",
        "gaps.missing": "Not in this report: {sources}. Check the company again to see it.",
        "years.one": "The balance sheet for {years} could not be checked.",
        "years.many": "At least one of these years could not be checked: {years}.",
        "years.some": "Not every year could be checked.",
        "years.range": "The years {first}–{last} could not be checked.",
        "chat.nobody": "Nobody.",
        "chat.nobody.gaps": "Nobody, in what could be checked.",
        "chat.nobody_else": "Nobody, besides those in the company's own insolvency, listed below.",
        "chat.nobody_else.gaps": "Nobody in what could be checked, besides those in the company's own insolvency, "
        "listed below.",
        "gaps.people": "legal representatives",
        "chat.partial": "Checked only in part: there may be more.",
        "chat.no_proof": "A lawsuit does not prove a debt.",
        "chat.same_name": "Different people with the same name are counted together.",
        "chat.pdf_rest": "The rest is in the PDF.",
        "chat.pdf_all": "The PDF has all of them.",
        "chat.pdf_first": "The PDF has the first {count}.",
        "chat.pdf_newest": "The PDF has the newest {count}.",
        "risk.line": "Insolvency risk",
        "risk.state_line": "Company state",
        "risk.based_on": "Based on the balance sheet of {year}",
        "risk.level.high": "high",
        "risk.level.medium": "medium",
        "risk.level.low": "low",
        "risk.level.unknown": "cannot be worked out",
        "risk.signs.none": "no risk signs",
        "risk.signs.one": "1 risk sign",
        "risk.signs.many": "{count} risk signs",
        "risk.small_debts": "small debts",
        "risk.reason.no_balance_sheet": "No balance sheet for {year}; the newest one is of {newest}",
        "risk.reason.revenue_drop": "Revenue down by more than 30%: {before} ({previous}), then {after} ({year}), "
        "{change}",
        "risk.reason.net_loss": "Net loss: {amount} ({year})",
        "risk.reason.debt_ratio": "Debt is {percent}% of assets: {debt} of {assets} ({year})",
        "risk.reason.debt_without_assets": "Debt without any assets: {debt} ({year})",
        "risk.reason.low_cash": "Cash is below 3% of debt: {part} against {whole} ({year})",
        "risk.reason.receivables": "Receivables are above half of assets: {part} of {whole} ({year})",
        "risk.reason.large_debt": "Debt of at least 1,000,000 lei: {amount} ({year})",
        "risk.reason.failed": "The balance sheets could not be checked.",
        "risk.reason.partial": "ANAF answered only in part, and the balance sheets of both {before} and {year} are "
        "needed.",
        "risk.reason.none": "No balance sheet was found for the years checked.",
        "risk.reason.new": "The company is too new to have a balance sheet.",
        "risk.reason.old": "The newest balance sheet is of {year}, which is too old to tell.",
        "risk.state": "The company's state is shown instead of a level.",
        "risk.small_debt": "Debt is under 200,000 lei. Companies with small debts are more often dissolved than "
        "declared insolvent.",
        "risk.state_unchecked": "The company's state could not be fully checked: court cases or trade registry data "
        "are missing.",
        "risk.frequency.high": "Of the companies at this level in 2021-2023, about 6 in 100 were insolvent within "
        "about two years.",
        "risk.frequency.medium": "Of the companies at this level in 2021-2023, about 3 in 100 were insolvent within "
        "about two years.",
        "risk.frequency.low": "Of the companies at this level in 2021-2023, fewer than 1 in 100 were insolvent within "
        "about two years.",
        "risk.limits": "Most companies at high risk did not become insolvent. About half of the insolvencies were "
        "among companies at low risk. Court cases are not part of this measurement. This is not advice.",
        "risk.not_in_report": "This report is from before the risk level. Check the company again to see it.",
        "section.risk": "Risk",
        "compare.title": "Comparison",
        "compare.state": "State",
        "compare.year": "Newest year",
        "compare.against": "Cases against",
        "compare.not_checked": "not checked",
        "compare.not_all_checked": "not fully checked",
        "compare.year_not_checked": "{year}: not checked",
        "section.finances": "Finances",
        "industry.title": "Comparison with the industry",
        "industry.intro": "Compared with {count} companies with the activity {activity}, {year}",
        "industry.intro.wider": (
            "Compared with {count} companies in the group {group}, {year}. The company's activity: {activity}"
        ),
        "industry.intro.alone": "The company's activity: {activity}, {year}",
        "industry.header.measure": "Measure",
        "industry.header.company": "Company",
        "industry.header.middle": "Middle of the industry",
        "industry.header.position": "Position",
        "industry.margin": "Net margin",
        "industry.debt_ratio": "Debt to assets",
        "industry.growth": "Revenue growth",
        "industry.revenue_per_employee": "Revenue per employee",
        "industry.in_group": "{measure} (in {group})",
        "industry.margin.above": "better than about 3 in 4",
        "industry.margin.below": "worse than about 3 in 4",
        "industry.debt_ratio.above": "worse than about 3 in 4",
        "industry.debt_ratio.below": "better than about 3 in 4",
        "industry.growth.above": "higher than about 3 in 4",
        "industry.growth.below": "lower than about 3 in 4",
        "industry.revenue_per_employee.above": "higher than about 3 in 4",
        "industry.revenue_per_employee.below": "lower than about 3 in 4",
        "industry.middle": "about the middle",
        "industry.too_few": "too few companies",
        "industry.over": "over 1,000%",
        "industry.under": "under −1,000%",
        "industry.no_debt_ratio": "Debt to assets: the imported data has no assets for {year}.",
        "industry.no_growth": "Revenue growth: the imported data has no revenue for {previous} to compare with.",
        "industry.no_revenue_per_employee": "Revenue per employee: the imported data has no employees for {year}.",
        "industry.note": (
            "Half of the companies compared are below the middle of the industry and half above. For debt to "
            "assets, lower counts as better."
        ),
        "industry.no_revenue": "Nothing to compare with the industry: the imported data has no revenue for {year}.",
        "industry.not_imported": "No comparison with the industry: the data of the industries has not been imported.",
        "industry.not_listed": (
            "No comparison with the industry: the imported balance sheets of the newest years give no code of "
            "activity for this company."
        ),
        "industry.failed": "The comparison with the industry could not be made.",
        "section.tax": "Tax status",
        "section.courts": "Court cases",
        "section.suing": "Who is suing the company",
        "section.contracts": "Public contracts",
        "finances.results": "Results",
        "finances.owns": "What it owns",
        "finances.financed": "How it is financed",
        "finances.other": "Ratios and staff",
        "finances.unit": "Amounts in lei",
        "finances.net_revenue": "Revenue",
        "finances.total_income": "Total income",
        "finances.total_expenses": "Total expenses",
        "finances.net_result": "Net result",
        "finances.fixed_assets": "Fixed assets",
        "finances.current_assets": "Current assets",
        "finances.inventories": "Stock",
        "finances.receivables": "Receivables",
        "finances.cash": "Cash and bank",
        "finances.total_equity": "Equity",
        "finances.total_debt": "Debt",
        "finances.employees": "Employees (average)",
        "finances.debt_to_equity": "Debt / equity",
        "finances.assets_to_debt": "Current assets / debt",
        "finances.negative_equity": "negative equity",
        "finances.zero_equity": "zero equity",
        "finances.no_debt": "no debt",
        "finances.zeros": "All the figures are zero.",
        "finances.no_sheet": "No balance sheet found for {years}.",
        "tax.note": "Not checked by this bot. Look the company up in ANAF's list:",
        "pledges.note": "Pledges and other security are not checked by this bot. Search RNPM, the public register, "
        "yourself: the site has an anti-robot check.",
        "sanctions.none": "No organisation with this name on the EU sanctions list of {date}.",
        "sanctions.one": "The company's name is the same as that of an organisation on the EU sanctions list of "
        "{date}.",
        "sanctions.many": "Organisations with the company's name on the EU sanctions list of {date}: {count}.",
        "sanctions.unsure": "The name alone does not show whether it is this company: it may be another one. Compare "
        "the address and the registration number with the official list before deciding.",
        "sanctions.people": "The company's owners and managers are not checked against the sanctions list.",
        "sanctions.checked": "The list is of {date}, last compared with the official one on {checked}.",
        "sanctions.old": "The last comparison was more than {days} days before this report. Later changes to the list, "
        "if any, are missing.",
        "vies.invalid": "The VAT number is not valid in VIES. A company has to ask to be registered there, so this is "
        "not a problem in itself.",
        "bot.start": "👋 <b>I check Romanian companies</b>\n\n"
        "Send me the CUI or the name of a company. I show what public data says about it:\n\n"
        "📊 balance sheets\n⚖️ court cases\n👥 legal representatives\n"
        "🏛 status at ANAF and the trade registry\n🏗 public contracts and EU-funded projects\n"
        "🇪🇺 the EU sanctions list (by name)\n\n/check – then a CUI or a name\n"
        "/compare – two or three companies side by side\n"
        "/watches – the companies you watch",
        "bot.refused": "🔒 <b>Private bot</b>\nYour Telegram ID: {id}\nSend it to the owner to get access.",
        "bot.check_usage": "Write the CUI or the name after the command, for example: /check 14399840",
        "bot.hint": "Send a CUI or a company name, or use /check, /compare, /watches or /start.",
        "bot.compare_usage": "Write two or three CUIs after the command, for example: /compare 14399840 1590082",
        "bot.compare_check_digit": "CUI {cui} is mistyped. Its check digit is wrong.",
        "bot.compare_many": "At most three companies can be compared. Send two or three CUIs.",
        "bot.compare_still": "I am still waiting for the other company.",
        "bot.compare_ask": "⚖️ <b>Compare</b> CUI {cui}\n"
        "Send the CUI or the name of the other company, within 10 minutes.",
        "bot.comparing": "🔎 <b>Checking</b> company {number} of {count}: CUI {cui}…\n"
        "Very large companies can take up to two minutes.",
        "bot.checking": "🔎 <b>Checking</b> CUI {cui}…\nVery large companies can take up to two minutes.",
        "bot.busy": "A check of yours is still running. Ask again when it is done.",
        "bot.failed": "The check failed. Try again later.",
        "bot.action_failed": "That did not work. Try again later.",
        "bot.interrupted": "The check was interrupted because the bot is stopping. Ask again later.",
        "bot.report_gone": "The report is no longer stored.",
        "bot.list_gone": "The list of companies is no longer available. Send the name again.",
        "bot.watching": "🔔 <b>Watching</b> CUI {cui}\nI check once a day and write only if something changes.\n"
        "I do not watch the VAT number in VIES, public contracts, EU tenders, EU-funded projects or the EU sanctions "
        "list.",
        "bot.already_watching": "🔔 <b>You already watch</b> CUI {cui}",
        "bot.watching_incomplete": "Not fully checked for this company: {sources}. "
        "Changes there may be reported late or not at all.",
        "bot.watches": "Watched companies. Tap one to stop watching it.",
        "bot.no_watches": "You are not watching any company. To watch one, open its report and tap 🔔.",
        "bot.stopped_watching": "No longer watching.",
        "find.length": "To find a company by name, write at least 3 letters or digits of it, besides the legal form, "
        "and at most 200 characters.",
        "find.not_imported": "Companies cannot be found by name yet: the trade registry file must be imported again. "
        "Checks by CUI work.",
        "find.none": "No company with a name like this in the trade registry file of {date}. Very new companies and "
        "sole traders are not in it. If you know the company's CUI, send it and I check it.",
        "find.one": "One company with a similar name. Tap it to check it.",
        "find.choose": "Several companies have this name or a similar one. Tap the one to check.",
        "find.more": "There are more than these 10. If yours is missing, write a longer name or send the CUI.",
        "find.struck_off": "struck off",
        "find.source": "Source: ONRC, the trade registry, CC BY 4.0, data of {date}.",
        "command.start": "What the bot does",
        "command.check": "Check a company by its CUI or name",
        "command.compare": "Compare two or three companies",
        "command.watches": "Companies you watch",
        "button.sample": "🔎 Try a sample company",
        "button.language": "English",
        "button.check_again": "🔄 Check again",
        "button.report": "📋 Open the report",
        "button.risk": "📉 Risk",
        "button.finances": "📊 Finances",
        "button.tax": "🏛 Tax status",
        "button.courts": "⚖️ Court cases",
        "button.suing": "👤 Who is suing",
        "button.contracts": "🏗 Public contracts",
        "button.people": "👥 Representatives",
        "button.sources": "🔗 Sources",
        "button.back": "◀ Back",
        "button.list": "🔎 Choose another company",
        "button.compare": "⚖️ Compare",
        "button.pdf": "📄 PDF",
        "button.watch": "🔔 Watch",
        "button.unwatch": "🔕 Stop watching",
        "watch.changes": "Changes since the last check",
        "watch.as_of": "As of {date}",
        "watch.notice": "About a company you watch",
        "change.company_gone": "ANAF no longer knows a company with this CUI.",
        "change.flag_raised": "New warning flag: {title}",
        "change.flag_cleared": "Warning flag no longer raised: {title}",
        "change.status_added": "New trade registry status: {status}",
        "change.status_removed": "Trade registry status no longer listed: {status}",
        "change.vat.yes": "The company is now registered for VAT.",
        "change.vat.no": "The company is no longer registered for VAT.",
        "change.inactive.yes": "ANAF now lists the company as inactive.",
        "change.inactive.no": "ANAF no longer lists the company as inactive.",
        "change.name": "New name: {new}, previously {old}",
        "change.balance_year": "New balance sheet figures for {year}.",
        "change.new_case": "New court case: {details}",
        "change.found_case": "Court case found, filed earlier: {details}",
        "change.undated_case": "Court case found, without a filing date: {details}",
        "change.misdated_case": "Court case found, with a filing date in the future: {details}",
        "change.own_case": "Court case now listed as an insolvency of the company itself: {details}",
        "change.more_cases": "More court cases, not listed here: {count}",
        "change.older_cases": "Older court cases that were not known before, not listed here: {count}",
        "change.first_check": "{source}: checked in full for the first time since you started watching.",
        "change.flag_present": "It shows: {title}",
        "change.courts_renamed": "Court cases are now searched under the new name.",
        "change.found_again": "ANAF knows the company again.",
        "change.checked_again": "This company can be checked again.",
        "change.fully_monitored": "{source}: checked in full again.",
        "change.partly_monitored.one": "{source}: not checked in full for 7 days, so currently only partly monitored.",
        "change.partly_monitored.many": "{source}: not checked in full for 7 days, so currently only partly monitored.",
        "change.unchecked": "This company could not be checked since {date}, so it is currently not monitored.",
        "change.not_monitored.one": "{source}: not checked in full for 7 days, so currently not monitored.",
        "change.not_monitored.many": "{source}: not checked in full for 7 days, so currently not monitored.",
        "status.one.ok": "checked",
        "status.one.partial": "checked only in part",
        "status.one.not_found": "no data found",
        "status.one.failed": "could not be checked",
        "status.many.ok": "checked",
        "status.many.partial": "checked only in part",
        "status.many.not_found": "no data found",
        "status.many.older": "none found for {first}–{last}, the newest one found is from {newest}",
        "status.many.failed": "could not be checked",
        "refusal.not_found": "ANAF does not know a company with this CUI.",
        "refusal.not_legal_entity": "Only legal entities can be checked.",
        "refusal.unavailable": "The company data could not be fetched from ANAF. Try again later.",
        "refusal.daily_limit": "The daily limit of new checks has been reached. Try again tomorrow.",
        "cui.format": "This is not a CUI: it has 2 to 10 digits, optionally after RO. A name works too.",
        "cui.check_digit": "This CUI is mistyped: its check digit is wrong.",
    },
    "ro": {
        "flag.inactive_anaf.title": "Inactivă la ANAF",
        "flag.inactive_anaf.explanation": "ANAF, autoritatea fiscală, menționează compania ca inactivă fiscal.",
        "flag.deregistered.title": "Radiată",
        "flag.deregistered.explanation": "Registrul comerțului sau ANAF arată compania ca radiată.",
        "flag.not_vat_payer.title": "Neînregistrată în scopuri de TVA",
        "flag.not_vat_payer.explanation": "La ANAF, compania nu apare ca înregistrată în scopuri de TVA. "
        "Este ceva obișnuit la multe companii mici.",
        "flag.insolvency_status.title": "Stare legată de insolvență la registru",
        "flag.insolvency_status.explanation": "Registrul comerțului menționează o stare legată de insolvență.",
        "flag.dissolution_status.title": "Stare de dizolvare sau lichidare",
        "flag.dissolution_status.explanation": "Registrul comerțului menționează o stare de dizolvare sau lichidare.",
        "flag.insolvency_case.title": "Dosar de insolvență înregistrat",
        "flag.insolvency_case.explanation": "În evidențele instanțelor, căutate după nume, există un dosar de "
        "insolvență cu compania ca debitor. Ele nu arată dacă dosarul mai este deschis: cele închise și cele respinse "
        "arată la fel.",
        "flag.similar_name_insolvency.title": "Dosar de insolvență pe un nume similar",
        "flag.similar_name_insolvency.explanation": "În evidențele instanțelor există un dosar de insolvență pentru un "
        "debitor cu nume similar. Poate fi o altă companie.",
        "flag.negative_equity.title": "Capitaluri proprii negative",
        "flag.negative_equity.explanation": "Cel mai nou bilanț găsit arată capitaluri proprii sub zero.",
        "flag.net_loss.title": "Pierdere netă",
        "flag.net_loss.explanation": "Cel mai nou bilanț găsit arată o pierdere netă.",
        "flag.revenue_drop.title": "Cifra de afaceri a scăzut cu peste 30%",
        "flag.revenue_drop.explanation": "Cifra de afaceri netă a scăzut cu peste 30% de la un an la altul, "
        "în cele mai noi bilanțuri găsite.",
        "flag.no_recent_balance_sheet.title": "Fără bilanț recent",
        "flag.no_recent_balance_sheet.explanation": "La ANAF nu există bilanț pentru cel mai recent an "
        "care ar trebui să fie deja disponibil.",
        "flag.sanctions_name_match.title": "Același nume ca o organizație de pe lista de sancțiuni a UE, poate fi altă "
        "companie",
        "flag.sanctions_name_match.explanation": "Numele companiei este același cu al unei organizații de pe lista de "
        "sancțiuni a UE. Poate fi o altă companie: comparați adresa și numărul de înregistrare cu lista oficială "
        "înainte de a decide.",
        "summary.inactive_anaf": "ANAF menționează compania ca inactivă.",
        "summary.inactive_anaf.since": "ANAF menționează compania ca inactivă din {inactive_since}.",
        "summary.deregistered": "{source} arată compania ca radiată.",
        "summary.not_vat_payer": "Compania nu este înregistrată în scopuri de TVA.",
        "summary.insolvency_status": "Registrul comerțului menționează o stare legată de insolvență: „{status}”.",
        "summary.dissolution_status": "Registrul comerțului menționează o stare de dizolvare sau lichidare: "
        "„{status}”.",
        "summary.insolvency_case": "Dosare de insolvență înregistrate cu compania ca debitor, identificate după nume: "
        "{own_insolvency_count}. Dosarele înregistrate pot fi deja închise sau respinse.",
        "summary.insolvency_case.newest": "Dosare de insolvență înregistrate cu compania ca debitor, identificate "
        "după nume: {own_insolvency_count}. Cel mai nou este dosarul {case_number}, din {case_date}. "
        "Dosarele înregistrate pot fi deja închise sau respinse.",
        "summary.similar_name_insolvency": "Dosare de insolvență înregistrate pentru debitori cu nume similar: "
        "{unclear_insolvency_count}. Pot privi o altă companie.",
        "summary.negative_equity": "Capitalurile proprii erau negative: {total_equity}.",
        "summary.net_loss": "Compania a raportat o pierdere netă de {net_loss}.",
        "summary.revenue_drop": "Cifra de afaceri netă a scăzut de la {before} la {after}.",
        "summary.no_recent_balance_sheet": "La ANAF nu a fost găsit un bilanț recent.",
        "summary.no_recent_balance_sheet.year": "Cel mai nou bilanț găsit la ANAF este pentru anul {year}, "
        "mai vechi decât era de așteptat.",
        "summary.sanctions_name_match": "Numele companiei este același cu al unei organizații de pe lista de "
        "sancțiuni a UE. Poate fi o altă companie: comparați adresa și numărul de înregistrare cu lista oficială "
        "înainte de a decide.",
        # Stored reports have these words, and `presentation.summary_texts` finds them there. If they change, it must
        # know the old ones too.
        "summary.no_flags": "Niciuna dintre verificările automate nu a ridicat un semnal de avertizare.",
        "summary.no_flags.gaps": "Verificările care s-au putut face nu au ridicat niciun semnal de avertizare, dar "
        "nu totul a putut fi verificat.",
        "summary.other_statuses": "Registrul comerțului mai menționează următoarele, care nu au ridicat un semnal de "
        "avertizare: "
        "{statuses}.",
        "summary.moved": "Registrul comerțului menționează atât „{operating}”, cât și „{deregistered}”. "
        "Datele nu arată motivul.",
        "summary.operating": "Registrul comerțului menționează starea „{operating}”.",
        "summary.not_in_registry": "Compania nu a fost găsită în fișierul registrului comerțului.",
        "summary.not_in_registry.dated": "Compania nu a fost găsită în fișierul registrului comerțului din {date}.",
        "summary.failed": "Aceste surse nu au putut fi verificate: {sources}.",
        "summary.partial": "Aceste surse au fost verificate doar parțial: {sources}.",
        "summary.revenue.rose": "Cifra de afaceri netă a crescut de la {first} la {last}{highest}.",
        "summary.revenue.fell": "Cifra de afaceri netă a scăzut de la {first} la {last}{highest}.",
        "summary.revenue.same": "Cifra de afaceri netă a fost aceeași în ambii ani: {first} și {last}{highest}.",
        "summary.revenue.highest": ", cu valoarea cea mai mare în {year}",
        "summary.losses": "{losses} din cele {total} bilanțuri anuale găsite arată pierdere netă.",
        "summary.losses.one": "{losses} din cele {total} bilanțuri anuale găsite arată pierdere netă.",
        "summary.losses.none": "Niciunul dintre cele {total} bilanțuri anuale găsite nu arată pierdere netă.",
        "summary.unchecked": "Bilanțurile din {years} nu s-au putut verifica.",
        "summary.unchecked.one": "Bilanțul din {years} nu s-a putut verifica.",
        "summary.unchecked.and": " și ",
        "name.anaf_company": "ANAF",
        "name.registry": "Registrul comerțului",
        "quoted": "„{text}”",
        "source.anaf_company": "starea companiei la ANAF",
        "source.anaf_financials": "bilanțurile de la ANAF",
        "source.courts": "dosarele din instanțe",
        "source.registry": "stările de la registrul comerțului",
        "source.vies": "starea codului de TVA în VIES",
        "source.contracts": "contractele publice din SEAP",
        "source.tenders": "licitațiile europene din TED",
        "source.eu_funds": "proiectele cu fonduri europene",
        "source.sanctions": "lista de sancțiuni a UE",
        "financial.net_revenue": "Cifra de afaceri netă a fost de {value}.",
        "financial.net_profit": "Profitul net a fost de {value}.",
        "financial.net_loss": "Pierderea netă a fost de {value}.",
        "financial.total_equity": "Capitalurile proprii au fost de {value}.",
        "financial.total_debt": "Datoriile totale au fost de {value}.",
        "financial.employees": "Compania a avut în medie {value}.",
        "employee": "salariat",
        "employees": "salariați",
        "report.summary": "Rezumat",
        "report.flags": "Semnale de avertizare",
        "report.pending.courts": "Dosarele din instanță sunt încă în curs de verificare",
        "report.no_flags": "niciunul",
        "report.no_flags.gaps": "niciunul în ce s-a putut verifica",
        "report.sources": "Surse",
        "report.retrieved": "preluat la {date}",
        "report.file_date": "date din {date}",
        "report.disclaimer": "Doar cu scop informativ. Bazat pe date publice; verificați înainte de a decide.",
        "report.matched_by_name": "Identificate după nume.",
        "registry.old": "Datele registrului comerțului sunt mai vechi de 60 de zile, din {date}. Schimbările "
        "ulterioare lipsesc.",
        "report.checked_on": "Verificat la {date}",
        "report.page": "Pagina {page}",
        "severity.serious": "grav",
        "severity.warning": "atenție",
        "severity.info": "notă",
        "yes": "da",
        "no": "nu",
        "fact.name": "Denumire",
        "fact.registration_number": "Număr de înregistrare",
        "fact.registration_status": "Starea înregistrării",
        "fact.registration_date": "Data înregistrării",
        "fact.legal_form": "Forma juridică",
        "fact.vat_payer": "Plătitor de TVA",
        "fact.vat_since": "Plătitor de TVA din",
        "fact.vat_cash": "TVA la încasare",
        "fact.vat_split": "Plata defalcată a TVA (split TVA)",
        "fact.e_invoice": "Înscrisă în Registrul RO e-Factura",
        "fact.valid": "Cod de TVA valabil pentru comerțul în UE (VIES)",
        "fact.inactive": "Inactivă la ANAF",
        "fact.inactive_since": "Inactivă din",
        "fact.reactivated_on": "Reactivată la",
        "fact.deregistered_on": "Radiată la",
        "fact.matches": "Organizații cu acest nume pe lista de sancțiuni a UE",
        "fact.reference": "Referință UE",
        "fact.address": "Adresa",
        "fact.caen_code": "Cod CAEN",
        "fact.net_revenue": "Cifra de afaceri netă",
        "fact.net_profit": "Profit net",
        "fact.net_loss": "Pierdere netă",
        "fact.total_equity": "Capitaluri proprii",
        "fact.total_debt": "Datorii totale",
        "fact.employees": "Număr mediu de salariați",
        "fact.case_count": "Dosare găsite",
        "fact.own_insolvency_count": "Dosare de insolvență cu compania ca debitor",
        "fact.unclear_match_count": "Dosare pe un nume similar, neincluse",
        "fact.unclear_insolvency_count": "Dosare de insolvență ale unor debitori cu nume similar, neincluse",
        "fact.searched_from": "Căutare începând cu",
        "fact.status": "Stare",
        "fact.status_code": "Codul stării",
        "case.number": "Număr",
        "case.court": "Instanța",
        "case.date": "Data",
        "figures.header": "Indicator (lei; salariați: număr mediu)",
        "figures.note": "Sume în lei; salariați: număr mediu.",
        "case.shown": "Mai jos: {shown} din {total} dosare, întâi cele de insolvență ale companiei, apoi cele mai noi.",
        "case.category": "Categorie",
        "case.stage": "Stadiu",
        "case.role": "Calitatea",
        "case.own": "Dosar de insolvență cu compania ca debitor",
        "case.other": "Dosar de insolvență, compania nu apare ca debitor",
        "fact.total_income": "Venituri totale",
        "fact.total_expenses": "Cheltuieli totale",
        "fact.fixed_assets": "Active imobilizate",
        "fact.current_assets": "Active circulante",
        "fact.inventories": "Stocuri",
        "fact.receivables": "Creanțe",
        "fact.cash": "Casa și conturi la bănci",
        "details.balance": "Bilanțuri",
        "details.ratios": "Indicatori calculați",
        "details.overview": "Dosarele pe scurt",
        "details.overview_note": "Pe lângă dosarele din perioadă, sunt numărate dosarele de insolvență ale companiei "
        "de orice vechime. Un dosar aflat la două instanțe, de exemplu după un apel, se numără de două ori.",
        "details.courts_partial": "Instanțele au fost verificate doar parțial, deci pot fi mai multe decât arată "
        "aceste numere.",
        "details.suing": "Părți care au acționat compania în instanță",
        "details.suing_note": "Cei cu pretenții în dosarele împotriva companiei sau în propria ei insolvență. Un "
        "proces nu dovedește o datorie. Persoanele diferite cu același nume sunt numărate împreună.",
        "details.creditors": "Creditori în insolvența companiei",
        "details.creditors_note": "Așa cum apar la instanță. Nu se cunosc sumele și nici dacă creanțele au fost "
        "acceptate.",
        "details.appeal_note": "Un dosar și apelul lui la altă instanță se numără ca două dosare.",
        "details.people": "Reprezentanți legali",
        "details.taxes": "Datorii la buget",
        "details.taxes_note": "Botul nu verifică datoriile la buget. ANAF publică o listă a companiilor care au astfel "
        "de datorii, unde puteți căuta compania:",
        "details.pledges": "Garanții reale mobiliare",
        "details.pledges_note": "Botul nu verifică gajurile și alte garanții asupra bunurilor mobile ale companiei. "
        "Ele sunt înscrise în registrul public RNPM, unde trebuie să căutați dumneavoastră, pentru că site-ul cere o "
        "verificare anti-robot:",
        "details.tenders": "Licitații europene",
        "details.eu_funds": "Proiecte cu fonduri europene",
        # `one` and `many` as for `status`, and `people` for creditors and representatives.
        "details.not_in_report.one": "Nu apare în acest raport. Verificați din nou compania pentru a vedea.",
        "details.not_in_report.many": "Nu apar în acest raport. Verificați din nou compania pentru a le vedea.",
        "details.not_in_report.people": "Nu apar în acest raport. Verificați din nou compania pentru a-i vedea.",
        "ratio.header": "Indicator",
        "ratio.debt_to_equity": "Datorii totale raportate la capitaluri proprii (datorii totale împărțite la "
        "capitaluri proprii)",
        "ratio.assets_to_debt": "Active circulante raportate la datorii totale (active circulante împărțite la datorii "
        "totale)",
        "ratio.negative_equity": "fără raport, capitalurile proprii sunt negative",
        "ratio.zero_equity": "fără raport, capitalurile proprii sunt zero",
        "ratio.no_debt": "fără raport, nu sunt raportate datorii",
        "ratio.none": "Bilanțurile nu au cifrele necesare.",
        "overview.started": "Pornite de companie",
        "overview.against": "Pornite împotriva companiei",
        "overview.own_insolvency": "Dosare de insolvență ale companiei",
        "overview.creditor": "Dosare de insolvență ale altora, cu compania creditor",
        "overview.criminal": "Dosare penale",
        "overview.other": "Niciuna dintre acestea sau neclar",
        "overview.categories": "Pe categorii",
        "overview.no_category": "fără categorie",
        "parties.name": "Nume",
        "parties.count": "Dosare",
        "parties.date": "Cel mai nou, din",
        "parties.cases": "dosare: {count}",
        "parties.latest": "cel mai nou din {date}",
        "parties.more": "Alte părți, care nu apar aici: {count}",
        "parties.unknown": "Părțile nu se pot afla din datele instanțelor.",
        "parties.left_out": "Părți omise, pentru că numele poate fi chiar al companiei: {count}",
        "suing.only_insolvency": "Niciuna, în afară de cele din insolvența companiei, de mai jos.",
        "suing.only_insolvency.gaps": "Niciuna în ce s-a putut verifica, în afară de cele din insolvența companiei, "
        "de mai jos.",
        "suing.unnamed": "Dosare în care datele instanțelor nu numesc o astfel de parte: {count}",
        "creditors.unnamed": "Dosare de insolvență în care datele instanțelor nu numesc un creditor: {count}",
        "people.more": "Alții, care nu apar aici: {count}",
        "people.none": "Fișierul registrului comerțului nu menționează pe nimeni.",
        "people.partial": "Pot fi și alții: unul dintre numerele de înregistrare ale companiei aparține mai multor "
        "companii în fișier.",
        "people.unavailable": "Nu se cunosc: compania nu este în fișierul registrului comerțului sau numărul ei de "
        "înregistrare aparține acolo mai multor companii.",
        "people.failed": "Nu s-au putut verifica.",
        "people.not_imported": "Nu se cunosc încă: fișierul registrului comerțului trebuie importat din nou.",
        "people.file_date": "Din fișierul registrului comerțului, date din {date}.",
        "contracts.quarters": "Trimestre acoperite: din {first} până în {last}",
        "contracts.quarter": "Trimestru acoperit: {first}",
        "contracts.missing": "Lipsesc sau sunt incomplete: {quarters}. Pot fi mai multe contracte.",
        "contracts.none": "Niciun contract pe acest CUI în trimestrele acoperite.",
        "contracts.none.gaps": "Niciun contract pe acest CUI în trimestrele care s-au putut verifica.",
        "contracts.total": "Contracte găsite: {count}",
        "contracts.contracts": "Fără acord-cadru: {count}",
        "contracts.frameworks": "Acorduri-cadru: {count}",
        "contracts.call_offs": "În baza unui acord-cadru: {count}",
        "contracts.buyers": "Cumpărători diferiți: {count}",
        "contracts.values_note": "Valorile sunt cele publicate, pentru întregul contract, chiar dacă îl împart mai "
        "multe companii, deci nu se pot aduna. La un acord-cadru, valoarea este un maxim.",
        "contracts.match_note": "Contractele sunt identificate după CUI-ul companiei, așa cum a fost publicat. "
        "Achizițiile directe, de valoare mică, nu sunt incluse.",
        "tenders.total": "Anunțuri de atribuire cu compania printre câștigători: {count}",
        "tenders.none": "Niciun anunț de atribuire cu acest CUI printre câștigători.",
        "tenders.none.gaps": "Niciun anunț de atribuire cu acest CUI printre câștigători, în ce s-a putut verifica.",
        "tenders.none.unmatched": "Niciun anunț de atribuire nu a putut fi asociat cu certitudine companiei.",
        "tenders.unmatched": "Anunțuri care pot fi despre companie, dar nu au putut fi asociate cu certitudine: "
        "{count}. Ele nu sunt numărate și nici afișate.",
        "tenders.overlap_note": "TED este jurnalul UE pentru licitațiile publice mari. Același contract poate apărea "
        "și aici, și printre contractele publice din SEAP.",
        "tenders.values_note": "Un anunț privește o licitație întreagă, care poate avea mai mulți câștigători și mai "
        "multe anunțuri, deci nu este arătată nicio valoare.",
        "tenders.match_note": "Anunțurile mai vechi, mai ales cele dinainte de sfârșitul anului 2023, pot să nu "
        "conțină CUI-ul câștigătorului și atunci pot să nu fie găsite.",
        "awards.at_least": "cel puțin {count}",
        "awards.newest": "Cele mai noi întâi:",
        "awards.more": "Altele, care nu apar aici: {count}",
        "awards.no_buyer": "cumpărător nemenționat",
        "awards.no_value": "fără valoare publicată",
        "awards.framework": "acord-cadru",
        "awards.call_off": "în baza unui acord-cadru",
        "awards.notice": "anunțul {number} din {date}",
        "funds.covered": "Programe verificate, cu data fiecărei liste, așa cum a fost publicată: {lists}",
        "funds.missing": "Liste care lipsesc sau nu se pot citi: {programmes}. Pot fi mai multe proiecte.",
        "funds.unclear": "Proiecte care pot fi ale altei companii: {count}. O altă companie are sau a avut același "
        "nume ori lista dă altă formă juridică.",
        "funds.unlisted": "Nu s-au putut căuta: compania nu apare cu acest nume în fișierul registrului comerțului, "
        "iar proiectele se pot asocia doar cu numele de acolo.",
        "funds.none": "Niciun proiect pe numele companiei în aceste programe.",
        "funds.none.gaps": "Niciun proiect pe numele companiei în programele care s-au putut verifica.",
        "funds.total": "Proiecte găsite: {count}",
        "funds.no_title": "fără titlu publicat",
        "funds.started": "început la {date}",
        "funds.values_note": "Valoarea este a întregului proiect, așa cum a fost publicată, nu suma primită de "
        "companie.",
        "funds.match_note": "Sunt acoperite doar programele europene din 2014-2020, nu și cele din 2021-2027 sau PNRR. "
        "Proiectele sunt identificate după numele exact al companiei și, unde apare, după forma juridică (SRL, SA), "
        "doar dacă ea este beneficiarul principal. Cele pe un nume mai vechi nu sunt găsite.",
        "programme.POIM": "POIM (infrastructură mare)",
        "programme.POR": "POR (regional)",
        "programme.POCU": "POCU (capital uman)",
        "programme.POC": "POC (competitivitate)",
        "programme.POCA": "POCA (capacitate administrativă)",
        "programme.POAT": "POAT (asistență tehnică)",
        "programme.POAD": "POAD (ajutorarea persoanelor defavorizate)",
        "stage.finished": "finalizat",
        "stage.running": "în implementare",
        "stage.unfinished": "nefinalizat",
        "stage.phased": "etapizat",
        "stage.terminated": "contract reziliat",
        "stage.terminating": "contract în curs de reziliere",
        "stage.nonfunctional": "nefuncțional",
        "stage.unknown": "stadiu neclar",
        # What only the chat says, short enough for a phone.
        "key.compared": "{year} față de {before}",
        "key.year": "Bilanțul din {year}",
        "key.net_revenue": "Cifra de afaceri",
        "key.profit_before": "profit în {year}",
        "key.loss_before": "pierdere în {year}",
        "key.cases": "Dosare",
        "key.matched": "după nume, din {date}",
        "key.against": "Împotriva companiei",
        "key.started": "Pornite de companie",
        "key.contracts": "Contracte publice",
        "key.published": "publicate din {quarter}",
        "key.frameworks": "acorduri-cadru: {count}",
        "gaps.failed": "Nu s-au putut verifica: {sources}",
        "gaps.partial": "Verificate doar parțial: {sources}",
        "gaps.missing": "Lipsește din acest raport: {sources}. Verificați din nou compania pentru a vedea rezultatul.",
        "years.one": "Bilanțul din {years} nu s-a putut verifica.",
        "years.many": "Cel puțin unul dintre acești ani nu s-a putut verifica: {years}.",
        "years.some": "Nu toți anii s-au putut verifica.",
        "years.range": "Anii {first}–{last} nu s-au putut verifica.",
        "chat.nobody": "Nimeni.",
        "chat.nobody.gaps": "Nimeni, în ce s-a putut verifica.",
        "chat.nobody_else": "Nimeni, în afară de cei din insolvența companiei, de mai jos.",
        "chat.nobody_else.gaps": "Nimeni în ce s-a putut verifica, în afară de cei din insolvența companiei, "
        "de mai jos.",
        "gaps.people": "reprezentanții legali",
        "chat.partial": "Verificate doar parțial: pot fi mai multe.",
        "chat.no_proof": "Un proces nu dovedește o datorie.",
        "chat.same_name": "Persoanele diferite cu același nume sunt numărate împreună.",
        "chat.pdf_rest": "Restul este în PDF.",
        "chat.pdf_all": "PDF-ul le are pe toate.",
        "chat.pdf_first": "PDF-ul are primele {count}.",
        "chat.pdf_newest": "PDF-ul le are pe cele mai noi {count}.",
        "risk.line": "Risc de insolvență",
        "risk.state_line": "Starea companiei",
        "risk.based_on": "Pe baza bilanțului din {year}",
        "risk.level.high": "mare",
        "risk.level.medium": "mediu",
        "risk.level.low": "mic",
        "risk.level.unknown": "nu se poate calcula",
        "risk.signs.none": "niciun semn de risc",
        "risk.signs.one": "1 semn de risc",
        "risk.signs.many": "{count} semne de risc",
        "risk.small_debts": "datorii mici",
        "risk.reason.no_balance_sheet": "Lipsește bilanțul din {year}; cel mai nou este din {newest}",
        "risk.reason.revenue_drop": "Cifra de afaceri a scăzut cu peste 30%: {before} ({previous}), apoi {after} "
        "({year}), {change}",
        "risk.reason.net_loss": "Pierdere netă: {amount} ({year})",
        "risk.reason.debt_ratio": "Datoriile sunt {percent}% din active: {debt} din {assets} ({year})",
        "risk.reason.debt_without_assets": "Datorii fără niciun activ: {debt} ({year})",
        "risk.reason.low_cash": "Numerarul este sub 3% din datorii: {part} față de {whole} ({year})",
        "risk.reason.receivables": "Creanțele sunt peste jumătate din active: {part} din {whole} ({year})",
        "risk.reason.large_debt": "Datorii de cel puțin 1.000.000 lei: {amount} ({year})",
        "risk.reason.failed": "Bilanțurile nu s-au putut verifica.",
        "risk.reason.partial": "ANAF a răspuns doar parțial, iar bilanțurile din {before} și {year} sunt amândouă "
        "necesare.",
        "risk.reason.none": "Nu s-a găsit niciun bilanț pentru anii verificați.",
        "risk.reason.new": "Compania este prea nouă ca să aibă un bilanț.",
        "risk.reason.old": "Cel mai nou bilanț este din {year}, prea vechi pentru a calcula un nivel.",
        "risk.state": "În locul unui nivel este arătată starea companiei.",
        "risk.small_debt": "Datoriile sunt sub 200.000 lei. Companiile cu datorii mici sunt mai des dizolvate decât "
        "intrate în insolvență.",
        "risk.state_unchecked": "Starea companiei nu s-a putut verifica pe deplin: lipsesc date despre dosare sau din "
        "registrul comerțului.",
        "risk.frequency.high": "Dintre companiile de la acest nivel din 2021-2023, aproximativ 6 din 100 au ajuns în "
        "insolvență în circa doi ani.",
        "risk.frequency.medium": "Dintre companiile de la acest nivel din 2021-2023, aproximativ 3 din 100 au ajuns în "
        "insolvență în circa doi ani.",
        "risk.frequency.low": "Dintre companiile de la acest nivel din 2021-2023, mai puțin de 1 din 100 au ajuns în "
        "insolvență în circa doi ani.",
        "risk.limits": "Cele mai multe companii cu risc mare nu au ajuns în insolvență. Aproximativ jumătate din "
        "insolvențe au fost la companii cu risc mic. Dosarele din instanță nu fac parte din această "
        "măsurătoare. Acesta nu este un sfat.",
        "risk.not_in_report": "Acest raport este dinainte de nivelul de risc. Verificați din nou compania pentru a-l "
        "vedea.",
        "section.risk": "Risc",
        "compare.title": "Comparație",
        "compare.state": "Stare",
        "compare.year": "Ultimul an",
        "compare.against": "Dosare împotrivă",
        "compare.not_checked": "neverificat",
        "compare.not_all_checked": "neverificat complet",
        "compare.year_not_checked": "{year}: neverificat",
        "section.finances": "Finanțe",
        "industry.title": "Comparație cu domeniul",
        "industry.intro": "Comparație cu firmele cu activitatea {activity}, {year}. Număr de firme: {count}",
        "industry.intro.wider": (
            "Comparație cu firmele din grupa {group}, {year}. Număr de firme: {count}. Activitatea companiei: "
            "{activity}"
        ),
        "industry.intro.alone": "Activitatea companiei: {activity}, {year}",
        "industry.header.measure": "Indicator",
        "industry.header.company": "Companie",
        "industry.header.middle": "Mijlocul domeniului",
        "industry.header.position": "Poziție",
        "industry.margin": "Marja netă",
        "industry.debt_ratio": "Grad de îndatorare",
        "industry.growth": "Creșterea cifrei de afaceri",
        "industry.revenue_per_employee": "Cifra de afaceri pe salariat",
        "industry.in_group": "{measure} (în {group})",
        "industry.margin.above": "mai bună decât la circa 3 din 4",
        "industry.margin.below": "mai slabă decât la circa 3 din 4",
        "industry.debt_ratio.above": "mai slab decât la circa 3 din 4",
        "industry.debt_ratio.below": "mai bun decât la circa 3 din 4",
        "industry.growth.above": "mai mare decât la circa 3 din 4",
        "industry.growth.below": "mai mică decât la circa 3 din 4",
        "industry.revenue_per_employee.above": "mai mare decât la circa 3 din 4",
        "industry.revenue_per_employee.below": "mai mică decât la circa 3 din 4",
        "industry.middle": "cam la mijloc",
        "industry.too_few": "prea puține firme",
        "industry.over": "peste 1.000%",
        "industry.under": "sub −1.000%",
        "industry.no_debt_ratio": "Grad de îndatorare: datele importate nu au active pentru {year}.",
        "industry.no_growth": (
            "Creșterea cifrei de afaceri: datele importate nu au o cifră de afaceri pentru {previous}."
        ),
        "industry.no_revenue_per_employee": (
            "Cifra de afaceri pe salariat: datele importate nu au salariați pentru {year}."
        ),
        "industry.note": (
            "Jumătate dintre firmele comparate sunt sub mijlocul domeniului și jumătate peste. La gradul de "
            "îndatorare, o valoare mai mică este considerată mai bună."
        ),
        "industry.no_revenue": (
            "Nu există ce compara cu domeniul: datele importate nu au o cifră de afaceri pentru {year}."
        ),
        "industry.not_imported": "Fără comparație cu domeniul: datele despre domenii nu au fost importate.",
        "industry.not_listed": (
            "Fără comparație cu domeniul: bilanțurile importate din ultimii ani nu dau un cod de activitate "
            "pentru această companie."
        ),
        "industry.failed": "Comparația cu domeniul nu a putut fi făcută.",
        "section.tax": "Situație fiscală",
        "section.courts": "Dosare în instanță",
        "section.suing": "Cine a acționat compania în instanță",
        "section.contracts": "Contracte publice",
        "finances.results": "Rezultate",
        "finances.owns": "Ce deține",
        "finances.financed": "Cum se finanțează",
        "finances.other": "Indicatori și personal",
        "finances.unit": "Sume în lei",
        "finances.net_revenue": "Cifra de afaceri",
        "finances.total_income": "Venituri totale",
        "finances.total_expenses": "Cheltuieli totale",
        "finances.net_result": "Rezultat net",
        "finances.fixed_assets": "Active imobilizate",
        "finances.current_assets": "Active circulante",
        "finances.inventories": "Stocuri",
        "finances.receivables": "Creanțe",
        "finances.cash": "Casa și conturi la bănci",
        "finances.total_equity": "Capitaluri proprii",
        "finances.total_debt": "Datorii",
        "finances.employees": "Salariați (număr mediu)",
        "finances.debt_to_equity": "Datorii / capitaluri proprii",
        "finances.assets_to_debt": "Active circulante / datorii",
        "finances.negative_equity": "capitaluri proprii negative",
        "finances.zero_equity": "capitaluri proprii zero",
        "finances.no_debt": "fără datorii",
        "finances.zeros": "Toate cifrele sunt zero.",
        "finances.no_sheet": "Nu s-a găsit bilanț pentru {years}.",
        "tax.note": "Neverificate de acest bot. Căutați compania în lista ANAF:",
        "pledges.note": "Gajurile și alte garanții nu sunt verificate de acest bot. Căutați dumneavoastră în RNPM, "
        "registrul public: site-ul cere o verificare anti-robot.",
        "sanctions.none": "Nicio organizație cu acest nume pe lista de sancțiuni a UE din {date}.",
        "sanctions.one": "Numele companiei este același cu al unei organizații de pe lista de sancțiuni a UE din "
        "{date}.",
        "sanctions.many": "Organizații cu numele companiei pe lista de sancțiuni a UE din {date}: {count}.",
        "sanctions.unsure": "Numele singur nu arată dacă este vorba de această companie: poate fi alta. Comparați "
        "adresa și numărul de înregistrare cu lista oficială înainte de a decide.",
        "sanctions.people": "Proprietarii și administratorii companiei nu sunt căutați în lista de sancțiuni.",
        "sanctions.checked": "Lista este din {date} și a fost comparată ultima dată cu cea oficială la {checked}.",
        "sanctions.old": "Ultima comparație a fost cu peste {days} zile înainte de acest raport. Schimbările "
        "ulterioare ale listei, dacă există, lipsesc.",
        "vies.invalid": "Codul de TVA nu este valabil în VIES. Înregistrarea acolo se face la cerere, deci lipsa ei nu "
        "este o problemă în sine.",
        "bot.start": "👋 <b>Verific companii din România</b>\n\n"
        "Trimiteți CUI-ul sau numele unei companii. Vă arăt ce spun datele publice despre ea:\n\n"
        "📊 bilanțurile\n⚖️ dosarele din instanțe\n👥 reprezentanții legali\n"
        "🏛 starea la ANAF și la registrul comerțului\n🏗 contractele publice și proiectele europene\n"
        "🇪🇺 lista de sancțiuni a UE (după nume)\n\n/check – apoi un CUI sau un nume\n"
        "/compare – două sau trei companii, una lângă alta\n"
        "/watches – companiile urmărite",
        "bot.refused": "🔒 <b>Bot privat</b>\nID-ul dumneavoastră Telegram: {id}\n"
        "Trimiteți-l proprietarului pentru acces.",
        "bot.check_usage": "Scrieți CUI-ul sau numele după comandă, de exemplu: /check 14399840",
        "bot.hint": "Trimiteți un CUI sau numele unei companii ori folosiți /check, /compare, /watches sau /start.",
        "bot.compare_usage": "Scrieți două sau trei CUI-uri după comandă, de exemplu: /compare 14399840 1590082",
        "bot.compare_check_digit": "CUI-ul {cui} este greșit. Cifra de control nu se potrivește.",
        "bot.compare_many": "Se pot compara cel mult trei companii. Trimiteți două sau trei CUI-uri.",
        "bot.compare_still": "Încă aștept cealaltă companie.",
        "bot.compare_ask": "⚖️ <b>Comparați</b> CUI {cui}\nTrimiteți CUI-ul sau numele celeilalte companii, "
        "în cel mult 10 minute.",
        "bot.comparing": "🔎 <b>Verific</b> compania {number} din {count}: CUI {cui}…\n"
        "La companiile foarte mari poate dura până la două minute.",
        "bot.checking": "🔎 <b>Verific</b> CUI {cui}…\nLa companiile foarte mari poate dura până la două minute.",
        "bot.busy": "O verificare a dumneavoastră este încă în curs. Cereți din nou după ce se termină.",
        "bot.failed": "Verificarea a eșuat. Încercați mai târziu.",
        "bot.action_failed": "Nu a reușit. Încercați mai târziu.",
        "bot.interrupted": "Verificarea a fost întreruptă pentru că botul se oprește. Cereți din nou mai târziu.",
        "bot.report_gone": "Raportul nu mai este păstrat.",
        "bot.list_gone": "Lista de companii nu mai este disponibilă. Trimiteți din nou numele.",
        "bot.watching": "🔔 <b>Urmăresc</b> CUI {cui}\nVerific o dată pe zi și scriu doar dacă se schimbă ceva.\n"
        "Nu urmăresc codul de TVA în VIES, contractele publice, licitațiile și proiectele europene și nici lista de "
        "sancțiuni a UE.",
        "bot.already_watching": "🔔 <b>Urmăriți deja</b> CUI {cui}",
        "bot.watching_incomplete": "Neverificate complet pentru această companie: {sources}. "
        "Schimbările de acolo pot fi anunțate târziu sau deloc.",
        "bot.watches": "Companii urmărite. Apăsați pe una ca să nu o mai urmăriți.",
        "bot.no_watches": "Nu urmăriți nicio companie. Ca să urmăriți una, deschideți raportul ei și apăsați 🔔.",
        "bot.stopped_watching": "Nu mai este urmărită.",
        "find.length": "Ca să găsesc o companie după nume, scrieți cel puțin 3 litere sau cifre din el, în afară de "
        "forma juridică, și cel mult 200 de caractere.",
        "find.not_imported": "Deocamdată, companiile nu pot fi găsite după nume: fișierul registrului comerțului "
        "trebuie importat din nou. Verificările după CUI funcționează.",
        "find.none": "Nicio companie cu un astfel de nume în fișierul registrului comerțului din {date}. Companiile "
        "foarte noi și persoanele fizice autorizate nu apar în el. Dacă știți CUI-ul companiei, "
        "trimiteți-l și o verific.",
        "find.one": "O companie cu un nume similar. Apăsați pe ea ca să o verific.",
        "find.choose": "Mai multe companii au acest nume sau unul similar. Apăsați pe cea de verificat.",
        "find.more": "Sunt mai multe decât aceste 10. Dacă a dumneavoastră lipsește, scrieți un nume mai lung sau "
        "trimiteți CUI-ul.",
        "find.struck_off": "radiată",
        "find.source": "Sursa: ONRC, registrul comerțului, CC BY 4.0, date din {date}.",
        "command.start": "Ce face botul",
        "command.check": "Verifică o companie după CUI sau nume",
        "command.compare": "Compară două sau trei companii",
        "command.watches": "Companiile urmărite",
        "button.sample": "🔎 Încercați o companie exemplu",
        "button.language": "Română",
        "button.check_again": "🔄 Verifică din nou",
        "button.report": "📋 Vezi raportul",
        "button.risk": "📉 Risc",
        "button.finances": "📊 Finanțe",
        "button.tax": "🏛 Situație fiscală",
        "button.courts": "⚖️ Dosare",
        "button.suing": "👤 Reclamanți",
        "button.contracts": "🏗 Contracte publice",
        "button.people": "👥 Reprezentanți",
        "button.sources": "🔗 Surse",
        "button.back": "◀ Înapoi",
        "button.list": "🔎 Alege altă companie",
        "button.compare": "⚖️ Compară",
        "button.pdf": "📄 PDF",
        "button.watch": "🔔 Urmărește",
        "button.unwatch": "🔕 Nu mai urmări",
        "watch.changes": "Schimbări de la ultima verificare",
        "watch.as_of": "La data de {date}",
        "watch.notice": "Despre o companie urmărită",
        "change.company_gone": "ANAF nu mai cunoaște nicio companie cu acest CUI.",
        "change.flag_raised": "Semnal de avertizare nou: {title}",
        "change.flag_cleared": "Semnal de avertizare care nu mai apare: {title}",
        "change.status_added": "Stare nouă la registrul comerțului: {status}",
        "change.status_removed": "Stare care nu mai apare la registrul comerțului: {status}",
        "change.vat.yes": "Compania este acum înregistrată în scopuri de TVA.",
        "change.vat.no": "Compania nu mai este înregistrată în scopuri de TVA.",
        "change.inactive.yes": "ANAF menționează acum compania ca inactivă.",
        "change.inactive.no": "ANAF nu mai menționează compania ca inactivă.",
        "change.name": "Denumire nouă: {new}, anterior {old}",
        "change.balance_year": "Cifre noi de bilanț pentru {year}.",
        "change.new_case": "Dosar nou în instanță: {details}",
        "change.found_case": "Dosar găsit în instanță, depus mai devreme: {details}",
        "change.undated_case": "Dosar găsit în instanță, fără data depunerii: {details}",
        "change.misdated_case": "Dosar găsit în instanță, cu data depunerii în viitor: {details}",
        "change.own_case": "Dosar care apare acum ca insolvență a companiei înseși: {details}",
        "change.more_cases": "Alte dosare din instanțe, neenumerate aici: {count}",
        "change.older_cases": "Dosare mai vechi, necunoscute până acum și neenumerate aici: {count}",
        "change.first_check": "{source}: verificare completă pentru prima dată de când urmăriți compania.",
        "change.flag_present": "Apare: {title}",
        "change.courts_renamed": "Dosarele din instanțe sunt acum căutate după noua denumire.",
        "change.found_again": "ANAF recunoaște din nou compania.",
        "change.checked_again": "Această companie poate fi verificată din nou.",
        "change.fully_monitored": "{source}: din nou cu verificare completă.",
        "change.partly_monitored.one": "{source}: fără verificare completă de 7 zile, deci momentan este monitorizată "
        "doar parțial.",
        "change.partly_monitored.many": "{source}: fără verificare completă de 7 zile, deci momentan sunt monitorizate "
        "doar parțial.",
        "change.unchecked": "Această companie nu a putut fi verificată din {date}, deci momentan nu este monitorizată.",
        "change.not_monitored.one": "{source}: fără verificare completă de 7 zile, deci momentan nu este monitorizată.",
        "change.not_monitored.many": "{source}: fără verificare completă de 7 zile, deci momentan nu sunt "
        "monitorizate.",
        "status.one.ok": "verificată",
        "status.one.partial": "verificată doar parțial",
        "status.one.not_found": "nu s-au găsit date",
        "status.one.failed": "nu s-a putut verifica",
        "status.many.ok": "verificate",
        "status.many.partial": "verificate doar parțial",
        "status.many.not_found": "nu s-au găsit date",
        "status.many.older": "niciunul găsit pentru {first}–{last}, cel mai nou găsit este din {newest}",
        "status.many.failed": "nu s-au putut verifica",
        "refusal.not_found": "ANAF nu cunoaște nicio companie cu acest CUI.",
        "refusal.not_legal_entity": "Pot fi verificate doar persoanele juridice.",
        "refusal.unavailable": "Datele companiei nu au putut fi preluate de la ANAF. Încercați mai târziu.",
        "refusal.daily_limit": "S-a atins limita zilnică de verificări noi. Încercați mâine.",
        "cui.format": "Acesta nu este un CUI: are între 2 și 10 cifre, opțional după RO. Puteți trimite și numele.",
        "cui.check_digit": "CUI-ul este greșit: cifra de control nu se potrivește.",
    },
}


class Vocabulary(NamedTuple):
    """The only words that Claude's sentences about the balance sheets may use, in lowercase."""

    # The names of the figures and the fact key each one means.
    nouns: dict[str, str]
    # Words that say nothing about the company by themselves.
    other: frozenset[str]
    rise: frozenset[str]
    fall: frozenset[str]
    negative: frozenset[str]
    # What stands before the earlier and the later figure of a comparison, and what always says an order.
    earlier: tuple[str, ...]
    later: tuple[str, ...]
    # The same for a later figure after the word for a rise or a fall. "An increase of" would give its size instead.
    later_after_change: tuple[str, ...]
    order: str


def _nouns(**names: str) -> dict[str, str]:
    return {name.strip(): key for key, text in names.items() for name in text.split(",")}


VOCABULARY: dict[Lang, Vocabulary] = {
    "en": Vocabulary(
        nouns=_nouns(
            net_revenue="net revenue, net turnover",
            net_profit="net profit",
            net_loss="net loss",
            total_equity="total equity, equity",
            total_debt="total debt, total debts",
            employees="average number of employees, an average of",
        ),
        other=frozenset(
            "the company company's its it had has reported recorded posted showed was were is stood amounted "
            "a an of at to in for and with while compared from against".split()
        ),
        rise=frozenset("rose rising increased increasing increase grew growing up".split()),
        fall=frozenset("fell falling decreased decreasing decrease declined declining dropped down".split()),
        negative=frozenset({"negative"}),
        earlier=("from", "compared with", "compared to", "against"),
        later=("to", "at", "of", "was", "were"),
        later_after_change=("to", "at"),
        order="from",
    ),
    "ro": Vocabulary(
        nouns=_nouns(
            net_revenue="cifra de afaceri netă, cifră de afaceri netă, cifrei de afaceri nete",
            net_profit="profitul net, profit net, profitului net",
            net_loss="pierderea netă, pierdere netă, pierderi nete, pierderii nete",
            total_equity="capitalurile proprii, capitaluri proprii, capitalurile proprii totale, "
            "capitaluri proprii totale, capitalurilor proprii",
            total_debt="datoriile totale, datorii totale, datoriile, datorii, datoriilor totale",
            employees="numărul mediu de salariați, numărul mediu de angajați, în medie",
        ),
        other=frozenset(
            "compania companiei societatea societății a au avut avea are aveau fost era erau este sunt fiind raportat "
            "înregistrat situat s-a s-au se la de un o unei unui și iar cu în timp ce pentru "
            "față comparativ".split()
        ),
        rise=frozenset("crescut creștere crescând majorat".split()),
        fall=frozenset("scăzut scădere scăzând diminuat redus".split()),
        negative=frozenset("negativ negativă negative".split()),
        earlier=("de la", "față de", "comparativ cu"),
        later=("la", "de", "fost", "era", "erau", "în medie"),
        later_after_change=("la",),
        order="de la",
    ),
}


def fold(text: str) -> str:
    """Reduce to lowercase without diacritics, for comparisons."""
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char)).casefold()


def localized(number: str, lang: Lang) -> str:
    """A number written the English way, with the separators of the language."""
    return number.translate(str.maketrans(",.", ".,")) if lang == "ro" else number


def format_amount(amount: int, lang: Lang) -> str:
    return localized(f"{amount:,}", lang)


def lei(amount: int, lang: Lang) -> str:
    return f"{signed_amount(amount, lang)} lei"


def signed_amount(amount: int, lang: Lang) -> str:
    """The whole amount, with a minus sign that is as wide as a digit."""
    return format_amount(amount, lang).replace("-", "\u2212")


def percent_change(before: int | None, after: int | None, lang: Lang, limit: int | None = None) -> str | None:
    """The change in whole percent. None: it cannot be said, because a figure is missing or the first is not positive.

    A change that rounds to nothing has no sign. It has a decimal where whole percents would mislead: a fall by
    more than `limit` percent that rounds to `limit`, and a fall that rounds to all of it but is not.
    """
    if before is None or after is None or before <= 0:
        return None
    change = Decimal(after - before) * 100 / before
    percent = change.quantize(Decimal(1), ROUND_HALF_UP)
    if abs(percent) > 999:
        return ">999%" if percent > 0 else "<\u2212999%"
    if (percent == -100 and after != 0) or (limit and percent == -limit and change < percent):
        tenth, whole = Decimal("0.1"), percent
        percent = change.quantize(tenth, ROUND_HALF_UP)
        if percent == whole:
            percent += tenth if change > whole else -tenth
    sign = "+" if percent > 0 else "\u2212" if percent < 0 else ""
    return f"{sign}{localized(str(abs(percent)), lang)}%"


def format_date(day: date, lang: Lang) -> str:
    return f"{day:%d.%m.%Y}" if lang == "ro" else f"{day.day} {day:%B %Y}"


def format_quarter(quarter: str, lang: Lang) -> str:
    """A quarter such as 2024-Q4, in words."""
    year, number = quarter.split("-Q")
    return f"trim. {('I', 'II', 'III', 'IV')[int(number) - 1]} {year}" if lang == "ro" else f"Q{number} {year}"


def printable(text: str) -> str:
    """Make text from a source safe to show on one line.

    Control and format characters, such as escape sequences, line breaks and bidirectional overrides, become spaces.
    """
    return "".join(" " if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") else char for char in text)
