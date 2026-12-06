"""Bounded numerical provenance checks against successful executed evidence.

This checks consistency with observed results, not whether SQL answered the
right business question. Printed Python text and arbitrary string cells are
not independent numerical evidence.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation, localcontext
from itertools import islice
from typing import Final

from app.sql_filters import NumericFilter

MAX_ANSWER_CHARS: Final = 20_000
MAX_NUMERIC_CLAIMS: Final = 200
MAX_EVIDENCE_CELLS: Final = 20_000
MAX_TOKEN_CHARS: Final = 64
MIN_ROUNDING_PLACES: Final = 2
DECIMAL_PRECISION: Final = 64
MAX_NUMBER_EXPONENT: Final = 30
MAX_FILTER_MENTIONS: Final = 32
NUMERICAL_TOLERANCE: Final = Decimal("0.000001")
# Wider than any distance at which a value can match a claim: the tolerance, or
# half a unit in the last of at least `MIN_ROUNDING_PLACES` decimal places.
MATCH_WINDOW: Final = Decimal("0.01")
PERCENT_SCALE: Final = Decimal(100)
# A number, perhaps with a scale ("5k") or written in percentage points ("1.18pp").
NUMBER: Final = re.compile(
    r"(?<![\w.])(?P<value>[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
    r"(?:[eE][+-]?\d+)?)(?P<scale>[kKmMbB])?(?P<points>pp|pts?)?(?![\w])"
)
CURRENCIES: Final = "USD|EUR|GBP|CAD|AUD|NZD|JPY|INR|BDT|CHF|CNY|HKD|SGD|AED|SAR|KRW"
CURRENCY_ADJACENCY: Final = re.compile(
    rf"\b(?:{CURRENCIES})(?=[+-]?(?:\d|\.\d))|(?<=\d)(?:{CURRENCIES})\b", re.IGNORECASE
)
NUMERIC_UNDERSCORE: Final = re.compile(r"(?<=\d)_(?=\d)")
# Every currency symbol in Unicode's Basic Multilingual Plane (category Sc).
CURRENCY_SYMBOLS: Final = (
    "$\u00a2\u00a3\u00a4\u00a5\u058f\u060b\u07fe\u07ff\u09f2\u09f3\u09fb\u0af1\u0bf9\u0e3f"
    "\u17db\u20a0\u20a1\u20a2\u20a3\u20a4\u20a5\u20a6\u20a7\u20a8\u20a9\u20aa\u20ab\u20ac"
    "\u20ad\u20ae\u20af\u20b0\u20b1\u20b2\u20b3\u20b4\u20b5\u20b6\u20b7\u20b8\u20b9\u20ba"
    "\u20bb\u20bc\u20bd\u20be\u20bf\u20c0\ua838\ufdfc\ufe69\uff04\uffe0\uffe1\uffe5\uffe6"
)
# A currency before an amount: a symbol, perhaps with a country's letters (US$), or a code.
CURRENCY: Final = rf"(?:[A-Z]{{0,2}}[{re.escape(CURRENCY_SYMBOLS)}]|(?:{CURRENCIES}))"
# The fullwidth "+"; and the Unicode minus sign, its superscript and heavy forms,
# the small and fullwidth forms of "-", the hyphen, the non-breaking hyphen and
# the figure dash, which all read as "-".
SIGNS: Final = str.maketrans("\uff0b\u2212\u207b\u2796\ufe63\uff0d\u2010\u2011\u2012", "+--------")
PLUS_MINUS: Final = re.compile(r"\+/-")
SHORT_PLUS_MINUS: Final = re.compile(r"\+-")
# Markdown emphasis. A run of "*" or "_" opens emphasis where a word can
# start: not after a letter, a digit or the end of an amount ("**-$5**", "_300_",
# "South\u2014**-5%**", "North:**-5%**"). An underscore that is not inside a word
# or a number ("unit_price", "1_000") is emphasis too.
OPENING_EMPHASIS: Final = re.compile(r"(?<![^\W_])(?<![%)\]}\u00b0*_])[*_]+(?=[^\s*_])")
EMPHASIS_UNDERSCORE: Final = re.compile(r"(?<![^\W_])_+|_+(?![^\W_])")
# A sign starts an amount only where an amount can start: never after a
# letter, a digit, a dot, a slash, a hyphen, a percent sign, a closing bracket,
# a degree sign or closing emphasis ("5-$3", "gain--$5", "5%\u201315%", "**West**\u2013$5").
# After an en dash it can: "\u2212$5\u2013\u2212$3" runs from -5 to -3.
SIGN_POSITION: Final = r"(?<![\w./%)\]}\u00b0*-])"
# What may follow a sign that starts an amount: "~", a currency and the number.
AMOUNT_AHEAD: Final = rf"(?=~?(?:{CURRENCY} ?)?\.?\d)"
# A sign in emphasis of its own before its amount: "**\u2212**$5".
WRAPPED_SIGN: Final = re.compile(
    rf"{SIGN_POSITION}(?P<open>[*_]+)(?P<sign>[-+\u2013])(?P<close>[*_]+){AMOUNT_AHEAD}"
)
# A sign written before the emphasis or code that holds its amount: "+**$5**",
# "\u2013_5%_", "\u2212`$5`".
SIGN_BEFORE_EMPHASIS: Final = re.compile(
    rf"{SIGN_POSITION}(?P<sign>[-+\u2013])(?P<run>[*_`]+){AMOUNT_AHEAD}"
)
EN_DASH_SIGN: Final = re.compile(rf"{SIGN_POSITION}\u2013{AMOUNT_AHEAD}")
# A sign before a currency, in any case, or before "~": "-$5", "-usd 5", "-~5%".
SIGN_BEFORE_CURRENCY: Final = re.compile(
    rf"{SIGN_POSITION}(?P<sign>[-+])(?P<currency>~?{CURRENCY} ?|~)(?=\.?\d)", re.IGNORECASE
)
# A "-" right after an amount that ends in a percent or degree sign, a closing
# bracket or closing emphasis joins it to the next amount, as a "-" after a
# digit does: "5%-15%" and "(5)-3" are ranges, like "5-15". "(Q4)-5" is not.
# An amount starts only where its run of digits and commas starts, and the run
# is read once, so that a long run ("1,2,3,...") can't make the search slow.
DASH_AFTER_AMOUNT: Final = re.compile(
    r"(?P<amount>(?<![\w.])(?<!\d,)(?:\d[\d,]*+(?:\.\d+)?|\.\d+)[kKmMbB]?"
    r"(?:[%\u00b0][*_)\]}]{0,2}|[*_)\]}]{1,2}))-(?=\.?\d)"
)
# Space within one line. It never gives back what it took, so that runs of it
# can't make a search slow.
SPACE: Final = r"[^\S\n]"
# An amount as an answer writes it: "$96,039.75", "63.29%", "$1.2 million".
AMOUNT: Final = (
    rf"(?:{CURRENCY}{SPACE}?)?(?:\d[\d,]*(?:\.\d+)?|\.\d+)"
    rf"(?:{SPACE}?[kmb]\b|{SPACE}+(?:thousand|million|billion)\b)?"
    rf"(?:{SPACE}?%|{SPACE}+percent\b)?"
)
# Fall words that are also products: "Spinach Dip", "Garden Shed".
PRODUCT_FALL: Final = r"Dips?|Sheds?|Sinks?|Slips?|Trails?|Slides?|Plunges?|Shrink|Lags?"
# A fall word that is a name: "Fall" the season, and, after a word or a comma
# on its line, a product ("Top sellers: Spinach Dip ($5)", "Chips $3, Dip $5",
# "- **Garden Shed:** $5").
NAMED_FALL: Final = rf"(?-i:Falls?\b|(?<=[\w,%)&] )(?:{PRODUCT_FALL})\b)"
# Verbs that say that an amount fell or was taken off.
FALL_VERB: Final = (
    r"fell|falls?|fallen|falling|drop(?:s|ped|ping)?|declin(?:e|es|ed|ing)|"
    r"decreas(?:e|es|ed|ing)|shr(?:ank|inks?|inking|unk)|sl(?:id|ides?|iding)|"
    r"slip(?:s|ped|ping)?|s(?:ank|inks?|inking|unk)|plung(?:e|es|ed|ing)|"
    r"plummet(?:s|ed|ing|ted|ting)?|tumbl(?:e|es|ed|ing)|dip(?:s|ped|ping)?|"
    r"slump(?:s|ed|ing)?|los(?:e|es|t|ing)|reduc(?:e|es|ed|ing)|cut(?:s|ting)?|"
    r"contract(?:ed|ing)|shed(?:s|ding)?|trail(?:s|ed)?|lag(?:s|ged)?|lower(?:s|ed|ing)|"
    r"erod(?:e|es|ed|ing)|eas(?:ed|ing)|retreat(?:s|ed|ing)?|deduct(?:s|ed|ing)?|"
    r"subtract(?:s|ed|ing)?|weaken(?:s|ed|ing)?|down"
)
# Nouns for a fall, a loss or a deduction that are not verbs too.
LOSS_NOUN: Final = (
    r"loss(?:es)?|reductions?|contractions?|erosion|deductions?|shortfalls?|deficits?|"
    r"down(?:turn|swing|tick)s?|discount(?:s|ed)?|markdowns?|write-?(?:down|off)s?|"
    r"refunds?|rebates?"
)
FALL_WORD: Final = rf"{FALL_VERB}|{LOSS_NOUN}"
FALL_NOUN: Final = (
    rf"drops?|declines?|decreases?|dips?|slides?|slumps?|cuts?|falls?|plunges?|{LOSS_NOUN}"
)
# Fall words that are nouns as often as verbs: "a drop", "the price cut".
NOUN_FALL: Final = r"drops?|declines?|decreases?|dips?|slides?|slumps?|cuts?|falls?|plunges?"
# Fall verbs in the past tense, and "down", which come after their subject and
# so may follow a word such as "in": "Revenue in South fell 5%".
FALL_PAST: Final = re.compile(
    r"fell|fallen|dropped|declined|decreased|shr(?:ank|unk)|slid|slipped|s(?:ank|unk)|"
    r"plunged|plummett?ed|tumbled|dipped|slumped|lost|reduced|contracted|trailed|lagged|"
    r"lowered|eroded|eased|retreated|deducted|subtracted|weakened|down",
    re.IGNORECASE,
)
# A fall verb as a whole word that a search found, such as "fell" in "fell by $5",
# or a fall word in the past tense ("discounted by 18%").
FALL_ACTION: Final = re.compile(rf"{FALL_VERB}|[a-z]+ed", re.IGNORECASE)
# After a verb ("outpaced declines in South by $5") a fall word that may be a
# noun is one, and "by" after it is another word's.
AMBIGUOUS_FALL: Final = re.compile(NOUN_FALL, re.IGNORECASE)
# Comparisons state a fall right after an amount ("$5 lower") or with "by" ("lower by $5").
COMPARISON: Final = r"lower|less|fewer|smaller|behind|short|below|under|worse"
# Words in -ed that are adjectives, not verbs: "negative adjusted EBITDA",
# "reduced fixed costs by $5".
ED_ADJECTIVE: Final = (
    r"adjusted|annuali[sz]ed|reported|reali[sz]ed|unreali[sz]ed|projected|estimated|implied|"
    r"weighted|blended|combined|consolidated|normali[sz]ed|restated|audited|unaudited|"
    r"expected|forecasted|budgeted|fixed|related|associated|allocated|accrued|deferred"
)
# Words in -ing that name a thing, not an action: "reduced shipping costs by $5",
# "cut operating expenses by $5", "costs in existing stores".
ING_NOUN: Final = (
    r"operating|shipping|marketing|selling|advertising|existing|outstanding|remaining|"
    r"pending|recurring|ongoing|incoming|outgoing|underlying|spending|pricing|discounting|"
    r"funding|financing|lending|borrowing|banking|accounting|billing|hiring|staffing|"
    r"training|onboarding|consulting|engineering|manufacturing|processing|packaging|"
    r"housing|building|clothing|catering|lodging|parking|printing|licensing|ordering|"
    r"purchasing|sourcing|warehousing"
)
# A word that ends like a verb and is none of those. In the object of a fall
# verb it is a verb, which takes the "by" itself: "Price cuts widened margins by
# 5%", "We cut costs widening margins by 5%". Only lower case: "Clothing" and
# "Spring" are names.
VERB_FORM: Final = rf"(?!(?:{ED_ADJECTIVE}|{ING_NOUN})\b)(?-i:[a-z]+(?:ed|ing))"
# "negative growth", "a negative change": at most two words that say what was
# negative, but no word that joins or a verb ("negative but rose by 5%",
# "negative, then recovered by 5%"), though an adjective in -ed may be one
# ("negative annualized growth"). After a hyphen it is no fall ("non-negative",
# "near-negative").
NEGATIVE: Final = (
    rf"(?<!-)negative(?:{SPACE}++(?!(?:by|of|at|was|is|were|are|be|been|and|or|but|nor|"
    rf"then|to|from|than|in|for|on|with|while|whereas|yet|after|before|since|until|as|so|"
    rf"turn(?:s|ed|ing)?|(?!(?:{ED_ADJECTIVE})\b)(?-i:[a-z]+ed))\b)[a-z][\w'-]*){{0,2}}"
)
# Words that say that an amount rose.
RISE_TERM: Final = (
    rf"rose|rises?|risen|rising|grew|grows?|grown|growing|growth|increas(?:e|es|ed|ing)|"
    rf"gain(?:s|ed|ing|ers?)?|climb(?:s|ed|ing)?|jump(?:s|ed|ing)?|surg(?:e|es|ed|ing)|"
    rf"soar(?:s|ed|ing)?|spik(?:e|es|ed|ing)|rebound(?:s|ed|ing)?|boost(?:s|ed|ing)?|"
    rf"improv(?:e|es|ed|ing|ements?)|expand(?:s|ed|ing)?|expansion|recover(?:s|ed|ing|y)?|"
    rf"rall(?:y|ies|ied|ying)|advanc(?:e|es|ed|ing)|lift(?:s|ed|ing)?|bump(?:s|ed|ing)?|"
    rf"recoup(?:s|ed|ing)?|claw(?:s|ed|ing)?{SPACE}++back|up(?:tick|turn|swing)s?|positive|"
    rf"rais(?:e|es|ed|ing)|hik(?:e|es|ed|ing)|uplift(?:s|ed|ing)?|inflation(?!-)|markups?"
)
# Comparisons that say that an amount is higher when they take it with "by":
# "higher by $5", "ahead by $5". Elsewhere they give a rank ("ahead of East") or
# a name ("higher-end models", "Greater China").
RISE_COMPARISON: Final = r"higher|greater|larger|bigger|ahead|above|better"
# These and "up" say so too, but "up to" and "up from" name a level, and "up
# until" a time.
RISE_WORD: Final = (
    rf"{RISE_TERM}|(?:{RISE_COMPARISON})(?={SPACE}++by\b)|up(?!{SPACE}++(?:to|from|until|till)\b)"
)
# A rise word before an amount in its clause. "ended up $5 lower" is no rise.
RISE: Final = re.compile(rf"\b(?:{RISE_TERM})\b", re.IGNORECASE)
# Verbs that say that an amount changed but not which way, or that it was made
# up for. "changed by $5" and "offset by $5" are theirs.
NEUTRAL_VERB: Final = (
    r"chang(?:e|es|ed|ing)|mov(?:e|es|ed|ing)|shift(?:s|ed|ing)?|differ(?:s|ed|ing)?|"
    r"var(?:y|ies|ied|ying)|sw(?:ing|ings|ung|inging)|offset(?:s|ting)?"
)
# A word in "-ly" that says how: "fell sharply". Not one before "of", which
# names a thing ("Despite losses, a rally of 5% lifted the year"), or one with
# a capital, which is a name ("Germany posted losses, Italy $5").
ADVERB: Final = rf"(?-i:[a-z]+ly)(?!{SPACE}++of\b)"
# Small words between a fall word and its amount: "fell by about $5", "a
# decline of $5", "the drop was $5", "fell the most, at $5", "declined too, by $5".
FILLER: Final = (
    rf"by|of|at|was|is|were|are|been|about|around|approximately|roughly|nearly|almost|"
    rf"just|some|over|under|more|than|a|an|another|further|the|most|least|total|short|"
    rf"worth|totall?(?:ed|ing)|amount(?:s|ed|ing)?{SPACE}++to|c(?:ame|omes?|oming){SPACE}++to|"
    rf"close{SPACE}++to|reach(?:ed|ing)|st(?:ood|ands?|anding){SPACE}++at|too|also|"
    rf"as{SPACE}++well|less|smaller|amounts?|given|applied|impact|{ADVERB}"
)
# Words that are verbs as often as nouns ("North leads by $5", "win rate",
# "lead times"). They are verbs after a word or before "by".
LEAD_NOUN: Final = r"lead|leads|win|wins|add|adds"
# Not right after a word such as "the" or "South's", which makes the next word
# a noun: "reduced the lead times by 5%", "The decline spurs sales by 5%".
# ("this" may be a subject too: "This reduced revenue by $5".)
UNDETERMINED: Final = (
    r"(?<!\bthe )(?<!\ba )(?<!\ban )(?<!\bits )(?<!\bour )(?<!\btheir )(?<!\bhis )"
    r"(?<!\bher )(?<!\byour )(?<!\bmy )(?<!'s )(?<!\u2019s )"
)
# One of those after a word, which makes it a verb ("Costs fell as West leads by
# 5%"), unless the word is one such as "the" or "this" ("reduced the lead times
# by 5%", "cut this lead time by 5%").
LEAD_AFTER_WORD: Final = rf"{UNDETERMINED}(?<!\bthis )(?<!\bthese )(?<!\bthose )(?-i:{LEAD_NOUN})\b"
# Words in "out-" that are nouns: "outlet", "outdoor", "output".
OUT_NOUN: Final = (
    r"(?:let|door|look|put|come|reach|bound|side|lier|age|flow|fit|lay|line|post|set|"
    r"skirt|patient|erwear|field|sider|ward|law|break|burst|cast|fall|cry|rage|right)s?"
)
# Verbs that say that an amount is ahead of another: "North beat West by $5",
# "North outsold West by $5", "North outgrew it by $5". (Their forms in "-ed"
# and "-ing", such as "led", "leading" and "added", are verbs anyway.)
LEAD_VERB: Final = rf"beat(?:s|en)?|won|exceeds?|surpass(?:es)?|out(?!{OUT_NOUN}\b)[a-z]{{3,}}"
# Verbs in the present tense that would read as plural nouns: "The price cut
# helps sales by 5%", "The drop in North tops South by 5%".
PRESENT_VERB: Final = (
    r"helps|spurs|fuels|aids|enables|allows|lets|causes|widens|deepens|extends|protects|"
    r"strengthens|accelerates|broadens|doubles|triples|generates|delivers|creates|tops|"
    r"edges|drives|pushes|keeps|puts|holds|brings|takes|sends|pulls|leaves|gives|gets|"
    r"earns|saves|supports|bolsters|propels|overtakes|secures|captures|attracts|retains|"
    r"restores|compensates|cushions|contributes|represents|reflects|suggests|indicates|"
    r"implies|explains|translates|produces|pays|invests|sells|stretches|sustains|"
    r"maintains|preserves|provides|needs|requires|sees"
)
# Such verbs without "-s" that are seldom nouns. They can't stand in a phrase or
# after the first word of a fall verb's object: "Price drops in North help sales
# by 5%".
PLAIN_VERB: Final = (
    r"help|spur|enable|allow|let|widen|deepen|extend|protect|strengthen|accelerate|"
    r"broaden|generate|deliver|create|keep|bring|send|give|get|earn|save|bolster|propel|"
    r"overtake|attract|retain|restore|compensate|contribute|represent|reflect|suggest|"
    r"indicate|imply|explain|translate|sustain|maintain|preserve|provide"
)
# Those and the ones that are as often nouns ("fuel costs", "support costs", "the
# take rate"), which can't follow a fall word in "-s": "Price cuts help sales by
# 5%", "Price cuts fuel growth by 5%".
BASE_VERB: Final = (
    rf"{PLAIN_VERB}|cause|double|triple|top|edge|drive|push|pull|hold|take|leave|fuel|aid|"
    r"support|secure|capture|cushion|produce"
)
# Verbs that put an amount somewhere: "left revenue at $5", "left Q4 revenue
# above Q3 by $5".
PLACING: Final = (
    r"leaving|left|putting|put|keeping|kept|holding|held|setting|set|placing|bringing|"
    r"brought|taking|took|taken|sending|sent|driving|drove|driven|pushing|pulling"
)
# Verbs in the past tense that don't end in "-ed": "Profit fell after marketing
# overspent its budget by 12%". ("sold", "spent" and "built" are left out: "units
# sold".)
IRREGULAR_VERB: Final = (
    r"struck|stricken|caught|beaten|shaken|underwent|undergone|withheld|"
    r"over(?:spent|ran|run|shot|took|taken|paid|sold|did|done|drew|drawn|bought|built|grew|"
    r"grown|came|threw|thrown)"
)
# Words that may be verbs. They count only in lower case, since a word that
# starts with a capital inside a sentence is a name: "Clothing", "United States".
# "hit" and "hurt" are among them ("Sales fell by 3%, hit by a 5% price hike"),
# though they don't end a fall verb's object, since they say that it fell too:
# "Price cuts hurt sales by 5%".
GUESSED_VERB: Final = (
    rf"(?-i:{LEAD_VERB}|made|makes|got|saw|went|came|gave|{PRESENT_VERB}|{PLACING}|"
    rf"{IRREGULAR_VERB}|hit|hurt|[a-z]+ed|[a-z]+ing)"
)
# Words that are or may be verbs, or that say which way an amount went, and so
# make a clause their own. (A fall word before an amount is read on its own.)
VERB_WORD: Final = (
    rf"{RISE_WORD}|{NEUTRAL_VERB}|was|were|is|are|be|been|had|has|have|{GUESSED_VERB}"
)
# Words that can't stand in a phrase: a word that joins or starts another
# phrase, and a fall verb in the past tense.
PHRASE_STOP: Final = (
    r"and|but|or|nor|while|whereas|than|versus|vs|against|plus|minus|unlike|to|from|by|at|"
    r"in|for|across|among|between|fell|fallen|shr(?:ank|unk)|slid|s(?:ank|unk)|lost"
)
# A word in a phrase that names a place or a period, such as "South" or "Q3":
# not a verb, which would make the amount its own, such as "shrank" in "losses
# in South shrank by $5", "leaving" in "the drop in South leaving revenue at
# $5" or "leads" in "the decline in North leads by 5%". A verb in the present
# tense before "was" is a plural ("the decline in hard drives was $5"), and a
# word joined to the next by a hyphen is part of a name ("in-store").
PHRASE_WORD: Final = (
    rf"(?:(?-i:{PRESENT_VERB})(?={SPACE}++(?:was|were|is|are)\b)|"
    rf"(?!(?:{PHRASE_STOP}|{VERB_WORD}|(?-i:{PLAIN_VERB}))\b(?!-)|{LEAD_AFTER_WORD})"
    r"[a-z][\w'&-]*)"
)
# The first word of a phrase, right after "in", may end like a verb: "the decline
# in existing stores", "the decline in discounted sales".
PHRASE_FIRST: Final = rf"(?!(?:{PHRASE_STOP})\b(?!-))[a-z][\w'&-]*"
# A phrase between a fall word and its amount that names a place or a period:
# "the decline in South was $5", "the drop from Q3 to Q4 was $5", "the
# decrease between Q3 and Q4, $5", "the decline versus Q3 was $5". A word
# follows "in", or a month or a date that the guard has set aside, which leaves
# two spaces ("the decline in 2025-06, at $5"), so that "Sales dropped in at $5"
# names a level. It never ends right before an amount, so that "fell from Q3 to
# $5" names a level and "losses versus a $5 profit" no fall. (A search that ends
# at the amount sees the amount's place as the end of the text.)
PHRASE: Final = (
    rf"(?:(?:in|for|across|among)"
    rf"(?:{SPACE}++{PHRASE_FIRST}(?:{SPACE}++{PHRASE_WORD}){{0,2}}|(?={SPACE}{SPACE}))|"
    rf"(?:versus|vs)(?:{SPACE}++{PHRASE_WORD}){{1,3}}|"
    rf"from(?:{SPACE}++{PHRASE_WORD}){{0,2}}{SPACE}++to(?:{SPACE}++{PHRASE_WORD}){{0,2}}|"
    rf"between(?:{SPACE}++{PHRASE_WORD}){{0,2}}{SPACE}++and(?:{SPACE}++{PHRASE_WORD}){{0,2}})"
    rf"(?!{SPACE}*+(?:{CURRENCY}{SPACE}?)?(?:[-+]?\.?\d|$))"
)
# The end of the words before an amount, which may restate a first amount in
# brackets or after "or", or give a second after "and" ("fell by $5 (3%)",
# "fell by $5, or 3%", "fell by $5 and $3, respectively"), and the amount's currency.
RESTATED: Final = (
    rf"{SPACE}*+(?:{AMOUNT}(?:{SPACE}*+\({SPACE}*+(?:or\b)?|,?{SPACE}++(?:or|and)\b){SPACE}*+)?"
    rf"(?:{CURRENCY}{SPACE}?)?$"
)
# A fall word before an amount: "fell by $5", "down 5%", "a loss of $5", "the
# decline in South was $5", "lower by $5", "| Discounts | $5 |". "fell to $5"
# and "down from $5" name a level, so "to" and "from" end the words.
FALL_BEFORE: Final = re.compile(
    rf"(?P<word>\b(?!{NAMED_FALL})(?:{FALL_WORD}|(?:{COMPARISON}){SPACE}++by|{NEGATIVE})\b)"
    rf"(?:{SPACE}*+[:(=,~|\u2014\u2013-]|{SPACE}++(?:{FILLER}|{PHRASE})\b){{0,5}}+{RESTATED}",
    re.IGNORECASE,
)
# Words that start a clause of its own, whose verb the guard may not know: "Costs
# fell as West tops North by 5%", "South ($5), because North tops West by $3",
# "Costs fell so West tops North by 5%". "as well as" and "such as" only join,
# and "so far", "so much", "as expected", "as usual" and "once again" name no
# clause.
CLAUSE_WORD: Final = (
    rf"(?<!\bsuch )(?<!\bwell )as(?!{SPACE}++(?:well|expected|usual)\b)|because|although|"
    rf"though|if|unless|so(?!{SPACE}++(?:far|much)\b)|"
    rf"once(?!{SPACE}++(?:again|more)\b)|when|whenever|whereas|while|whilst|who|whom|whose|where"
)
# "to" before a verb, which names a purpose with a "by" of its own: "We cut costs
# to widen margins by 5%", "Prices fell for sales to grow by 5%". Before "the",
# a number, a name, a time or a plural it names whom or what: "reduced sales to
# retailers by $5", "decreased from Q3 to Q4 by $5", "reduced sales to this
# region by $5", "reduced sales to wholesale customers by $5". (A word that ends
# in one "-s" after "to", such as "retailers", "this" or "its", is no verb, since
# a verb there has no "-s"; "to focus" and "to address" end in "-us" and "-ss".)
TO_VERB: Final = (
    rf"to(?={SPACE}++(?!(?:the|a|an|their|our|her|your|my|that|these|those|"
    r"them|us|each|every|all|both|one|last|next|prior|previous|current|same|other|"
    r"another|date|day|week|month|quarter|year|period|new|large|small|major|online|"
    r"local|domestic|international|regional|national|global|loyal|wholesale|retail|"
    rf"independent|corporate|key|repeat|first|high|low|{ED_ADJECTIVE}|"
    rf"{ING_NOUN})\b|(?-i:[a-z][\w'&-]*?)(?<![su])s\b)(?-i:[a-z]))"
)
# Words that end the object of a fall verb: "by", a word that joins or starts a
# clause, "more" (but not "once more"), "ahead" or "above" (but not "above
# $500"), a word such as "after" or "until" that may start a clause ("Unit sales
# fell after we adjusted prices upward by 5%", though "up until June" names a
# time, unless three words follow it), a subject such as "we", or a verb, which
# takes the "by" itself ("the Q3 dip left Q4 revenue above Q3 by $5", "cut
# prices selling more units by 5%", "We cut costs which helps margins by 5%",
# "Costs dropped so West could top North by 5%", "Sales dropped ahead of plan by
# 5%", "Profit fell as marketing overspent its budget by 12%").
OBJECT_STOP: Final = (
    rf"by|and|but|yet(?!{SPACE}++again\b)|or|nor|than|being|(?<!\bonce )more|after|before|"
    rf"since|despite|"
    rf"(?<!\bup )(?:until|till)|(?:until|till)(?=(?:{SPACE}++[\w'&-]+){{3}})|we|they|he|she|"
    rf"(?:ahead|above)(?!{SPACE}++(?:{CURRENCY}{SPACE}?)?[-+]?\.?\d)|"
    rf"{CLAUSE_WORD}|which|that|{TO_VERB}|{RISE_WORD}|{NEUTRAL_VERB}|"
    r"was|were|is|are|be|been|had|has|have|"
    rf"(?-i:{LEAD_VERB}|made|makes|got|saw|went|came|took|gave|{PLACING}|{PRESENT_VERB}|"
    rf"{IRREGULAR_VERB}|can|could|will|would|shall|should|may|might|must)"
)
# A fall verb, its object and "by" before an amount: "decreased from Q3 to Q4 by
# $5", "reduced gross sales of $9 by $5", "trails West by $5", "reduced shipping
# costs by $5". A verb among them governs the "by" itself, and the fall word is
# then a noun: "changed by $5", "the decline was offset by $5", "the price cut
# raised unit sales by 1,200", "We cut costs widening margins by 5%", "Costs
# fell as West leads by 5%". So is a fall word after "the", or one in "-s" that
# may be a plural before a verb: "The decline spurs sales by 5%", "Price cuts
# help sales by 5%", but "Management reduces support costs by 12%" and "Central
# trails top-selling West by $5".
FALL_BY: Final = re.compile(
    rf"(?P<word>\b(?!{NAMED_FALL}){UNDETERMINED}(?:{FALL_VERB})\b)"
    rf"(?!(?<=s)(?<!reduces)(?<!lowers){SPACE}++(?-i:{BASE_VERB})\b(?!-))"
    rf"{SPACE}++(?!(?:{OBJECT_STOP}|{VERB_FORM})\b)(?:{AMOUNT}|[\w'&-]+)"
    rf"(?:{SPACE}++(?!(?:{OBJECT_STOP}|{VERB_FORM}|(?-i:{PLAIN_VERB}))\b|{LEAD_AFTER_WORD})"
    rf"(?:{AMOUNT}|[\w'&-]+)){{0,4}}+"
    rf"{SPACE}++by"
    rf"(?:{SPACE}++(?:{FILLER})\b){{0,3}}{RESTATED}",
    re.IGNORECASE,
)
# Words that can't stand between an amount and a fall noun after it, because they
# make the noun no word about the amount: "$5 after discounts", "5% despite a
# drop in orders", "a 1.23% change in discount", "profit of $5 was lower".
AFTER_STOP: Final = (
    rf"of|in|to|from|than|and|but|or|nor|vs|versus|not|no|while|whereas|the|its|their|by|"
    rf"at|for|on|with|as|that|which|after|before|despite|amid|amidst|under|over|behind|"
    rf"below|above|beyond|following|since|until|during|through|throughout|excluding|"
    rf"including|without|within|per|via|against|among|across|into|onto|upon|was|were|is|"
    rf"are|be|been|being|has|have|had|will|would|could|should|may|might|can|must|do|does|"
    rf"did|ex|plus|minus|pre|post|chang(?:e|es)|differences?|shifts?|swings?|gaps?|moves?|"
    rf"movement|variance|delta|then|because|although|though|when|whenever|once|so|yet|where|"
    rf"if|unless|even|still|again|later|thereafter|afterwards|meanwhile|{RISE_WORD}"
)
# What may stand between an amount and a word about it: a scale word, a percent
# sign, a closing bracket and the amount restated in brackets ("$5 million
# lower", "a $5 (3%) decline").
AFTER_AMOUNT: Final = (
    rf"{SPACE}*+(?:(?:thousand|million|billion)\b{SPACE}*+)?(?:%|percent\b)?{SPACE}*+"
    rf"(?:\){SPACE}*+)?(?:\({SPACE}*+{AMOUNT}{SPACE}*+\){SPACE}*+)?"
)
# At most two words between an amount and a noun about it ("a 5%
# quarter-over-quarter drop"), none of which makes the noun about something else.
AFTER_WORDS: Final = rf"(?:(?!(?:{AFTER_STOP})\b)[a-z][\w'-]*{SPACE}++){{0,2}}"
# A fall word after an amount: a comparison right after it ("$5 lower", "13
# fewer"), or a fall noun after at most two other words ("a 5% drop", "a $5
# (3%) decline", "a 5% quarter-over-quarter drop", "$5 in losses").
FALL_AFTER: Final = re.compile(
    rf"{AFTER_AMOUNT}(?:{COMPARISON}|down(?!{SPACE}++(?:to|from)\b)|"
    rf"{AFTER_WORDS}(?:in{SPACE}++)?(?!{NAMED_FALL})(?:{FALL_NOUN}))\b",
    re.IGNORECASE,
)
# A rise word right after an amount: a comparison, "more" or "up" ("North $3
# higher", "$3 more than usual", "$3 up on Q3"), or a rise noun after at most
# two other words ("a $3 increase", "$3 of growth"). It makes the amount no
# fall, whatever comes before it ("losses were $5 higher", "Decrease: South
# $5, North $3 higher"), except that after a fall verb in the same clause
# "more" says that it fell further ("fell by $5 more than North"), a rise word
# after "in" or "of" names what fell ("fell 5% in the growth rate"), and "ahead
# of" a time ("fell 8% ahead of the holidays", but "North $5 ahead of plan" and
# "eased in December, roughly 8% ahead of plan").
RISE_AFTER: Final = re.compile(
    rf"{AFTER_AMOUNT}(?:(?P<ahead>ahead{SPACE}++of)|{RISE_COMPARISON}|(?P<more>more)|"
    rf"up(?!{SPACE}++(?:to|from|until|till)\b)|{AFTER_WORDS}"
    rf"(?:(?P<named>(?:in|of)(?:{SPACE}++(?:the|its|their))?){SPACE}++)?(?:{RISE_TERM}))\b",
    re.IGNORECASE,
)
# A clause ends at a colon, a semicolon, a comma that isn't in a number, or a
# word such as "and" or "but".
CLAUSE_BREAK: Final = re.compile(
    r"[;:]|,(?!\d)|\b(?:and|but|while|whereas|although|though|yet)\b", re.IGNORECASE
)
# A clause that leaves out its verb, so that it goes the way of the amount before
# it: "fell by $5, and East by $3", "fell by $5 in South and by $3 in East".
ELIDED: Final = re.compile(
    rf"(?:,(?!\d){SPACE}*+(?:and{SPACE}++)?|{SPACE}++and{SPACE}++)"
    rf"(?P<words>(?:[\w'&.-]+{SPACE}++){{0,3}})by(?:{SPACE}++(?:{FILLER})\b){{0,3}}{RESTATED}",
    re.IGNORECASE,
)
# A verb in a clause that would leave out its own: a verb word ("driven by a 5%
# tariff", "hit by a 5% price hike"), a comparison ("and above plan by $3", but
# not "and higher-end models by $3"), "leads", "wins" or "adds", "lead", "win"
# or "add" after a word, before "by", or before a name or a word such as "the"
# ("and North leads by $3", "and leads West by $3", "and lead by $3", "and lead
# West by $3", but not "and win rate by 3"), or a word that starts a clause ("as
# North tops by $3").
VERB: Final = re.compile(
    rf"\b(?:{VERB_WORD}|{CLAUSE_WORD}|which)\b|(?-i:(?<!-)\b(?:{RISE_COMPARISON})\b(?!-))|"
    rf"(?<=\S){SPACE}++(?-i:{LEAD_NOUN})\b|\b(?-i:{LEAD_NOUN}){SPACE}++(?:by\b|(?-i:[A-Z])|"
    r"(?:the|a|an|its|their|our|it|them|us|all|both|each|every)\b)|\b(?-i:leads|wins|adds)\b",
    re.IGNORECASE,
)
# "by" and the small words between it and an amount: "by about $5".
BY_BEFORE: Final = re.compile(
    rf"\bby(?:{SPACE}++(?:{FILLER})\b){{0,3}}{SPACE}*+(?:{CURRENCY}{SPACE}?)?$", re.IGNORECASE
)
# Words just before a fall word or an amount that say the fall isn't the
# amount's: a negation, perhaps with two words after it, though not "and" or
# "but" ("didn't fall by $5", "not a $5 drop", "did not see a $5 drop", "avoided
# a $5 drop", "instead of a $5 drop", "a non-loss of $5", "anything but
# negative", "far from the $5 decline many expected", but "did not rise but fell
# 5%"), or a rise that makes the fall one of two ways ("gain or loss: $5",
# "increase/decrease: $5", "higher or lower by $5").
NEGATED: Final = re.compile(
    rf"(?:(?:\b(?:not|never|no|neither|nor|without|instead{SPACE}++of|rather{SPACE}++than|"
    rf"anything{SPACE}++but|far{SPACE}++from|avoid(?:s|ed|ing)?|avert(?:s|ed|ing)?|"
    rf"prevent(?:s|ed|ing)?|escap(?:e|es|ed|ing)|spar(?:e|es|ed|ing)|dodg(?:e|es|ed|ing)|"
    rf"forestall(?:s|ed|ing)?|stav(?:e|es|ed|ing){SPACE}++off)|n't)"
    rf"(?:{SPACE}++(?!(?:and|but)\b)[a-z][\w'-]*+){{0,2}}|"
    rf"\bnon-?|\b(?:{RISE_WORD}|{RISE_COMPARISON})(?:{SPACE}*+/|{SPACE}++(?:or|and)\b))"
    rf"(?:{SPACE}++(?:a|an|the|any|its|their|[a-z]+ly)\b)?{SPACE}*+(?:{CURRENCY}{SPACE}?)?$",
    re.IGNORECASE,
)
# A word such as "after" or "and" before a fall word, perhaps with an article and
# two more words, makes the fall an object, not the amount's own, unless "of" or
# "by" ties the fall to the amount: "profit after the loss was $5", "revenue and
# discount is 0.04", "| revenue vs discount | 0.04 |", but "with a loss of $5".
# Not at the end of a word with hyphens: "the like-for-like decline was $5".
OBJECT: Final = re.compile(
    rf"\b(?<!-)(?:after|before|excluding|including|less|minus|of|from|and|with|without|vs|"
    rf"versus|between|for|per|in|on|by|than|to|despite|amid|amidst|over|under|against|"
    rf"since|following|during|throughout|through|until|till|within|across|among|amongst|"
    rf"beyond|like|unlike|around|toward|towards|upon|into|onto|via|ahead)"
    rf"(?:{SPACE}++(?:a|an|the|any|its|their))?"
    rf"(?:{SPACE}++(?!(?:a|an|the)\b)(?:{AMOUNT}|[a-z][\w'-]*)){{0,2}}{SPACE}*+$",
    re.IGNORECASE,
)
OWN_LINK: Final = re.compile(r"\b(?:of|by)\b", re.IGNORECASE)
# "by" after a fall word that is no verb belongs to another word: "Gains
# outpaced losses by $5".
BY_LINK: Final = re.compile(r"\bby\b", re.IGNORECASE)
# A verb right before a fall word that may be a noun makes it one: "outpaced
# declines in South by $5", "saw a drop by". A word that names a thing ("Free
# shipping cut cart abandonment by 8%") or a helping verb ("Prices got cut by
# 10%") doesn't.
AFTER_VERB: Final = re.compile(
    rf"\b(?!(?:{ING_NOUN}|got|gets|getting|having|being)\b)"
    rf"(?:{RISE_WORD}|{NEUTRAL_VERB}|{GUESSED_VERB}|(?-i:{LEAD_NOUN}))"
    rf"(?:{SPACE}++(?:a|an|the|its|their|[a-z]+ly))?{SPACE}++$",
    re.IGNORECASE,
)
# A verb such as "was" between a fall verb in the past tense and an amount makes
# the fall verb part of a phrase before it: "Revenue after prices dropped was $5".
COPULA: Final = re.compile(r"\b(?:was|were|is|are|been|be)\b", re.IGNORECASE)
# A rise or a change word after "the" and at most one more word is a noun, so a
# fall word after it is a verb: "The price increase cut unit sales by 8%". Not a
# word in the past tense ("These gains offset declines in North by $5") or one
# after a word in "-s" ("The stores increase cuts by 5%").
NOUN_PHRASE: Final = re.compile(
    rf"\b(?:the|a|an|its|their|our|this|that|these|those)"
    rf"(?:{SPACE}++[\w'&-]++(?<!s))?{SPACE}++"
    rf"(?!(?:rose|grew|risen|grown|swung|offset)\b)(?:{RISE_TERM}|{NEUTRAL_VERB})(?<!ed)"
    rf"(?<!ing){SPACE}++$",
    re.IGNORECASE,
)
# Words that name a level after a fall verb without "by": "Revenue declined,
# reaching $5", "dipped under $50", "fell, standing at $5". After a fall noun
# they give its size: "The decline reached $5".
LEVEL_AFTER_VERB: Final = re.compile(
    rf"\b(?:under|reach(?:es|ed|ing)?|totall?(?:ed|ing)|amount(?:s|ed|ing)?{SPACE}++to|"
    rf"c(?:ame|omes?|oming){SPACE}++to|st(?:ood|ands?|anding){SPACE}++at)\b",
    re.IGNORECASE,
)
# A verb after a rise word, which takes the amount from it: "Raising prices
# caused a 5% drop in orders".
LATER_VERB: Final = re.compile(rf"\b(?:{GUESSED_VERB}|(?-i:{LEAD_NOUN}))\b", re.IGNORECASE)
# A label that calls what follows it a fall, at the start of a sentence or after
# a comma: "**Decrease:** South $5", "- Largest decline (Q3 to Q4): South, $5",
# "biggest gain: North ($9); biggest fall: South ($5)". It holds until the next
# colon or the end of its sentence, a word such as "but", "while" or "whose", a
# word that says which way an amount went ("North higher by $9", "with North
# higher ($9)"), a clause with its own subject ("Q4 sales were $9"), a verb with
# "by" ("cushioned by North ($9)", "driven by a 5% tariff"), "ahead of" with "by"
# ("North ahead of plan by $9"), or a verb that takes an amount, right after it
# or with "by" ("North added $9", "North leading by $9", "North beat East by
# $9"). "led by Furniture ($9)" names who, "hampered by low inventory, at $9"
# closes its phrase before the amount, "ahead of East ($9)" gives a rank, "North
# was $9" lists the next fall, and "totalling $9" is a small word, so none ends
# it. A negation, an object, a period ("during the downturn"), a second subject
# or a rise makes it no label: "South didn't fall: it rose by $9", "Regions
# without a decline:", "Nothing declined:", "Regions spared a decline:", labels
# like "Reversed declines:", "After the price cut:", "Revenue and discounts:",
# or "Gains minus losses:".
LABEL_WORD: Final = (
    rf"(?!(?:not|no|never|without|with|after|before|since|despite|excluding|including|"
    rf"except|in|of|for|from|to|by|on|at|that|which|who|whose|where|avoid(?:s|ed|ing)?|"
    rf"escap(?:e|es|ed|ing)|spar(?:e|es|ed|ing)|revers(?:e|es|ed|ing|als?)|"
    rf"halt(?:s|ed|ing)?|resist(?:s|ed|ing)?|prevent(?:s|ed|ing)?|buck(?:s|ed|ing)?|"
    rf"def(?:y|ies|ied|ying)|dodg(?:e|es|ed|ing)|offset(?:s|ting)?|nothing|none|neither|"
    rf"nor|beyond|than|vs|versus|between|and|or|during|throughout|through|following|amid|"
    rf"amidst|until|till|within|across|among|amongst|over|under|against|toward|towards|"
    rf"upon|into|onto|via|around|like|unlike)\b|[\w'-]*n't\b)"
    rf"[\w'&-]+{SPACE}++"
)
FALL_LABEL: Final = re.compile(
    rf"{SPACE}*+(?:[-+>#\u2022]+{SPACE}*+)?(?P<label>(?:{LABEL_WORD}){{0,4}}(?!{NAMED_FALL})"
    rf"(?:{FALL_WORD}|{NEGATIVE})\b(?:{SPACE}*+\([^()\n:]{{0,30}}\))?){SPACE}*+:",
    re.IGNORECASE,
)
# A label that also names a rise or a second way is two-way: "Gains minus
# losses:", "Net loss (or profit):", "Move down (or up):".
TWO_WAY: Final = re.compile(rf"\b(?:or|{RISE_WORD})\b", re.IGNORECASE)
# Verbs whose "by" names who or what made the fall, so that a label holds
# across them before a name: "led by Furniture ($5)", "followed by East ($3)",
# but not "driven by a 5% tariff".
ATTRIBUTION: Final = (
    r"led|driven|followed|caused|explained|dominated|headed|topped|concentrated|"
    r"cent(?:er|r)ed|fuell?ed|powered|impacted|affected|hit|hurt|weighed|dragged|pulled|"
    r"triggered|prompted|spurred|sparked|measured|ranked|sorted|grouped|ordered|"
    r"calculated|computed|defined|segmented|filtered"
)
# Small words that may follow a comma that closes a phrase inside a label, before
# the label's amount: "**Largest decline:** Furniture, hampered by low inventory,
# at $5".
LABEL_RESUME: Final = r"at|of|about|around|roughly|nearly|almost|totall?(?:ed|ing)"
LABEL_END: Final = re.compile(
    rf"\b(?:but|yet(?!{SPACE}++again\b)|versus|vs|{CLAUSE_WORD}|(?<!\bof )which|"
    rf"{RISE_WORD})\b|"
    rf"(?<!-)\b(?-i:{RISE_COMPARISON})\b(?!-|{SPACE}++of\b)|"
    rf"\b(?-i:{RISE_COMPARISON}){SPACE}++of(?:{SPACE}++(?!by\b)[\w'&-]+){{0,3}}{SPACE}++by\b|"
    rf"(?<![\w'-])(?-i:[a-z][\w'-]*+){SPACE}++(?:was|were|is|are)\b|"
    rf"\b(?!(?:{ATTRIBUTION})(?:{SPACE}++[a-z]+ly)?{SPACE}++by{SPACE}++(?-i:[A-Z]))"
    rf"(?:{NEUTRAL_VERB}|{GUESSED_VERB})(?:{SPACE}++[a-z]+ly)?{SPACE}++by\b"
    rf"(?![^,\d\n]*,(?:{SPACE}++(?:{LABEL_RESUME})\b)*+{SPACE}*+(?:{CURRENCY}{SPACE}?)?$)|"
    rf"\b(?!(?:{FILLER}|{FALL_WORD})\b)(?:{NEUTRAL_VERB}|{GUESSED_VERB}|(?-i:{LEAD_NOUN}))\b"
    rf"(?:(?:{SPACE}++(?!by\b)[\w'&-]+){{0,2}}{SPACE}++by(?:{SPACE}++(?:{FILLER})\b){{0,3}})?"
    rf"{SPACE}*+(?:{CURRENCY}{SPACE}?)?(?=\.?\d|$)",
    re.IGNORECASE,
)
# "to" or "from" before an amount make it a level, under a label too: "Largest
# decline: South, from $5 in Q3 to $3 in Q4".
LEVEL: Final = re.compile(
    rf"\b(?:to|from)(?:{SPACE}++(?:about|around|almost|just|[a-z]+ly))?{SPACE}*+"
    rf"(?:{CURRENCY}{SPACE}?)?$",
    re.IGNORECASE,
)
# A sentence ends at a semicolon, at the end of its line, or at a full stop, a
# question mark or an exclamation mark before a space. Nothing reads across it.
SENTENCE_BREAK: Final = re.compile(r"[;\n]|[.!?](?=\s)")
# Emphasis and code marks, which the words of an answer are read without.
WORD_MARKS: Final = str.maketrans("*`", "  ")
FALL_WINDOW: Final = 96
CHAIN_WINDOW: Final = 160
DETACH_WINDOW: Final = 32
# How many clauses that leave out their verb can follow one another.
MAX_CHAIN: Final = 8
# A column whose name says that it holds falls as positive amounts, such as
# "decline" or "revenue_drop": a negative value there may be a rise, so no fall
# word can state it.
FALL_COLUMN: Final = re.compile(
    r"declin|drop|decreas|fall|fell|reduc|shr[iu]nk|loss|lost|dip|deficit|shortfall",
    re.IGNORECASE,
)
WORD_SCALE: Final = re.compile(r"^\s*(thousand|million|billion)\b", re.IGNORECASE)
PERCENT_SUFFIX: Final = re.compile(r"^\s*(?:%|percent\b)", re.IGNORECASE)
SCALES: Final = (
    ("k", Decimal(1000)),
    ("thousand", Decimal(1000)),
    ("m", Decimal(1_000_000)),
    ("million", Decimal(1_000_000)),
    ("b", Decimal(1_000_000_000)),
    ("billion", Decimal(1_000_000_000)),
)
ISO_DATE: Final = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
DATE_VALUE: Final = re.compile(r"\d{4}-\d{2}-\d{2}(?:T[\d:.+Z-]+)?")
MONTH_VALUE: Final = re.compile(r"\d{4}-\d{2}")
MONTH_NAMES: Final = (
    ("January", 1),
    ("February", 2),
    ("March", 3),
    ("April", 4),
    ("May", 5),
    ("June", 6),
    ("July", 7),
    ("August", 8),
    ("September", 9),
    ("October", 10),
    ("November", 11),
    ("December", 12),
    ("Jan", 1),
    ("Feb", 2),
    ("Mar", 3),
    ("Apr", 4),
    ("Jun", 6),
    ("Jul", 7),
    ("Aug", 8),
    ("Sept", 9),
    ("Sep", 9),
    ("Oct", 10),
    ("Nov", 11),
    ("Dec", 12),
)
MONTH_NAME: Final = re.compile(
    r"\b(?P<name>" + "|".join(name for name, _ in MONTH_NAMES) + r")\.? (?P<year>\d{4})\b"
)
# A month label (2025-05), or a month name with its year (May 2025).
MONTH_MENTION: Final = re.compile(
    r"(?P<label>(?<![\w-])\d{4}-\d{2}(?![\w-]))|" + MONTH_NAME.pattern
)
# A list number at the start of a line. It reads only the space on its line, so
# that a run of blank lines can't make the search slow.
LIST_MARKER: Final = re.compile(r"(?m)^[^\S\n]*(?:[-*][^\S\n]+)?\d+[.)][^\S\n]+")
NONFINITE: Final = re.compile(r"\b(?:NaN|Infinity|Inf)\b", re.IGNORECASE)
FILTER_TEXT: Final = re.compile(
    r"\b(?P<column>[a-z_][a-z0-9_]{0,62})`?(?:\s+(?:of|is|was))?\s*"
    r"(?P<operator>>=|<=|!=|<>|≥|≤|>|<|=|\bat\s+least\b|\bat\s+most\b|"
    r"\b(?:greater|more|less|fewer)\s+than\b|\bequal\s+to\b)\s*"
    r"(?P<value>[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?![\w]|[.,]\d)",
    re.IGNORECASE,
)
FILTER_CURRENCY_SUFFIX: Final = re.compile(rf"^\s*(?:{CURRENCIES})\b", re.IGNORECASE)
FILTER_OPERATORS: Final = (
    ("at least", ">="),
    ("≥", ">="),
    ("at most", "<="),
    ("≤", "<="),
    ("greater than", ">"),
    ("more than", ">"),
    ("less than", "<"),
    ("fewer than", "<"),
    ("equal to", "="),
    ("<>", "!="),
)


@dataclass(frozen=True, slots=True)
class GroundingDecision:
    """A safe verdict; unsupported model text is never echoed in its message."""

    ok: bool
    code: str = "grounded"
    message: str = ""


def blocked(code: str, message: str) -> GroundingDecision:
    """Create a denied final-answer verdict."""
    return GroundingDecision(False, code, message)


def numeric_value(value: object) -> Decimal | None:
    """Accept finite typed numbers, never numbers embedded in strings or booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        found = Decimal(str(value))
    except InvalidOperation:
        return None
    return found if found.is_finite() else None


