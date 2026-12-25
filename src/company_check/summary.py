"""The short summary. Code writes everything about flags, statuses and sources; Claude only describes the figures."""

import json
import re
import unicodedata
from collections.abc import Sequence
from datetime import date

from anthropic import AsyncAnthropicBedrock
from pydantic import BaseModel

from company_check.models import SOURCES, Fact, Flag, Sentence, SourceResult
from company_check.presentation import has_gaps, year_runs
from company_check.rules import facts_by_id
from company_check.texts import TEXTS, VOCABULARY, Lang, Vocabulary, format_amount, format_date

_TIMEOUT_SECONDS = 30
_MAX_TOKENS = 4096
_MAX_LENGTH = 300
_MAX_SENTENCES = 4
# In the order in which code writes about them.
_FINANCIAL_KEYS = ("net_revenue", "net_profit", "net_loss", "total_equity", "total_debt", "employees")
_OPERATING = 1048
_DEREGISTERED = 1084
# The flags whose sentence gives the figures themselves.
_FLAGS_WITH_FIGURES = ("negative_equity", "net_loss", "revenue_drop")
# With fewer years that have figures, the sentences about the newest ones say enough.
_HISTORY_YEARS = 4


class SummaryUnavailable(Exception):
    """Claude gave no usable summary. The message is safe to log."""


class TooFewFigures(SummaryUnavailable):
    """There is nothing for Claude to describe, so it was not asked."""


def _financial_facts(facts: Sequence[Fact]) -> dict[str, Fact]:
    return {
        fact.id: fact
        for fact in facts
        if fact.source == "anaf_financials" and fact.key in _FINANCIAL_KEYS and fact.value is not None and fact.as_of
    }


def _says_nothing(fact: Fact) -> bool:
    """A year has both a profit and a loss, and the one that did not happen is 0."""
    return fact.key in ("net_profit", "net_loss") and fact.value <= 0


def _counted(noun: str, number: int, lang: Lang) -> str:
    """The noun as it stands after this number: Romanian says "19 salariați" but "20 de salariați".

    Without a noun, only the word that the number needs before it, if any.
    """
    if lang == "ro" and number and not 1 <= number % 100 <= 19:
        return f"de {noun}".rstrip()
    return noun


def _shown(fact: Fact, lang: Lang) -> str:
    """A balance sheet value with its unit and year."""
    unit = "lei"
    if fact.key == "employees":
        unit = TEXTS[lang]["employee" if fact.value == 1 else "employees"]
        unit = _counted(unit, fact.value, lang)
    return f"{format_amount(fact.value, lang)} {unit} ({fact.as_of.year})"


# --- Asking Claude ---

_LANGUAGES: dict[Lang, str] = {"ro": "Romanian", "en": "English"}

_SYSTEM = """\
You describe the balance sheet figures of one company in 1 to 4 short sentences. You get the figures as JSON: each has \
an id, a key, a year and a value. Say what the newest figures are and how they changed.

Never write a figure or a year. Write a placeholder, which is the id in braces, such as \
{{anaf_financials.net_revenue.2024}}. It is replaced by the value with its unit and year, such as \
"1,234 lei (2024)" or "12 employees (2024)", so do not write units either.

Use only these words, with correct diacritics, a comma or semicolon where needed, and one full stop at the end:
- names of figures: {nouns}
- for a rise: {rise}
- for a fall: {fall}
- for a value below 0: {negative}
- other words: {other}

Rules:
- Start with a capital letter.
- Name each figure before its placeholder. The employees are an average: {employees}
- A name of a figure is always followed by its own placeholder before the next name.
- A sentence with a word for a rise or a fall holds one such word and exactly two placeholders, of the same figure in \
two years, with the earlier one marked: {comparison}
- A placeholder is always a level, never the size of a change. After the word for a rise or a fall, the later figure \
follows only {later}. Never write {size}.
- A word for a value below 0 stands between the name of a figure and its placeholder, and all \
figures of that name in the sentence must be below 0.
- To name figures without comparing them, use a separate sentence.
- Leave out everything else: reasons, opinions, advice, sums and percentages."""

_EXAMPLES: dict[Lang, dict[str, str]] = {
    "en": {
        "employees": '"The company had an average of {anaf_financials.employees.2024}."',
        "later": '"to" or "at"',
        "size": '"an increase of"',
        "comparison": '"Net revenue rose from {anaf_financials.net_revenue.2023} '
        'to {anaf_financials.net_revenue.2024}."',
    },
    "ro": {
        "employees": '"Compania a avut în medie {anaf_financials.employees.2024}."',
        "later": '"la"',
        "size": '"o creștere de"',
        "comparison": '"Cifra de afaceri netă a crescut de la {anaf_financials.net_revenue.2023} '
        'la {anaf_financials.net_revenue.2024}."',
    },
}


