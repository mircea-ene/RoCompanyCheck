import random
import re
from datetime import date
from types import SimpleNamespace
from typing import get_args

import anthropic
import httpx2
import pytest
from facts import (
    HEALTHY_YEAR,
    TODAY,
    all_facts,
    company,
    courts,
    creditor_case,
    financials,
    healthy,
    own_case,
    registry,
    sanctions,
)

from company_check.models import Fact, FlagCode, Older, Sentence, SourceResult
from company_check.rules import evaluate
from company_check.summary import SummaryUnavailable, summarize, template_summary, verify
from company_check.texts import TEXTS

LANGS = ("ro", "en")
# Revenue and employees fall, a loss becomes a profit, equity goes from below zero to above it, debt rises.
YEARS = {
    2023: {
        "net_revenue": 1_000_000,
        "net_profit": 0,
        "net_loss": 70_000,
        "total_equity": -5_000,
        "total_debt": 40_000,
        "employees": 15,
    },
    2024: {
        "net_revenue": 900_000,
        "net_profit": 50_000,
        "net_loss": 0,
        "total_equity": 300_000,
        "total_debt": 90_000,
        "employees": 12,
    },
}
FACTS = all_facts([financials(YEARS)])


def expand(text: str) -> str:
    """Write `{net_revenue.2024}` for the full placeholder."""
    return re.sub(r"\{(?=[a-z_]+\.\d{4}\})", "{anaf_financials.", text)


def check(text: str, lang: str = "en") -> list[str]:
    """The problems of one draft sentence, which is kept exactly when there are none."""
    kept, problems = verify([expand(text)], FACTS, lang)
    assert len(kept) + len(problems) == 1
    return problems


# Financial sentences that hold


@pytest.mark.parametrize(
    ("lang", "text", "shown"),
    [
        ("en", "Net revenue was {net_revenue.2024}.", "Net revenue was 900,000 lei (2024)."),
        (
            "ro",
            "Cifra de afaceri netă a fost de {net_revenue.2024}.",
            "Cifra de afaceri netă a fost de 900.000 lei (2024).",
        ),
        ("en", "The company had an average of {employees.2024}.", "The company had an average of 12 employees (2024)."),
        ("ro", "Compania a avut în medie {employees.2024}.", "Compania a avut în medie 12 salariați (2024)."),
        (
            "en",
            "Total equity was negative, at {total_equity.2023}.",
            "Total equity was negative, at -5,000 lei (2023).",
        ),
    ],
)
def test_placeholders_become_figures(lang, text, shown):
    kept, problems = verify([expand(text)], FACTS, lang)
    assert problems == []
    assert kept == [Sentence(text=shown, fact_ids=re.findall(r"\{(.+?)\}", expand(text)))]


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        ("en", "Net revenue fell from {net_revenue.2023} to {net_revenue.2024}."),
        ("en", "Net revenue was {net_revenue.2024}, down from {net_revenue.2023}."),
        ("en", "The company's total debt rose to {total_debt.2024} from {total_debt.2023}."),
        ("en", "Total equity increased from {total_equity.2023} to {total_equity.2024}."),
        ("en", "The average number of employees decreased from {employees.2023} to {employees.2024}."),
        ("en", "The company had an average of {employees.2024}, down from {employees.2023}."),
        ("en", "The company reported net revenue of {net_revenue.2024}, down from {net_revenue.2023}."),
        ("en", "Total debt recorded an increase to {total_debt.2024} from {total_debt.2023}."),
        ("en", "The company recorded an increase in total debt from {total_debt.2023} to {total_debt.2024}."),
        ("en", "The company reported a net profit of {net_profit.2024}, compared with a net loss of {net_loss.2023}."),
        ("en", "Total equity was {total_equity.2024} and total debt was {total_debt.2024}."),
        ("en", "The company had a net loss of {net_loss.2023}, and total equity was negative at {total_equity.2023}."),
        (
            "ro",
            "Pierderea netă a fost de {net_loss.2023}, iar capitalurile proprii erau negative, la {total_equity.2023}.",
        ),
        ("en", "Net revenue was {net_revenue.2024}; the average number of employees was {employees.2024}."),
        ("ro", "Cifra de afaceri netă a scăzut de la {net_revenue.2023} la {net_revenue.2024}."),
        ("ro", "Datoriile totale au fost de {total_debt.2024}, în creștere față de {total_debt.2023}."),
        ("ro", "Compania a avut o cifră de afaceri netă de {net_revenue.2024}, în scădere față de {net_revenue.2023}."),
        ("ro", "Datoriile totale au înregistrat o creștere la {total_debt.2024}, de la {total_debt.2023}."),
        ("ro", "Numărul mediu de salariați a scăzut de la {employees.2023} la {employees.2024}."),
        ("ro", "Compania a avut în medie {employees.2024}, în scădere de la {employees.2023}."),
        ("ro", "Capitalurile proprii au crescut de la {total_equity.2023} la {total_equity.2024}."),
        (
            "ro",
            "Compania a înregistrat un profit net de {net_profit.2024}, față de o pierdere netă de {net_loss.2023}.",
        ),
        ("ro", "Capitalurile proprii erau negative, la {total_equity.2023}."),
    ],
)
def test_true_sentences_are_kept(lang, text):
    assert check(text, lang) == []


def test_text_is_composed_before_it_is_read():
    assert check("Cifra de afaceri neta\u0306 a fost de {net_revenue.2024}.", "ro") == []


# Placeholders


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Net revenue was reported.", "no placeholder"),
        ("Net revenue was {net_revenue.2019}.", "unknown placeholder"),
        ("Net revenue was {anaf_company.name}.", "unknown placeholder"),
        ("Net revenue was {courts.case_count}.", "unknown placeholder"),
        ("Net revenue was {net_revenue}.", "unknown placeholder"),
        ("Net revenue was {}.", "unknown placeholder"),
        ("Net revenue was {{net_revenue.2024}}.", "not allowed"),
        ("Net revenue was { net_revenue.2024 }.", "not allowed"),
        ("Net revenue was {net_revenue.2024!r}.", "not allowed"),
        ("Net revenue was {net_revenue.2024}{net_revenue.2023}.", "not allowed"),
        ("Net revenue was {net_revenue.2024} and {net_revenue.2023.", "not allowed"),
        ("Net revenue was {net_revenue.2024}000.", "not allowed"),
    ],
)
def test_bad_placeholders(text, reason):
    assert reason in check(text)[0]