def matching_number(claim: Decimal, observed: Decimal) -> bool:
    """Allow tiny serialization noise and correctly rounded decimal displays."""
    try:
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            if abs(claim - observed) <= NUMERICAL_TOLERANCE:
                return True
            exponent = claim.as_tuple().exponent
            if not isinstance(exponent, int):
                return False
            places = -exponent
            return (
                places >= MIN_ROUNDING_PLACES
                and observed.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP) == claim
            )
    except DecimalException:
        return False


def parsed_claim(match: re.Match[str], suffix: str) -> Decimal:
    """Normalize conventional numeric abbreviations without treating them as text."""
    value = Decimal(match.group("value").replace(",", ""))
    if abs(value.adjusted()) > MAX_NUMBER_EXPONENT:
        return value
    scale = (match.group("scale") or "").lower()
    word = WORD_SCALE.match(suffix)
    if not scale and word is not None:
        scale = word.group(1).lower()
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        for label, multiplier in SCALES:
            if scale == label:
                value *= multiplier
                break
    return value


def filter_operator(text: str) -> str:
    """Normalize familiar comparison phrases to the SQL operator."""
    operator = " ".join(text.lower().split())
    for spelling, canonical in FILTER_OPERATORS:
        if operator == spelling:
            return canonical
    return operator


