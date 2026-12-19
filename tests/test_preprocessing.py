# tests/test_preprocessing.py
"""
Unit tests for text preprocessing, cleaning, and splitting utilities.
"""
import unittest

from last_fm_auto import preprocessing


class SplitArtistTrackTests(unittest.TestCase):
    def test_preserves_spacing_after_removed_parenthetical(self):
        cleaned_title = preprocessing.clean_youtube_title(
            "Nelly Furtado - Promiscuous (Official Music Video) ft. Timbaland"
        )

        self.assertEqual(
            cleaned_title,
            "Nelly Furtado - Promiscuous ft. Timbaland",
        )

    def test_strips_fullwidth_cjk_bracketed_junk(self):
        cases = [
            ("Lily Chou-Chou - グライド（Music Video）", "Lily Chou-Chou - グライド"),
            ("Artist - Track【Official Music Video】", "Artist - Track"),
            ("Artist - Track［Lyrics］", "Artist - Track"),
            ("Artist - Track「Official Audio」", "Artist - Track"),
            ("Artist - Track『Visualizer』", "Artist - Track"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(preprocessing.clean_youtube_title(raw), expected)

    def test_splits_youtube_title_with_en_dash_separator(self):
        cleaned_title = preprocessing.clean_youtube_title(
            "boygenius \u2013 Not Strong Enough (official music video)"
        )

        self.assertEqual(
            preprocessing.split_artist_track(cleaned_title, ["boygenius"]),
            {"artist": "boygenius", "track": "Not Strong Enough"},
        )

    def test_splits_common_unicode_dash_separators(self):
        for separator in ["-", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2212"]:
            with self.subTest(separator=separator.encode("unicode_escape").decode()):
                self.assertEqual(
                    preprocessing.split_artist_track(
                        f"boygenius {separator} Not Strong Enough",
                        ["boygenius"],
                    ),
                    {"artist": "boygenius", "track": "Not Strong Enough"},
                )

    def test_normalizes_youtube_channel_suffixes(self):
        self.assertEqual(
            preprocessing.normalize_youtube_channel_name("@boygenius - Topic"),
            "boygenius",
        )
        self.assertEqual(
            preprocessing.normalize_youtube_channel_name("AdeleVEVO"),
            "Adele",
        )
        self.assertEqual(
            preprocessing.normalize_youtube_channel_name("Official Arctic Monkeys"),
            "Arctic Monkeys",
        )
        self.assertEqual(
            preprocessing.normalize_youtube_channel_name("ModjoOfficial"),
            "Modjo",
        )

    def test_strictly_matches_youtube_channel_to_artist(self):
        self.assertEqual(
            preprocessing.match_youtube_channel_artist("boygenius - Topic", ["boygenius", "Boys Noize"])["artist"],
            "boygenius",
        )

    def test_rejects_noisy_youtube_channel_near_match(self):
        self.assertIsNone(
            preprocessing.match_youtube_channel_artist("Some Music Channel", ["Some Musician"])["artist"],
        )

    def test_does_not_split_on_featured_artist(self):
        artists = ["Earl Sweatshirt", "Navy Blue", "Jane Remover"]
        for query in [
            "The Mint feat. Navy Blue",
            "The Mint (feat. Navy Blue)",
            "The Mint ft. Navy Blue",
            "The Mint featuring Navy Blue",
            "Uncanny long arms (with Jane Remover)",
        ]:
            with self.subTest(query=query):
                self.assertEqual(
                    preprocessing.split_artist_track(query, artists),
                    {"artist": None, "track": query},
                )

        # Dash-separated primary artist still splits cleanly
        self.assertEqual(
            preprocessing.split_artist_track("Earl Sweatshirt - The Mint feat. Navy Blue", artists),
            {"artist": "Earl Sweatshirt", "track": "The Mint feat. Navy Blue"},
        )


class AbbreviationExpansionTests(unittest.TestCase):
    def test_expands_abbreviation_at_beginning_of_query(self):
        self.assertEqual(
            preprocessing.expand_abbreviations("am I made of chalk"),
            "Arctic Monkeys I made of chalk",
        )

    def test_expands_abbreviation_at_end_of_query(self):
        self.assertEqual(
            preprocessing.expand_abbreviations("chalk is what I am"),
            "chalk is what I Arctic Monkeys",
        )

    def test_does_not_expand_abbreviation_in_middle_of_query(self):
        self.assertEqual(
            preprocessing.expand_abbreviations("I am made of chalk"),
            "I am made of chalk",
        )

    def test_expands_entire_query_when_it_is_abbreviation(self):
        self.assertEqual(
            preprocessing.expand_abbreviations("am"),
            "Arctic Monkeys",
        )


if __name__ == "__main__":
    unittest.main()