def test_each_figure_needs_its_own_name():
    for text in (
        "Net profit was {net_revenue.2024}.",
        "Total debt was {total_equity.2024}.",
        "Net revenue and net profit were {net_revenue.2024} and {net_profit.2024}.",
        "The company reported {net_revenue.2024}.",
        "Net revenue was {employees.2024}.",
        "The average number of employees was {total_debt.2024}.",
        "The company had an average of {net_revenue.2024}.",
        # ANAF gives the average of the year.
        "The company had {employees.2024}.",
        "The number of employees was {employees.2024}.",
        "Net revenue was {net_revenue.2024} with a net profit.",
        "The company had a net loss, a net profit of {net_profit.2024}.",
        "Total revenue was {net_revenue.2024}.",
        "The company had {employees.2024} employees.",
    ):
        assert check(text), text
    assert check("Profitul net a fost de {net_revenue.2024}.", "ro")
    assert check("Compania a avut {employees.2024}.", "ro")
    assert check("Numărul de salariați a fost de {employees.2024}.", "ro")
    assert check("Datoriile au fost de {total_equity.2024}.", "ro")


def test_profit_and_loss_need_an_amount():
    # Both exist for every year, and one of them is 0.
    for lang, text in (
        ("en", "Net profit was {net_profit.2023}."),
        ("en", "Net loss was {net_loss.2024}."),
        ("en", "The company reported a net loss of {net_profit.2024}."),
        ("en", "The company reported a net profit of {net_loss.2023}."),
        ("ro", "Pierderea netă a fost de {net_loss.2024}."),
        ("ro", "Compania a raportat o pierdere netă de {net_profit.2024}."),
        ("ro", "Compania a raportat un profit net de {net_loss.2023}."),
    ):
        assert check(text, lang), text


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        ("en", "Total equity was negative, at {A} and {B}."),
        ("en", "Total equity was negative, at {A}, {B}."),
        ("en", "Total equity was negative, rising from {A} to {B}."),
        ("en", "Total equity was negative, at {A} and {B}, and total debt was {anaf_financials.total_debt.2024}."),
        ("en", "The company had negative total equity of {A} and {B}."),
        ("ro", "Capitalurile proprii au fost negative, de {A} și de {B}."),
        ("ro", "Capitalurile proprii au fost negative, de {A}, {B}."),
        ("ro", "Capitalurile proprii au fost negative, crescând de la {A} la {B}."),
        ("ro", "Capitalurile proprii negative au crescut de la {A} la {B}."),
        ("en", "Total equity was negative, rising from {A} and total equity to {B}."),
        ("ro", "Capitalurile proprii au fost negative, crescând de la {A} și capitaluri proprii la {B}."),
        (
            "ro",
            "Capitalurile proprii au fost negative, de {A} și de {B}, iar datoriile totale au fost de "
            "{anaf_financials.total_debt.2024}.",
        ),
    ],
)
def test_negative_covers_every_figure_of_its_name(lang, text):
    def kept(first: int, second: int, old: int = 2023, new: int = 2024) -> bool:
        years = {2023: {"total_equity": first}, 2024: {"total_equity": second, "total_debt": 90_000}}
        draft = text.replace("{A}", f"{{anaf_financials.total_equity.{old}}}")
        draft = draft.replace("{B}", f"{{anaf_financials.total_equity.{new}}}")
        return bool(verify([draft], all_facts([financials(years)]), lang)[0])

    assert not kept(-5_000, 40_000)
    assert not kept(-5_000, 40_000, old=2024, new=2023)
    assert not kept(40_000, -5_000)
    assert kept(-5_000, -4_000)


def test_an_unchanged_figure_neither_rose_nor_fell():
    facts = all_facts([financials({2023: HEALTHY_YEAR, 2024: HEALTHY_YEAR})])
    for word in ("rose", "fell"):
        text = expand(f"Net revenue {word} from {{net_revenue.2023}} to {{net_revenue.2024}}.")
        assert verify([text], facts, "en")[0] == []