class _Draft(BaseModel):
    sentences: list[str]


async def summarize(
    client: AsyncAnthropicBedrock, facts: Sequence[Fact], lang: Lang, problems: Sequence[str], *, model: str
) -> list[str]:
    """Ask Claude to describe the balance sheet figures. Return drafts with placeholders, for `verify`."""
    figures = [fact for fact in _financial_facts(facts).values() if not _says_nothing(fact)]
    if len(figures) < 2:
        raise TooFewFigures("there are too few figures to describe")
    words = VOCABULARY[lang]
    system = _SYSTEM.format(
        **{name: ", ".join(sorted(getattr(words, name))) for name in ("nouns", "rise", "fall", "negative", "other")},
        **_EXAMPLES[lang],
    )
    sent = [{"id": fact.id, "key": fact.key, "year": fact.as_of.year, "value": fact.value} for fact in figures]
    prompt = f"{json.dumps(sent)}\n\nWrite the sentences in {_LANGUAGES[lang]}."
    if problems:
        prompt += "\n\nThese earlier sentences were rejected. Avoid the same problems:\n" + "\n".join(problems)
    try:
        message = await client.messages.parse(
            model=model,
            max_tokens=_MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_format=_Draft,
            timeout=_TIMEOUT_SECONDS,
        )
    # Not only API errors: cut off output fails to parse, and expired AWS logins raise errors of their own.
    except Exception as error:
        raise SummaryUnavailable(f"the request failed: {type(error).__name__}") from None
    if message.stop_reason != "end_turn" or not message.parsed_output or not message.parsed_output.sentences:
        raise SummaryUnavailable(f"no complete answer, stop reason {message.stop_reason}")
    return message.parsed_output.sentences


# --- Verifying ---

_PLACEHOLDER = re.compile(r"\{([\w.]*)\}")


def _token_pattern(words: Vocabulary) -> re.Pattern:
    nouns = "|".join(sorted(words.nouns, key=len, reverse=True))
    return re.compile(rf"(?:\{{(?P<fact>[\w.]*)\}}|(?P<noun>{nouns})|(?P<word>[^ ,;]+))[,;]?(?: (?=.)|$)", re.DOTALL)


_TOKENS = {lang: _token_pattern(words) for lang, words in VOCABULARY.items()}


def _tokens(text: str, lang: Lang) -> tuple[list[tuple[str, str]], list[str]]:
    """Split a sentence into (kind, text) tokens. Also return the parts that are not allowed."""
    words = VOCABULARY[lang]
    allowed = words.other | words.rise | words.fall | words.negative
    if not text.endswith("."):
        return [], ["a sentence without a full stop at its end"]
    body, tokens, bad, position = text[:-1], [], [], 0
    while position < len(body):
        match = _TOKENS[lang].match(body, position)
        if not match:
            return tokens, [*bad, body[position:]]
        kind = match.lastgroup
        if kind == "word" and match["word"] not in allowed:
            bad.append(match["word"])
        tokens.append((kind, match[kind]))
        position = match.end()
    return tokens, bad


def _check_names(tokens: list[tuple[str, str]], facts: dict[str, Fact], words: Vocabulary) -> str | None:
    """Check that each figure stands after its own name, that each name has a figure, and what is called negative."""
    name, waiting = None, False
    # The keys of the figures whose name got a word for a value below 0, anywhere in the sentence.
    negative: set[str] = set()
    all_negative = all(facts[text].value < 0 for kind, text in tokens if kind == "fact")
    for kind, text in tokens:
        if kind == "noun":
            if waiting:
                break
            name, waiting = words.nouns[text], True
        elif kind == "fact":
            key = facts[text].key
            waiting = False
            if key != name:
                return f"{{{text}}} must come right after its own name"
            if _says_nothing(facts[text]):
                return f"{{{text}}} is 0, so there is none to report"
        elif text in words.negative:
            # Between a name and its figure the word is about every figure up to the next name. Elsewhere, such as
            # before a name, it could be about any figure in the sentence.
            if not waiting and not all_negative:
                return f"'{text}' must stand between the name and the placeholder of a figure below 0"
            if name:
                negative.add(name)
    if waiting:
        return "each name of a figure needs its own placeholder before the next name"
    for kind, text in tokens:
        if kind == "fact" and facts[text].key in negative and facts[text].value >= 0:
            return f"{{{text}}} is not below 0"
    return None


