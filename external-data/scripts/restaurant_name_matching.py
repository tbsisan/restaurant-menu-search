"""Compare restaurant names. The score measures the name only, not branch identity."""

from dataclasses import dataclass
from functools import cache
from html import unescape
import json
import math
from pathlib import Path
import re
import unicodedata


FREQUENCIES = Path(__file__).resolve().parents[1] / "derived/restaurant-name-frequencies.json"
FILLERS = {"the", "and", "of"}
DIGIT_WORDS = dict(zip("zero one two three four five six seven eight nine".split(), "0123456789"))
DESCRIPTORS = frozenset("""
    bar grill restaurant restaurants ristorante hall club cafe bakery kitchen lounge deli food dining family
    pizza pizzeria house pub coffee coffeehouse steakhouse shop store eatery bistro mexican seafood market
""".split())
NAME_THRESHOLD = 0.50
DOTTED_INITIALS = re.compile(r"(?<!\w)(?:[a-z]\.[ \t]*)+[a-z](?!\w)(?:\.(?=['’‘]s\b))?")


def name_words(value):
    value = unescape(value or "").casefold().replace("&", " and ")
    # Collapse interior dots in initials before stripping possessives (B.C.'s).
    # A period between ordinary words, or between an initialism and the next
    # word (e.g. T.G.I.Fridays), still separates tokens.
    value = DOTTED_INITIALS.sub(lambda m: ''.join(c for c in m[0] if c.isalpha()), value)
    value = unicodedata.normalize("NFKD", value.translate(str.maketrans("", "", "'’‘")))
    return tuple(re.findall(r"[^\W_]+", "".join(c for c in value if not unicodedata.combining(c))))


@cache
def _frequencies():
    return json.loads(FREQUENCIES.read_text())


def word_frequency(token):
    stats = _frequencies()
    return stats["compound_counts"].get(token, stats["word_counts"].get(token, 0))


def rare_local_name_word(name, city, max_listings):
    """Return the least frequent attested distinctive word and its local count."""
    excluded = DESCRIPTORS | FILLERS | set(name_words(city))
    local = _frequencies()["word_counts"]
    counts = [(local[w], w) for w in name_words(name)
              if w in local and len(w) >= 3 and w.isalpha() and w not in excluded
              and word_frequency(w) <= max_listings]
    count, word = min(counts, default=(0, ""))
    return word, count


@dataclass(frozen=True)
class NameComparison:
    agreement: float
    exact: bool = False
    compound: str = ""
    anchor: str = ""
    typo: tuple[str, str] = ()
    rarity_word: str = ""

    @property
    def score(self):
        """Name evidence: agreement scaled by the information in its rarest shared word."""
        if not self.rarity_word:
            return self.agreement / 2
        # Normalize inverse document frequency to [0, 1]. Unseen words receive the
        # same finite support as singletons. Keep half the score for text agreement.
        count = max(1, word_frequency(self.rarity_word))
        rarity = 1 - math.log1p(count) / math.log1p(_frequencies()["local_listings"])
        return self.agreement * (1 + rarity) / 2

    @property
    def matches(self):
        # Existing discovery gates ask whether the names textually correspond.
        return self.agreement >= NAME_THRESHOLD


def _one_letter_edit(a, b):
    """Levenshtein distance exactly one for two different words."""
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    first = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), len(a))
    if len(a) == len(b):
        return first < len(a) and a[first + 1:] == b[first + 1:]
    return a[first:] == b[first + 1:]