def test_negative_must_match_the_sign():
    for lang, text in (
        ("en", "Total equity was negative, at {total_equity.2024}."),
        ("en", "Total equity was {total_equity.2023} and total debt was negative, at {total_debt.2023}."),
        ("en", "Total debt was {total_debt.2023}, negative, and total equity was {total_equity.2023}."),
        ("en", "Total equity was negative, at {total_equity.2023}, compared with {total_equity.2024}, negative."),
        ("en", "Total equity was {total_equity.2023}, with negative total debt of {total_debt.2023}."),
        ("en", "Total equity rose from {total_equity.2023} to {total_equity.2024}, negative."),
        ("en", "Total equity was below zero, at {total_equity.2024}."),
        ("en", "Total equity was minus {total_equity.2023}."),
        ("en", "Total equity was positive, at {total_equity.2023}."),
        ("ro", "Capitalurile proprii erau negative, la {total_equity.2024}."),
        ("ro", "Capitalurile proprii erau sub zero, la {total_equity.2024}."),
    ):
        assert check(text, lang), text


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        # The values go the other way.
        ("en", "Net revenue rose from {net_revenue.2023} to {net_revenue.2024}."),
        ("en", "Net revenue was {net_revenue.2024}, up from {net_revenue.2023}."),
        ("en", "Total debt fell from {total_debt.2023} to {total_debt.2024}."),
        ("ro", "Cifra de afaceri netă a crescut de la {net_revenue.2023} la {net_revenue.2024}."),
        ("ro", "Datoriile totale au fost de {total_debt.2024}, în scădere față de {total_debt.2023}."),
        # The years go the other way.
        ("en", "Net revenue rose from {net_revenue.2024} to {net_revenue.2023}."),
        ("en", "Net revenue fell to {net_revenue.2023} from {net_revenue.2024}."),
        ("ro", "Cifra de afaceri netă a crescut de la {net_revenue.2024} la {net_revenue.2023}."),
        # Not one comparison of two figures of the same kind.
        ("en", "Net revenue fell to {net_revenue.2024}."),
        ("en", "Net revenue fell from {net_revenue.2023} to {net_revenue.2023}."),
        ("en", "Net revenue fell and was {net_revenue.2024}, {net_revenue.2023}."),
        ("en", "Net revenue rose, fell from {net_revenue.2023} to {net_revenue.2024}."),
        ("en", "Net revenue fell, rose from {net_revenue.2023} to {net_revenue.2024}."),
        ("en", "Net revenue fell from {net_revenue.2023} to {net_revenue.2024} and total debt was {total_debt.2024}."),
        ("en", "Net profit rose to {net_profit.2024} from a net loss of {net_loss.2023}."),
        # From one to the other says an order even without a direction.
        ("en", "Net revenue was from {net_revenue.2024} to {net_revenue.2023}."),
        ("ro", "Cifra de afaceri netă a fost de la {net_revenue.2024} la {net_revenue.2023}."),
        # The figure is the level, not the change.
        ("en", "Net revenue fell by {net_revenue.2024} from {net_revenue.2023}."),
        ("ro", "Cifra de afaceri netă a scăzut cu {net_revenue.2024} față de {net_revenue.2023}."),
        ("en", "Total debt recorded an increase of {total_debt.2024} from {total_debt.2023}."),
        ("en", "The company recorded an increase in total debt of {total_debt.2024} from {total_debt.2023}."),
        ("en", "The increase in total debt was {total_debt.2024}, compared with {total_debt.2023}."),
        ("en", "From {total_debt.2023}, the company had an increase in total debt of {total_debt.2024}."),
        ("en", "The average number of employees fell from {employees.2023} an average of {employees.2024}."),
        ("ro", "Datoriile totale au înregistrat o creștere de {total_debt.2024} față de {total_debt.2023}."),
        ("ro", "Compania a înregistrat o creștere a datoriilor totale de {total_debt.2024} față de {total_debt.2023}."),
        ("ro", "Creșterea datoriilor totale a fost de {total_debt.2024} față de {total_debt.2023}."),
        # "Raised", and also "high", which would be an opinion.
        ("ro", "Compania a ridicat cifra de afaceri netă la {net_revenue.2024}, față de {net_revenue.2023}."),
        ("ro", "Compania a avut un profit net ridicat, de {net_profit.2024}."),
        ("ro", "Cifra de afaceri netă a ajuns la {net_revenue.2024}, față de {net_revenue.2023}."),
    ],
)
def test_wrong_or_ambiguous_direction(lang, text):
    assert check(text, lang)


@pytest.mark.parametrize(
    ("count", "shown"),
    [(0, "0 salariați"), (1, "1 salariat"), (19, "19 salariați"), (20, "20 de salariați"), (100, "100 de salariați")]
    + [(112, "112 salariați"), (7207, "7.207 salariați"), (7220, "7.220 de salariați")],
)
def test_romanian_counts_of_employees(count, shown):
    facts = all_facts([financials({2025: {"employees": count}})])
    kept, _ = verify(["Compania a avut în medie {anaf_financials.employees.2025}."], facts, "ro")
    assert kept[0].text == f"Compania a avut în medie {shown} (2025)."


# Everything that is not about the figures. Each is a true sentence with a false or unsupported part.

FALSE_PARTS = {
    "en": [
        "inactive, not active",
        "not inactive",
        "active",
        "insolvent",
        "not insolvent",
        "insol-vent",
        "i n s o l v e n t",
        "insolv\u0435nt",
        "insolve\u0301nt",
        "ins\u00adolvent",
        "insol\u200bvent",
        "bankrupt",
        "wound up",
        "defunct",
        "in receivership",
        "the court confirmed the company's bankruptcy in case",
        "the court rejected the petition",
        "the case was won",
        "no court cases",
        "registered for VAT",
        "no warning signs were found",
        "safe",
        "a safe partner",
        "sound",
        "solid",
        "strong",
        "poor",
        "a red flag",
        "do not sign",
        "you should wait",
        "stay away",
        "because of fraud",
        "due to mismanagement",
        "a million",
        "twelve employees",
        "minus",
        "XII",
        "5",
        "\u0665",
        "\u2167",
        "half",
        "doubled",
        "about",
        "@someone",
        "t.me/someone",
        "example.xyz",
        "https://example.com",
        "<b>x</b>",
        "&amp;",
        "[x](y)",
        "in the sector, the lowest",
    ],
    "ro": [
        "inactivă, nu activă",
        "nu este inactivă",
        "insolventă",
        "în insolvență",
        "insol-venta",
        "\u00eens\u043elven\u021b\u0103",
        "falită",
        "radiată",
        "lichidată",
        "instanța a confirmat falimentul companiei în dosarul",
        "instanța a respins cererea",
        "fără dosare",
        "plătitoare de TVA",
        "nu există semnale de avertizare",
        "sigură",
        "de încredere",
        "solidă",
        "slabă",
        "evitați",
        "nu semnați",
        "din cauza unei fraude",
        "un milion",
        "doisprezece salariați",
        "minus",
        "jumătate",
        "dublată",
        "aproximativ",
        "@cineva",
        "exemplu.ro",
    ],
}
BASE = {"en": "Net revenue was {net_revenue.2024}", "ro": "Cifra de afaceri netă a fost de {net_revenue.2024}"}


@pytest.mark.parametrize(("lang", "part"), [(lang, part) for lang, parts in FALSE_PARTS.items() for part in parts])
def test_other_claims_are_rejected(lang, part):
    assert check(f"{BASE[lang]}.", lang) == []
    for text in (f"{BASE[lang]}, {part}.", f"{part.capitalize()}, {BASE[lang]}.", f"{BASE[lang]} {part.upper()}."):
        assert "not allowed" in check(text, lang)[0]


@pytest.mark.parametrize(
    "text",
    [
        "",
        ".",
        "Net revenue was {net_revenue.2024}",
        "Net revenue was {net_revenue.2024}..",
        "Net revenue was {net_revenue.2024}. Net profit was {net_profit.2024}.",
        "Net revenue was {net_revenue.2024}!",
        "net revenue was {net_revenue.2024}.",
        "Net revenue was\n{net_revenue.2024}.",
        "Net revenue was {net_revenue.2024}.\n",
        "Net revenue was\u00a0{net_revenue.2024}.",
        "Net\u2011revenue was {net_revenue.2024}.",
    ],
)
def test_form(text):
    assert check(text)


