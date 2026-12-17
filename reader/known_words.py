"""Known words from Anki (and jpdb, with an API key), and their coverage of manga volumes and EPUBs."""

import hashlib
import html
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser

from . import PROJECT_DIR, config, furigana, jpdb, web

STATUSES = ("new", "learning", "known")  # worst first; a word takes the best status of its cards
JPDB_KEY = ""


def configure(anki, jpdb_key=""):
    """Use the "anki" settings from config.load(); config.DEFAULTS says what each one means."""
    global ANKI_URL, ANKI_SEARCH, KNOWN_INTERVAL, WORD_FIELDS, WORD_LIST_FIELDS, WORD_CARDS_ONLY, JPDB_KEY
    ANKI_URL, ANKI_SEARCH, KNOWN_INTERVAL = anki["url"], anki["search"], anki["knownInterval"]
    WORD_FIELDS = dict(anki["wordFields"])
    WORD_LIST_FIELDS, WORD_CARDS_ONLY = set(anki["wordListFields"]), set(anki["wordCardsOnly"])
    JPDB_KEY = jpdb.API_KEY = jpdb_key


configure(config.DEFAULTS["anki"])


def notes_query(models=None):
    """Anki search for notes of the configured note types (or of models) within the configured search."""
    names = WORD_FIELDS if models is None else models
    return f"{ANKI_SEARCH} (" + " OR ".join(f'"note:{name}"' for name in names) + ")"


def anki_queries():
    notes = notes_query()
    return {
        # Suspended cards count by how far they got: most are duplicates, but some are a word's only card.
        "known": f"{notes} -is:new prop:ivl>={KNOWN_INTERVAL}",
        "learning": f"{notes} -is:new prop:ivl<{KNOWN_INTERVAL}",
        # Waiting cards that will come up; a waiting sentence card doesn't make each of its words a card.
        "new": f"{notes} is:new -is:suspended " + " ".join(
            f'-"note:{name}"' for name, field in WORD_FIELDS.items() if field in WORD_LIST_FIELDS),
    }
ANKI_REFRESH_SECONDS = 600
ANKI_RETRY_SECONDS = 30  # while Anki is offline
# Nothing here writes to Anki.
READ_ONLY_ACTIONS = {"findNotes", "notesInfo", "findCards", "cardsInfo", "modelNames", "modelFieldNames",
                     "deckNames", "version"}
CACHE_DIR = os.path.join(PROJECT_DIR, "known_words_cache")
CACHE_VERSION = 7  # bump when tokenizing changes, so cached volumes are redone
BOOK_CACHE_VERSION = 2  # the same for EPUBs
MERGE_LIMIT = 6  # tokens tried as one word when a card spells it that way (よろしくお願いします)

SKIPPED_POS = {"補助記号", "記号", "空白"}
ALWAYS_KNOWN_POS = {"助詞", "助動詞"}  # particles and auxiliaries
JAPANESE = re.compile(r"[぀-ヿ㐀-鿿豈-﫿々〆]")
KANA_ONLY = re.compile(r"[぀-ヿ]+")


class AnkiOffline(Exception):
    pass


def anki(action, **params):
    if action not in READ_ONLY_ACTIONS:
        raise ValueError(f"AnkiConnect action {action!r} is not allowed")
    body = json.dumps({"action": action, "version": 6, "params": params}).encode("utf-8")
    request = urllib.request.Request(ANKI_URL, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            reply = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError) as error:  # URLError and timeouts are OSErrors; bad JSON is a ValueError
        raise AnkiOffline(str(error)) from error
    if not isinstance(reply, dict) or reply.get("error"):
        raise AnkiOffline(f"AnkiConnect error: {reply.get('error') if isinstance(reply, dict) else reply}")
    return reply.get("result")


def field_text(value):
    # Ruby readings are annotations, not part of the expression.
    value = re.sub(r"<(rt|rp)\b[^>]*>.*?</\1>", "", value, flags=re.I | re.S)
    return html.unescape(re.sub(r"<[^>]*>", "", value))


def clean_word(value):
    """'<b>家賃</b>[2]', ' 持[も]つ' and '（カレンダーが）掛かる' become 家賃, 持つ and 掛かる."""
    value = field_text(value)
    value = re.sub(r"\[[^\]]*\]|[(（][^)）]*[)）]", "", value)
    return re.sub(r"\s+", "", value)


def note_words(note):
    model = note.get("modelName")
    field = WORD_FIELDS.get(model)
    value = ((note.get("fields") or {}).get(field) or {}).get("value", "")
    value = field_text(value).strip()
    if field in WORD_LIST_FIELDS:
        parts = value.split()
    elif model in WORD_CARDS_ONLY and re.search(r"\s", value):
        return []
    else:
        parts = [value]
    return [word for word in map(clean_word, parts) if word]