def filter_mentions(text: str) -> dict[tuple[int, int], NumericFilter]:
    """Find plain numeric comparisons and retain each cutoff's exact text span."""
    if len(text) > MAX_ANSWER_CHARS:
        return {}
    mentions: dict[tuple[int, int], NumericFilter] = {}
    for match in islice(FILTER_TEXT.finditer(text), MAX_FILTER_MENTIONS):
        token = match.group("value")
        suffix = text[match.end() :]
        if (
            len(token) > MAX_TOKEN_CHARS
            or PERCENT_SUFFIX.match(suffix)
            or WORD_SCALE.match(suffix)
            or FILTER_CURRENCY_SUFFIX.match(suffix)
        ):
            continue
        mentions[match.span("value")] = NumericFilter(
            match.group("column").casefold(),
            filter_operator(match.group("operator")),
            Decimal(token.replace(",", "")),
        )
    return mentions


def blanked(text: str, pattern: re.Pattern[str]) -> str:
    """`text` with each match of `pattern` turned into as many spaces."""
    chars = list(text)
    for match in pattern.finditer(text):
        chars[match.start() : match.end()] = " " * len(match.group())
    return "".join(chars)


def written_signs(text: str) -> str:
    """Write every sign where the number parser reads it, keeping the text's length.

    The fullwidth "+" becomes "+", and the Unicode minus sign and the other
    forms of "-" become "-". "+/-" and "+-" become "±". A sign in emphasis of
    its own ("**-**$5") moves after it, and a sign written before the emphasis
    or code that holds its amount moves inside it ("+**$5**" becomes
    "**+$5**"). Emphasis that opens ("**-$5**", "_300_") becomes spaces, so
    that it can't hide a sign, and an en dash that starts an amount becomes
    "-". A "-" that joins two amounts, as in "5%-15%", becomes a space. A sign
    written before a currency or "~" moves after it: "-$5" becomes "$-5" and
    "-USD 5" becomes "USD -5", so that they read as -5. Last, the other
    emphasis underscores become spaces, so that they can't hide a number.
    """
    signed = SHORT_PLUS_MINUS.sub("\u00b1 ", PLUS_MINUS.sub("\u00b1  ", text.translate(SIGNS)))
    unwrapped = WRAPPED_SIGN.sub(r"\g<open>\g<close>\g<sign>", signed)
    opened = blanked(SIGN_BEFORE_EMPHASIS.sub(r"\g<run>\g<sign>", unwrapped), OPENING_EMPHASIS)
    joined = DASH_AFTER_AMOUNT.sub(r"\g<amount> ", EN_DASH_SIGN.sub("-", opened))
    moved = SIGN_BEFORE_CURRENCY.sub(r"\g<currency>\g<sign>", joined)
    return blanked(moved, EMPHASIS_UNDERSCORE)


