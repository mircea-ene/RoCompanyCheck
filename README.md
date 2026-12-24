# RoCompanyCheck

A Telegram bot that checks **Romanian companies**. Send a name or a tax ID (CUI) and get a short report with its sources. It only works for companies registered in Romania.

## What you get

- **Status:** active, inactive, struck off, insolvent, VAT registration
- **Finances:** revenue, profit, debt, equity and simple ratios from the yearly balance sheets
- **Court cases:** how many, who started them, who is suing the company, and its creditors if it is insolvent
- **People:** administrators and other legal representatives
- **Warning flags** for things worth a closer look
- **PDF report**, in Romanian or English
- **Alerts** when something changes at a company you watch

## How it works

1. You send a name or a CUI. If several companies have similar names, you choose one.
2. The bot collects the data from the official public sources below.
3. Fixed rules in code raise the warning flags.
4. Claude writes a few sentences about the financial figures. It receives only numbers, no names, and code checks each sentence before it is shown.

If a source doesn't answer, the report says so instead of treating the company as clean.

| Source | Data |
|---|---|
| [ANAF](https://www.anaf.ro) | Tax status, VAT, balance sheets |
| [ONRC, on data.gov.ro](https://data.gov.ro/organization/onrc) | Names, registry status, legal representatives ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) |
| [portal.just.ro](http://portal.just.ro) | Court cases |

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
company-check bot
```

While it runs, the bot looks for new files once a day and imports them by itself.

Send `/start` to your bot. It replies with your Telegram ID: add it to `ALLOWED_USER_IDS` in `.env` and restart. Only the users listed there can use the bot.

A new check costs about 1 cent in Claude usage. The public data is free.

## Limitations

- Court cases are matched by company name, so some can be missed or belong to a company with a similar name.
- Registry data comes from a periodic file, so very recent changes and new companies can be missing.
- Shareholders and tax debts are not included. The report links to ANAF's public list of tax debts.
- Reports contain names of real people from public records. If you host the bot or share its reports, you are responsible for how that data is used.
- Informational only, not legal or financial advice.

## License

[MIT](LICENSE). The DejaVu fonts have [their own license](src/company_check/fonts/LICENSE), and the public data keeps the terms of its sources.
