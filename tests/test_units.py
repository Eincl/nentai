import struct
from pathlib import Path

import numpy as np
import pytest

from nentai import query as q
from nentai.hitomi.client import Gg
from nentai.hitomi.gallery import parse_gallery_info, real_full_path_from_hash
from nentai.hitomi.search import SearchArgs, SortMode, decode_node, nozomi_url
from nentai.store import Store

GG_JS = """'use strict';
gg = { m: function(g) {
var o = 0;
switch (g) {
case 3070:
case 483:
o = 1; break;
}
return o;
},
s: function(h) { var m = /(..)(.)$/.exec(h); return parseInt(m[2]+m[1], 16).toString(10); },
b: '1795233602/'
};
"""


def ids(*xs: int) -> np.ndarray:
    return np.array(xs, dtype=np.int32)


def test_gg_parse_and_s() -> None:
    default, cases, b = Gg.parse(GG_JS)
    assert default == 0
    assert cases == {3070: 1, 483: 1}
    assert b == "1795233602/"
    assert Gg.s("0" * 61 + "e31") == str(int("1e3", 16))


def test_real_full_path() -> None:
    h = "a" * 61 + "b2c"
    assert real_full_path_from_hash(h) == f"c/b2/{h}"


def test_parse_gallery_info_genders() -> None:
    js = (
        'var galleryinfo = {"title":"T","type":"manga","language":"korean","date":"2026-01-01",'
        '"tags":[{"tag":"catgirl","female":"1","male":""},{"tag":"catboy","female":"","male":"1"},'
        '{"tag":"digital"}],"artists":[{"artist":"a","url":""}],"parodys":null,'
        '"files":[{"hash":"h","name":"1.jpg","width":100,"height":200,"hasavif":1}],"related":[5]}'
    )
    g = parse_gallery_info(7, js)
    assert g.tags == ["female:catgirl", "male:catboy", "digital"]
    assert g.artists == ["a"] and g.series == []
    assert g.summary()["cover_ratio"] == 0.5
    assert g.related == [5]


def test_nozomi_urls() -> None:
    base = "https://ltn.gold-usergeneratedcontent.net/n"
    assert (
        nozomi_url(SearchArgs("all", "index", "all"), SortMode.DATE_ADDED)
        == f"{base}/index-all.nozomi"
    )
    assert (
        nozomi_url(SearchArgs.from_term("female:big breasts"), SortMode.DATE_ADDED)  # type: ignore[arg-type]
        == f"{base}/tag/female:big%20breasts-all.nozomi"
    )
    assert (
        nozomi_url(SearchArgs.from_term("language:korean"), SortMode.POPULAR_WEEK)  # type: ignore[arg-type]
        == f"{base}/popular/week-korean.nozomi"
    )
    assert (
        nozomi_url(SearchArgs.from_term("artist:abc"), SortMode.POPULAR_YEAR)  # type: ignore[arg-type]
        == f"{base}/artist/popular/year/abc-all.nozomi"
    )
    assert SearchArgs.from_term("plain") is None


def test_decode_node() -> None:
    raw = struct.pack(">i", 2)
    raw += struct.pack(">i", 4) + b"\x01\x02\x03\x04"
    raw += struct.pack(">i", 4) + b"\x05\x06\x07\x08"
    raw += struct.pack(">i", 2) + struct.pack(">qi", 100, 20) + struct.pack(">qi", 200, 40)
    raw += struct.pack(">" + "q" * 17, *range(17))
    node = decode_node(raw)
    assert node.keys == [b"\x01\x02\x03\x04", b"\x05\x06\x07\x08"]
    assert node.datas == [(100, 20), (200, 40)]
    assert node.sub_node_addresses == list(range(17))


def test_parse_query() -> None:
    assert q.parse("") is None
    assert q.parse("female:big_breasts") == q.Tag("female", "big breasts")
    parsed = q.parse("Artist:ABC -male:yaoi a|tag:b")
    assert parsed == q.And(
        (
            q.Tag("artist", "abc"),
            q.Not(q.Tag("male", "yaoi")),
            q.Or((q.Tag(None, "a"), q.Tag("tag", "b"))),
        )
    )
    assert q.to_text(parsed) == "artist:abc -male:yaoi a|tag:b"
    assert q.parse("unknown:thing") == q.Tag(None, "unknown:thing")