def answer_text(text: str) -> str:
    """An answer as the guard reads it: list numbers ("1. ") out, signs written out.

    The list numbers come out first, so that nothing done later can make a
    number look like one.
    """
    return written_signs(LIST_MARKER.sub("", text))


def month_number(name: str) -> int:
    """The number of a month from its English name or abbreviation (May is 5)."""
    for spelling, number in MONTH_NAMES:
        if spelling == name:
            return number
    return 0


def month_label(value: str) -> str:
    """The month, such as 2025-05, that `value` names as a whole, or "" if none.

    A month is written the ways strftime writes one: 2025-05 ('%Y-%m'), or
    May 2025 and Sep 2025 ('%B %Y' and '%b %Y').
    """
    named = MONTH_NAME.fullmatch(value)
    if named is not None:
        value = f"{named.group('year')}-{month_number(named.group('name')):02d}"
    if MONTH_VALUE.fullmatch(value) is None:
        return ""
    try:
        _ = date(int(value[:4]), int(value[5:]), 1)
    except ValueError:
        return ""
    return value


def mentioned_month(found: re.Match[str]) -> str:
    """The month, such as 2025-05, that a match of `MONTH_MENTION` names, or "" if none."""
    label = found.group("label")
    return month_label(label or f"{found.group('name')} {found.group('year')}")


