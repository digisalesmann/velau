# The News screen used to show whatever NewsAPI matched (sports, films) because
# the query's single quotes were ignored. Only gold and its macro drivers pass.

import pytest

from news.news_pipeline import XAU_QUERY, classify, filter_relevant


@pytest.mark.parametrize("title,want", [
    ("Gold prices hit record high as Fed rate cut bets grow", "gold"),
    ("Spot gold steadies near $2,700 an ounce", "gold"),
    ("Gold slips as dollar firms ahead of US CPI data", "gold"),
    ("XAU/USD Price Forecast: bulls eye 2,750", "gold"),
    ("Central banks keep buying gold at record pace", "gold"),
    ("Treasury yields climb after hot inflation report", "macro"),
    ("Fed officials signal patience on interest rates", "macro"),
    ("Olympic champion wins gold medal in Paris", None),
    ("Golden State Warriors beat the Lakers", None),
    ("Goldman Sachs reports quarterly earnings", None),
    ("Inflation hits restaurants hard this holiday season", None),
    ("Nets at Knicks game preview: How to watch, injuries, starting lineups", None),
    ("Boxing Day test live updates: Black Caps v Australia", None),
])
def test_classify(title, want):
    assert classify({"title": title}) == want


def test_filter_drops_noise_dedupes_and_sorts():
    raw = [
        {"title": "Nets vs Knicks preview", "publishedAt": "2026-12-28T10:00:00Z"},
        {"title": "Gold rallies as dollar weakens", "publishedAt": "2026-12-28T09:00:00Z"},
        {"title": "Gold rallies as dollar weakens!", "publishedAt": "2026-12-28T08:00:00Z"},
        {"title": "[Removed]", "publishedAt": "2026-12-28T11:00:00Z"},
        {"title": "Fed holds interest rates steady", "publishedAt": "2026-12-28T12:00:00Z"},
    ]
    out = filter_relevant(raw)
    assert [a["title"] for a in out] == ["Fed holds interest rates steady", "Gold rallies as dollar weakens"]
    assert [a["topic"] for a in out] == ["macro", "gold"]


def test_query_uses_double_quoted_phrases():
    assert "'" not in XAU_QUERY
    assert '"gold price"' in XAU_QUERY
