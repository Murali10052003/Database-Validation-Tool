"""Generate the Japanese-text test tables and their target-side anomalies.

    python tests/live_data/generate_japanese.py

Writes oracle/japanese.sql, postgres/japanese.sql and postgres/japanese_anomalies.sql. Every
non-ASCII character is written as an escape (UNISTR in Oracle, U&'' in PostgreSQL), so the scripts
load the same text whatever the client character set (NLS_LANG, client_encoding) is.

FDV_JAPANESE      10,000 rows: kanji names, katakana, half-width katakana, addresses with
                  full-width digits, notes with symbols (wave dash, circled digits, ㈱, ￥ ...).
FDV_JAPANESE_KEY  500 rows whose primary key is Japanese text.

Generated scripts are ASCII only; keep the anomaly descriptions ASCII too.
The anomalies damage single rows in PostgreSQL the way migrations damage Japanese text. Every one
must be reported as "Different values" in the named column (or, for key damage, as one row
missing in target plus one row only in target).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROWS = 10_000
KEY_ROWS = 500

SURNAMES = ["山田", "佐藤", "鈴木", "高橋", "田中", "渡辺", "伊藤", "中村", "小林", "髙橋", "齋藤",
            "渡邊", "𠮷田"]
GIVEN = ["太郎", "花子", "一郎", "さくら", "翔太", "美咲", "健", "陽菜"]
KANA = ["カブシキガイシャテスト", "ヤマダショウジ", "スズキデンキ", "ニホンコウギョウ",
        "トウキョウボウエキ", "サトウショウテン", "タナカセイサクショ"]
HANKAKU = ["ｶﾌﾞｼｷｶﾞｲｼｬ", "ﾔﾏﾀﾞｼｮｳｼﾞ", "ｽｽﾞｷﾃﾞﾝｷ", "ﾆﾎﾝｺｳｷﾞｮｳ", "ﾄｳｷｮｳﾎﾞｳｴｷ"]
ADDRESSES = ["東京都千代田区丸の内１－２－３", "大阪府大阪市北区梅田２丁目４番９号",
             "北海道札幌市中央区北１条西２丁目", "福岡県福岡市博多区博多駅前３－２－１",
             "神奈川県横浜市西区みなとみらい２－２－１", "京都府京都市下京区烏丸通七条下ル"]
NOTES = ["納期：〜３月末", "①②③ 優先対応", "㈱テスト 様", "価格 ￥１，０００（税込）",
         "「重要」※要確認", "半角ｶﾅ混在 abc 123", "髙橋様 宛", "～全角チルダ～", "温度 −５℃",
         "見積―回答待ち", "区切り‖記号"]

COLUMNS = {
    "name_kanji": (SURNAMES, GIVEN),
    "name_kana": (KANA,),
    "name_hankaku": (HANKAKU,),
    "address": (ADDRESSES,),
    "note": (NOTES,),
}


def value(column: str, n: int) -> str:
    return "".join(values[n % len(values)] for values in COLUMNS[column])


def key_value(n: int) -> str:
    return f"{KANA[n % len(KANA)]}-{n}"


# -- escaping ---------------------------------------------------------------------------------

def ora(text: str) -> str:
    """An Oracle literal of ``text`` in the database character set (ASCII-only script)."""
    out = []
    for ch in text:
        if ch == "'":
            out.append("''")
        elif ch == "\\":
            out.append("\\005C")
        elif ord(ch) < 128:
            out.append(ch)
        else:
            units = ch.encode("utf-16-be")
            out.extend(f"\\{units[i]:02X}{units[i + 1]:02X}" for i in range(0, len(units), 2))
    # TO_CHAR: UNISTR returns NVARCHAR2; mixing NCHAR and CHAR in a CASE raises ORA-12704.
    return f"TO_CHAR(UNISTR('{''.join(out)}'))"


def pg(text: str) -> str:
    out = []
    for ch in text:
        if ch == "'":
            out.append("''")
        elif ch == "\\":
            out.append("\\\\")
        elif ord(ch) < 128:
            out.append(ch)
        elif ord(ch) <= 0xFFFF:
            out.append(f"\\{ord(ch):04X}")
        else:
            out.append(f"\\+{ord(ch):06X}")
    return f"U&'{''.join(out)}'"


def case(values: list[str], oracle: bool, indent: str = "       ") -> str:
    head = f"CASE MOD(n, {len(values)})" if oracle else f"CASE n % {len(values)}"
    lit = ora if oracle else pg
    lines = [head] + [f"{indent}  WHEN {i} THEN {lit(v)}" for i, v in enumerate(values)]
    return f"\n{indent}".join([*lines, "END"])


def column_expr(column: str, oracle: bool) -> str:
    return " || ".join(case(values, oracle) for values in COLUMNS[column])


# -- damage done by migrations ----------------------------------------------------------------

def _sjis_ok(text: str) -> bool:
    try:
        text.encode("cp932")
    except UnicodeEncodeError:
        return False
    return True


def _replace_first(text: str, count: int, mark: str) -> str:
    out, left = [], count
    for ch in text:
        if left and not ch.isascii():
            out.append(mark)
            left -= 1
        else:
            out.append(ch)
    return "".join(out)


Damage = tuple[str, str, Callable[[str], bool], Callable[[str], str]]

DAMAGE: list[Damage] = [
    ("name_kanji", "UTF-8 bytes read as Shift-JIS (mojibake)", _sjis_ok,
     lambda v: v.encode("utf-8").decode("cp932", "replace")),
    ("name_kana", "Shift-JIS bytes read as Windows-1252 (mojibake)", _sjis_ok,
     lambda v: v.encode("cp932").decode("cp1252", "replace")),
    ("address", "Shift-JIS bytes read as UTF-8 (U+FFFD runs)", _sjis_ok,
     lambda v: v.encode("cp932").decode("utf-8", "replace")),
    ("name_kanji", "Mojibake cut short by the column length", _sjis_ok,
     lambda v: v.encode("utf-8").decode("cp932", "replace")[:5]),
    ("address", "Unconvertible characters replaced by ?", lambda v: True,
     lambda v: "".join(c if c.isascii() else "?" for c in v)),
    ("note", "Two characters replaced by U+FFFD", lambda v: True,
     lambda v: _replace_first(v, 2, "\ufffd")),
    ("note", "Wave dash U+301C became full-width tilde U+FF5E", lambda v: "\u301c" in v,
     lambda v: v.replace("\u301c", "\uff5e")),
    ("note", "Minus sign U+2212 became full-width hyphen-minus U+FF0D", lambda v: "\u2212" in v,
     lambda v: v.replace("\u2212", "\uff0d")),
    ("name_kanji", "Variant kanji U+9AD9 became U+9AD8 (taka)", lambda v: "髙" in v,
     lambda v: v.replace("髙", "高")),
    ("name_kanji", "Character outside Shift-JIS (U+20BB7) became ?", lambda v: "𠮷" in v,
     lambda v: v.replace("𠮷", "?")),
    ("name_hankaku", "Half-width katakana converted to full-width", lambda v: True,
     lambda v: unicodedata.normalize("NFKC", v)),
    ("name_kana", "Voiced kana decomposed (NFD: base kana + combining mark)",
     lambda v: "ガ" in v or "ジ" in v,
     lambda v: unicodedata.normalize("NFD", v)),
    ("address", "Full-width digits converted to half-width", lambda v: "１" in v,
     lambda v: unicodedata.normalize("NFKC", v)),
    ("name_kana", "Trailing full-width space added", lambda v: True, lambda v: v + "\u3000"),
    ("name_kanji", "Real edit (different name)", lambda v: True, lambda v: "変更済み太郎"),
]

KEY_DAMAGE: list[tuple[str, Callable[[str], bool], Callable[[str], str]]] = [
    ("Key: UTF-8 bytes read as Shift-JIS (mojibake)", _sjis_ok,
     lambda v: v.encode("utf-8").decode("cp932", "replace")),
    ("Key: voiced kana decomposed (NFD)", lambda v: "ガ" in v or "ジ" in v,
     lambda v: unicodedata.normalize("NFD", v)),
]


def pick_rows() -> list[tuple[int, str, str, str]]:
    """``(id, column, description, damaged value)``: one distinct row per kind of damage."""
    used: set[int] = set()
    picked = []
    for column, description, applies, damage in DAMAGE:
        n = 101
        while n in used or not applies(value(column, n)) or damage(value(column, n)) == value(
                column, n):
            n += 1
        used.add(n)
        picked.append((n, column, description, damage(value(column, n))))
    return picked


def pick_keys() -> list[tuple[int, str, str]]:
    used: set[int] = set()
    picked = []
    for description, applies, damage in KEY_DAMAGE:
        n = 51
        while n in used or not applies(key_value(n)):
            n += 1
        used.add(n)
        picked.append((n, description, damage(key_value(n))))
    return picked


# -- scripts ----------------------------------------------------------------------------------

HEADER = "-- Generated by tests/live_data/generate_japanese.py; edit that file, not this one.\n"


def oracle_script() -> str:
    select = ",\n       ".join(column_expr(c, True) for c in COLUMNS)
    key = case(KANA, True) + " || '-' || TO_CHAR(n)"
    return HEADER + f"""-- Japanese text tables (source side).