def month_labels(text: str, *, named: bool = False) -> list[str]:
    """The real months among the first `MAX_NUMERIC_CLAIMS` month labels in `text`.

    The labels are written like 2025-05, and with `named`, also like May 2025.
    """
    labels = (
        mentioned_month(found)
        for found in islice(MONTH_MENTION.finditer(text), MAX_NUMERIC_CLAIMS)
        if named or found.group("label")
    )
    return [label for label in labels if label]


def without_months(text: str, months: AbstractSet[str]) -> str:
    """Put a space for each month in `months` that `text` mentions.

    A label such as 2025-05 goes, and so does the year of a month name with
    its year, such as the 2025 of May 2025. A month that `months` doesn't hold
    stays, as does every mention after the first `MAX_NUMERIC_CLAIMS`.
    """
    kept: list[str] = []
    start = 0
    for found in islice(MONTH_MENTION.finditer(text), MAX_NUMERIC_CLAIMS if months else 0):
        if mentioned_month(found) in months:
            part = "label" if found.group("label") else "year"
            kept.append(text[start : found.start(part)] + " ")
            start = found.end(part)
    kept.append(text[start:])
    return "".join(kept)


def claim_text(text: str, months: AbstractSet[str] = frozenset()) -> str:
    """The text that numerical claims are read from, given an `answer_text`.

    ISO dates and the months in `months` become spaces (the guard checks dates
    and month labels on their own), so that what follows them still reads as
    a number: "2025-05-01.999" leaves ".999", not "999" hidden behind a dot.
    The underscores between digits, as in 1_000, come out.
    """
    return NUMERIC_UNDERSCORE.sub("", without_months(ISO_DATE.sub(" ", text), months))


