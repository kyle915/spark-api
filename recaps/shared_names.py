"""Which product a written name means when two product lines share the name.

A brand can sell a "Peach" in two of its lines. Spark reads many products from
words: a ticked "Line — Product" label, a "Units sold: <product>" field, a
column in a file. Every such place asks here, so they all give one answer:

1. The words name the line: that line's product, however the dash, spacing or
   capitals are written.
2. They do not: the facts on that one recap, its form and its booking decide,
   and only when they leave exactly one line.
3. Still open: no product. Never the oldest one, and never a guess. Each place
   then treats the name as it treats any product it does not know.

Only names that two or more lines of one brand share are decided here. Every
other name is read by the caller as it always was. A product entered twice in
one line is not a shared name.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import re

from recaps.catalog_hygiene import is_placeholder_sku_name
from recaps.comment_insights import normalise

_DECIMAL_RE = re.compile(r"(?<=\d)[.,](?=\d)")
# Ids that stand for "this name, line not known". Below -1, which the
# scorecard's label matcher already uses.
_FIRST_UNDECIDED_ID = -2


def _words(text) -> str:
    """``text`` as lower-case words. "7.5mg" and "75mg" stay two names."""
    return normalise(_DECIMAL_RE.sub("p", str(text or "")))


def _has(text: str, phrase: str) -> bool:
    return bool(phrase) and f" {phrase} " in f" {text} "


def _without(text: str, phrase: str) -> set[str]:
    """What is left of ``text`` once ``phrase`` is taken out of it, from either
    end; nothing when it is not in there. "LagoonFizz" counts as "Lagoon Fizz"."""
    if not phrase:
        return set()
    if _has(text, phrase):
        padded, needle = f" {text} ", f" {phrase} "
        first = padded.partition(needle)
        last = padded.rpartition(needle)
        return {
            " ".join(f"{before} {after}".split())
            for before, _needle, after in (first, last)
        }
    words = text.split()
    joined = phrase.replace(" ", "")
    if joined in words:
        words.remove(joined)
        return {" ".join(words)}
    return set()


def _at_the_dash(label: str | None) -> list[tuple[str, str]]:
    """The words before and after each " — " of a label, which is how Spark
    writes a line and its product."""
    from events.event_confirmations import PRODUCT_CATEGORY_SEPARATOR

    parts = str(label or "").split(PRODUCT_CATEGORY_SEPARATOR)
    return [
        (_words(" ".join(parts[:cut])), _words(" ".join(parts[cut:])))
        for cut in range(1, len(parts))
    ]


def _only(lines: Iterable[str]) -> str | None:
    found = set(lines)
    return next(iter(found)) if len(found) == 1 else None


@dataclass(frozen=True)
class Written:
    """What a label says: a product name and, when it names one, the line."""

    name: str
    line: str | None
    # It names a line that has no such product: another line of the brand, or
    # one that Spark does not know (renamed, or left without products).
    wrong_line: bool = False


class SharedNames:
    """The names that two or more product lines of one brand have in common.

    ``products`` are ``(product id, name, line name)`` rows, oldest first, the
    archived ones too: old recaps still name them. False when no name is
    shared, which is what nearly every brand gives.
    """

    def __init__(self, products: Iterable[tuple[int, str | None, str | None]]) -> None:
        self._pids: dict[str, dict[str, list[int]]] = {}
        self._pair: dict[int, tuple[str, str]] = {}
        self._as_written: dict[str, str] = {}
        self._product_name: dict[int, str] = {}
        self._read: dict[str, Written | None] = {}
        for pid, name, line in products:
            key, line_key = _words(name), _words(line)
            # A line with only placeholders is still a line that a label can name.
            self._as_written.setdefault(line_key, " ".join((line or "").split()))
            if not key or is_placeholder_sku_name(name):
                continue
            self._product_name[pid] = " ".join((name or "").split())
            self._pair[pid] = (key, line_key)
            self._pids.setdefault(key, {}).setdefault(line_key, []).append(pid)
        self._lines = {
            name: frozenset(by_line)
            for name, by_line in self._pids.items()
            if len(by_line) > 1
        }
        # People drop the "The" of a line called "The …", unless another line
        # is called just that.
        self._spellings = {
            line: (line, short)
            if (short := line.removeprefix("the ")) not in self._as_written
            else (line,)
            for line in self._as_written
        }
        self._undecided = {
            name: _FIRST_UNDECIDED_ID - place
            for place, name in enumerate(sorted(self._lines))
        }

    @classmethod
    def for_tenant(cls, tenant_id: int | None) -> SharedNames:
        return cls(brand_products(tenant_id) if tenant_id else ())

    def __bool__(self) -> bool:
        return bool(self._lines)

    def __contains__(self, name: str) -> bool:
        return name in self._lines

    def shared_name(self, product_id: int | None) -> str | None:
        """The name of a product, when another line has it too."""
        name = self._pair.get(product_id or 0, ("", ""))[0]
        return name if name in self._lines else None

    def pair(self, product_id: int) -> tuple[str, str] | None:
        return self._pair.get(product_id)

    def line_of(self, product_id: int) -> str | None:
        return self._pair.get(product_id, (None, None))[1]

    def lines(self, name: str) -> frozenset[str]:
        return self._lines.get(name, frozenset())

    def only_line(self, name: str) -> str | None:
        """The line of a name that is not shared."""
        return _only(self._pids.get(name, ()))

    def product_ids(self, name: str, line: str | None) -> list[int]:
        """The products of that name in that line, oldest first."""
        if line is None:
            return []
        return list(self._pids.get(name, {}).get(line, ()))

    def undecided_id(self, name: str) -> int:
        return self._undecided[name]

    def undecided_ids(self) -> frozenset[int]:
        return frozenset(self._undecided.values())

    def unsure_beside(self, product_ids: Iterable[int]) -> frozenset[int]:
        """The products that a "line not known" id among these could be."""
        here = set(product_ids)
        named = {name for name, pid in self._undecided.items() if pid in here}
        if not named:
            return frozenset()
        return frozenset(pid for pid, (name, _line) in self._pair.items() if name in named)

    def sold_beside(self, sold: Iterable[int], sampled: Iterable[int]) -> set[int]:
        """The sold ids of a recap that stand for a product of their own there.
        A "line not known" id does not when a product it could be was sampled
        there: it is one of those, so it gets no share of the samples."""
        there = set(sampled)
        return {pid for pid in sold if not self.unsure_beside((pid,)) & there}

    def option_keys(self) -> set[str]:
        """The catalog as ``product_choice_fields`` looks options up in it."""
        from events.event_confirmations import PRODUCT_CATEGORY_SEPARATOR

        keys: set[str] = set()
        for pid, (_name, line_key) in self._pair.items():
            name, line = self._product_name[pid], self._as_written[line_key]
            keys.add(name.lower())
            if line:
                keys.add(f"{line}{PRODUCT_CATEGORY_SEPARATOR}{name}".lower())
        return keys

    def label(self, product_id: int, name: str | None = None) -> str:
        """``name``, with its line in front when another line has it too."""
        from events.event_confirmations import PRODUCT_CATEGORY_SEPARATOR

        shown = name or self._product_name.get(product_id, "")
        if self.shared_name(product_id) is None:
            return shown
        line = self._as_written[self._pair[product_id][1]]
        return f"{line}{PRODUCT_CATEGORY_SEPARATOR}{shown}" if line else shown

    def read(self, label: str | None) -> Written | None:
        """The catalog name a label spells in full, with or without a line.
        None when it spells none. An unshared name comes with its only line."""
        label = str(label or "")
        if label not in self._read:
            self._read[label] = (
                self._as_spark_writes(label)
                or self._spelled(_words(label))
                or self._of_an_unknown_line(label)
            )
        return self._read[label]

    def _as_spark_writes(self, label: str) -> Written | None:
        """A label in Spark's own form, "Line — Product", read at its dash. Its
        words alone can fit two products: "Red — Berry Mix", "Red Berry — Mix"."""
        for line, name in _at_the_dash(label):
            if line in self._pids.get(name, ()):
                return Written(name, line)
        return None

    def _of_an_unknown_line(self, label: str) -> Written | None:
        """"Old Line — Product", when the brand has no line called just that."""
        for line, name in _at_the_dash(label):
            if line and name in self._pids:
                return self._in_longer_words(label, name)
        return None

    def labelled(self, label: str | None) -> list[int]:
        """The products that "Line — Product" is the full label of, oldest
        first, whether or not another line has the name too. A sold line keeps
        its product line after the other product was renamed."""
        written = self._as_spark_writes(str(label or ""))
        return self.product_ids(written.name, written.line) if written else []

    def _spelled(self, text: str) -> Written | None:
        by_line = self._pids.get(text)
        if by_line is not None:
            return Written(text, _only(by_line))
        found = {
            (len(line), line, rest)
            for line in self._as_written
            for rest in self._beside(text, line)
            if rest in self._pids
        }
        if not found:
            return None
        # "Red Berry — Mix" is the Mix of Red Berry, not the Berry Mix of Red.
        _length, line, name = max(found)
        if line not in self._pids[name]:
            return Written(name, None, wrong_line=True)
        return Written(name, line)

    def _beside(self, text: str, line: str) -> set[str]:
        """What ``text`` says besides the line, for each way to write it."""
        return next(filter(None, (_without(text, way) for way in self._spellings[line])), set())

    def written_line(self, label: str | None, name: str) -> Written:
        """The line a label names next to ``name``, in any wording."""
        spelled = self.read(label)
        if spelled is not None and spelled.name == name:
            return spelled
        return self._in_longer_words(label, name)

    def _in_longer_words(self, label: str | None, name: str) -> Written:
        text = _words(label)
        named = {
            line
            for line in self._as_written
            for rest in self._beside(text, line)
            if _has(rest, name) or not _has(text, name)
        }
        # "Lagoon Fizz" inside "Lagoon Fizz Zero" is not a second line.
        named = {
            line
            for line in named
            if not any(line != other and _has(other, line) for other in named)
        }
        line = _only(named & self.lines(name))
        elsewhere = bool(named) or any(
            before and not _has(before, name) and _has(after, name)
            for before, after in _at_the_dash(label)
        )
        return Written(name, line, wrong_line=elsewhere and line is None)

    def line_beside(self, text: str | None, name: str) -> str | None:
        """The one line written right next to ``name`` in free text, where a
        line named further on may be about something else."""
        words = _words(text)
        return _only(
            line
            for line in self.lines(name)
            for way in self._spellings[line]
            if way and (_has(words, f"{way} {name}") or _has(words, f"{name} {way}"))
        )


def catalog_products(
    names: SharedNames, on_sale: Iterable[int], label: str | None
) -> list[int] | None:
    """The products a label means where there is no recap to ask, oldest first.
    ``on_sale`` are the products that are not archived: a line that no longer
    sells the name is not an option. None when the name is not a shared one."""
    written = names.read(label) if names else None
    if written is None or written.name not in names:
        return None
    line = written.line
    if line is None and not written.wrong_line:
        sold = set(on_sale)
        line = _only(
            each
            for each in names.lines(written.name)
            if sold.intersection(names.product_ids(written.name, each))
        )
    return names.product_ids(written.name, line)


def held_product[T](held: Mapping[int, T], product_ids: Iterable[int]) -> T | None:
    """The one of these products a page holds, by id. Where a line has the
    product twice it is the last one held, as in the pages' lookups by name."""
    wanted = set(product_ids)
    found = [row for pid, row in held.items() if pid in wanted]
    return found[-1] if found else None