--   sqlplus fdv_test/<password>@//<host>:1521/FREEPDB1 @japanese.sql
SET DEFINE OFF FEEDBACK ON VERIFY OFF
WHENEVER SQLERROR EXIT SQL.SQLCODE
BEGIN
  FOR t IN (SELECT table_name FROM user_tables
             WHERE table_name IN ('FDV_JAPANESE', 'FDV_JAPANESE_KEY')) LOOP
    EXECUTE IMMEDIATE 'DROP TABLE ' || t.table_name || ' PURGE';
  END LOOP;
END;
/
CREATE TABLE fdv_japanese (
  id            NUMBER(9)           NOT NULL,
  name_kanji    VARCHAR2(100 CHAR),
  name_kana     VARCHAR2(100 CHAR),
  name_hankaku  VARCHAR2(100 CHAR),
  address       VARCHAR2(200 CHAR),
  note          VARCHAR2(200 CHAR),
  CONSTRAINT fdv_japanese_pk PRIMARY KEY (id)
);
INSERT INTO fdv_japanese
SELECT n,
       {select}
FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= {ROWS});
CREATE TABLE fdv_japanese_key (
  code  VARCHAR2(100 CHAR)  NOT NULL,
  val   NUMBER(9),
  CONSTRAINT fdv_japanese_key_pk PRIMARY KEY (code)
);
INSERT INTO fdv_japanese_key
SELECT {key}, n
FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= {KEY_ROWS});
COMMIT;
EXEC DBMS_STATS.GATHER_TABLE_STATS(USER, 'FDV_JAPANESE')
EXEC DBMS_STATS.GATHER_TABLE_STATS(USER, 'FDV_JAPANESE_KEY')
SELECT table_name, num_rows FROM user_tables
 WHERE table_name IN ('FDV_JAPANESE', 'FDV_JAPANESE_KEY') ORDER BY table_name;