def date_like(value: object) -> bool:
    """A cell that holds a whole ISO date or names a month, such as 2025-05."""
    return isinstance(value, str) and (
        DATE_VALUE.fullmatch(value) is not None or month_label(value) != ""
    )


def separate_currency(text: str) -> str:
    """Separate currency codes without moving numeric text spans."""
    return blanked(text, CURRENCY_ADJACENCY)


def preceded(text: str, low: int, position: int, pattern: re.Pattern[str]) -> bool:
    """True if `pattern` matches the words that end at `position`, from `low` on."""
    return pattern.search(text, max(low, position - DETACH_WINDOW), position) is not None


def attached(text: str, low: int, before: re.Match[str], start: int) -> bool:
    """True if the fall word that `before` found before the amount at `start` is its.

    A negation or a rise before the word detaches it ("didn't fall by $5",
    "gain or loss: $5"), and so does "by" after a word that is no fall verb,
    or a noun after a verb, since "by" is then another word's ("Gains
    outpaced losses by $5", "Gains outpaced declines in South by $5", but
    "The price increase cut unit sales by 8%"). A word that names a level
    after a fall verb without "by" detaches it too ("declined, reaching $5").
    So does a word such as "after" or "and" before it, unless the word is a
    verb in the past tense with no "was" after it ("Revenue in South fell
    $5", but "Revenue after prices dropped was $5") or "of" or "by" ties it
    to the amount: "profit after the loss was $5" and "revenue and discount
    is 0.04", but "with a loss of $5".
    """
    word = before.start("word")
    fall = before.group("word")
    ambiguous = AMBIGUOUS_FALL.fullmatch(fall) is not None
    noun = FALL_ACTION.fullmatch(fall) is None or (
        ambiguous
        and preceded(text, low, word, AFTER_VERB)
        and not preceded(text, low, word, NOUN_PHRASE)
    )
    by = BY_LINK.search(text, before.end("word"), start) is not None
    if (
        preceded(text, low, word, NEGATED)
        or (noun and by)
        or (
            not noun
            and not ambiguous
            and not by
            and LEVEL_AFTER_VERB.search(text, before.end("word"), start) is not None
        )
    ):
        return False
    return (
        (
            FALL_PAST.fullmatch(fall) is not None
            and COPULA.search(text, before.end("word"), start) is None
        )
        or OWN_LINK.search(text, word, start) is not None
        or not preceded(text, low, word, OBJECT)
    )


