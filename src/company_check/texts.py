"""User-facing texts in Romanian and English, and the helpers that fit values into them."""

import unicodedata
from datetime import date
from typing import Literal

Lang = Literal["ro", "en"]

# `flag.<code>.title` and `flag.<code>.explanation` describe a flag. `summary.<code>` states it about one company:
# every one of these must pass `summary.verify`.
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
        "summary.inactive_anaf": "ANAF lists the company as inactive.",
        "summary.inactive_anaf.since": "ANAF lists the company as inactive since {date}.",
        "summary.deregistered": "Official records show the company as deregistered.",
        "summary.not_vat_payer": "The company is not registered for VAT.",
        "summary.insolvency_status": "The trade registry lists an insolvency-related status: “{status}”.",
        "summary.dissolution_status": "The trade registry lists a dissolution or liquidation status: “{status}”.",
        "summary.insolvency_case": "Insolvency cases on record with the company as debtor, matched by name: {count}. "
        "The newest is case {number}, filed on {date}. Cases on record may already be closed or rejected.",
        "summary.similar_name_insolvency": "Insolvency cases on record for debtors with a similar name: {count}. "
        "They may concern a different company.",
        "summary.negative_equity": "Total equity was negative at the end of {year}: {amount} lei.",
        "summary.net_loss": "The company reported a net loss of {amount} lei for {year}.",
        "summary.revenue_drop": "Net revenue fell from {before} lei in {year_before} to {after} lei in {year}.",
        "summary.no_recent_balance_sheet": "No recent balance sheet was found at ANAF.",
        "summary.no_recent_balance_sheet.year": "The newest balance sheet found at ANAF is for {year}, "
        "older than expected by now.",
        "summary.no_flags": "No warning signs were found in the sources that could be checked.",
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
        "summary.inactive_anaf": "ANAF menționează compania ca inactivă.",
        "summary.inactive_anaf.since": "ANAF menționează compania ca inactivă din {date}.",
        "summary.deregistered": "Evidențele oficiale arată compania ca radiată.",
        "summary.not_vat_payer": "Compania nu este înregistrată în scopuri de TVA.",
        "summary.insolvency_status": "Registrul comerțului menționează o stare legată de insolvență: „{status}”.",
        "summary.dissolution_status": "Registrul comerțului menționează o stare de dizolvare sau lichidare: "
        "„{status}”.",
        "summary.insolvency_case": "Dosare de insolvență înregistrate cu compania ca debitor, identificate după nume: "
        "{count}. Cel mai nou este dosarul {number}, din {date}. Dosarele înregistrate pot fi deja închise sau "
        "respinse.",
        "summary.similar_name_insolvency": "Dosare de insolvență înregistrate pentru debitori cu nume similar: "
        "{count}. Pot privi o altă companie.",
        "summary.negative_equity": "Capitalurile proprii erau negative la sfârșitul anului {year}: {amount} lei.",
        "summary.net_loss": "Compania a raportat o pierdere netă de {amount} lei pentru anul {year}.",
        "summary.revenue_drop": "Cifra de afaceri netă a scăzut de la {before} lei în {year_before} "
        "la {after} lei în {year}.",
        "summary.no_recent_balance_sheet": "La ANAF nu a fost găsit un bilanț recent.",
        "summary.no_recent_balance_sheet.year": "Cel mai nou bilanț găsit la ANAF este pentru anul {year}, "
        "mai vechi decât era de așteptat.",
        "summary.no_flags": "Nu au fost găsite semnale de avertizare în sursele care au putut fi verificate.",
    },
}


def without_accents(text: str) -> str:
    """The text without diacritics, whether they are written with a cedilla or a comma."""
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))


def fold(text: str) -> str:
    """Reduce to lowercase without diacritics, for comparisons."""
    return without_accents(text).casefold()


def format_amount(amount: int, lang: Lang) -> str:
    text = f"{amount:,}"
    return text.replace(",", ".") if lang == "ro" else text


def format_date(day: date, lang: Lang) -> str:
    return f"{day:%d.%m.%Y}" if lang == "ro" else f"{day.day} {day:%B %Y}"