def test_apply_defaults() -> None:
    base = q.parse("female:glasses")
    out = q.apply_defaults(base, ["korean", "english"], ["male:yaoi"])
    assert q.to_text(out) == "female:glasses language:korean|language:english -male:yaoi"
    # an explicit language in the query wins over the default
    out = q.apply_defaults(q.parse("language:japanese"), ["korean"], [])
    assert q.to_text(out) == "language:japanese"
    assert q.apply_defaults(None, [], []) is None


def test_set_ops_keep_order() -> None:
    assert q.intersect(ids(5, 4, 3, 2), ids(2, 4)).tolist() == [4, 2]
    assert q.subtract(ids(5, 4, 3), ids(4)).tolist() == [5, 3]
    assert q.union([ids(3, 1), ids(2, 3, 9)]).tolist() == [3, 1, 2, 9]
    assert q.ranked_by(ids(1, 7, 3), ids(9, 3, 8, 1)).tolist() == [3, 1, 7]


async def test_evaluate() -> None:
    table = {
        "female:a": ids(9, 8, 7, 6, 5),
        "female:b": ids(8, 6, 4),
        "male:c": ids(6),
        "x": ids(1, 2),
    }
    calls: list[str] = []

    async def lookup(t: q.Tag) -> np.ndarray:
        calls.append(str(t))
        return table.get(str(t), ids())

    async def everything() -> np.ndarray:
        calls.append("*")
        return ids(9, 8, 7, 6, 5, 4, 3, 2, 1)

    r = await q.evaluate(q.parse("female:a female:b -male:c"), lookup, everything)
    assert r.tolist() == [8]
    assert "*" not in calls
    r = await q.evaluate(q.parse("-female:a"), lookup, everything)
    assert r.tolist() == [4, 3, 2, 1]
    r = await q.evaluate(q.parse("female:b|x"), lookup, everything)
    assert sorted(r.tolist()) == [1, 2, 4, 6, 8]
    assert q.needs_ranking(q.parse("female:b|x"))
    assert not q.needs_ranking(q.parse("female:a -female:b"))
    assert q.needs_ranking(q.parse("hello"))


def test_store_watch_flow(tmp_path: Path) -> None:
    s = Store(tmp_path / "db.sqlite3")
    s.add_watch("artist:a")
    assert s.watch_checked("artist:a", [10, 9, 8]) == []  # first check only remembers
    assert s.watch_checked("artist:a", [12, 11, 10, 9]) == [12, 11]
    assert s.watch("artist:a")["new_ids"] == [12, 11]  # type: ignore[index]
    assert s.watch_checked("artist:a", [13, 12, 11]) == [13]
    assert s.watch("artist:a")["new_ids"] == [13, 12, 11]  # type: ignore[index]
    s.mark_watch_seen("artist:a")
    assert s.watch("artist:a")["new_ids"] == []  # type: ignore[index]
    s.watch_checked("artist:a", [], error="Timeout")
    assert s.watch("artist:a")["error"] == "Timeout"  # type: ignore[index]
    assert s.watch("artist:a")["seen"] == [13, 12, 11]  # type: ignore[index]
    s.close()


def test_store_settings_and_history(tmp_path: Path) -> None:
    s = Store(tmp_path / "db.sqlite3")
    assert s.settings()["reader_mode"] == "vertical"
    s.update_settings({"reader_mode": "single", "unknown": 1})
    assert s.settings()["reader_mode"] == "single"
    for i in range(60):
        s.record_search(f"q{i}")
    assert len(s.search_history()) == 50
    assert s.search_history()[0] == "q59"
    s.record_read(1, 2, 10)
    s.record_read(1, 5, 10)
    rows, total = s.history(0, 10)
    assert total == 1 and rows[0]["page"] == 5
    s.close()


@pytest.mark.parametrize("sort", list(SortMode))
def test_sort_mode_keys(sort: SortMode) -> None:
    assert sort.order_by in ("date", "popular")
    assert sort.order_by_key