def sentence_start(text: str, low: int, position: int) -> int:
    """Where the sentence that holds `position` starts, at `low` or later."""
    start = low
    for found in SENTENCE_BREAK.finditer(text, low, position):
        start = found.end()
    return start


def rose_before(text: str, start: int) -> bool:
    """True if a rise word comes before the amount at `start` in its clause.

    A verb between them takes the amount from the rise word: "Raising prices
    caused a 5% drop in orders".
    """
    low = sentence_start(text, max(0, start - FALL_WINDOW), start)
    for found in CLAUSE_BREAK.finditer(text, low, start):
        low = found.end()
    rise: re.Match[str] | None = None
    for found in RISE.finditer(text, low, start):
        rise = found
    return rise is not None and LATER_VERB.search(text, rise.end(), start) is None


def amount_by_before(text: str, position: int) -> re.Match[str] | None:
    """The last amount after "by" before `position` in its sentence, or None."""
    low = sentence_start(text, max(0, position - CHAIN_WINDOW), position)
    last: re.Match[str] | None = None
    for found in NUMBER.finditer(text, low, position):
        if preceded(text, low, found.start(), BY_BEFORE):
            last = found
    return last


def rose_after(text: str, end: int, before: re.Match[str] | None) -> bool:
    """True if a rise word right after the amount that ends at `end` makes it no fall.

    `before` is the fall word before the amount, if any. After a fall verb in
    the same clause, "more" says that it fell further ("fell by $5 more than
    North"), a rise word after "in" or "of" names what fell ("fell 5% in the
    growth rate"), and "ahead of" names a time ("fell 8% ahead of the
    holidays", but "eased in December, roughly 8% ahead of plan").
    """
    rise = RISE_AFTER.match(text, end)
    if rise is None:
        return False
    further = rise.group("more") or rise.group("named") or rise.group("ahead")
    return (
        not further
        or before is None
        or FALL_ACTION.fullmatch(before.group("word")) is None
        or CLAUSE_BREAK.search(text, before.end("word"), end) is not None
    )


def fall_labelled(text: str, start: int) -> bool:
    """True if the last label before the amount at `start` in its sentence calls it a fall.

    The label starts at the start of the sentence or after the last comma
    before its colon, within `CHAIN_WINDOW` characters of the amount. An
    amount after "to" or "from" is a level, not a fall.
    """
    sentence = sentence_start(text, max(0, start - CHAIN_WINDOW), start)
    colon = text.rfind(":", sentence, start)
    if colon < 0 or preceded(text, sentence, start, LEVEL):
        return False
    clause = max(sentence, text.rfind(",", sentence, colon) + 1)
    label = FALL_LABEL.fullmatch(text, clause, colon + 1)
    return (
        label is not None
        and TWO_WAY.search(label.group("label")) is None
        and LABEL_END.search(text, colon + 1, start) is None
    )


def fall_step(text: str, start: int, end: int) -> bool | tuple[int, int]:
    """What the words attached to the amount at `start`:`end` say, read once.

    True or False if they say whether the amount fell (see `fall_worded`),
    or, if its clause leaves out its verb, the span of the amount after "by"
    before it, whose way it goes.
    """
    low = max(0, start - FALL_WINDOW)
    if FALL_AFTER.match(text, end) is not None:
        return not preceded(text, low, start, NEGATED) and not rose_before(text, start)
    before = FALL_BEFORE.search(text, low, start) or FALL_BY.search(text, low, start)
    if rose_after(text, end, before):
        return False
    if before is not None:
        return attached(text, low, before, start)
    elided = ELIDED.search(text, low, start)
    if elided is None or VERB.search(text, elided.start("words"), elided.end()) is not None:
        return fall_labelled(text, start)
    previous = amount_by_before(text, elided.start())
    return False if previous is None else previous.span()