def test_the_length_limit_counts_the_figures():
    pair = "net revenue was {net_revenue.2024}, "
    assert check("In the company, " + pair * 6 + "and its total debt was {total_debt.2024}.") == []
    assert "300 characters" in check("In the company, " + pair * 7 + "and its total debt was {total_debt.2024}.")[0]


def test_a_sentence_in_the_other_language_is_rejected():
    assert check("Net revenue was {net_revenue.2024}.", "ro")


def test_problems_name_the_sentence_and_the_words():
    good, bad = (
        expand("Net revenue was {net_revenue.2024}."),
        expand("The insolvent company had an average of {employees.2024}."),
    )
    kept, problems = verify([bad, good], FACTS, "en")
    assert [sentence.text for sentence in kept] == ["Net revenue was 900,000 lei (2024)."]
    assert len(problems) == 1
    assert bad in problems[0]
    assert "insolvent" in problems[0].split('": ')[1]


def test_at_most_four_sentences_after_verifying():
    texts = [expand(f"Net {word} was {{net_{word}.2024}}.") for word in ("loss", "revenue", "profit")] * 3
    kept, problems = verify(texts, FACTS, "en")
    assert len(kept) == 4
    assert len(problems) == 3


# Sentences written by code


def summary_texts(results, lang="en", financial=()):
    return [s.text for s in template_summary(results, evaluate(results, TODAY), lang, financial)]


def figures(text: str, lang: str) -> list[int]:
    """All numbers in a text, read back the way the language writes them."""
    mark = "." if lang == "ro" else ","
    return [int(n.replace(mark, "")) for n in re.findall(rf"-?\d+(?:\{mark}\d{{3}})*", text)]


def flagged_results(values: random.Random) -> list[SourceResult]:
    """Results that raise every flag that can go together, with other values each time."""
    before = values.randrange(1_000, 10**10)
    old = HEALTHY_YEAR | {"net_revenue": before}
    new = HEALTHY_YEAR | {
        "net_revenue": before // 2,
        "net_profit": 0,
        "net_loss": values.randrange(1, 10**9),
        "total_equity": -values.randrange(1, 10**9),
    }
    year = values.randrange(2015, 2024)
    day = date(values.randrange(2010, 2026), values.randrange(1, 13), values.randrange(1, 29))
    return [
        company(vat_payer=False, inactive=True, inactive_since=day.isoformat()),
        financials({year: old, year + 1: new}),
        courts(own_case(day.isoformat(), f"{values.randrange(1, 9999)}/3/{day.year}"), unclear_insolvencies=7),
        registry((1048, "funcțiune"), (1107, "insolvență"), (1052, "lichidare")),
        sanctions(1),
    ]


@pytest.mark.parametrize("lang", LANGS)
def test_every_code_written_sentence_holds_the_values_of_its_facts(lang):
    codes = set()
    for seed in range(50):
        # Deregistration hides two of the flags, so it comes on its own.
        for results in (flagged_results(random.Random(seed)), [company(), registry((1084, "radiată"))]):
            flags = evaluate(results, TODAY)
            codes |= {flag.code for flag in flags}
            facts = {fact.id: fact for fact in all_facts(results)}
            sentences = template_summary(results, flags, lang)
            used = {fact_id for sentence in sentences for fact_id in sentence.fact_ids}
            assert all(used & set(flag.fact_ids) for flag in flags)
            for sentence in sentences:
                cited = [facts[fact_id] for fact_id in sentence.fact_ids]
                expected = []
                for fact in cited:
                    if fact.source == "anaf_financials":
                        # The sentence about the newest balance sheet at ANAF gives only its year.
                        expected += [fact.as_of.year] if "ANAF" in sentence.text else [fact.value, fact.as_of.year]
                    elif fact.key in ("inactive_since", "case_date"):
                        day = date.fromisoformat(fact.value)
                        text = f"{day:%d.%m.%Y}" if lang == "ro" else f"{day.day} {day:%B} {day.year}"
                        assert text in sentence.text
                    elif fact.key == "case_number" or (fact.key == "status" and fact.value != "radiată"):
                        assert fact.value in sentence.text
                    elif fact.key.endswith("_count"):
                        expected.append(fact.value)
                rest = re.sub(r"\d+/\d+/\d+|\d\d\.\d\d\.\d{4}|\d+ [A-Z][a-z]+ \d{4}", "", sentence.text)
                assert sorted(figures(rest, lang)) == sorted(expected), sentence.text
                assert "{" not in sentence.text
    assert codes == set(get_args(FlagCode))


def test_flag_wording():
    texts = summary_texts(flagged_results(random.Random(1)))
    assert texts[0].startswith("ANAF lists the company as inactive since ")
    assert "The trade registry lists an insolvency-related status: “insolvență”." in texts
    results = [company(), financials({2025: HEALTHY_YEAR | {"net_loss": 812_400, "net_profit": 0}})]
    assert "The company reported a net loss of 812,400 lei (2025)." in summary_texts(results)
    assert "Compania a raportat o pierdere netă de 812.400 lei (2025)." in summary_texts(results, "ro")
    assert "ANAF lists the company as inactive." in summary_texts([company(inactive=True)])
    assert "ANAF lists the company as inactive." in summary_texts([company(inactive=True, inactive_since="soon")])
    assert "No recent balance sheet was found at ANAF." in summary_texts([company(), financials({})])


def test_a_case_without_a_date_is_still_named():
    texts = summary_texts([courts(own_case("2025-01-01") | {"date": None})])
    assert any(text.startswith("Insolvency cases on record with the company as debtor") for text in texts)


def test_the_newest_own_case_is_named():
    cases = courts(own_case("2012-01-02", "9/85/2012"), own_case("2025-04-07"), creditor_case("2026-01-01"))
    text = next(text for text in summary_texts([cases]) if "Insolvency" in text)
    assert text == (
        "Insolvency cases on record with the company as debtor, matched by name: 2. The newest is case 1234/3/2025, "
        "filed on 7 April 2025. Cases on record may already be closed or rejected."
    )


