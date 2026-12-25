# RoCompanyCheck

A Telegram bot that checks **Romanian companies**. Send a name or a tax ID (CUI) and get a short report with its sources. It only works for companies registered in Romania.

## What you get

- **Status:** active, inactive, struck off, insolvent
- **Tax status:** VAT registration and since when, e-Factura, and whether the VAT number is valid in the EU
- **Finances:** revenue, profit, debt, equity and simple ratios from the yearly balance sheets; in the chat back to 2008, three years at a time
- **Court cases:** how many, who started them, who is suing the company, and its creditors if it is insolvent
- **People:** administrators and other legal representatives
- **Public money:** public contracts, large EU tenders and EU-funded projects
- **EU sanctions list:** a warning if an organisation on it has the same name
- **Warning flags** for things worth a closer look
- **Insolvency risk:** high, medium or low, with the reasons and how often it came true in the past
- **Industry comparison:** margin, debt, growth and revenue per employee next to companies with the same activity
- **Side by side:** two or three companies in one table
- **PDF report**, in Romanian or English
- **Alerts** when something changes at a company you watch

## How it works

1. You send a name or a CUI. If several companies have similar names, you choose one.
2. The bot collects the data from the official public sources below.
3. Fixed rules in code raise the warning flags.
4. Other fixed rules give the insolvency risk from the newest balance sheets.
5. Claude writes a few sentences about the financial figures of the last three years. It receives only numbers, no names, and code checks each sentence before it is shown. Code writes the sentences about the older years.

If a source doesn't answer, the report says so instead of treating the company as clean. When the court portal is slow, the bot shows the rest of the report first and adds the court cases when they arrive.

To compare companies, send two or three CUIs in one message, use `/compare`, or press Compare on a report.

| Source | Data |
|---|---|
| [ANAF](https://www.anaf.ro) | Tax status, VAT, balance sheets |
| [Ministry of Finance, on data.gov.ro](https://data.gov.ro/organization/mfp) | Balance sheets of 2008-2025 and activity codes ([OGL](https://www.nationalarchives.gov.uk/doc/open-government-licence/) and [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) |
| [ONRC, on data.gov.ro](https://data.gov.ro/organization/onrc) | Names, registry status, legal representatives ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) |
| [portal.just.ro](http://portal.just.ro) | Court cases |
| [VIES](https://ec.europa.eu/taxation_customs/vies/) | Whether the VAT number is valid in the EU |
| [SEAP, on data.gov.ro](https://data.gov.ro/dataset/achizitii-publice-2026) | Public contracts since October 2024 ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) |
| [TED](https://ted.europa.eu) | Large tenders published in the EU |
| [EU-funded projects, on data.gov.ro](https://data.gov.ro/dataset/proiecte-contractate) | Projects of the 2014-2020 programmes |
| [EU sanctions list](https://data.europa.eu/data/datasets/consolidated-list-of-persons-groups-and-entities-subject-to-eu-financial-sanctions) | Names of sanctioned organisations |

Built with Python, LangGraph, aiogram, Postgres and Claude on Amazon Bedrock.

## Running it

You need Python 3.12, Docker, a bot token from [@BotFather](https://t.me/BotFather), and an AWS account with access to Claude on Amazon Bedrock.

```bash
cp .env.example .env            # fill in the values
docker compose up -d --wait     # Postgres
pip install -e .
company-check import-onrc       # trade registry, about 6 minutes and 1.1 GB
company-check import-contracts  # public contracts, about 130 MB
company-check import-eu-funds   # EU-funded projects, after the registry, about 12 MB
company-check import-sanctions  # EU sanctions list, about 35 MB
company-check import-balances   # balance sheets of 2008-2025, about 6 minutes and 1.2 GB
company-check bot
```

The imported data takes a little over 3 GB of disk, and up to about 6 GB during an update. While it runs, the bot looks for new files once a day and imports them by itself.

Send `/start` to your bot. It replies with your Telegram ID: add it to `ALLOWED_USER_IDS` in `.env` and restart. Only the users listed there can use the bot.

A new check costs about 1 cent in Claude usage. The public data is free.

## Accuracy

On 25 December 2026 the bot checked 30 companies: profitable, loss-making, very small, new, inactive, insolvent, dissolved, struck off, very large, a bank and an insurer. Most were picked at random. Every result was compared with the official data, downloaded and read separately from the bot's code.

| Compared | Correct |
|---|---|
| Balance sheet figures | 663 of 663 |
| Warning flags | 62 of 62, none missing |
| Summary sentences supported by the data | 150 of 150 |

- The bank's and the insurer's balance sheets could not be read, and their reports said so.
- A report took about 9 seconds, up to 94 for companies with very many court cases, and cost about 1 cent. When the court portal is slow, any report can take up to about 100 seconds.
- The imported history was compared with ANAF for 35 companies and the years 2019-2022: 1,547 of 1,547 figures were the same. 3 of 122 balance sheets were missing from the files, so the bot asks ANAF for such a year.
- This shows that the bot repeats its sources correctly in this sample, not that the sources are right. Public contracts, tenders, EU projects, sanctions matches, the insolvency risk, the industry comparison and comparing companies were not part of it.

## Insolvency risk

The level comes from simple signs, such as a missing balance sheet, falling revenue, a loss, high debt or little cash. The rules were tested on past data: the balance sheets of 2021-2023, and which of those companies were insolvent within about two years.

| Level | Companies | Became insolvent | Share of all insolvencies |
|---|---|---|---|
| High | 2.6% | 6.2% | 15% |
| Medium | 14.7% | 2.8% | 37% |
| Low | 82.7% | 0.6% | 48% |

The rates for 2016-2019 were about the same, but the rules were chosen with both periods in view. Most companies at high risk did not become insolvent, and about half of the insolvencies were at low risk, so "low" does not mean safe. Court cases and inactivity at ANAF could not be tested. A company that is already insolvent, dissolved, inactive or struck off gets its state instead of a level. With debt under 200,000 lei the level is always low, whatever the signs.

## Limitations

- Balance sheets of banks and insurers use other forms and are not read.
- ANAF answers only for 2019 and later. Balance sheets of 2008-2018 come from yearly files, could not be compared with ANAF, and can lack one that was filed late.
- The industry comparison uses the activity code in the newest balance sheet file, which can differ from what the company really does. The 2025 file mixes the old and the new list of codes.
- Court cases are matched by company name, so some can be missed or belong to a company with a similar name.
- Registry data comes from a periodic file, so very recent changes and new companies can be missing.
- Public contracts don't include small direct purchases. Their values are shown one by one and never added up, because the published data repeats them.
- EU-funded projects are matched by company name and don't cover PNRR or the 2021-2027 programmes.
- The sanctions check compares only the company's name, not its owners or managers. A match can be another company with the same name.
- Alerts don't cover VIES, contracts, tenders, EU projects, the sanctions list, the insolvency risk or the industry comparison.
- Shareholders, tax debts and pledged assets (RNPM) are not included. The report links to the public pages for tax debts and RNPM.
- Reports contain names of real people from public records. If you host the bot or share its reports, you are responsible for how that data is used.
- Informational only, not legal or financial advice.

## License

[MIT](LICENSE). The DejaVu fonts have [their own license](src/company_check/fonts/LICENSE), and the public data keeps the terms of its sources.