def fall_worded(
    text: str, start: int, end: int, steps: dict[tuple[int, int], bool | tuple[int, int]]
) -> bool:
    """True if words attached to the amount at `start`:`end` say that it fell.

    `text` is read without emphasis or code marks. The words are a fall word
    right after the amount ("a 5% drop", "$5 lower") with no rise word before
    the amount in its clause; one before it with nothing but small words or a
    place or a period between ("fell by $5", "a loss of $5", "the decline in
    South was $5"); a fall verb with its object and "by" ("decreased from Q3
    to Q4 by $5"); or a label ("Decrease: South $5"). A negation makes them no
    fall ("didn't fall by $5"), and so does a rise word right after the amount
    ("losses were $5 higher", but not "fell by $5 more"). A clause that leaves
    out its verb ("and East by $3") goes the way of the amount after "by"
    before it ("South fell by $5"). No words reach across a line break.

    `steps` holds what each amount's words said (`fall_step`), so that a
    chain of such clauses reads each amount's words once.
    """
    for _ in range(MAX_CHAIN):
        step = steps.get((start, end))
        if step is None:
            step = fall_step(text, start, end)
            steps[start, end] = step
        if isinstance(step, bool):
            return step
        start, end = step
    return False


def matches_any(ordered: list[Decimal], claim: Decimal, *, percent: bool) -> bool:
    """A percent can display a computed fraction, but an arbitrary scalar cannot.

    `ordered` holds the observed values in order. Only those within
    `MATCH_WINDOW` of a candidate can match it, so they are found by bisecting.
    """
    candidates = (claim, claim / PERCENT_SCALE) if percent else (claim,)
    for candidate in candidates:
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            low = bisect_left(ordered, candidate - MATCH_WINDOW)
            high = bisect_right(ordered, candidate + MATCH_WINDOW)
        if any(matching_number(candidate, value) for value in ordered[low:high]):
            return True
    return False


def fall_columns(columns: object) -> frozenset[int]:
    """The columns whose names say that they hold falls as positive amounts.

    A negative value in a column such as "decline" may be a rise, so no fall
    word can state it.
    """
    if not isinstance(columns, list):
        return frozenset()
    return frozenset(
        index
        for index, name in enumerate(columns[:MAX_EVIDENCE_CELLS])
        if FALL_COLUMN.search(str(name))
    )


@dataclass(slots=True)
class EvidenceLedger:
    """Per-run bounded facts from selected schema and successful SQL payloads."""

    numbers: set[Decimal] = field(default_factory=set)
    dates: set[str] = field(default_factory=set)
    months: set[str] = field(default_factory=set)
    falls: set[Decimal] = field(default_factory=set)
    cells: int = 0
    overflow: bool = False
    truncated: bool = False
    requested_filters: frozenset[NumericFilter] = frozenset()
    verified_filters: set[NumericFilter] = field(default_factory=set)
    _ordered: list[Decimal] = field(default_factory=list, init=False, repr=False, compare=False)
    _ordered_falls: list[Decimal] = field(
        default_factory=list, init=False, repr=False, compare=False
    )

    def observe_value(self, value: object, *, falls: bool = True) -> None:
        """Record one typed cell within the evidence bound.

        A negative number is also a fall that words may state ("fell by $5"),
        unless `falls` is False: in a column such as "decline", a negative may
        be a rise.
        """
        self.cells += 1
        if self.cells > MAX_EVIDENCE_CELLS:
            self.overflow = True
            return
        found = numeric_value(value)
        if found is not None:
            self.numbers.add(found)
            if falls and found < 0:
                self.falls.add(found)
        elif isinstance(value, str) and DATE_VALUE.fullmatch(value):
            self._observe_date(value)
        elif isinstance(value, str) and (label := month_label(value)):
            # Only as itself: unlike a date's, a month's parts are not numbers.
            self.months.add(label)

    def _observe_date(self, value: str) -> None:
        """Recognize only a complete ISO date, not arbitrary uploaded text."""
        try:
            parsed = date.fromisoformat(value[:10])
        except ValueError:
            return
        self.dates.add(parsed.isoformat())
        self.months.add(parsed.isoformat()[:7])
        self.numbers.update(Decimal(n) for n in (parsed.year, parsed.month, parsed.day))

    def observe_schema(self, info: Mapping[str, object]) -> None:
        """Trust row-count metadata, dates and months, never metrics from preview values."""
        self.observe_value(info.get("row_count"))
        sample = info.get("sample")
        if isinstance(sample, list):
            for row in sample[:MAX_EVIDENCE_CELLS]:
                if isinstance(row, list):
                    for value in row[:MAX_EVIDENCE_CELLS]:
                        if date_like(value):
                            self.observe_value(value)

    def _observe_row(self, row: list[object], falls: frozenset[int]) -> None:
        """Record a bounded result row without parsing string instructions."""
        for index, value in enumerate(row[:MAX_EVIDENCE_CELLS]):
            self.observe_value(value, falls=index not in falls)
            if self.overflow:
                return

    def observe_result(
        self,
        display: Mapping[str, object],
        *,
        is_error: bool,
        filters: tuple[NumericFilter, ...] = (),
    ) -> None:
        """Accept successful structured SQL results; ignore stdout/error strings."""
        if is_error:
            return
        payload = display.get("result")
        if not isinstance(payload, dict):
            return
        self.truncated = self.truncated or payload.get("truncated") is True
        rows = payload.get("rows")
        if isinstance(rows, list):
            self.verified_filters.update(self.requested_filters.intersection(filters))
            self.observe_value(len(rows))
            falls = fall_columns(payload.get("columns"))
            for row in rows[:MAX_EVIDENCE_CELLS]:
                if isinstance(row, list):
                    self._observe_row(row, falls)
                if self.overflow:
                    break

    def month_known(self, label: str) -> bool:
        """True if the evidence holds the month that `label`, such as 2025-05, names.

        A query returned it as a month label or as the month of a date, or
        returned its year and its month as numbers, as a row with the year 2025
        and the month 5 does.
        """
        return label in self.months or (
            self.supports(Decimal(label[:4]), percent=False)
            and self.supports(Decimal(label[5:]), percent=False)
        )

    def supports(self, claim: Decimal, *, percent: bool) -> bool:
        """True if an observed value matches `claim` as it is written."""
        if len(self._ordered) != len(self.numbers):
            # The numbers only grow, so a sorted copy of the same size is current.
            self._ordered = sorted(self.numbers)
        return matches_any(self._ordered, claim, percent=percent)

    def supports_fall(self, claim: Decimal, *, percent: bool) -> bool:
        """True if an observed fall matches `claim` written without its minus."""
        if len(self._ordered_falls) != len(self.falls):
            self._ordered_falls = sorted(self.falls)
        return matches_any(self._ordered_falls, -claim, percent=percent)

    def check(self, text: str) -> GroundingDecision:
        """Withhold unsupported numerical/date claims before emitting an answer."""
        if not text.strip():
            return blocked("empty_answer", "No verifiable answer was produced.")
        if len(text) > MAX_ANSWER_CHARS or self.overflow:
            return blocked("evidence_limit", "The answer exceeds the verifiable evidence limit.")
        if NONFINITE.search(text):
            return blocked("nonfinite_claim", "The answer contains an unverifiable numeric value.")
        written = answer_text(text)
        months = {label for label in month_labels(written, named=True) if self.month_known(label)}
        if any(match.group() not in self.dates for match in ISO_DATE.finditer(written)) or any(
            label not in months for label in month_labels(written)
        ):
            return blocked(
                "unsupported_date", "The answer includes a date not verified by results."
            )
        normalized = claim_text(written, months)
        allowed_spans = (
            {
                span
                for span, mention in filter_mentions(normalized).items()
                if mention in self.verified_filters
            }
            if self.verified_filters
            else set()
        )
        # Keep indices aligned with the filter spans when separating currency codes.
        return self._check_numbers(separate_currency(normalized), allowed_spans)

    def _check_numbers(
        self, normalized: str, filter_spans: set[tuple[int, int]]
    ) -> GroundingDecision:
        """Validate a bounded set of scalar claims after date/list normalization.

        A number in percentage points ("1.18pp") is read as a percent is.
        """
        words = normalized.translate(WORD_MARKS)
        steps: dict[tuple[int, int], bool | tuple[int, int]] = {}
        for count, match in enumerate(NUMBER.finditer(normalized), start=1):
            if count > MAX_NUMERIC_CLAIMS or len(match.group()) > MAX_TOKEN_CHARS:
                return blocked("claim_limit", "The answer has too many numerical claims to verify.")
            suffix = normalized[match.end() :]
            try:
                claim = parsed_claim(match, suffix)
            except DecimalException:
                return blocked("number_range", "A numeric claim exceeds the supported range.")
            if abs(claim.adjusted()) > MAX_NUMBER_EXPONENT:
                return blocked("number_range", "A numeric claim exceeds the supported range.")
            if match.span() in filter_spans:
                continue
            percent = match.group("points") is not None or PERCENT_SUFFIX.match(suffix) is not None
            if not self.supports(claim, percent=percent) and not self._supports_fall(
                words, match, claim, steps, percent=percent
            ):
                return blocked(
                    "unsupported_numeric_claim",
                    "The answer was withheld because a number was not supported by query results.",
                )
        return GroundingDecision(True)

    def _supports_fall(
        self,
        words: str,
        match: re.Match[str],
        claim: Decimal,
        steps: dict[tuple[int, int], bool | tuple[int, int]],
        *,
        percent: bool,
    ) -> bool:
        """An amount without a sign that words call a fall may match a negative result.

        "fell by $5" and "a $5 drop" may state -5. Any other amount without a
        sign must match a value as it is written, so that "Profit was $5" can't
        state a loss of -5.
        """
        return (
            match.group("value")[0] not in "+-"
            and self.supports_fall(claim, percent=percent)
            and fall_worded(words, match.start(), match.end(), steps)
        )