def _compare(left, right, city_words, compound=""):
    # Align a spelled-out digit only when the other name actually uses that
    # numeral. Other comparisons keep the spelling and its corpus frequency.
    def terms(words, other):
        aliases = {word: digit for word, digit in DIGIT_WORDS.items() if digit in other}
        return tuple(aliases.get(t, t) for t in words if t not in FILLERS)

    a, b = terms(left, right), terms(right, left)
    if not a or not b:
        return NameComparison(0)
    words = (t for t in set(a).intersection(b) if len(t) >= 3 and t.isalpha() and t not in city_words)
    rarity_word = min(words, key=lambda t: (word_frequency(t), t), default="")
    if a == b:
        return NameComparison(1, exact=True, compound=compound, rarity_word=rarity_word)
    stats = _frequencies()
    rare_cutoff = stats["local_listings"] * .01

    def distinctive(t):
        return t not in DESCRIPTORS and t not in city_words and 0 < word_frequency(t) < rare_cutoff

    def anchor_for(words):
        return min((t for t in words if len(t) >= 3 and distinctive(t)), key=word_frequency, default="")

    anchor = anchor_for(a)
    if anchor != anchor_for(b):
        anchor = ""

    def weights(words):
        result = {}
        for i, t in enumerate(words):
            if t in result:
                continue
            weight = 1 / math.sqrt((word_frequency(t) + 5) * (i + 1))
            if i and t in DESCRIPTORS:
                weight *= .25
            result[t] = weight * (1.5 if t == anchor else 1)
        return result

    aw, bw = weights(a), weights(b)
    shared = aw.keys() & bw.keys()
    overlap = len(shared) / min(len(aw), len(bw))
    denominator = sum(aw.values()) + sum(bw.values())
    weighted = 2 * sum(min(aw[t], bw[t]) for t in sorted(shared)) / denominator

    # A compound already received its single token contribution. It cannot
    # generate a second bonus from either its parts or its neighboring word.
    bigrams = set(zip(a, a[1:])) & set(zip(b, b[1:]))
    bigram_bonus = .05 * max((sum(distinctive(t) for t in pair)
                              for pair in bigrams if compound not in pair), default=0)

    # One near-spelling may support an exact shared term. An unattested
    # spelling is common for a typo, but at least one side must be attested.
    def typo_candidate(t):
        return (len(t) >= 5 and t.isalpha() and t not in DESCRIPTORS and t not in city_words
                and word_frequency(t) < rare_cutoff)

    only_spelling_differs = len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1
    typo_bonus, typo = 0, ()
    if shared:
        for x in sorted(aw.keys() - shared):
            for y in sorted(bw.keys() - shared):
                if (typo_candidate(x) and typo_candidate(y) and (word_frequency(x) or word_frequency(y))
                        and _one_letter_edit(x, y)):
                    weight_share = 2 * min(aw[x], bw[y]) / denominator
                    bonus = min(.10, weight_share)
                    if only_spelling_differs:
                        # The edit distance is exactly one here. A longer
                        # near-identical word keeps more of its exact-match weight.
                        similarity = 1 - 1 / max(len(x), len(y))
                        bonus = max(bonus, weight_share * similarity ** 3)
                    if (bonus, sorted((x, y))) > (typo_bonus, sorted(typo)):
                        typo_bonus, typo = bonus, (x, y)
    if (typo and only_spelling_differs and len(typo[0]) != len(typo[1])
            and typo[0][0] == typo[1][0] and typo[0][-1] == typo[1][-1]):
        # The overlap component otherwise discards the entire edited word,
        # even in "Magdaleno Ristorante" / "Magadaleno Ristorante".
        spelling = 1 - 1 / max(map(len, typo))
        overlap = min(1, overlap + spelling ** 3 / min(len(aw), len(bw)))
    score = (overlap + 2 * min(1, weighted + bigram_bonus + typo_bonus)) / 3
    return NameComparison(score, compound=compound, anchor=anchor, typo=typo, rarity_word=rarity_word)


def compare_names(left, right, city=""):
    """Align at most one adjacent split against a literal token in the other name."""
    left, right = name_words(left), name_words(right)
    city_words = set(name_words(city))
    baseline = _compare(left, right, city_words)
    if baseline.exact:
        return baseline
    aligned = []
    for words, other, reverse in ((left, right, False), (right, left, True)):
        for i, (x, y) in enumerate(zip(words, words[1:])):
            combined = x + y
            if combined not in other:
                continue
            merged = words[:i] + (combined,) + words[i + 2:]
            a, b = (other, merged) if reverse else (merged, other)
            aligned.append(_compare(a, b, city_words, combined))
    return max([baseline, *aligned], key=lambda r: (r.exact, r.agreement, r.compound))