def _check_comparison(tokens: list[tuple[str, str]], facts: dict[str, Fact], words: Vocabulary) -> str | None:
    """Check the words for a rise or a fall against the values and years."""
    used = [facts[text] for kind, text in tokens if kind == "fact"]
    plain = [text for kind, text in tokens if kind == "word"]
    changes = [word for word in plain if word in words.rise | words.fall]
    sequence = " ".join(text if kind == "word" else "|" for kind, text in tokens)
    if not changes:
        implied = f" {words.order} " in f" {sequence} "
        return f"'{words.order}' needs a word for a rise or a fall" if implied else None

    earlier, later = [], []
    for before, fact in zip(_texts_before_facts(tokens), used, strict=True):
        after_change = not set(changes).isdisjoint(before.split())
        later_markers = words.later_after_change if after_change else words.later
        if before.endswith(tuple(f" {marker}" for marker in words.earlier)):
            earlier.append(fact)
        elif before.endswith(tuple(f" {marker}" for marker in later_markers)):
            later.append(fact)
    if len(changes) != 1 or len(used) != 2 or len(earlier) != 1 or len(later) != 1 or earlier[0].key != later[0].key:
        return (
            "a rise or a fall needs one word for it and exactly two placeholders of the same figure, as its start and "
            "its end; a placeholder is never the size of the change"
        )
    old, new = earlier[0], later[0]
    if old.as_of >= new.as_of:
        return "the earlier year must be the starting point"
    if old.value == new.value or (new.value > old.value) != (changes[0] in words.rise):
        return f"'{changes[0]}' does not match the values"
    return None


def _texts_before_facts(tokens: list[tuple[str, str]]) -> list[str]:
    """For each placeholder, the words of the sentence before it."""
    result, before = [], ""
    for kind, text in tokens:
        if kind == "fact":
            result.append(before)
        before += f" {text}"
    return result


def verify(drafts: Sequence[str], facts: Sequence[Fact], lang: Lang) -> tuple[list[Sentence], list[str]]:
    """Return at most four finished sentences, and one problem for each rejected draft.

    A draft may use only the vocabulary of its language, so that it cannot say anything but what the figures are and
    whether they rose or fell, and that is checked against the facts. The problems can be given back to `summarize`.
    """
    known = _financial_facts(facts)
    kept, problems = [], []
    for draft in drafts:
        text = unicodedata.normalize("NFC", draft)
        ids = _PLACEHOLDER.findall(text)
        shown = _PLACEHOLDER.sub(lambda match: _shown(known[match[1]], lang) if match[1] in known else match[0], text)
        tokens, bad = _tokens(text.lower(), lang)
        if bad:
            problem = f"not allowed: {', '.join(bad)}"
        elif not ids:
            problem = "no placeholder"
        elif not text[0].isupper():
            problem = "it must start with a capital letter"
        elif unknown := [fact_id for fact_id in ids if fact_id not in known]:
            problem = f"unknown placeholder: {', '.join(unknown)}"
        elif len(shown) > _MAX_LENGTH:
            problem = f"longer than {_MAX_LENGTH} characters"
        else:
            words = VOCABULARY[lang]
            problem = _check_names(tokens, known, words) or _check_comparison(tokens, known, words)
        if problem:
            problems.append(f'"{text[:_MAX_LENGTH]}": {problem}')
        else:
            kept.append(Sentence(text=shown, fact_ids=list(dict.fromkeys(ids))))
    return kept[:_MAX_SENTENCES], problems


# --- Sentences written by code ---


def _sentence(lang: Lang, key: str, facts: Sequence[Fact] = (), **values: object) -> Sentence:
    return Sentence(text=TEXTS[lang][key].format(**values), fact_ids=[fact.id for fact in facts])


def _day(fact: Fact | None, lang: Lang) -> str | None:
    try:
        return format_date(date.fromisoformat(str(fact.value)), lang) if fact else None
    except ValueError:
        return None