def brand_products(tenant_id: int):
    """``(id, name, line name)`` of every product of a brand, oldest first."""
    from events.models import Product

    return (
        Product.objects.filter(tenant_id=tenant_id)
        .order_by("id")
        .values_list("id", "name", "product_type__name")
    )


@dataclass
class _Facts:
    """What one recap, its form and its booking say, as (name, line) pairs."""

    form: set[str] = field(default_factory=set)
    sampled: set[tuple[str, str]] = field(default_factory=set)
    booked: set[tuple[str, str]] = field(default_factory=set)


class RecapLines:
    """Decides a shared name from the recap it is written on.

    Recaps are keyed ``C<id>`` (custom) and ``L<id>`` (legacy). Their facts
    are read once for all of them, and only when a name needs them.
    """

    def __init__(
        self,
        names: SharedNames,
        custom_ids: Iterable[int] = (),
        legacy_ids: Iterable[int] = (),
    ) -> None:
        self.names = names
        self._custom_ids = custom_ids
        self._legacy_ids = legacy_ids
        self._facts: dict[str, _Facts] | None = None

    def products(self, label: str | None, recap: str) -> list[int] | None:
        """The products a label on this recap means, oldest first: more than
        one only when the line has it twice, none when the line stays open.
        None when the label is not about a shared name."""
        if not self.names:
            return None
        written = self.names.read(label)
        if written is None or written.name not in self.names:
            return None
        return self.names.product_ids(written.name, self.settle(written, recap))

    def right_product(self, label: str | None, found: int, recap: str = "") -> int | None:
        """``found``, a product that some looser match gave for ``label``, or
        the one of the same name in the line that is meant. None when the
        line stays open."""
        name = self.names.shared_name(found)
        if name is None:
            return found
        line = self.settle(self.names.written_line(label, name), recap)
        in_line = self.names.product_ids(name, line)
        if found in in_line:
            return found
        return in_line[0] if in_line else None

    def settle(self, written: Written, recap: str) -> str | None:
        """The line that was written, else the one the recap's facts leave."""
        if written.line is not None or written.wrong_line:
            return written.line
        return self.line(written.name, recap)

    def line(self, name: str, recap: str) -> str | None:
        """The one line that ``name`` can be on this recap, else None."""
        if self._facts is None:
            self._facts = self._load()
        facts = self._facts.get(recap)
        if facts is None:
            return None
        there = {line for sampled, line in facts.sampled if sampled == name}
        if there:
            return _only(there)
        lines = left = self.names.lines(name)
        for fact in (
            facts.form,
            {line for booked, line in facts.booked if booked == name},
            {line for _name, line in facts.sampled or facts.booked},
        ):
            if fact & lines:
                left = left & fact
        return _only(left)

    def _load(self) -> dict[str, _Facts]:
        facts: dict[str, _Facts] = {}
        by_request: dict[int, list[_Facts]] = {}
        custom_ids, legacy_ids = list(self._custom_ids), list(self._legacy_ids)
        if custom_ids:
            by_form: dict[int, list[_Facts]] = {}
            for recap_id, form_id, request_id in custom_recap_links(custom_ids):
                fact = facts[f"C{recap_id}"] = _Facts()
                if form_id:
                    by_form.setdefault(form_id, []).append(fact)
                if request_id:
                    by_request.setdefault(request_id, []).append(fact)
            for form_id, lines in form_lines(list(by_form)):
                for fact in by_form[form_id]:
                    fact.form.update(lines)
            for recap_id, product_id in custom_samples(custom_ids):
                self._note(facts, f"C{recap_id}", product_id)
            for recap_id, value in ticked_answers(custom_ids, list(by_form), self.names):
                for label in ticked_labels(value):
                    written = self.names.read(label)
                    fact = facts.get(f"C{recap_id}")
                    if fact is not None and written is not None and written.line is not None:
                        fact.sampled.add((written.name, written.line))
        if legacy_ids:
            for recap_id, request_id in legacy_recap_links(legacy_ids):
                fact = facts[f"L{recap_id}"] = _Facts()
                if request_id:
                    by_request.setdefault(request_id, []).append(fact)
            for recap_id, product_id in legacy_samples(legacy_ids):
                self._note(facts, f"L{recap_id}", product_id)
        if by_request:
            for request_id, product_id in booked_products(list(by_request)):
                pair = self.names.pair(product_id)
                if pair is not None:
                    for fact in by_request[request_id]:
                        fact.booked.add(pair)
        return facts

    def _note(self, facts: dict[str, _Facts], recap: str, product_id: int) -> None:
        pair = self.names.pair(product_id)
        if pair is not None and recap in facts:
            facts[recap].sampled.add(pair)