def fetch_anki_words():
    """{"known": [...], "learning": [...], "new": [...], "at": time}; each word is in its best list only."""
    result, better, queries = {"at": time.time()}, set(), anki_queries()
    for status in reversed(STATUSES):
        words = set()
        ids = anki("findNotes", query=queries[status])
        for start in range(0, len(ids), 1000):  # notesInfo is about three times faster than cardsInfo
            for note in anki("notesInfo", notes=ids[start:start + 1000]):
                words.update(note_words(note))
        result[status] = sorted(words - better)
        better |= words
    return result


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=os.path.dirname(path),
                                         suffix=".tmp", delete=False) as file:
            tmp_path = file.name
            json.dump(data, file, ensure_ascii=False)
        os.replace(tmp_path, path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return None  # missing or damaged cache: rebuilt from the source


def word_sets(saved, offline):
    words = {status: set(saved.get(status, ())) for status in STATUSES}  # lists saved before "new" existed lack it
    result = {**words, "knownCount": len(saved["known"]), "at": saved["at"], "offline": offline}
    cards, grammar = {}, set()
    for status in STATUSES:
        for value in words[status]:
            for form in re.split(r"[/／]", value):
                marked = form.strip().startswith(("〜", "～", "~"))
                form = form.strip().strip("〜～~")
                if form and JAPANESE.search(form):
                    cards[form] = status
                    if marked:
                        grammar.add(form)
    result["grammar"] = grammar
    result["cards"] = cards
    # Segmentation depends on which expressions exist, never on their review intervals.
    result["signature"] = hashlib.sha256(json.dumps([sorted(cards), sorted(grammar)]).encode()).hexdigest()
    result["readings"] = {}
    result["inflections"] = set()
    result["predicates"] = {}
    result["nominals"] = {}
    result["noun_readings"] = {}
    result["nouns"] = set()
    result["mixed"] = {}
    result["verb_stems"] = {}
    result["related"] = {}
    result["inferred_parts"] = {}
    result["quantities"] = {}
    result["counters"] = {}
    result["card_readings"] = {}
    result["states"] = dict(cards)
    result["kana"] = {furigana._hiragana(form): status for status in STATUSES
                      for form, st in cards.items() if st == status and KANA_ONLY.fullmatch(form)}
    try:
        index_cards(result)
    except furigana.FuriganaUnavailable:
        pass
    return result


def fetch_jpdb_words():
    """The words in your jpdb decks, in the same form as fetch_anki_words()."""
    try:
        found = jpdb.deck_words()
    except web.LookupFailed as error:
        raise AnkiOffline(str(error)) from error
    result, better = {"at": time.time()}, set()
    for status in reversed(STATUSES):
        result[status] = sorted(found[status] - better)
        better |= found[status]
    return result


# Where the words come from: Anki always, jpdb with an API key. Each source's last list is saved, so
# one that is offline still counts with the words it had.
SOURCES = {"anki": (lambda: fetch_anki_words(), "anki-words.json"), "jpdb": (lambda: fetch_jpdb_words(), "jpdb-words.json")}


def active_sources():
    return ["anki", "jpdb"] if JPDB_KEY else ["anki"]


def ping(source):
    if source == "anki":
        anki("findNotes", query="nid:1")  # a quick question, only to learn whether Anki is running
    else:
        try:
            jpdb.ping()
        except web.LookupFailed as error:
            raise AnkiOffline(str(error)) from error


_anki_lock = threading.Lock()
_refresh_lock = threading.Lock()
_anki_state = {"words": None, "checked": 0.0, "saved": {}, "offline": {}, "errors": {}}


def valid_saved(saved):
    return (isinstance(saved, dict) and isinstance(saved.get("at"), (int, float)) and
            isinstance(saved.get("known"), list) and all(isinstance(saved.get(status, []), list) for status in STATUSES))


def merged_words():
    """word_sets() of every active source's saved list, a word taking its best status; None if none is saved."""
    sources = [name for name in active_sources() if _anki_state["saved"].get(name)]
    if not sources:
        return None
    combined, better = {"at": min(_anki_state["saved"][name]["at"] for name in sources)}, set()
    for status in reversed(STATUSES):
        words = set().union(*(_anki_state["saved"][name].get(status, ()) for name in sources))
        combined[status] = sorted(words - better)
        better |= words
    offline = any(_anki_state["offline"].get(name, True) for name in active_sources())
    words = word_sets(combined, offline=offline)
    words["sources"] = {name: {"offline": _anki_state["offline"].get(name, True),
                               "error": _anki_state["errors"].get(name),
                               "at": (_anki_state["saved"].get(name) or {}).get("at"),
                               "counts": {status: len((_anki_state["saved"].get(name) or {}).get(status, ()))
                                          for status in STATUSES}}
                        for name in active_sources()}
    return words


def refresh_anki_words():
    """Read every active source again; keep a source's saved list while it is offline."""
    with _refresh_lock:
        for name in active_sources():
            fetch, filename = SOURCES[name]
            try:
                saved = fetch()
            except AnkiOffline as error:
                _anki_state["offline"][name], _anki_state["errors"][name] = True, str(error)
                continue
            _anki_state["saved"][name] = saved
            _anki_state["offline"][name], _anki_state["errors"][name] = False, None
            try:
                write_json(os.path.join(CACHE_DIR, filename), saved)
            except OSError:
                pass  # the list still works until the server stops
        words = merged_words()
        _anki_state["words"] = words
        return words


def forget_anki_words():
    """Fetch the word lists again on next use, as after changing the AnkiConnect or jpdb settings."""
    with _anki_lock:
        _anki_state.update(words=None, checked=0.0, saved={}, offline={}, errors={})


def refresh_now():
    """Read the sources now, as after adding a card; the merged words, or None if there are none."""
    with _anki_lock:
        _anki_state["checked"] = time.time()
    return refresh_anki_words()


def anki_words():
    """Words by status ("known", "learning", "new") from Anki and jpdb, refreshed every few minutes.

    While a source is offline its last saved list is used and the result is marked offline; None if
    nothing has been saved yet.
    """
    with _anki_lock:
        words = _anki_state["words"]
        wait = ANKI_REFRESH_SECONDS if words and not words["offline"] else ANKI_RETRY_SECONDS
        if time.time() - _anki_state["checked"] < wait:
            return words
        _anki_state["checked"] = time.time()
        if words is None:
            # After a restart the lists saved by the last run show at once.
            for name in active_sources():
                saved = read_json(os.path.join(CACHE_DIR, SOURCES[name][1]))
                if valid_saved(saved):
                    _anki_state["saved"][name] = saved
                try:
                    ping(name)
                    _anki_state["offline"][name] = False
                except AnkiOffline as error:
                    _anki_state["offline"][name], _anki_state["errors"][name] = True, str(error)
            words = merged_words()
            if words is None:
                return refresh_anki_words()  # nothing saved: wait for the sources
            _anki_state["words"] = words
            if all(_anki_state["offline"].get(name) for name in active_sources()):
                return words
    # Reading every note takes seconds, so a list already in hand is refreshed behind this request.
    threading.Thread(target=refresh_anki_words, daemon=True).start()
    return words


def word_summary(words):
    """What the settings page and the readers show about the word lists."""
    if words is None:
        return {"available": False, "offline": True, "knownInterval": KNOWN_INTERVAL,
                "sources": {name: {"offline": True, "error": _anki_state["errors"].get(name)} for name in active_sources()}}
    return {"available": True, "offline": words["offline"], "at": words["at"], "knownInterval": KNOWN_INTERVAL,
            "counts": {status: len(words[status]) for status in STATUSES}, "sources": words.get("sources", {})}


def note_types():
    """Anki note types that have notes, with their fields, a few sample values and the field likely holding the word."""
    result = []
    for name in sorted(anki("modelNames"), key=str.casefold):
        ids = anki("findNotes", query=f'"note:{name}"')
        if not ids:
            continue
        fields = anki("modelFieldNames", modelName=name)
        notes = anki("notesInfo", notes=ids[:5])
        values = {field: [clean_word(html.unescape(re.sub(r"<[^>]*>", "", ((note.get("fields") or {}).get(field) or {})
                                                          .get("value", ""))))[:40] for note in notes]
                  for field in fields}
        result.append({"name": name, "notes": len(ids), "fields": fields,
                       "samples": {field: [value for value in sample if value][:3] for field, sample in values.items()},
                       "suggested": suggest_field(fields, values),
                       "japanese": any(JAPANESE.search(value) for sample in values.values() for value in sample)})
    present = {entry["name"] for entry in result}
    # The note types in use first, then those with Japanese in them; the rest last.
    result.sort(key=lambda entry: (entry["name"] not in WORD_FIELDS, not entry["japanese"]))
    return {"noteTypes": result, "missing": sorted(set(WORD_FIELDS) - present),
            "decks": sorted(anki("deckNames"), key=str.casefold)}


WORD_FIELD_NAMES = ["expression", "word", "vocabkanji", "vocabulary-kanji", "vocab", "vocabulary", "jlab-lemma",
                    "key", "target word", "front"]


def suggest_field(fields, values):
    """The field that most likely holds one Japanese word: a usual name, else the one with short Japanese values."""
    by_name = {field.casefold(): field for field in fields}
    for name in WORD_FIELD_NAMES:
        if name in by_name and any(JAPANESE.search(value) for value in values[by_name[name]]):
            return by_name[name]

    def score(field):
        sample = [value for value in values[field] if value]
        return sum(bool(JAPANESE.search(value)) and len(value) <= 12 for value in sample) / max(1, len(sample))
    best = max(fields, key=score, default=None)
    return best if best and score(best) >= 0.5 else None


def word_key(word):
    """(lemma, base form, reading, always known) of a tagger word; None for punctuation, numbers and other scripts."""
    feature, surface = word.feature, word.surface
    if feature.pos1 in SKIPPED_POS or feature.pos2 == "数詞" or not JAPANESE.search(surface):
        return None
    lemma = (feature.lemma or surface).split("-")[0]  # UniDic writes loanwords as "テレビ-television"
    # UniDic groups supporting a favourite (推す) with physically pushing (押す).
    if feature.orthBase in ("推す", "推せる"):
        lemma = "推す"
    return (lemma, feature.orthBase or surface, furigana._hiragana(feature.lForm or surface),
            feature.pos1 in ALWAYS_KNOWN_POS)


def nominal_part(token):
    """Normalise noun spellings but preserve affixes and avoid merging predicates."""
    f = token.feature
    if f.pos1 in ("名詞", "代名詞") and f.lemma and f.pos2 != "固有名詞":
        return f.pos1, f.lemma.split("-")[0]
    if f.pos1 in ("接頭辞", "接尾辞"):
        return f.pos1, token.surface
    return None


# Restrict numeric normalisation to a leading quantity. A kanji such as 一
# inside a word or a name isn't interchangeable with the digit 1.
QUANTITY = re.compile(r"([0-9０-９]+|[一二三四五六七八九十百千]+)([^0-9０-９一二三四五六七八九十百千].*)")
DIGITS = "〇一二三四五六七八九"
UNITS = {"千": 1000, "百": 100, "十": 10}


def quantity_key(form, last):
    match = QUANTITY.fullmatch(form)
    if not match:
        return None
    number, unit = match.groups()
    if unit == last.surface and is_counter(last) and last.feature.lemma:
        unit = last.feature.lemma.split("-")[0]
    if len(number) > 8:
        return None
    if number.isdecimal():
        return int(number), unit
    total, digit, previous = 0, 0, 10000
    for char in number:
        if char in UNITS:
            factor = UNITS[char]
            if factor >= previous:
                return None
            total += (digit or 1) * factor
            digit, previous = 0, factor
        elif digit:
            return None
        else:
            digit = DIGITS.index(char)
    return total + digit, unit


def is_number(token):
    return token.feature.pos2 == "数詞" or token.surface.isdecimal()


def is_counter(token):
    return token.feature.pos1 == "接尾辞" or token.feature.pos3 in ("助数詞", "助数詞可能")


KATAKANA = re.compile(r"[ァ-ヺー]{2,}")


def standalone_noun(form):
    # Read each feature before reusing the tagger, whose node storage is shared.
    tokens = furigana._tagger()(form)
    if len(tokens) == 1 and not tokens[0].is_unk and tokens[0].feature.pos2 == "普通名詞":
        return word_key(tokens[0])


def katakana_parts(form, lemma):
    """Check the foreign spelling too. プロポーズ isn't プロ + ポーズ."""
    source = lemma.partition("-")[2]
    if not source or not (5 <= len(form) <= 16 and KATAKANA.fullmatch(form)):
        return
    tagger = furigana._tagger()
    for cut in range(2, len(form) - 1):
        keys, spellings = [], []
        for part in (form[:cut], form[cut:]):
            tokens = tagger(part)
            if len(tokens) != 1 or tokens[0].is_unk or tokens[0].feature.pos2 != "普通名詞":
                break
            keys.append(word_key(tokens[0]))
            spellings.append((tokens[0].feature.lemma or "").partition("-")[2])
        if len(keys) == 2 and all(spellings) and "".join(spellings) == source:
            yield from keys


def index_components(words, form, tokens, reading):
    """Separate evidence of a related card from a direct vocabulary match."""
    if len(tokens) > 1:
        parts = tuple(map(nominal_part, tokens))
        if all(parts):
            register_unique(words["nominals"], parts, form)
            # Replace just one written component with its card reading (きっさ店).
            for i, t in enumerate(tokens):
                if is_number(tokens[0]) or not t.feature.kana or not furigana._KANJI.search(t.surface):
                    continue
                mixed = "".join(furigana._hiragana(p.feature.kana) if i == j else p.surface
                                for j, p in enumerate(tokens))
                if furigana._KANJI.search(mixed):
                    register_unique(words["mixed"], mixed, form)
        # Require a dictionary word boundary. プリンター is not evidence for プリン.
        phrase = all(parts) or any(t.feature.pos1 in PREDICATES for t in tokens)
        for i, token in enumerate(tokens):
            counter = i > 0 and is_number(tokens[i - 1]) and is_counter(token)
            f = token.feature
            if (not phrase and not counter) or (f.pos1 == "接尾辞" and token.surface in ("様", "達")):
                continue
            if (f.pos1 not in PREDICATES | {"名詞", "接尾辞"} or f.pos2 == "固有名詞"
                    or not (furigana._KANJI.search(token.surface) or KATAKANA.fullmatch(token.surface))):
                continue
            key = word_key(token)
            if key and (len(key[2]) >= 2 or (f.pos1 == "接尾辞" and f.pos3 == "一般")):
                words["related"].setdefault((key[0], key[2]), set()).add(form)
    elif tokens[0].feature.pos2 == "普通名詞" and KATAKANA.fullmatch(form):
        for key in katakana_parts(form, tokens[0].feature.lemma or ""):
            words["related"].setdefault((key[0], key[2]), set()).add(form)
    elif (tokens[0].feature.pos1 == "名詞" and tokens[0].feature.pos2 != "固有名詞"
          and len(form) == 2 and all(map(furigana._KANJI.fullmatch, form))):
        if form.startswith("一") and reading.startswith("いっ") and len(reading) >= 4:
            register_unique(words["mixed"], "一" + reading[2:], form)
        # Single-token compounds like 雪兎 need both the character and its reading.
        for index in (0, 1):
            key = standalone_noun(form[index])
            if key and 2 <= len(key[2]) < len(reading):
                if len(key[2]) == 2:
                    # For short matches require two compatible nouns, not just
                    # the same initial character and sound.
                    other = standalone_noun(form[1 - index])
                    if not other or index != 0 or not compound_reading(reading, key[2], other[2]):
                        continue
                matches = reading.startswith if index == 0 else reading.endswith
                if matches(key[2]):
                    words["inferred_parts"].setdefault((key[0], key[2]), set()).add(form)


# Voicing of the second word is common in compounds such as 流れ + 星 → ながれぼし.
VOICED = str.maketrans("かきくけこさしすせそたちつてとはひふへほ", "がぎぐげござじずぜぞだぢづでどばびぶべぼ")


def compound_reading(reading, first, second):
    return reading in (first + second, first + second[:1].translate(VOICED) + second[1:])


def component_cards(words, lemma, reading):
    """A compound can have two separately studied parts. Never credit the compound."""
    if not (2 <= len(lemma) <= 12 and furigana._KANJI.search(lemma)):
        return None
    if lemma.startswith("毎") and lemma[1:] in words["nouns"] and reading == "まい" + words["card_readings"][lemma[1:]]:
        return lemma[1:]
    if lemma.endswith("っこ") and lemma[:-2] in words["nouns"] and reading == words["card_readings"][lemma[:-2]] + "っこ":
        return lemma[:-2]
    for cut in range(1, len(lemma)):
        left, right = lemma[:cut], lemma[cut:]
        if right not in words["nouns"]:
            continue
        if left not in words["nouns"]:
            # The first half of 洗い場 is the continuative stem of 洗う.
            if right in ("場", "方", "物", "道", "所", "声"):
                verb = words["verb_stems"].get(left)
                if verb and reading == verb[1] + words["card_readings"][right]:
                    return f"{verb[0]} + {right}"
            continue
        first, second = words["card_readings"][left], words["card_readings"][right]
        if compound_reading(reading, first, second):
            return f"{left} + {right}"
    return None


def related_card(words, lemma, reading):
    # Prefer actual token boundaries (バス + 代) over inferred ones (代 + 理).
    key = (lemma, reading)
    candidates = words["related"].get(key) or words["inferred_parts"].get(key)
    if candidates:
        return min(candidates, key=lambda form: (-STATUSES.index(words["cards"][form]), len(form), form))
    # A nominal stem (知らせ) and its verb (知らせる) are related, not identical.
    verb = words["verb_stems"].get(lemma)
    if verb and verb[1] == reading:
        return verb[0]
    if lemma and ord(lemma[-1]) in GODAN_STEM and reading.endswith(lemma[-1]):
        # A godan verb can have a separately studied noun in a longer
        # expression (喋る → 喋り → お喋り). Verify the conjugation class.
        ending = lemma[-1].translate(GODAN_STEM)
        stem = (lemma[:-1] + ending, reading[:-1] + ending)
        forms = words["related"].get(stem)
        if forms:
            tokens = furigana._tagger()(lemma)
            if len(tokens) == 1 and (tokens[0].feature.cType or "").startswith("五段"):
                return min(forms, key=lambda form: (len(form), form))
    return component_cards(words, lemma, reading)


GODAN_STEM = str.maketrans("うくぐすつぬぶむる", "いきぎしちにびみり")


def index_cards(words):
    """Keep written forms separate from inferred aliases and ambiguous pronunciations."""
    readings = words["readings"]
    for form, status in words["cards"].items():
        tokens = list(furigana._tagger()(form))
        if not tokens:
            continue
        reading = furigana._hiragana("".join(t.feature.kana or t.surface for t in tokens))
        words["card_readings"][form] = reading
        if form in words["grammar"]:
            continue
        # A standalone 推し card denotes the favourite, not every form of 推す.
        if form == "推し":
            continue
        if form.startswith("ー") and len(form) > 1:
            # ー歳 means any age, whereas 21歳 is just one example.
            words["counters"][form[1:]] = form
            continue
        if len(tokens) > 1 and is_number(tokens[0]) and (quantity := quantity_key(form, tokens[-1])):
            register_unique(words["quantities"], quantity, form)
        first = tokens[0]
        key = word_key(first)
        if (len(tokens) == 1 and first.feature.pos1 == "動詞" and form == first.feature.orthBase
                and furigana._KANJI.search(form)):
            kind = first.feature.cType or ""
            if kind.startswith("五段"):
                register_unique(words["verb_stems"], form[:-1] + form[-1].translate(GODAN_STEM),
                                (form, reading[:-1] + reading[-1].translate(GODAN_STEM)))
            elif "一段" in kind and form.endswith("る"):
                register_unique(words["verb_stems"], form[:-1], (form, reading[:-1]))
        elif (len(tokens) == 2 and first.feature.pos1 == "動詞" and tokens[1].surface == "せる"
              and tokens[1].feature.pos1 == "助動詞" and furigana._KANJI.search(form)):
            # UniDic may split 知らせる as 知ら + せる even when 知らせ is a noun.
            register_unique(words["verb_stems"], form[:-1], (form, reading[:-1]))
        if len(tokens) == 1 and first.feature.pos2 == "普通名詞" and key:
            words["nouns"].add(form)
            if furigana._KANJI.search(form) and first.feature.kana:
                # Reading variants of the same lemma (晩御飯, 晩ご飯) agree.
                options = words["noun_readings"].setdefault(reading, {})
                options[key[0]] = min(options.get(key[0], form), form)

        # Decks often store na-adjectives in their attributive form. Only
        # strip a genuine copula, never the final kana of a noun like 花.
        if (len(tokens) == 2 and first.feature.pos1 == "形状詞"
                and tokens[1].surface == "な" and tokens[1].feature.orthBase == "だ"):
            words["states"].setdefault(first.surface, status)
            register_unique(readings, ("形状詞", reading[:-1]), form)
        # A conjugated card like 食べました also covers 食べる.
        inflected = first.feature.pos1 in PREDICATES and ending(tokens, 1) == len(tokens)
        if key and not key[3] and (len(tokens) == 1 or inflected):
            for alias in key[:2]:
                current = words["states"].get(alias)
                if not current or STATUSES.index(status) > STATUSES.index(current):
                    words["states"][alias] = status
        if inflected and len(tokens) > 1:
            # Keep 食べました and 食べる under one dictionary entry, even with both cards.
            words["inflections"].add(form)
            continue
        # Match both 気が付いた and 気がついた without equating unrelated homophones.
        if len(tokens) > 1 and tokens[-1].feature.pos1 in PREDICATES:
            last = tokens[-1]
            slot = (form[:-len(last.surface)], last.feature.lemma)
            register_unique(words["predicates"], slot, form)
        index_components(words, form, tokens, reading)
        if not furigana._KANJI.search(form) or any(not t.feature.kana for t in tokens):
            continue
        if len(reading) < 2:
            continue
        pos = first.feature.pos1 if len(tokens) == 1 else "compound"
        register_unique(readings, (pos, reading), form)


def register_unique(index, slot, form):
    """If two spellings compete for a fallback, require an exact match instead."""
    index[slot] = form if slot not in index or index[slot] == form else None


CONTRACTIONS = {"てる": "ている", "でる": "ている", "ちゃう": "てしまう",
                "じゃう": "てしまう", "とく": "ておく", "どく": "ておく"}
PREDICATES = {"動詞", "形容詞"}
TE_HELPERS = {"いる", "ある", "おく", "しまう", "みる", "くれる", "もらう", "くださる", "あげる"}


def ending(tokens, start, expressions=()):
    """Exclusive end of a predicate, stopping before a separately studied grammar pattern."""
    i = start
    while i < len(tokens):
        token, prev = tokens[i], tokens[i - 1]
        if i in expressions:
            break
        f = token.feature
        connector = (token.surface in ("て", "で") and f.pos2 == "接続助詞") or (
            token.surface == "ば" and (prev.feature.cForm or "").startswith("仮定形"))
        helper = (prev.surface in ("て", "で") and prev.feature.pos2 == "接続助詞"
                  and f.orthBase in TE_HELPERS)
        negative = (f.orthBase in ("ない", "ある") and
                    (prev.feature.pos1 == "形容詞" or prev.feature.orthBase in ("たい", "だ")))
        if not (f.pos1 == "助動詞" or connector or helper or negative):
            break
        i += 1
    return i


def noun_card(words, reading):
    forms = words["noun_readings"].get(reading)
    if forms and len(forms) == 1:
        return next(iter(forms.values()))


def split_noun_card(words, tokens, start, end, reading):
    """Recover a kana noun split into pieces like はく + しゅ or だい + じん."""
    if len(reading) < 4:
        return None
    card = noun_card(words, reading)
    if not card:
        return None
    parts = tokens[start:end]
    if (start == 0 or tokens[start - 1].feature.pos1 == "補助記号") and (
            (parts[0].feature.pos1 == "感動詞" and all(t.feature.pos2 == "終助詞" for t in parts[1:]))
            or (parts[0].feature.pos1 == "助詞" and parts[-1].feature.pos1 == "副詞"
                and (end == len(tokens) or tokens[end].feature.pos1 in ("助詞", "補助記号")))
            or (parts[0].feature.pos1 == "形状詞" and parts[-1].surface == "ん")):
        return card
    if any(t.feature.pos1 in PREDICATES | ALWAYS_KNOWN_POS for t in parts):
        return None
    if not any(t.feature.pos1 == "名詞" for t in parts):
        return None
    # Two independent deck words are stronger evidence than a guessed reading.
    if all(t.surface in words["states"] or t.feature.lemma in words["states"] for t in parts):
        return None
    return card


KINSHIP = re.compile(r"(?:ばあ|じい|かあ|とう|にい|ねえ)(?:ちゃん|さん)")


def expression(tokens, i, words):
    """Longest contiguous card, allowing the last token to be inflected."""
    first = tokens[i]
    # The negative ん in ませんでした cannot start the explanatory んです.
    if first.surface == "ん" and first.feature.pos1 == "助動詞":
        return None
    # でした is part of the same polite negative, even if it has a card of its own.
    if i and first.surface == "でし" and tokens[i - 1].feature.orthBase == "ぬ":
        return None
    cards, readings = words["cards"], words["readings"]
    match = None
    numeric = is_number(first)
    if numeric and i and is_number(tokens[i - 1]):
        return None  # 二十 + 一週間 cannot use a card for just 一週間.
    stem = ""
    parts = ()
    for j in range(i, min(i + MERGE_LIMIT, len(tokens))):
        token = tokens[j]
        if token.feature.pos1 in SKIPPED_POS:
            break
        if parts is not None:
            part = nominal_part(token)
            parts = (*parts, part) if part else None
        prefix = stem
        base = prefix + (token.feature.orthBase or token.surface)
        stem += token.surface
        if j == i:
            if token.feature.pos1 in ALWAYS_KNOWN_POS and (
                    base in words["grammar"] or (base == "らしい" and base in cards)):
                match = (j + 1, base)
            elif token.feature.pos1 == "助動詞" and CONTRACTIONS.get(base) in cards:
                match = (j + 1, CONTRACTIONS[base])
            continue
        for form in (stem,) if stem == base else (stem, base):
            card = None
            if form in cards and form not in words["inflections"]:
                card = form
            elif form in words["mixed"]:
                card = words["mixed"][form]
            elif first.surface == "で" and first.feature.pos2 == "接続助詞" and "て" + form[1:] in cards:
                card = "て" + form[1:]
            elif KANA_ONLY.fullmatch(form):
                kana = furigana._hiragana(form)
                card = readings.get(("compound", kana))
                if not card and form == stem and KINSHIP.fullmatch(kana) and "お" + kana in cards:
                    card = "お" + kana
                if not card and form == stem:
                    card = split_noun_card(words, tokens, i, j + 1, kana)
                # UniDic sometimes splits a noun after の or an adjective into final particles.
                if not card and i and (tokens[i - 1].surface == "の" or tokens[i - 1].feature.pos1 == "形容詞"):
                    if all(t.feature.pos2 == "終助詞" for t in tokens[i:j + 1]):
                        card = readings.get(("名詞", kana))
            if card:
                match = (j + 1, card)
                break
        else:
            if numeric and (quantity := quantity_key(stem, token)):
                numeric_card = words["quantities"].get(quantity)
                if not numeric_card and is_counter(token) and all(is_number(t) for t in tokens[i:j]):
                    unit = quantity[1]
                    numeric_card = words["counters"].get(unit) or words["counters"].get(token.surface)
                if numeric_card:
                    match = (j + 1, numeric_card)
            if parts and (nominal := words["nominals"].get(parts)):
                match = (j + 1, nominal)
            if token.feature.pos1 not in PREDICATES:
                continue
            card = words["predicates"].get((prefix, token.feature.lemma))
            # A spurious honorific can even change the first kana of the verb's
            # dictionary form (お + どり → とる). Preserve the written stem.
            if not card and j == i + 1 and first.feature.pos1 == "接頭辞" and KANA_ONLY.fullmatch(base):
                verb = token.feature.orthBase or token.surface
                if len(verb) > 1 and len(token.surface) > 1:
                    restored = prefix + token.surface[0] + verb[1:]
                    card = readings.get((token.feature.pos1, furigana._hiragana(restored)))
            if card:
                match = (j + 1, card)
    return match


# Passage-local evidence only. A given name can otherwise alternate between
# a proper noun and a common noun, or split into several words (文 + 作).
INTRODUCED = re.compile(
    r"(?<![一-龯ァ-ヺー])([一-龯ァ-ヺー]{2,8})という、?(?:[一二三四五六七八九十0-9０-９]+(?:さい|歳)の)?(?:男|女)(?:の子|性|が|で|だ)")
KATAKANA_NAME = re.compile(
    r"(?<![ァ-ヺー])([ァ-ヺー]{2,16})(?=さん|ちゃん|くん|君|様|さま|先生|は[一二三四五六七八九十0-9０-９]+(?:さい|歳))")
FULL_NAME = re.compile(r"(?<![一-龯])(?:[一-龯]{3,5}(?![一-龯])|[一-龯]{2}[ぁ-ん]{2,3}?(?=は|が|さん))")
PLACE_NAME = re.compile(r"の国([ァ-ヺー]{2,16})(?=[とのにはが])")
PET_NAME = re.compile(r"(?:ねこ|猫|いぬ|犬|ペット)を[「『]([ぁ-んァ-ヺー一-龯]{2,12})[」』]と(?:呼|よび|よん)")
SPEAKER = re.compile(r"(?<![一-龯])([一-龯]{2,3})(?:は|が|も)、?(?:言った|答えた|さけんだ|聞いた)")
PAIR = re.compile(r"(?<![一-龯])([一-龯]{2,3})と([ァ-ヺー]{2,16})(?=[がはも])")


PERSON_CONTEXT = re.compile(
    r"(?<![一-龯])([一-龯]{2,3})(?=(?:は|が)「|の顔|に電話|からのメッセージ|(?:は|が)声を)")


def passage_names(texts, words):
    names, speakers, pairs = set(), set(), []
    for text in texts:
        # A name like 成美 in 成美の顔 can be analysed as a common noun.
        # Require both a personal context and an independent name reading.
        for candidate in PERSON_CONTEXT.findall(text):
            pair = furigana._tagger()(candidate + "さん")
            if len(pair) == 2 and pair[0].surface == candidate and pair[0].feature.pos4 in ("姓", "名"):
                names.add(candidate)
        speakers.update(SPEAKER.findall(text))
        pairs.extend(PAIR.findall(text))
        names.update(INTRODUCED.findall(text))
        names.update(KATAKANA_NAME.findall(text))
        names.update(PLACE_NAME.findall(text))
        for candidate in FULL_NAME.findall(text):
            pair = list(furigana._tagger()(candidate))
            if len(pair) == 2 and pair[0].feature.pos4 == "姓" and pair[1].feature.pos4 == "名":
                names.add(pair[1].surface)
                if KANA_ONLY.fullmatch(pair[1].surface):
                    names.add(pair[0].surface)
    # A speaking subject coordinated with an established name (小夜とマメ).
    names.update(person for person, partner in pairs if person in speakers and partner in names)
    # A card for the name still gets its own colour, even when UniDic splits it.
    return names.difference(words["cards"] if words else ())


# Common kana spellings that UniDic splits into unrelated words. Retain the
# surface and only repair whole token pairs, never part of a longer token.
SPLIT_WORDS = {("わが", "はい"): "我が輩", ("ま", "おう"): "魔王", ("ま", "ぞく"): "魔族",
               ("ま", "いかい"): "毎回"}


def passage_tokens(run, words):
    tagger = furigana._tagger()
    tokens = list(tagger(run))
    # Retag the whole run with corrected boundaries so surrounding context
    # still determines the readings. Spaces do not appear in token surfaces.
    cuts = []
    offset = 0
    for i, left in enumerate(tokens[:-1]):
        offset += len(left.surface)
        middle = tokens[i + 1]
        if left.feature.pos2 == "フィラー" and (left.surface, middle.surface) == ("ま", "どの"):
            cuts.append(offset + 1)
        elif words and i + 2 < len(tokens):
            right = tokens[i + 2]
            # 青 / いか / さ → 青い / かさ, with evidence for both words.
            if (middle.surface.startswith("い") and left.surface + "い" in words["cards"]
                    and furigana._KANJI.search(left.surface) and right.feature.pos1 == "接尾辞"
                    and noun_card(words, middle.surface[1:] + right.surface)):
                cuts.append(offset + 1)
    if cuts:
        return list(tagger(" ".join(run[a:b] for a, b in zip([0] + cuts, cuts + [len(run)]))))
    return tokens


def nominal_stem_card(words, tokens, i):
    """A verb stem before a particle or copula can be a noun (ひっこしを)."""
    token = tokens[i]
    if token.feature.pos1 != "動詞" or not KANA_ONLY.fullmatch(token.surface) or len(token.surface) < 3:
        return None
    if i + 1 == len(tokens) or not (token.feature.cForm or "").startswith(("連用形", "未然形")):
        return None
    after = tokens[i + 1]
    if after.feature.pos1 != "名詞" and after.surface not in ("を", "が", "の", "は", "ね", "だ", "です", "『"):
        return None
    return noun_card(words, furigana._hiragana(token.surface))


def spans(text, words=None, names=()):
    """Yield offsets, dictionary key and feature for both highlights and coverage."""
    cards = words["cards"] if words else {}
    readings = words["readings"] if words else {}
    name_starts = {name[0] for name in names}
    for run in re.finditer(r"\S+", text):
        tokens = passage_tokens(run.group(), words)
        offsets = [run.start()]
        for token in tokens:
            offsets.append(offsets[-1] + len(token.surface))
        if "".join(t.surface for t in tokens) != run.group():
            raise ValueError("Tokenizer returned text that does not match the input")
        expressions = {}
        if cards:
            for i in range(len(tokens)):
                match = expression(tokens, i, words)
                if match:
                    expressions[i] = match
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token.surface[0] in name_starts and token.feature.pos1 in ("名詞", "接頭辞", "形状詞"):
                # Require whole tokens, so 誠 doesn't swallow 誠実.
                stop = next((j for j in range(i + 1, min(i + 4, len(tokens)) + 1)
                             if text[offsets[i]:offsets[j]] in names), None)
                if stop and (i not in expressions or expressions[i][0] <= stop):
                    i = stop
                    continue
            key = word_key(token)
            end = i + 1
            pair = (token.surface, tokens[end].surface) if end < len(tokens) else None
            # 一つ + 部 is a tokenizer error in 一つぶ. Keep the number
            # separate just as for 一粒, unless the full phrase has a card.
            if (is_number(token) and i + 2 < len(tokens) and tokens[i + 1].surface == "つ"
                    and tokens[i + 2].surface == "ぶ" and (i not in expressions or expressions[i][0] <= i + 2)):
                yield offsets[i + 1], offsets[i + 3], ("粒", "つぶ", "つぶ", False), tokens[i + 2].feature
                i += 3
                continue
            if i in expressions:
                end, form = expressions[i]
                key = (form, form, words["card_readings"].get(form, form), False)
            elif (token.surface == "推し" and token.feature.orthBase in ("推す", "推する")
                  and (not pair or tokens[end].feature.pos1 in ("補助記号", "接尾辞", "名詞", "接頭辞")
                       or (tokens[end].feature.pos1 == "助詞" and pair[1] not in ("て", "ながら", "つつ"))
                       or pair[1] in ("だ", "です", "だっ", "じゃ", "で", "な", "みたい"))):
                yield offsets[i], offsets[end], ("推し", "推し", "おし", False), token.feature
                i = end
                continue
            elif (token.surface == "まおう" and token.feature.lemma == "仕舞う" and pair
                  and pair[1] in ("は", "が", "の", "を", "さん", "だ", "から")):
                # A noun in まおうの城, not a volitional form of 舞う or しまう.
                yield offsets[i], offsets[end], ("魔王", "まおう", "まおう", False), token.feature
                i = end
                continue
            elif pair == ("かた", "を") and re.match(r"[^。！？]{0,14}(?:たたい|たたく|叩|ふるわせ)", text[offsets[end + 1]:offsets[end + 1] + 20]):
                key = ("肩", "かた", "かた", False)
            elif pair == ("とう", "台"):
                end += 1
                key = ("灯台", "とう台", "とうだい", False)
            elif pair in (("コマ", "："), ("コマ", ":")) and i and tokens[i - 1].surface in ("（", "("):
                key = ("齣", "コマ", "こま", False)  # manga panel caption, not a spinning top
            elif token.surface == "さつ" and i and is_number(tokens[i - 1]):
                key = ("冊", "さつ", "さつ", False)
            elif pair == ("れい", "じょう") and i and tokens[i - 1].surface == "悪役":
                end += 1
                key = ("令嬢", "れいじょう", "れいじょう", False)
            elif words and (noun := nominal_stem_card(words, tokens, i)):
                key = (noun, noun, words["card_readings"][noun], False)
                yield offsets[i], offsets[end], key, token.feature
                i = end
                continue
            elif pair in SPLIT_WORDS:
                end += 1
                surface = "".join(pair)
                key = (SPLIT_WORDS[pair], surface, surface, False)
            elif pair in (("スマート", "フォン"), ("スマート", "ホン")) and "スマホ" in cards:
                end += 1
                key = ("スマホ", "スマホ", "すまほ", False)
            elif key and not key[3]:
                lemma, base, reading, _ = key
                plural = reading == "ら" and i and tokens[i - 1].feature.pos1 == "代名詞"
                if (token.feature.pos1 == "接尾辞" and (reading in ("たち", "さま") or plural) and
                        base not in cards and lemma not in cards and reading not in cards):
                    # Plural and honorific endings alone don't need a vocabulary card.
                    key = (lemma, base, reading, True)
                elif KANA_ONLY.fullmatch(base) and base not in cards and lemma not in cards:
                    form = readings.get((token.feature.pos1, furigana._hiragana(base)))
                    # UniDic can interpret a spatial noun as a pronoun (紙のうらに).
                    if not form and token.feature.pos1 == "代名詞" and lemma == base:
                        if ((i and tokens[i - 1].surface in ("の", "その", "この", "あの"))
                                or (end < len(tokens) and tokens[end].surface == "の")):
                            form = readings.get(("名詞", reading))
                    if form:
                        key = (form, form, reading, False)
            if key:
                pos = tokens[end - 1].feature.pos1
                if pos in PREDICATES or (i in expressions and pos == "助動詞"):
                    end = ending(tokens, end, expressions)
                yield offsets[i], offsets[end], key, token.feature
            i = end


def counted_words(text, words=None, names=()):
    for _, _, key, feature in spans(text, words, names):
        yield (*key, feature)


def word_types(text, words=None):
    """Counted words in text as {(lemma, base form, reading, always known): count}."""
    types = {}
    for *key, _ in counted_words(text, words):
        types[tuple(key)] = types.get(tuple(key), 0) + 1
    return types


def bubbles(path):
    """The text of each speech bubble in a .mokuro volume."""
    with open(path, encoding="utf-8") as file:
        volume = json.load(file)
    for page in volume.get("pages", []):
        for block in page.get("blocks", []):
            # One bubble at a time, so a word split across OCR lines is still one word.
            yield "".join(block.get("lines", []))


def volume_types(path, words=None):
    """Word types of a .mokuro volume, cached in CACHE_DIR until the file changes."""
    stat = os.stat(path)
    cache_path = os.path.join(CACHE_DIR, hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest() + ".json")
    stamp = [CACHE_VERSION, words and words["signature"], stat.st_mtime_ns, stat.st_size]
    cached = read_json(cache_path)
    if isinstance(cached, dict) and cached.get("stamp") == stamp:
        return [tuple(entry) for entry in cached["types"]]
    types = {}
    for text in bubbles(path):
        for key, count in word_types(text, words).items():
            types[key] = types.get(key, 0) + count
    result = [(*key, count) for key, count in types.items()]
    try:
        write_json(cache_path, {"stamp": stamp, "types": result})
    except OSError:
        pass  # recounted next time
    return result


def passage_context(paragraphs, words):
    """Bound name evidence and memory to a short passage, as in the book frame."""
    def with_names(batch):
        names = passage_names(batch, words)
        for text in batch:
            names.update(name for name in PET_NAME.findall(text) if not words or name not in words["cards"])
            yield text, names

    batch, length = [], 0
    for text in paragraphs:
        if batch and (len(batch) == 200 or length + len(text) > 8000):
            yield from with_names(batch)
            batch, length = [], 0
        batch.append(text)
        length += len(text)
    yield from with_names(batch)


def book_types(path, paragraphs, words=None):
    """(word types, names) of an EPUB at path, whose text paragraphs() yields; cached until the file changes.

    Names are the lemmas UniDic tags as proper nouns, prefixes or suffixes (達, 的), which are left out of
    the words to learn.
    """
    stat = os.stat(path)
    cache_path = os.path.join(CACHE_DIR, "book-" + hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest() + ".json")
    stamp = [BOOK_CACHE_VERSION, CACHE_VERSION, words and words["signature"], stat.st_mtime_ns, stat.st_size]
    cached = read_json(cache_path)
    if isinstance(cached, dict) and cached.get("stamp") == stamp:
        return [tuple(entry) for entry in cached["types"]], set(cached["names"])
    types, names = {}, set()
    for text, characters in passage_context(paragraphs(), words):
        for *key, feature in counted_words(text, words, characters):
            # Keep counter vocabulary on the study list even when tagged as a suffix.
            counter = feature.pos3 == "助数詞" or key[0] in ("冊", "枚", "歳")
            if counter and KANA_ONLY.fullmatch(key[1]) and furigana._KANJI.search(key[0]) and not (
                    words and key[1] in words["cards"]):
                key[1] = key[0]
            types[tuple(key)] = types.get(tuple(key), 0) + 1
            # A whole expression like お客さん is not a standalone prefix.
            affix = feature.pos1 in ("接尾辞", "接頭辞") and key[1] == feature.orthBase
            if feature.pos2 == "固有名詞" or (affix and not counter):
                names.add(key[0])
    result = [(*key, count) for key, count in types.items()]
    try:
        write_json(cache_path, {"stamp": stamp, "types": result, "names": sorted(names)})
    except OSError:
        pass  # recounted next time
    return result, names


def words_to_learn(types, words, names=(), limit=40):
    """The most frequent words not known yet: [{"word", "reading", "count", "status"}], status "new" for a waiting card."""
    word_status = word_state(words)
    found = {}
    for lemma, base, reading, always_known, count in types:
        state = word_status(lemma, base, reading, always_known)
        if state in ("known", "learning") or lemma in names:
            continue
        entry = found.setdefault((lemma, reading), {"forms": {}, "reading": reading, "count": 0, "status": state})
        if state is None and (card := related_card(words, lemma, reading)):
            entry["related"] = card
        entry["count"] += count
        entry["forms"][base] = entry["forms"].get(base, 0) + count
    result = []
    for entry in sorted(found.values(), key=lambda entry: -entry["count"])[:limit]:
        # The spelling the book uses most: UniDic's lemma of する is 為る.
        forms = entry.pop("forms")
        result.append({"word": max(forms, key=forms.get), **entry})
    return result


def word_state(words):
    """A function giving "known", "learning", "new" or None for (lemma, base form, reading, always known)."""
    states = words["states"]
    kana_states = words["kana"]

    def state(lemma, base, reading, always_known):
        if always_known:
            return "known"
        # A reading alone never makes a kanji word known.
        kana = kana_states.get(reading) if KANA_ONLY.fullmatch(base) else None
        candidates = (states.get(lemma), states.get(base), kana)
        return next((status for status in reversed(STATUSES) if status in candidates), None)
    return state


def annotator(words, context=()):
    """A function splitting text into pieces: [text] or, for a counted word, [text, status, dictionary form].

    Status 4 includes a related card as a fourth field. It confers no review credit.
    Status is otherwise 0 for no card or 1 + its index in STATUSES. Particles, auxiliaries, names
    that have no card, numbers and punctuation are not counted.
    """
    state = word_state(words)
    names = passage_names(context, words) if context else None

    def annotate(text):
        pieces, cursor = [], 0
        local_names = names if names is not None else passage_names([text], words)
        local_names.update(name for name in PET_NAME.findall(text) if name not in words["cards"])
        for start, end, key, feature in spans(text, words, local_names):
            status = state(*key)
            if key[3] or (status is None and feature.pos2 == "固有名詞"):
                continue
            if cursor < start:
                pieces.append([text[cursor:start]])
            if status is None and (card := related_card(words, key[0], key[2])):
                pieces.append([text[start:end], 4, key[0], card])
            else:
                pieces.append([text[start:end], 1 + STATUSES.index(status) if status else 0, key[0]])
            cursor = end
        if cursor < len(text):
            pieces.append([text[cursor:]])
        return pieces
    return annotate


def count_known(types, words):
    """Counts of running and unique words, and how many of them are known or still being learned."""
    word_status = word_state(words)
    result = {"words": 0, "known": 0, "learning": 0, "unique": 0, "uniqueKnown": 0}
    unique = {}
    for lemma, base, reading, always_known, count in types:
        state = word_status(lemma, base, reading, always_known)
        result["words"] += count
        if state in result:
            result[state] += count
        # A word written in kana in one place and in kanji in another is still one word.
        if unique.get((lemma, reading)) != "known":
            unique[(lemma, reading)] = state
    result["unique"] = len(unique)
    result["uniqueKnown"] = sum(state == "known" for state in unique.values())
    return result