@pytest.mark.parametrize("lang", LANGS)
def test_no_flags(lang):
    results = healthy()
    sentences = template_summary(results, [], lang)
    assert sentences[0] == Sentence(text=TEXTS[lang]["summary.no_flags"], fact_ids=[])
    # Nothing more than the figures follows.
    assert all("anaf_financials." in fact_id for sentence in sentences[1:] for fact_id in sentence.fact_ids)
    assert TEXTS[lang]["summary.no_flags"] not in summary_texts([company(vat_payer=False)], lang)


def test_no_flags_wording():
    assert TEXTS["en"]["summary.no_flags"] == "None of the automatic checks raised a warning flag."


@pytest.mark.parametrize("lang", LANGS)
def test_registry_statuses_without_a_flag_are_named(lang):
    seizure = "sechestru părți sociale/acțiuni"
    results = [*healthy()[:3], registry((1048, "funcțiune"), (2072, seizure), (2127, "raspundere penala"))]
    named = [s for s in template_summary(results, evaluate(results, TODAY), lang) if seizure in s.text]
    assert len(named) == 1
    assert "raspundere penala" in named[0].text
    assert "funcțiune" not in named[0].text
    assert named[0].fact_ids == ["registry.status.2", "registry.status.3"]


def test_registry_statuses_are_named_next_to_flags_and_only_once():
    results = [registry((1107, "insolvență"), (2072, "sechestru"))]
    texts = summary_texts(results)
    assert sum("sechestru" in text for text in texts) == 1
    assert sum("insolvență" in text for text in texts) == 1


@pytest.mark.parametrize("lang", LANGS)
def test_a_company_with_both_registry_statuses_is_not_presented_as_deregistered(lang):
    results = [*healthy()[:3], registry((1048, "funcțiune"), (1084, "radiată"))]
    assert [text for text in summary_texts(results, lang) if "radiată" in text] == [
        {
            "en": "The trade registry lists both “funcțiune” and “radiată”. The data does not show why.",
            "ro": "Registrul comerțului menționează atât „funcțiune”, cât și „radiată”. Datele nu arată motivul.",
        }[lang]
    ]


def test_a_deregistration_names_its_source():
    gone = company(registration_status="RADIERE din data 01.02.2020")
    by_anaf, by_registry = (
        "ANAF shows the company as deregistered.",
        "The trade registry shows the company as deregistered.",
    )
    operating = "The trade registry lists the status “funcțiune”."

    def about_status(*results):
        return [text for text in summary_texts(results) if "deregistered" in text or "registry lists" in text]

    assert about_status(gone, registry((1084, "radiată"))) == [by_registry, by_anaf]
    assert about_status(company(), registry((1084, "radiată"))) == [by_registry]
    assert about_status(gone) == [by_anaf]
    # The sources disagree.
    assert about_status(gone, registry((1048, "funcțiune"))) == [by_anaf, operating]
    assert about_status(gone, registry((1048, "funcțiune"), (1084, "radiată"))) == [by_anaf, operating]
    assert "Registrul comerțului arată compania ca radiată." in summary_texts([registry((1084, "radiată"))], "ro")


def test_each_deregistration_sentence_cites_its_own_source():
    results = [company(registration_status="RADIERE"), registry((1084, "radiată"))]
    sentences = template_summary(results, evaluate(results, TODAY), "en")
    assert sentences[0].fact_ids == ["registry.status_code.1", "registry.status.1"]
    assert sentences[1].fact_ids == ["anaf_company.registration_status"]


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        ("en", "The company was not found in the trade registry file."),
        ("ro", "Compania nu a fost găsită în fișierul registrului comerțului."),
    ],
)
def test_a_company_missing_from_the_registry_is_mentioned(lang, text):
    results = [*healthy()[:3], SourceResult(source="registry", status="not_found", facts=[])]
    texts = summary_texts(results, lang)
    assert text in texts
    assert not any(TEXTS[lang]["source.registry"] in other for other in texts)
    assert text not in summary_texts(healthy(), lang)
    assert text not in summary_texts([SourceResult(source="registry", status="failed", facts=[])], lang)


@pytest.mark.parametrize("lang", LANGS)
def test_failed_partial_and_missing_sources_are_named(lang):
    name = {source: TEXTS[lang][f"source.{source}"] for source in ("anaf_financials", "courts", "registry")}
    results = [
        company(),
        financials({2025: HEALTHY_YEAR}, partial=True),
        SourceResult(source="courts", status="failed", facts=[]),
    ]
    texts = summary_texts(results, lang)
    failed = next(text for text in texts if name["courts"] in text)
    # The registry gave no result at all.
    assert name["registry"] in failed
    assert name["anaf_financials"] not in failed
    partial = next(text for text in texts if name["anaf_financials"] in text)
    assert name["courts"] not in partial
    for source in name.values():
        assert not any(source in text for text in summary_texts(healthy(), lang))


def test_figures_are_written_by_code_when_every_verified_sentence_repeats_a_flag():
    year = HEALTHY_YEAR | {"net_profit": 0, "net_loss": 812_400}
    results = [company(), financials({2025: year}), courts(), registry((1048, "funcțiune"))]
    written, problems = verify(
        [expand("The company reported a net loss of {net_loss.2025}.")], all_facts(results), "en"
    )
    assert not problems

    texts = summary_texts(results, financial=written)

    assert "Total debt was 90,000 lei (2025)." in texts
    assert sum("812,400 lei (2025)" in text for text in texts) == 1


def test_without_any_source_no_check_is_claimed():
    results = [SourceResult(source="courts", status="failed", facts=[])]
    texts = summary_texts(results)
    assert len(texts) == 1
    assert "could not be checked" in texts[0]


def test_verified_financial_sentences_come_last():
    written = [Sentence(text="Net revenue was 1 lei (2025).", fact_ids=["anaf_financials.net_revenue.2025"])]
    assert summary_texts(healthy(), financial=written) == [TEXTS["en"]["summary.no_flags"], written[0].text]