# ─── the facts, one query each ──────────────────────────────────────


def custom_recap_links(custom_ids: list[int]):
    """``(recap id, form id, request id)``."""
    from recaps.models import CustomRecap

    return CustomRecap.objects.filter(id__in=custom_ids).values_list(
        "id", "custom_recap_template_id", "event__request_id"
    )


def legacy_recap_links(legacy_ids: list[int]):
    """``(recap id, request id)``."""
    from recaps.models import Recap

    return Recap.objects.filter(id__in=legacy_ids).values_list("id", "event__request_id")


def form_layouts(form_ids: list[int]):
    """``(form id, layout)``."""
    from recaps.models import CustomRecapTemplate

    return CustomRecapTemplate.objects.filter(id__in=form_ids).values_list("id", "layout")


def form_lines(form_ids: list[int]) -> list[tuple[int, set[str]]]:
    """The product lines each form offers, for the forms that name them."""
    from recaps.products_sampled import PRODUCTS_SAMPLED_TYPES_KEY

    out: list[tuple[int, set[str]]] = []
    for form_id, layout in form_layouts(form_ids):
        named = layout.get(PRODUCTS_SAMPLED_TYPES_KEY) if isinstance(layout, dict) else None
        if isinstance(named, list):
            out.append((form_id, {_words(line) for line in named if _words(line)}))
    return out