EXIT
"""


def postgres_script() -> str:
    select = ",\n       ".join(column_expr(c, False) for c in COLUMNS)
    key = case(KANA, False) + " || '-' || n"
    return HEADER + f"""-- Japanese text tables (target side), identical to oracle/japanese.sql.
--   psql "<connection>" -f japanese.sql
\\set ON_ERROR_STOP on
SET search_path TO fdv_test;
DROP TABLE IF EXISTS fdv_japanese, fdv_japanese_key;
CREATE TABLE fdv_japanese (
  id            integer PRIMARY KEY,
  name_kanji    varchar(100),
  name_kana     varchar(100),
  name_hankaku  varchar(100),
  address       varchar(200),
  note          varchar(200)
);
INSERT INTO fdv_japanese
SELECT n,
       {select}
FROM generate_series(1, {ROWS}) AS g(n);
CREATE TABLE fdv_japanese_key (
  code  varchar(100) PRIMARY KEY,
  val   integer
);
INSERT INTO fdv_japanese_key
SELECT {key}, n
FROM generate_series(1, {KEY_ROWS}) AS g(n);
ANALYZE fdv_japanese, fdv_japanese_key;
SELECT 'fdv_japanese' AS table_name, count(*) FROM fdv_japanese
UNION ALL SELECT 'fdv_japanese_key', count(*) FROM fdv_japanese_key;
"""


def anomalies_script() -> str:
    rows, keys = pick_rows(), pick_keys()
    expected = "\n".join(f"--   ID {n:>5}  {column.upper():<13} {description}"
                         for n, column, description, _ in rows)
    expected_keys = "\n".join(f"--   val {n:>4}  {description}" for n, description, _ in keys)
    updates = "\n".join(
        f"-- {description}\nUPDATE fdv_japanese SET {column} = {pg(damaged)} WHERE id = {n};"
        for n, column, description, damaged in rows)
    key_updates = "\n".join(
        f"-- {description}\nUPDATE fdv_japanese_key SET code = {pg(damaged)} WHERE val = {n};"
        for n, description, damaged in keys)
    return HEADER + f"""-- Japanese text damage on the target. Run after japanese.sql on both sides and a clean compare.
--   psql "<connection>" -f japanese_anomalies.sql
--
-- Expected result, FDV_JAPANESE: {len(rows)} rows "Different values", one column each:
{expected}
-- Expected result, FDV_JAPANESE_KEY: {len(keys)} missing in target + {len(keys)} only in target
-- (a damaged key no longer matches its source row):
{expected_keys}
\\set ON_ERROR_STOP on
SET search_path TO fdv_test;
BEGIN;
{updates}
{key_updates}
COMMIT;
ANALYZE fdv_japanese, fdv_japanese_key;
"""


def main() -> None:
    (HERE / "oracle" / "japanese.sql").write_text(oracle_script(), encoding="ascii", newline="\n")
    (HERE / "postgres" / "japanese.sql").write_text(postgres_script(), encoding="ascii",
                                                    newline="\n")
    (HERE / "postgres" / "japanese_anomalies.sql").write_text(anomalies_script(),
                                                              encoding="ascii", newline="\n")
    for n, column, description, _ in pick_rows():
        print(f"ID {n:>5}  {column:<13} {description}")
    for n, description, _ in pick_keys():
        print(f"key val {n:>3}  {description}")


if __name__ == "__main__":
    main()