def test_code_writes_the_financial_sentences_without_claude():
    results = healthy()
    results[1] = financials(YEARS)
    assert [s.text for s in template_summary(results, [], "en")][1:] == [
        "Net revenue was 900,000 lei (2024).",
        "Net profit was 50,000 lei (2024).",
        "Total equity was 300,000 lei (2024).",
        "Total debt was 90,000 lei (2024).",
        "The company had an average of 12 employees (2024).",
    ]
    loss = [company(), financials({2023: YEARS[2023]}), courts(), registry((1048, "funcțiune"))]
    assert "Pierderea netă a fost de 70.000 lei (2023)." in [s.text for s in template_summary(loss, [], "ro")]


@pytest.mark.parametrize("lang", LANGS)
def test_the_financial_templates_pass_verify(lang):
    for key in ("net_revenue", "net_profit", "total_equity", "total_debt", "employees"):
        assert check(TEXTS[lang][f"financial.{key}"].replace("{value}", f"{{{key}.2024}}"), lang) == []
    assert check(TEXTS[lang]["financial.net_loss"].replace("{value}", "{net_loss.2023}"), lang) == []


def test_missing_values_are_left_out():
    results = [financials({2025: HEALTHY_YEAR | {"net_revenue": None, "total_equity": None}})]
    assert not any("revenue" in text or "equity" in text for text in summary_texts(results))


# The history of the figures, which code writes


def history(
    revenue: dict[int, int | None],
    *,
    losses: tuple[int, ...] = (),
    missing: tuple[int, ...] = (),
    live=(2023, 2024, 2025),
    older: bool = True,
    partial: bool = False,
    status: str = "ok",
) -> SourceResult:
    """Balance sheets with this revenue, those of the years in `live` checked now and the others older."""
    years = {year: {"net_revenue": value, "net_loss": 5 if year in losses else 0} for year, value in revenue.items()}
    result = financials({year: values for year, values in years.items() if year in live}, partial=partial)
    earlier = financials({year: values for year, values in years.items() if year not in live}).facts
    found = Older(facts=earlier, since=2008, missing=list(missing)) if older else None
    return result.model_copy(update={"older": found, "status": status})


def told(result: SourceResult, lang: str = "en") -> list[str]:
    """The sentences about the history: what the older years add to the summary, at its end."""
    without = [sentence.text for sentence in template_summary([result.model_copy(update={"older": None})], [], lang)]
    texts = [sentence.text for sentence in template_summary([result], [], lang)]
    assert texts[: len(without)] == without
    return texts[len(without) :]


# Every year from 2008 to 2025, with a loss in four of them.
WHOLE = {year: 100_000 + (year - 2008) * 1_000 for year in range(2008, 2026)} | {2008: 60_499, 2025: 996_087}
LOSSES = (2009, 2010, 2020, 2024)


@pytest.mark.parametrize(
    ("lang", "said"),
    [
        (
            "en",
            [
                "Net revenue rose from 60,499 lei (2008) to 996,087 lei (2025), with its highest value in 2025.",
                "4 of the 18 yearly balance sheets found show a net loss.",
            ],
        ),
        (
            "ro",
            [
                "Cifra de afaceri netă a crescut de la 60.499 lei (2008) la 996.087 lei (2025), cu valoarea cea mai "
                "mare în 2025.",
                "4 din cele 18 bilanțuri anuale găsite arată pierdere netă.",
            ],
        ),
    ],
)
def test_the_whole_history_is_told(lang, said):
    assert told(history(WHOLE, losses=LOSSES), lang) == said


@pytest.mark.parametrize(
    ("lang", "first", "last", "said"),
    [
        ("en", 900, 100, "Net revenue fell from 900 lei (2020) to 100 lei (2025), with its highest value in 2020."),
        (
            "ro",
            900,
            100,
            "Cifra de afaceri netă a scăzut de la 900 lei (2020) la 100 lei (2025), cu valoarea cea mai mare în 2020.",
        ),
        (
            "en",
            100,
            100,
            "Net revenue was the same in both years: 100 lei (2020) and 100 lei (2025), with its highest value in "
            "2025.",
        ),
        (
            "ro",
            100,
            100,
            "Cifra de afaceri netă a fost aceeași în ambii ani: 100 lei (2020) și 100 lei (2025), cu "
            "valoarea cea mai mare în 2025.",
        ),
    ],
)
def test_revenue_that_fell_or_stayed(lang, first, last, said):
    revenue = {2020: first, 2021: 50, 2022: 60, 2023: 70, 2024: 80, 2025: last}
    assert told(history(revenue), lang)[0] == said


def test_the_newest_of_the_highest_years_is_named():
    revenue = {2021: 10, 2022: 900, 2023: 900, 2024: 30, 2025: 20}
    assert told(history(revenue))[0].endswith("with its highest value in 2023.")


def test_revenue_runs_to_the_newest_figure_also_when_it_is_zero():
    revenue = dict.fromkeys(range(2008, 2026), 0) | {2008: 5_373, 2009: 1_452}
    assert told(history(revenue))[0] == (
        "Net revenue fell from 5,373 lei (2008) to 0 lei (2025), with its highest value in 2008."
    )


def test_a_year_without_a_revenue_figure_is_not_an_end():
    revenue = {2019: None, 2020: 10, 2021: 20, 2022: 40, 2023: 30, 2024: None}
    assert told(history(revenue))[0] == (
        "Net revenue rose from 10 lei (2020) to 30 lei (2023), with its highest value in 2022."
    )


@pytest.mark.parametrize(
    ("lang", "said"),
    [
        (
            "en",
            "Net revenue was the same in both years: 0 lei (2022) and 0 lei (2025), with its highest value in 2023.",
        ),
        (
            "ro",
            "Cifra de afaceri netă a fost aceeași în ambii ani: 0 lei (2022) și 0 lei (2025), cu valoarea cea mai "
            "mare în 2023.",
        ),
    ],
)
def test_revenue_of_zero_at_both_ends_is_told_with_its_highest_value(lang, said):
    assert told(history({2022: 0, 2023: 7, 2024: 0, 2025: 0}), lang)[0] == said


@pytest.mark.parametrize(
    ("revenue", "options"),
    [
        (dict.fromkeys(range(2020, 2026), 0), {}),
        # The highest value cannot be named.
        ({2022: 0, 2023: 7, 2024: 0, 2025: 0}, {"partial": True}),
    ],
)
def test_revenue_that_says_nothing_is_left_out(revenue, options):
    assert not any("revenue" in text for text in told(history(revenue, **options)))