def custom_samples(custom_ids: list[int]):
    """``(recap id, product id)`` of the samples logged by product."""
    from recaps.models import CustomRecapProductSample

    return CustomRecapProductSample.objects.filter(
        custom_recap_id__in=custom_ids, quantity__gt=0
    ).values_list("custom_recap_id", "product_id")


def legacy_samples(legacy_ids: list[int]):
    """``(recap id, product id)`` of the samples logged by product."""
    from recaps.models import ProductSamples

    return ProductSamples.objects.filter(
        recap_id__in=legacy_ids, quantity__gt=0
    ).values_list("recap_id", "product_id")


def booked_products(request_ids: list[int]):
    """``(request id, product id)`` of the products a request booked."""
    from events.models import RequestProduct

    return RequestProduct.objects.filter(
        request_id__in=request_ids, product_id__isnull=False
    ).values_list("request_id", "product_id")


def form_fields(form_ids: list[int]):
    """``(field id, name, type name, options)`` of the forms' fields."""
    from recaps.models import CustomField

    return CustomField.objects.filter(custom_recap_template_id__in=form_ids).values_list(
        "id", "name", "custom_field_type__name", "options"
    )


def answers_to(custom_ids: list[int], field_ids: list[int]):
    """``(recap id, value)`` of the recaps' answers to these fields."""
    from recaps.models import CustomFieldValue

    return CustomFieldValue.objects.filter(
        custom_recap_id__in=custom_ids, custom_field_id__in=field_ids
    ).values_list("custom_recap_id", "value")


def ticked_answers(custom_ids: list[int], form_ids: list[int], names: SharedNames):
    """The answers that say which products were sampled."""
    from recaps.sku_scorecard import _is_sampled_sku_field

    keys = names.option_keys()
    field_ids = [
        field_id
        for field_id, name, type_name, options in form_fields(form_ids)
        if _is_sampled_sku_field(name or "", type_name, options, keys)
    ]
    return answers_to(custom_ids, field_ids) if field_ids else ()


def ticked_labels(value: str | None) -> list[str]:
    from recaps.sku_scorecard import _sampled_labels

    return _sampled_labels(value)