def _flag_sentences(flag: Flag, facts: dict[str, Fact], lang: Lang) -> list[Sentence]:
    evidence = [facts[fact_id] for fact_id in flag.fact_ids]
    by_key = {fact.key: fact for fact in evidence}
    key = f"summary.{flag.code}"
    match flag.code:
        case "deregistered":
            by_source = {fact.source: [f for f in evidence if f.source == fact.source] for fact in evidence}
            return [
                _sentence(lang, key, shown, source=TEXTS[lang][f"name.{source}"]) for source, shown in by_source.items()
            ]
        case "inactive_anaf" if since := _day(by_key.get("inactive_since"), lang):
            return [_sentence(lang, f"{key}.since", evidence, inactive_since=since)]
        case "inactive_anaf":
            return [_sentence(lang, key, [by_key["inactive"]])]
        case "insolvency_status" | "dissolution_status":
            return [_sentence(lang, key, [fact], status=fact.value) for fact in evidence if fact.key == "status"]
        case "insolvency_case":
            count = by_key["own_insolvency_count"]
            newest = max((f for f in evidence if f.key == "case_date"), key=lambda f: str(f.value), default=None)
            if newest is None:
                return [_sentence(lang, key, [count], own_insolvency_count=count.value)]
            number = facts[newest.id.replace(".case_date.", ".case_number.")]
            values = {
                "own_insolvency_count": count.value,
                "case_number": number.value,
                "case_date": _day(newest, lang),
            }
            return [_sentence(lang, f"{key}.newest", [count, number, newest], **values)]
        case "similar_name_insolvency":
            return [_sentence(lang, key, evidence, unclear_insolvency_count=evidence[0].value)]
        case "negative_equity" | "net_loss":
            return [_sentence(lang, key, evidence, **{evidence[0].key: _shown(evidence[0], lang)})]
        case "revenue_drop":
            before, after = evidence
            return [_sentence(lang, key, evidence, before=_shown(before, lang), after=_shown(after, lang))]
        case "no_recent_balance_sheet" if evidence:
            return [_sentence(lang, f"{key}.year", evidence[:1], year=evidence[0].as_of.year)]
    return [_sentence(lang, key, evidence)]


def _other_statuses(facts: dict[str, Fact], flags: Sequence[Flag], lang: Lang) -> list[Sentence]:
    """Point to the registry statuses that no flag is about."""
    flagged = {fact_id for flag in flags for fact_id in flag.fact_ids}
    names = {
        fact.value: facts[name_id]
        for fact in facts.values()
        if fact.source == "registry" and fact.key == "status_code"
        if (name_id := fact.id.replace(".status_code.", ".status.")) in facts and name_id not in flagged
    }
    sentences = []
    operating = names.pop(_OPERATING, None)
    old = names.pop(_DEREGISTERED, None)
    if any(flag.code == "deregistered" for flag in flags):
        # Then only ANAF shows it as deregistered: the registry would not list it as operating too.
        if operating:
            sentences.append(_sentence(lang, "summary.operating", [operating], operating=operating.value))
    elif operating and old:
        values = {"operating": operating.value, "deregistered": old.value}
        sentences.append(_sentence(lang, "summary.moved", [operating, old], **values))
    elif old:
        names[_DEREGISTERED] = old
    if names:
        quoted = "; ".join(TEXTS[lang]["quoted"].format(text=fact.value) for fact in names.values())
        sentences.append(_sentence(lang, "summary.other_statuses", list(names.values()), statuses=quoted))
    return sentences


def _source_gaps(results: Sequence[SourceResult], lang: Lang, pending: Sequence[str]) -> list[Sentence]:
    """Name the sources that failed, gave no result, were checked only in part, or do not know the company."""
    checked = {result.source: result for result in results if result.status != "failed"}
    failed = [source for source in SOURCES if source not in checked and source not in pending]
    partial = [source for source in SOURCES if source in checked and checked[source].partial]
    sentences = [
        _sentence(lang, key, sources=", ".join(TEXTS[lang][f"source.{source}"] for source in sources))
        for key, sources in (("summary.failed", failed), ("summary.partial", partial))
        if sources
    ]
    for result in results:
        if result.source == "registry" and result.status == "not_found":
            if result.as_of:
                day = format_date(result.as_of, lang)
                sentences.append(_sentence(lang, "summary.not_in_registry.dated", date=day))
            else:
                sentences.append(_sentence(lang, "summary.not_in_registry"))
    return sentences


def _newest_figures(facts: dict[str, Fact], lang: Lang) -> list[Sentence]:
    figures = _financial_facts(list(facts.values())).values()
    newest = max((fact.as_of for fact in figures), default=None)
    by_key = {fact.key: fact for fact in figures if fact.as_of == newest and not _says_nothing(fact)}
    return [
        _sentence(lang, f"financial.{key}", [by_key[key]], value=_shown(by_key[key], lang))
        for key in _FINANCIAL_KEYS
        if key in by_key
    ]