def test_losses_are_counted_over_the_years_that_have_the_figure():
    result = history(dict.fromkeys(range(2019, 2026), 100), losses=(2020,))
    older = [f for f in result.older.facts if f.id != "anaf_financials.net_loss.2019"]
    result = result.model_copy(update={"older": result.older.model_copy(update={"facts": older})})
    assert told(result)[-1] == "1 of the 6 yearly balance sheets found shows a net loss."


@pytest.mark.parametrize(
    ("years", "losses", "lang", "said"),
    [
        (18, 1, "en", "1 of the 18 yearly balance sheets found shows a net loss."),
        (18, 0, "en", "None of the 18 yearly balance sheets found shows a net loss."),
        (18, 1, "ro", "1 din cele 18 bilanțuri anuale găsite arată pierdere netă."),
        (18, 0, "ro", "Niciunul dintre cele 18 bilanțuri anuale găsite nu arată pierdere netă."),
        (19, 2, "ro", "2 din cele 19 bilanțuri anuale găsite arată pierdere netă."),
        (20, 20, "ro", "20 din cele 20 de bilanțuri anuale găsite arată pierdere netă."),
        (20, 0, "ro", "Niciunul dintre cele 20 de bilanțuri anuale găsite nu arată pierdere netă."),
    ],
)
def test_the_losses_are_counted(years, losses, lang, said):
    revenue = dict.fromkeys(range(2026 - years, 2026), 100)
    assert told(history(revenue, losses=tuple(revenue)[:losses]), lang)[1] == said


def test_a_year_without_a_balance_sheet_leaves_out_the_highest_value_only():
    revenue = {year: value for year, value in WHOLE.items() if year != 2015}
    assert told(history(revenue, losses=LOSSES)) == [
        "Net revenue rose from 60,499 lei (2008) to 996,087 lei (2025).",
        "4 of the 17 yearly balance sheets found show a net loss.",
    ]
    assert told(history(WHOLE | {2015: None}))[0].endswith("to 996,087 lei (2025).")


@pytest.mark.parametrize(
    ("options", "gap"),
    [
        ({"missing": (2015,)}, ["The balance sheet of 2015 could not be checked."]),
        ({"partial": True}, []),
        ({"status": "failed", "live": ()}, []),
    ],
)
def test_a_year_that_could_not_be_checked_leaves_out_the_highest_value_and_the_losses(options, gap):
    revenue = {year: value for year, value in WHOLE.items() if year not in options.get("missing", ())}
    if "status" in options:
        revenue = {year: value for year, value in revenue.items() if year < 2023}
    newest = max(revenue)
    said = f"Net revenue rose from 60,499 lei (2008) to {revenue[newest]:,} lei ({newest})."
    assert told(history(revenue, losses=LOSSES, **options)) == [said, *gap]


def test_a_year_outside_the_found_ones_that_could_not_be_checked_does_not_hide_the_losses():
    revenue = {year: value for year, value in WHOLE.items() if year > 2010}
    texts = told(history(revenue, losses=LOSSES, missing=(2008, 2009, 2010)))
    assert texts[0].endswith("with its highest value in 2025.")
    assert texts[1] == "2 of the 15 yearly balance sheets found show a net loss."
    assert texts[2] == "The balance sheets of 2008–2010 could not be checked."


@pytest.mark.parametrize(
    ("lang", "missing", "said"),
    [
        ("en", range(2008, 2019), "The balance sheets of 2008–2018 could not be checked."),
        ("ro", range(2008, 2019), "Bilanțurile din 2008–2018 nu s-au putut verifica."),
        ("ro", (2020,), "Bilanțul din 2020 nu s-a putut verifica."),
        ("en", (2008, 2009, 2012, 2015), "The balance sheets of 2008–2009, 2012 and 2015 could not be checked."),
        ("ro", (2008, 2009, 2012, 2015), "Bilanțurile din 2008–2009, 2012 și 2015 nu s-au putut verifica."),
        ("en", (2012, 2015), "The balance sheets of 2012 and 2015 could not be checked."),
    ],
)
def test_the_unchecked_years_are_named(lang, missing, said):
    # Also with too few balance sheets for the other sentences.
    assert told(history({2024: 1, 2025: 2}, missing=tuple(missing)), lang) == [said]


def test_three_years_with_figures_have_no_history():
    assert told(history({2023: 1, 2024: 2, 2025: 3})) == []
    assert len(told(history({2022: 1, 2023: 2, 2024: 3, 2025: 4}))) == 2


def test_a_stored_report_has_no_history():
    result = history(WHOLE, older=False, live=tuple(WHOLE))
    texts = summary_texts([result])
    assert not any("balance sheets" in text or "rose" in text for text in texts)


def test_the_history_names_its_facts():
    revenue = {2021: 10, 2022: 900, 2023: 40, 2024: 30, 2025: 20}
    sentences = template_summary([history(revenue, losses=(2021, 2024), missing=(2008,))], [], "en")
    assert [sentence.fact_ids for sentence in sentences[-3:]] == [
        [f"anaf_financials.net_revenue.{year}" for year in (2021, 2025, 2022)],
        [f"anaf_financials.net_loss.{year}" for year in (2021, 2024)],
        [],
    ]


def test_the_history_follows_the_sentences_of_claude():
    written = [Sentence(text="Net revenue was 20 lei (2025).", fact_ids=["anaf_financials.net_revenue.2025"])]
    result = history({2022: 10, 2023: 40, 2024: 30, 2025: 20})
    texts = [sentence.text for sentence in template_summary([result], [], "en", written)]
    assert texts.index(written[0].text) == len(texts) - 3


async def test_claude_does_not_get_the_older_years():
    client = FakeClient()
    await ask(client, all_facts([history(WHOLE)]))
    prompt = client.request["messages"][0]["content"]
    assert "2025" in prompt and "2008" not in prompt


# Claude


class FakeClient:
    """Stands in for the Bedrock client and records the request."""

    def __init__(self, stop_reason="end_turn", sentences=("Hello.",), error=None):
        self.stop_reason, self.sentences, self.error = stop_reason, sentences, error
        self.request = None
        self.messages = SimpleNamespace(parse=self.parse)

    async def parse(self, **request):
        self.request = request
        if self.error:
            raise self.error
        output = None if self.sentences is None else request["output_format"](sentences=list(self.sentences))
        return SimpleNamespace(stop_reason=self.stop_reason, parsed_output=output)


