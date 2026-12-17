import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

from reader import furigana, jpdb, known_words, server, web


def have_tagger():
    try:
        furigana._tagger()
        return True
    except furigana.FuriganaUnavailable:
        return False


def write_mokuro(path, *blocks):
    with open(path, "w", encoding="utf-8") as file:
        json.dump({"pages": [{"blocks": [{"lines": lines} for lines in blocks]}]}, file, ensure_ascii=False)


def words(known=(), learning=(), new=()):
    saved = {"known": list(known), "learning": list(learning), "new": list(new), "at": 0}
    return known_words.word_sets(saved, offline=False)


class AnkiWordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        patches = [mock.patch.object(known_words, "CACHE_DIR", self.temp.name),
                   mock.patch.object(known_words, "_anki_state", {"words": None, "checked": 0.0, "saved": {},
                                                                 "offline": {}, "errors": {}}),
                   mock.patch.object(known_words, "JPDB_KEY", "")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.temp.cleanup)

    def test_clean_word_drops_markup_readings_and_notes(self):
        for value, expected in (("<b>家賃</b>[2]", "家賃"), (" 持[も]つ", "持つ"), ("（カレンダーが）掛かる", "掛かる"),
                                ("<ruby>傘<rt>かさ</rt></ruby>", "傘"), ("お&nbsp;茶", "お茶"), ("<br>", "")):
            self.assertEqual(known_words.clean_word(value), expected, value)

    def test_words_come_from_mapped_fields_and_known_beats_learning(self):
        def note(model, field, value):
            return {"modelName": model, "fields": {field: {"value": value}}}

        mature = [note("Kaishi 1.5k", "Word", "家"),
                  note("JLPT Tango N5 Japanese", "Expression", "はさみ[;o]"),
                  note("JLPT Tango N5 Japanese", "Expression", "この[;h] はさみ[;o] を 使[つか,つかう;h]って"),
                  note("JlabNote-JlabConverted-1+", "Jlab-Lemma", "ちょっと 遠い けど"),
                  note("Kaishi 1.5k", "Other", "犬"),
                  note("Prefecture (Geography)", "Expression", "北海道")]
        young = [note("Japanese sentences", "VocabKanji", "家[2]"),
                 note("Lapis Simplified", "Expression", "<b>荷物</b>")]
        waiting = [note("Lapis Simplified", "Expression", "街"), note("Kaishi 1.5k", "Word", "荷物")]
        queries = []

        def fake_anki(action, **params):
            if action == "findNotes":
                queries.append(params["query"])
                return [len(queries)]
            return [mature, young, waiting][params["notes"][0] - 1]

        with mock.patch.object(known_words, "anki", side_effect=fake_anki):
            result = known_words.fetch_anki_words()
        self.assertEqual(result["known"], ["けど", "ちょっと", "はさみ", "家", "遠い"])
        self.assertEqual((result["learning"], result["new"]), (["荷物"], ["街"]))  # each word in its best list
        self.assertIn("prop:ivl>=21", queries[0])
        # Suspended cards count by how far they got, but a suspended card never studied is not waiting.
        self.assertNotIn("is:suspended", queries[0] + queries[1])
        self.assertIn("is:new -is:suspended", queries[2])
        self.assertIn('-"note:JlabNote-JlabConverted-1"', queries[2])  # sentence cards are not word cards

    def test_only_read_actions_reach_anki(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            with self.assertRaises(ValueError):
                known_words.anki("addNote", note={})
        urlopen.assert_not_called()

    def test_offline_anki_uses_the_saved_list_or_reports_none(self):
        offline = mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused"))
        with offline:
            self.assertIsNone(known_words.anki_words())
        saved = {"known": ["猫"], "learning": ["犬"], "at": 1700000000.0}
        known_words._anki_state.update(checked=0.0)
        with mock.patch.object(known_words, "fetch_anki_words", return_value=saved):
            self.assertFalse(known_words.anki_words()["offline"])
        known_words._anki_state.update(words=None, checked=0.0)  # as after a server restart
        with offline:
            result = known_words.anki_words()
        self.assertEqual((result["known"], result["at"], result["offline"]), ({"猫"}, 1700000000.0, True))

    def test_jpdb_words_count_with_anki_and_an_offline_source_keeps_its_list(self):
        anki = {"known": ["猫"], "learning": ["犬"], "new": [], "at": 10.0}
        mine = {"known": ["犬"], "learning": [], "new": ["鳥"], "at": 20.0}
        sources = {"anki": (lambda: anki, "anki-words.json"), "jpdb": (lambda: mine, "jpdb-words.json")}
        with mock.patch.object(known_words, "JPDB_KEY", "key"), mock.patch.dict(known_words.SOURCES, sources):
            result = known_words.refresh_anki_words()
            self.assertTrue({"猫", "犬"} <= result["known"] and "犬" not in result["learning"] and "鳥" in result["new"])
            self.assertEqual((result["offline"], result["at"], result["sources"]["jpdb"]["counts"]["new"]), (False, 10.0, 1))

            def offline():
                raise known_words.AnkiOffline("jpdb is down")
            with mock.patch.dict(known_words.SOURCES, {"jpdb": (offline, "jpdb-words.json")}):
                result = known_words.refresh_anki_words()
            self.assertTrue("鳥" in result["new"] and result["offline"])  # the words jpdb had still count
            self.assertEqual(result["sources"]["jpdb"]["error"], "jpdb is down")
            with open(os.path.join(self.temp.name, "jpdb-words.json"), encoding="utf-8") as file:
                self.assertEqual(json.load(file), mine)
        self.assertEqual(known_words.word_summary(result)["counts"]["new"], len(result["new"]))

    def test_jpdb_decks_and_card_states(self):
        self.assertEqual([jpdb.word_status(states) for states in (["known"], ["learning", "due"], ["new"], ["blacklisted"], None)],
                         ["known", "learning", "new", "known", None])

        def fake_api(endpoint, **params):
            if endpoint == "deck/list-user":
                return {"decks": [[1]]}
            if endpoint == "deck/list-vocabulary":
                if params["id"] == "blacklist":
                    raise web.LookupFailed("no such deck")
                return {"vocabulary": [[100, 1], [200, 2]] if params["id"] == 1 else [[300, 3]]}
            self.assertEqual(params["list"], [[100, 1], [200, 2], [300, 3]])
            return {"vocabulary_info": [["猫", "ねこ", ["known"]], ["犬", "いぬ", ["failed"]], ["鳥", "とり", None]]}

        with mock.patch.object(jpdb, "api", side_effect=fake_api):
            self.assertEqual(jpdb.deck_words(), {"known": {"猫"}, "learning": {"犬"}, "new": set()})

    def test_note_type_field_is_suggested_by_name_then_by_short_japanese_values(self):
        self.assertEqual(known_words.suggest_field(["Front", "Expression"], {"Front": ["dog"], "Expression": ["犬"]}), "Expression")
        self.assertEqual(known_words.suggest_field(["Sentence", "Target"], {"Sentence": ["これは長い文です。とても長い。"], "Target": ["猫", "犬"]}),
                         "Target")
        self.assertIsNone(known_words.suggest_field(["Text"], {"Text": ["Welcome to the deck"]}))

    def test_a_list_in_hand_is_returned_at_once_and_refreshed_behind_the_request(self):
        current = known_words.word_sets({"known": ["猫"], "at": 1.0}, offline=False)
        known_words._anki_state.update(words=current, checked=0.0)
        with mock.patch.object(known_words.threading, "Thread") as thread:
            self.assertIs(known_words.anki_words(), current)
            self.assertIs(known_words.anki_words(), current)  # checked a moment ago: no second refresh
        thread.assert_called_once_with(target=known_words.refresh_anki_words, daemon=True)
        thread.return_value.start.assert_called_once_with()


@unittest.skipUnless(have_tagger(), "fugashi and unidic-lite are not installed")
class CountingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patch = mock.patch.object(known_words, "CACHE_DIR", os.path.join(self.temp.name, "cache"))
        patch.start()
        self.addCleanup(patch.stop)

    def count(self, text, **lists):
        types = [(*key, count) for key, count in known_words.word_types(text).items()]
        return known_words.count_known(types, words(**lists))

    def test_book_words_to_learn_leave_out_names_suffixes_and_known_words(self):
        path = os.path.join(self.temp.name, "book.epub")
        with open(path, "wb") as file:
            file.write(b"book")
        types, names = known_words.book_types(path, lambda: ["田中さんは猫が好きです。", "猫と犬と犬。"])
        result = known_words.words_to_learn(types, words(known=["猫"], new=["犬"]), names)
        self.assertEqual([(entry["word"], entry["count"], entry["status"]) for entry in result], [("犬", 2, "new"), ("好き", 1, None)])
        # The second time the counts come from the cache.
        self.assertEqual(known_words.book_types(path, lambda: self.fail("read again"))[0], types)

    def test_punctuation_and_numbers_are_skipped_and_particles_are_known(self):
        result = self.count("猫が好きです。テレビ！１２３", known=["猫", "テレビ"])
        # 猫 が 好き です テレビ: only 好き is unknown
        self.assertEqual(result, {"words": 5, "known": 4, "learning": 0, "unique": 5, "uniqueKnown": 4})

    def test_words_match_by_dictionary_form_or_kana(self):
        result = self.count("ちょっと持って。コレ、都", known=["ちょっと", "これ", "と"], learning=["持つ"])
        # ちょっと (lemma 一寸) and コレ (read これ) are known, 持って is one learning word;
        # 都 is read と, but a reading alone never makes a kanji word known.
        self.assertEqual((result["words"], result["known"], result["learning"]), (4, 2, 1))

    def test_a_card_in_another_spelling_still_matches(self):
        # The cards say いい and 出来る; the text says 良い and できる.
        result = self.count("良い。できる", known=["いい"], new=["出来る"])
        self.assertEqual((result["words"], result["known"]), (2, 1))

    def test_text_is_split_into_pieces_with_each_word_and_its_status(self):
        annotate = known_words.annotator(words(known=["自転車", "いい"], learning=["乗る"], new=["気がつく"]))
        text = "自転車に乗った。良い！ 気がついた東京で12時のテレビ"
        pieces = annotate(text)
        self.assertEqual("".join(piece[0] for piece in pieces), text)
        self.assertEqual([piece for piece in pieces if len(piece) > 1], [
            ["自転車", 3, "自転車"],     # one card, though the tokenizer splits it into 自転 and 車
            ["乗った", 2, "乗る"],
            ["良い", 3, "良い"],
            ["気がついた", 1, "気がつく"],  # an expression card covers its inflected form
            ["時", 0, "時"],
            ["テレビ", 0, "テレビ"],      # not in Anki
        ])  # particles, auxiliaries, the name 東京 and the number are not counted
        self.assertEqual(pieces[1], ["に"])

    def test_kana_in_graded_reader_and_homophones(self):
        deck = words(known=["傘", "帰る", "お客さん"], learning=["池"])
        text = "みどりいろのかえるです。かさをさして、いけのそばに。おきゃくさん。あかいかさ。"
        pieces = known_words.annotator(deck)(text)
        self.assertIn(["かえる", 0, "蛙"], pieces)
        self.assertIn(["いけ", 2, "池"], pieces)
        self.assertIn(["おきゃくさん", 3, "お客さん"], pieces)
        self.assertEqual(pieces.count(["かさ", 3, "傘"]), 2)
        self.assertIn(["嵩", 0, "嵩"], known_words.annotator(deck)("嵩"))
        ambiguous = words(known=["傘"], new=["笠"])
        self.assertIn(["かさ", 0, "嵩"], known_words.annotator(ambiguous)("かさをさして"))

    def test_predicate_endings_and_card_variants(self):
        deck = words(known=["食べました", "んです", "でした", "話す", "勉強する"],
                     learning=["書く／描く"], new=["赤い"])
        text = "食べました。食べませんでした。 食べさせられなかった。話せます。勉強していました。描いている。赤くなかった。"
        pieces = known_words.annotator(deck)(text)
        self.assertEqual("".join(p[0] for p in pieces), text)
        self.assertEqual([p for p in pieces if len(p) > 1], [
            ["食べました", 3, "食べる"], ["食べませんでした", 3, "食べる"], ["食べさせられなかった", 3, "食べる"],
            ["話せます", 3, "話す"], ["勉強していました", 3, "勉強する"],
            ["描いている", 2, "描く"], ["赤くなかった", 1, "赤い"]])

    def test_explicit_grammar_has_its_own_status(self):
        deck = words(known=["読む", "食べる"], learning=["〜ている", "～たい"], new=["〜たことがある"])
        pieces = known_words.annotator(deck)("読んでいました。食べたくない。食べたことがあります。")
        self.assertEqual([p for p in pieces if len(p) > 1], [
            ["読ん", 3, "読む"], ["でいました", 2, "ている"],
            ["食べ", 3, "食べる"], ["たくない", 2, "たい"],
            ["食べ", 3, "食べる"], ["たことがあります", 1, "たことがある"]])

    def test_coverage_uses_same_matches_and_reuses_cache_only_for_same_forms(self):
        path = os.path.join(self.temp.name, "book.epub")
        with open(path, "wb") as file:
            file.write(b"book")
        text = "おきゃくさん。読んでいました。"
        first = words(known=["読む"])
        known_words.book_types(path, lambda: [text], first)
        deck = words(known=["読む"], new=["お客さん"])
        types, names = known_words.book_types(path, lambda: [text], deck)
        self.assertEqual(known_words.count_known(types, deck)["words"], 2)
        self.assertEqual(known_words.words_to_learn(types, deck, names)[0]["word"], "お客さん")
        mature = words(known=["読む", "お客さん"])
        cached, _ = known_words.book_types(path, lambda: self.fail("read again"), mature)
        self.assertEqual(known_words.count_known(cached, mature)["known"], 2)

    def test_contracted_grammar_and_conditionals(self):
        deck = words(known=["読む", "食べる", "書く"], learning=["〜ている", "〜ておく"], new=["〜てしまう"])
        text = "読んでる。食べちゃった。読んじゃいました。食べとく。書けば。"
        pieces = known_words.annotator(deck)(text)
        self.assertEqual([p for p in pieces if len(p) > 1], [
            ["読ん", 3, "読む"], ["でる", 2, "ている"],
            ["食べ", 3, "食べる"], ["ちゃった", 1, "てしまう"],
            ["読ん", 3, "読む"], ["じゃいました", 1, "てしまう"],
            ["食べ", 3, "食べる"], ["とく", 2, "ておく"], ["書けば", 3, "書く"]])
        self.assertEqual(known_words.word_types(text, deck)[("てしまう", "てしまう", "てしまう", False)], 2)
        self.assertIn(["読んでる", 3, "読む"], known_words.annotator(words(known=["読む"]))("読んでる"))

    def test_mixed_spelling_and_misplaced_honorific(self):
        deck = words(known=["取る", "気が付く"], learning=["踊る"])
        text = "気がついた。気が付いた。おどりました。おどる。"
        types = known_words.word_types(text, deck)
        counts = known_words.count_known([(*key, count) for key, count in types.items()], deck)
        self.assertEqual(counts, {"words": 4, "unique": 2, "known": 2, "learning": 2, "uniqueKnown": 1})
        self.assertEqual(types[("気が付く", "気が付く", "きがつく", False)], 2)
        self.assertIn(["おどりました", 2, "踊る"], known_words.annotator(deck)(text))

    def test_name_evidence_across_paragraphs_keeps_explicit_cards(self):
        texts = ["トッテンはケロケロ。", "トッテンさん。"]
        for deck, expected in [(words(), 0), (words(new=["トッテン"]), 2)]:
            annotate = known_words.annotator(deck, texts)
            pieces = [piece for text in texts for piece in annotate(text)]
            self.assertEqual(pieces.count(["トッテン", 1, "トッテン"]), expected)
            self.assertIn(["ケロケロ", 0, "けろけろ"], pieces)
            self.assertNotIn(["トッテン", 0, "トッテン"], pieces)
            path = os.path.join(self.temp.name, "story.epub")
            with open(path, "wb") as file:
                file.write(b"book")
            types, _ = known_words.book_types(path, lambda: texts, deck)
            self.assertEqual(sum(t[-1] for t in types if t[0] == "トッテン"), expected)

    def test_related_cards_are_evidence_only(self):
        deck = words(known=["雪兎", "図書館", "帰る"], new=["雲をつかむような", "目を丸くする"])
        text = "くもが一つ。うさぎの子。めはまるくて。図書。かえるです。"
        pieces = known_words.annotator(deck)(text)
        self.assertIn(["くも", 4, "雲", "雲をつかむような"], pieces)
        self.assertIn(["うさぎ", 4, "兎", "雪兎"], pieces)
        self.assertIn(["まるくて", 4, "丸い", "目を丸くする"], pieces)
        self.assertIn(["かえる", 0, "蛙"], pieces)
        types = [(*key, n) for key, n in known_words.word_types("図書。", deck).items()]
        self.assertEqual(known_words.count_known(types, deck)["known"], 0)
        self.assertEqual(known_words.words_to_learn(types, deck)[0]["related"], "図書館")
        direct = words(known=["雪兎"], learning=["兎"])
        self.assertIn(["うさぎ", 2, "兎"], known_words.annotator(direct)("うさぎの子"))
        self.assertIn(["うさぎ", 0, "兎"], known_words.annotator(words(known=["兎角"]))("うさぎの子"))

    def test_mixed_script_nouns_and_grammatical_suffixes(self):
        deck = words(known=["日曜日", "私たち"], learning=["猫"])
        pieces = known_words.annotator(deck)("日よう日。わたしたち。猫たち。おひさま。")
        self.assertIn(["日よう日", 3, "日曜日"], pieces)
        self.assertIn(["わたしたち", 3, "私たち"], pieces)
        self.assertIn(["猫", 2, "猫"], pieces)
        self.assertIn(["たち。"], pieces)
        self.assertIn(["さま。"], pieces)
        self.assertIn(["たち", 1, "達"], known_words.annotator(words(new=["たち"]))("猫たち。"))

    def test_counter_card_quantities_and_explicit_placeholders(self):
        deck = words(known=["１週間", "ー歳", "一枚"], learning=["21歳"], new=["５分間"])
        annotate = known_words.annotator(deck)
        self.assertIn(["一週間", 3, "１週間"], annotate("一週間。"))
        self.assertIn(["1週間", 3, "１週間"], annotate("1週間。"))
        self.assertIn(["五分間", 1, "５分間"], annotate("五分間。"))
        self.assertIn(["一まい", 3, "一枚"], annotate("一まい。"))
        self.assertIn(["二十一さい", 2, "21歳"], annotate("二十一さい。"))
        self.assertIn(["八さい", 3, "ー歳"], annotate("八さい。"))
        self.assertEqual(annotate("二十一週間。"), [["二十一"], ["週間", 4, "週間", "１週間"], ["。"]])
        self.assertNotIn(["歳", 3, "ー歳"], annotate("歳。"))

    def test_counter_study_entries_and_compound_boundaries(self):
        deck = words(known=["１００円ショップ", "準備室", "ボールペン", "プリンター"])
        annotate = known_words.annotator(deck)
        self.assertIn(["円", 4, "円", "１００円ショップ"], annotate("三百円。"))
        self.assertIn(["室", 4, "室", "準備室"], annotate("図書室。"))
        self.assertIn(["ペン", 4, "ペン", "ボールペン"], annotate("ペンを取った。"))
        self.assertEqual(annotate("プリン。")[0][1], 0)
        path = os.path.join(self.temp.name, "counts.epub")
        with open(path, "wb") as file:
            file.write(b"book")
        types, names = known_words.book_types(path, lambda: ["一まい。三枚。一さつ。"], deck)
        study = known_words.words_to_learn(types, deck, names)
        self.assertEqual([(row["word"], row["count"]) for row in study], [("枚", 2), ("冊", 1)])

    def test_name_introductions_are_local_and_preserve_cards(self):
        lines = ["文作という男がいた。", "黒木誠の顔は、こわい。", "太一という、八さいの男の子だった。"]
        annotate = known_words.annotator(words(known=["文", "ヒット作"]), lines)
        for name in ("文作", "誠", "太一"):
            self.assertEqual(annotate(name + "は。"), [[name + "は。"]])
        self.assertEqual(annotate("誠実。")[0][0], "誠実")
        self.assertEqual(known_words.annotator(words())("誠は。")[0][1], 0)
        self.assertIn(["文作", 1, "文作"], known_words.annotator(words(new=["文作"]), lines)("文作は。"))
        self.assertIn(["もち", 0, "餅"], annotate("おもちとおなじ。"))
        annotate("ねこを「おもち」とよびました。")
        self.assertEqual(annotate("おもちは。"), [["おもちは。"]])

    def test_kana_repairs_preserve_original_text(self):
        annotate = known_words.annotator(words(known=["裏", "窓", "スマホ"], learning=["吾輩"]))
        text = "わがはいは、まどの外を見た。紙のうらにスマートフォン。まおうは、手紙を読んだ。"
        pieces = annotate(text)
        self.assertEqual("".join(p[0] for p in pieces), text)
        for piece in (["わがはい", 2, "我が輩"], ["まど", 3, "窓"], ["うら", 3, "裏"],
                      ["スマートフォン", 3, "スマホ"], ["まおう", 0, "魔王"]):
            self.assertIn(piece, pieces)

    def test_mixed_script_lighthouse_and_manga_panel(self):
        annotate = known_words.annotator(words(known=["父", "独楽"], learning=["灯台", "齣"]))
        self.assertIn(["とう台", 2, "灯台"], annotate("白いとう台があります。"))
        self.assertIn(["コマ", 2, "齣"], annotate("（コマ：びっくり）"))
        self.assertIn(["さつ", 0, "冊"], annotate("えほんが一さつ売れた。"))

    def test_split_nouns_and_partial_kana_keep_card_status(self):
        annotate = known_words.annotator(words(
            known=["青い", "傘", "肩"], learning=["喫茶店", "引っ越し", "おばあちゃん", "一瞬"],
            new=["拍手", "大臣", "粒"]))
        for text, expected in [
            ("はくしゅ", ["はくしゅ", 1, "拍手"]),
            ("はくしゅをした", ["はくしゅ", 1, "拍手"]),
            ("だいじんを城へ", ["だいじん", 1, "大臣"]),
            ("ばあちゃんの食堂", ["ばあちゃん", 2, "おばあちゃん"]),
            ("きっさ店", ["きっさ店", 2, "喫茶店"]),
            ("ひっこしをした", ["ひっこし", 2, "引っ越し"]),
            ("かたをたたいた", ["かた", 3, "肩"]),
            ("一しゅん", ["一しゅん", 2, "一瞬"]),
            ("一つぶ食べた。", ["つぶ", 1, "粒"]),
        ]:
            with self.subTest(text=text):
                self.assertIn(expected, annotate(text))
        text = "青いかさを持った。"
        pieces = annotate(text)
        self.assertEqual(pieces[:2], [["青い", 3, "青い"], ["かさ", 3, "傘"]])
        self.assertEqual("".join(p[0] for p in pieces), text)

    def test_similar_readings_do_not_override_verb_or_counter(self):
        annotate = known_words.annotator(words(known=["使用", "姉妹", "一回"]))
        self.assertIn(["しよう", 0, "為る"], annotate("どうしよう。"))
        self.assertIn(["しまい", 0, "仕舞う"], annotate("しまい、"))
        self.assertIn(["かい", 0, "階"], annotate("一かいの部屋"))

    def test_related_compounds_need_compatible_readings(self):
        cards = "地 図 朝 流れ 星 洗う 場 スーツケース プリンター プロポーズ".split()
        annotate = known_words.annotator(words(known=cards))
        for text, evidence in [("地図", "地 + 図"), ("毎朝", "朝"), ("流れ星", "流れ + 星"),
                               ("洗い場", "洗う + 場"), ("ケース", "スーツケース")]:
            self.assertEqual(annotate(text), [[text, 4, text, evidence]])
        for text in ("ポーズ", "プリン"):
            self.assertEqual(annotate(text)[0][1], 0)
        direct = known_words.annotator(words(known=cards, new=["地図"]))
        self.assertEqual(direct("地図"), [["地図", 1, "地図"]])

    def test_favourite_noun_and_push_verbs_have_separate_cards(self):
        text = "推しが燃えた。推しを推している。推せなかった。押した。"
        push = known_words.annotator(words(known=["押す"]))(text)
        self.assertIn(["推し", 0, "推し"], push)
        self.assertIn(["推している", 0, "推す"], push)
        self.assertIn(["推せなかった", 0, "推す"], push)
        self.assertIn(["押した", 3, "押す"], push)
        deck = words(known=["推し"], learning=["推す"])
        pieces = known_words.annotator(deck)(text)
        self.assertEqual(pieces.count(["推し", 3, "推し"]), 2)
        self.assertIn(["推している", 2, "推す"], pieces)
        self.assertIn(["押した", 0, "押す"], pieces)
        types = known_words.word_types(text, deck)
        lexical = [(*key, count) for key, count in types.items() if not key[3]]
        counts = known_words.count_known(lexical, deck)
        self.assertEqual((counts["known"], counts["learning"]), (2, 2))

    def test_context_disambiguates_person_without_suppressing_cards(self):
        lines = ["成美からだった。", "成美が「行こう」と言った。"]
        self.assertEqual(known_words.passage_names(lines, words()), {"成美"})
        self.assertNotIn("成美", known_words.passage_names(lines[:1], words()))
        annotate = known_words.annotator(words(new=["成美"]), lines)
        self.assertIn(["成美", 1, "成美"], annotate(lines[0]))

    def test_adjectival_copula_and_hearsay(self):
        annotate = known_words.annotator(words(known=["らしい"], learning=["豊かな", "殴る"]))
        self.assertIn(["豊か", 2, "豊か"], annotate("豊かに"))
        self.assertIn(["豊か", 2, "豊か"], annotate("豊かだった"))
        self.assertEqual(annotate("殴ったらしい"), [["殴った", 2, "殴る"], ["らしい", 3, "らしい"]])
        self.assertEqual(known_words.annotator(words(known=["殴る"]))("殴ったらしい"),
                         [["殴ったらしい", 3, "殴る"]])

    def test_nominal_stems_and_voiced_compounds_are_related_only(self):
        annotate = known_words.annotator(words(known=["知らせる", "眉毛", "お喋り"]))
        for text, lemma, card in [("知らせ", "知らせ", "知らせる"), ("眉", "眉", "眉毛"),
                                  ("しゃべった", "喋る", "お喋り")]:
            self.assertEqual(annotate(text), [[text, 4, lemma, card]])

    def test_volumes_join_lines_per_bubble_and_are_cached_until_changed(self):
        path = os.path.join(self.temp.name, "v1.mokuro")
        write_mokuro(path, ["荷物を持", "ってくれ"], ["ありがとう"])
        types = known_words.volume_types(path)
        self.assertIn("持つ", {lemma for lemma, *_ in types})
        with mock.patch.object(known_words, "word_types", side_effect=AssertionError("not cached")):
            self.assertEqual(known_words.volume_types(path), types)
        write_mokuro(path, ["猫"])
        self.assertEqual([lemma for lemma, *_ in known_words.volume_types(path)], ["猫"])


@unittest.skipUnless(have_tagger(), "fugashi and unidic-lite are not installed")
class KnownWordsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        os.mkdir(os.path.join(self.temp.name, "series"))
        write_mokuro(os.path.join(self.temp.name, "series", "v2.mokuro"), ["猫が好き"])
        write_mokuro(os.path.join(self.temp.name, "series", "v10.mokuro"), ["猫"])
        for patch in (mock.patch.object(server, "ROOT", self.temp.name),
                      mock.patch.object(known_words, "CACHE_DIR", os.path.join(self.temp.name, "cache"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.server = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        connection.request("GET", path)
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def test_series_and_volume_counts(self):
        with mock.patch.object(known_words, "anki_words", return_value=words(known=["猫"])):
            status, body = self.get("/api/known-words?series=series")
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual([(v["name"], v["words"], v["known"]) for v in data["volumes"]], [("v2", 3, 2), ("v10", 1, 1)])
        self.assertEqual((data["series"]["words"], data["series"]["known"], data["series"]["unique"]), (4, 3, 3))
        self.assertEqual((data["ankiOffline"], data["knownWords"]), (False, 1))

    def post(self, texts):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        connection.request("POST", "/api/word-status", json.dumps({"texts": texts}), {"Content-Type": "application/json"})
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def test_word_status_of_book_text(self):
        with mock.patch.object(known_words, "anki_words", return_value=words(known=["猫"])):
            self.assertEqual(self.post(["猫が好き", ""]), (200, {
                "results": [[["猫", 3, "猫"], ["が"], ["好き", 0, "好き"]], []], "ankiOffline": False}))
        with mock.patch.object(known_words, "anki_words", return_value=None):
            self.assertEqual(self.post(["猫"]), (200, {"results": None, "ankiOffline": True}))

    def test_offline_anki_and_missing_series(self):
        with mock.patch.object(known_words, "anki_words", return_value=None):
            self.assertEqual(self.get("/api/known-words?series=series"), (200, b'{"ankiOffline": true}'))
            self.assertEqual(self.get("/api/known-words?series=missing")[0], 404)
            self.assertEqual(self.get("/api/known-words?series=..")[0], 404)


if __name__ == "__main__":
    unittest.main()