def _unchecked_sentence(years: Sequence[int], lang: Lang) -> Sentence:
    """Name the older years that could not be checked, as balance sheets: "the years" alone is unclear here."""
    runs = [str(first) if first == last else f"{first}–{last}" for first, last in year_runs(years)]
    named = runs[-1]
    if len(runs) > 1:
        named = f"{', '.join(runs[:-1])}{TEXTS[lang]['summary.unchecked.and']}{named}"
    return _sentence(lang, "summary.unchecked.one" if len(years) == 1 else "summary.unchecked", years=named)


def _history(results: Sequence[SourceResult], lang: Lang) -> list[Sentence]:
    """What the balance sheets of all the years show. A report from before the older years has no such sentence.

    The count of losses and the highest value are left out where a year that could not be checked could change them. The
    revenue sentence names the years it compares, which need not be the company's first and last.
    """
    result = next((result for result in results if result.source == "anaf_financials"), None)
    if result is None or (older := result.older) is None:
        return []
    facts = [fact for fact in [*older.facts, *result.facts] if fact.value is not None and fact.as_of]
    years = sorted({fact.as_of.year for fact in facts})
    revenue = {fact.as_of.year: fact for fact in facts if fact.key == "net_revenue"}
    # The balance sheets that say whether there was a loss, and those with one.
    results_known = sorted((fact for fact in facts if fact.key == "net_loss"), key=lambda fact: fact.as_of)
    losses = [fact for fact in results_known if fact.value > 0]
    # Which of the newest years failed is not known.
    live_checked = result.status != "failed" and not result.partial
    sentences = []
    if len(years) >= _HISTORY_YEARS:
        ends = sorted(revenue)
        if len(ends) > 1 and any(fact.value for fact in revenue.values()):
            first, last = revenue[ends[0]], revenue[ends[-1]]
            stated, highest = [first, last], ""
            span = range(ends[0], ends[-1] + 1)
            if live_checked and all(year in revenue for year in span):
                # Of equal values, the newest.
                top = max((revenue[year] for year in span), key=lambda fact: (fact.value, fact.as_of))
                highest = TEXTS[lang]["summary.revenue.highest"].format(year=top.as_of.year)
                stated += [top] if top not in stated else []
            change = "rose" if last.value > first.value else "fell" if last.value < first.value else "same"
            values = {"first": _shown(first, lang), "last": _shown(last, lang), "highest": highest}
            # "0 lei in both years" alone would hide the revenue in between.
            if highest or first.value or last.value:
                sentences.append(_sentence(lang, f"summary.revenue.{change}", stated, **values))
        counted = len(results_known)
        if (
            counted >= _HISTORY_YEARS
            and live_checked
            and not any(years[0] <= year <= years[-1] for year in older.missing)
        ):
            key = "summary.losses" if len(losses) > 1 else f"summary.losses.{'one' if losses else 'none'}"
            # The number with what joins it to its noun: "18", or "20 de" in Romanian.
            total = _counted("", counted, lang)
            values = {"losses": len(losses), "total": f"{counted} {total}".strip()}
            sentences.append(_sentence(lang, key, losses, **values))
    if older.missing:
        sentences.append(_unchecked_sentence(older.missing, lang))
    return sentences


def template_summary(
    results: Sequence[SourceResult],
    flags: Sequence[Flag],
    lang: Lang,
    financial: Sequence[Sentence] = (),
    pending: Sequence[str] = (),
) -> list[Sentence]:
    """Return the whole summary: what code says about flags, statuses and sources, then the figures.

    `financial` are the sentences that `verify` kept. One that says no more than the figures a flag sentence already
    gave is left out. If none is left, code writes the newest figures, leaving out the same ones. The history of the
    figures comes last. A source in `pending` is still being checked: it has not failed, and without it nothing is
    said about there being no flags.
    """
    facts = facts_by_id(results)
    sentences = [sentence for flag in flags for sentence in _flag_sentences(flag, facts, lang)]
    if not flags and not pending and any(result.status != "failed" for result in results):
        sentences.append(_sentence(lang, "summary.no_flags.gaps" if has_gaps(results) else "summary.no_flags"))
    sentences += _other_statuses(facts, flags, lang)
    sentences += _source_gaps(results, lang, pending)
    stated = {fact_id for flag in flags if flag.code in _FLAGS_WITH_FIGURES for fact_id in flag.fact_ids}

    def unsaid(figures: Sequence[Sentence]) -> list[Sentence]:
        return [sentence for sentence in figures if not set(sentence.fact_ids) <= stated]

    return sentences + (unsaid(financial) or unsaid(_newest_figures(facts, lang))) + _history(results, lang)