async def ask(client, facts: list[Fact] = FACTS, lang="en", problems=()) -> list[str]:
    return await summarize(client, facts, lang, list(problems), model="a-model")


async def test_summarize_returns_the_drafts():
    client = FakeClient()
    assert await ask(client) == ["Hello."]
    assert client.request["model"] == "a-model"
    assert client.request["timeout"] == 30


async def test_only_figures_are_sent():
    client = FakeClient()
    results = [company(), financials(YEARS), courts(own_case("2025-03-05")), registry((1107, "insolvență"))]
    await ask(client, all_facts(results))
    sent = str(client.request["messages"]) + client.request["system"]
    assert '{"id": "anaf_financials.net_revenue.2024", "key": "net_revenue", "year": 2024, "value": 900000}' in sent
    for text in ("EXEMPLU", "SECRETA", "http", "1234/3", "insolvență", "INREGISTRAT", "anaf_company", "courts"):
        assert text not in sent
    # A profit or loss of 0 says nothing.
    assert "net_loss.2024" not in sent


async def test_language_and_problems():
    client = FakeClient()
    await ask(client, lang="ro")
    assert "Romanian" in client.request["messages"][0]["content"]
    assert "cifra de afaceri" in client.request["system"]
    assert "a reason" not in client.request["messages"][0]["content"]
    await ask(client, problems=["a reason"])
    assert "English" in client.request["messages"][0]["content"]
    assert "a reason" in client.request["messages"][0]["content"]


async def test_claude_is_not_asked_about_fewer_than_two_figures():
    client = FakeClient()
    for figures in ({}, {2025: {"net_revenue": 5}}, {2025: {"net_revenue": 5, "net_loss": 0, "total_debt": None}}):
        with pytest.raises(SummaryUnavailable):
            await ask(client, all_facts([company(), financials(figures)]))
    assert client.request is None


@pytest.mark.parametrize(
    "client",
    [
        FakeClient(stop_reason="max_tokens"),
        FakeClient(stop_reason="refusal"),
        FakeClient(sentences=None),
        FakeClient(sentences=()),
        FakeClient(error=anthropic.APITimeoutError(request=httpx2.Request("POST", "https://secret.example"))),
        FakeClient(error=ValueError("secret")),
    ],
)
async def test_anything_else_is_unavailable(client):
    with pytest.raises(SummaryUnavailable) as caught:
        await ask(client)
    assert "secret" not in str(caught.value)
    # A traceback must not show the original error either.
    assert caught.value.__context__ is None or caught.value.__suppress_context__


@pytest.mark.parametrize(
    ("status", "text", "stop_reason", "expected"),
    [
        (200, '{"sentences": ["Hello."]}', "end_turn", True),
        (200, '{"sentences": ["secr', "max_tokens", False),
        (400, "secret", "end_turn", False),
    ],
)
async def test_with_the_real_client(status, text, stop_reason, expected):
    """The SDK itself raises on cut off output, so this is tested through it, with a fake network."""

    def answer(request):
        body = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "a-model",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return httpx2.Response(status, json=body)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http_client:
        client = anthropic.AsyncAnthropicBedrock(
            aws_region="eu-central-1", aws_access_key="fake", aws_secret_key="fake", http_client=http_client
        )
        if expected:
            assert await ask(client) == ["Hello."]
        else:
            with pytest.raises(SummaryUnavailable) as caught:
                await ask(client)
            assert "secr" not in str(caught.value)


def test_a_company_missing_from_the_registry_is_mentioned_with_the_file_date():
    missing = SourceResult(source="registry", status="not_found", facts=[], as_of=date(2026, 12, 3))
    results = [*healthy()[:3], missing]

    assert "The company was not found in the trade registry file of 3 December 2026." in summary_texts(results)
    expected = "Compania nu a fost găsită în fișierul registrului comerțului din 03.12.2026."
    assert expected in summary_texts(results, "ro")


@pytest.mark.parametrize("claude", [False, True])
def test_a_figure_that_a_flag_states_is_not_said_again(claude):
    old = HEALTHY_YEAR | {"total_equity": -1}
    new = old | {"net_revenue": 100_000, "net_profit": 0, "net_loss": 812_400}
    results = [company(), financials({2024: old, 2025: new})]
    written = ()
    if claude:
        written, problems = verify(
            [
                expand("The company reported a net loss of {net_loss.2025}."),
                expand("Total equity was {total_equity.2025}."),
                expand("Net revenue fell from {net_revenue.2024} to {net_revenue.2025}."),
                expand("Total debt was {total_debt.2025}."),
            ],
            all_facts(results),
            "en",
        )
        assert not problems

    texts = summary_texts(results, financial=written)

    for figure in ("812,400 lei (2025)", "-1 lei (2025)", "100,000 lei (2025)"):
        assert sum(figure in text for text in texts) == 1, figure
    assert "Total debt was 90,000 lei (2025)." in texts


@pytest.mark.parametrize("lang", LANGS)
def test_a_company_whose_registry_data_cannot_be_told_apart_does_not_look_clean(lang):
    unchecked = SourceResult(source="registry", status="failed", facts=[])

    texts = summary_texts([*healthy()[:3], unchecked, *healthy()[4:]], lang)

    assert TEXTS[lang]["summary.no_flags"] not in texts
    assert TEXTS[lang]["summary.no_flags.gaps"] in texts
    assert TEXTS[lang]["summary.failed"].format(sources=TEXTS[lang]["source.registry"]) in texts
    assert TEXTS[lang]["summary.no_flags"] in summary_texts(healthy(), lang)


@pytest.mark.parametrize("lang", LANGS)
def test_a_struck_off_registration_that_raised_no_flag_is_still_told(lang):
    partly = registry((1084, "radiată")).model_copy(update={"partial": True})

    texts = summary_texts([*healthy()[:3], partly], lang)

    assert any("radiată" in text for text in texts)
    assert TEXTS[lang]["summary.partial"].format(sources=TEXTS[lang]["source.registry"]) in texts
