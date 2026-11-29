"""法人番号公表サイトの CSV(zip) を raw_stage に投入する。

    # 全件
    uv run python scripts/load_houjin.py data/raw/31_tottori_all_20261030.zip
    uv run python scripts/load_houjin.py <zip> --city-code 201 --city-code 202
    # 差分（ファイル名が diff_ で始まるものを差分として扱う）
    uv run python scripts/load_houjin.py data/raw/diff_20261102.zip --pref-code 31

差分の取り込み条件:
    「--pref-code / --city-code の範囲内」または「その日より前に raw_stage に入った法人番号」。
    差分は日付順に適用する（全件より後の日付で、未投入の日は投入済みの差分より後であること）。
"""
from __future__ import annotations

import argparse
import csv
import io
import os
import re
import sys
import zipfile
from collections.abc import Iterator
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg

# ---------------------------------------------------------------------------
# 1. 列定義
# ---------------------------------------------------------------------------
# リソース定義書（ダウンロードファイル）項番 7〜36 の並び順。
COLUMNS = [
    "sequence_number", "corporate_number", "process", "correct", "update_date",
    "change_date", "name", "name_image_id", "kind", "prefecture_name",
    "city_name", "street_number", "address_image_id", "prefecture_code",
    "city_code", "post_code", "address_outside", "address_outside_image_id",
    "close_date", "close_cause", "successor_corporate_number", "change_cause",
    "assignment_date", "latest", "en_name", "en_prefecture_name",
    "en_city_name", "en_address_outside", "furigana", "hihyoji",
]
META_COLUMNS = ["_source_file", "_file_date", "_loaded_at"]

SCHEMA = "raw_stage"
TABLE = "houjin_bangou"
CORPORATE_NUMBER_RE = re.compile(r"^\d{13}$")
DIFF_PREFIX = "diff_"


class NoRowError(Exception):
    """投入件数が0件。トランザクションを巻き戻すために送出する。"""



# ---------------------------------------------------------------------------
# 2. DB 接続とテーブル作成
# ---------------------------------------------------------------------------
def connect() -> psycopg.Connection:
    missing = [k for k in ("PGDATABASE", "PGUSER", "PGPASSWORD") if k not in os.environ]
    if missing:
        sys.exit(f"環境変数が未設定です: {', '.join(missing)}")
    return psycopg.connect(
        host=os.environ.get("PGHOST", "localhost"),
        port=os.environ.get("PGPORT", "5433"),
        dbname=os.environ.get("PGDATABASE"),
        user=os.environ.get("PGUSER"),
        password=os.environ.get("PGPASSWORD"),
        autocommit=True,
    )


def ensure_table(conn: psycopg.Connection) -> None:
    source_cols = ",\n   ".join(f"{c} text" for c in COLUMNS)
    conn.execute(f"create schema if not exists {SCHEMA}")
    conn.execute(f"""
        create table if not exists {SCHEMA}.{TABLE} (
            {source_cols},
            _source_file text not null,
            _file_date date not null,
            _loaded_at timestamptz not null
        )
    """)


# ---------------------------------------------------------------------------
# 3. zip から CSV を読む
# ---------------------------------------------------------------------------
def parse_file_date(path: Path, override: str | None) -> date:
    if override:
        return date.fromisoformat(override)
    m = re.search(r"(\d{8})", path.name)
    if not m:
        sys.exit(r"ファイル名から日付を取れません: {path.name} (--file-date で指摘してください)")
    return datetime.strptime(m.group(1), "%Y%m%d").date()


def read_rows(path: Path) -> Iterator[list[str]]:
    with zipfile.ZipFile(path) as zf:
        members = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
        if not members:
            sys.exit(f"zip 内に CSV がありません: {path.name}")
        for member in members: # 300MB 超は分割されるため全 CSV を順に読む
            with zf.open(member) as raw:
                text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
                for lineno, row in enumerate(csv.reader(text), start=1):
                    if lineno == 1 and not CORPORATE_NUMBER_RE.match(row[1] if len(row) > 1 else ""):
                        continue # ヘッダー行があれば読み飛ばす
                    if len(row) != len(COLUMNS):
                        sys.exit(f"{member}:{lineno} 列数が {len(row)} (期待値 {len(COLUMNS)})")
                    yield row



# ---------------------------------------------------------------------------
# 4. 差分の前提チェックと、追跡対象の法人番号
# ---------------------------------------------------------------------------
def check_diff_order(conn: psycopg.Connection, source_file: str, file_date: date) -> None:
    row = conn.execute(
        f"""
        select
            max(_file_date) filter (where not starts_with(_source_file, %(p)s)),
            max(_file_date) filter (where starts_with(_source_file, %(p)s)),
            coalesce(bool_or(_source_file = %(f)s), false)
        from {SCHEMA}.{TABLE}
        """,
        {"p": DIFF_PREFIX, "f": source_file},
    ).fetchone()
    assert row is not None # 制約クエリは必ず1行返す
    full_max, diff_max, already_loaded = row

    if full_max is None:
        sys.exit("全件データが未投入です。先に全件を投入してください")
    if file_date <= full_max:
        sys.exit(f"{source_file}: 全件({full_max}) に反映済みの日付です")
    if not already_loaded and diff_max is not None and file_date < diff_max:
        sys.exit(f"{source_file}: 投入済みの差分 ({diff_max}) より前の日付です。日付順に適用してください。")


def known_corporate_numbers(conn: psycopg.Connection, file_date: date) -> set[str]:
    rows = conn.execute(
        f"select distinct corporate_number from {SCHEMA}.{TABLE} where _file_date < %s",
        (file_date,),
    ).fetchall()
    return {r[0] for r in rows}



# ---------------------------------------------------------------------------
# 5. 絞り込み
# ---------------------------------------------------------------------------
def filter_rows(
        rows: Iterator[list[str]],
        pref_code: str | None,
        city_codes: set[str],
        knowm: set[str],
) -> Iterator[list[str]]:
    i_corp = COLUMNS.index("corporate_number")
    i_pref = COLUMNS.index("prefecture_code")
    i_city = COLUMNS.index("city_code")
    for row in rows:
        in_range = (not pref_code or row[i_pref] == pref_code) and (
            not city_codes or row[i_pref] in city_codes
        )
        if in_range or row[i_corp] in knowm:
            yield row



# ---------------------------------------------------------------------------
# 6. 投入（同じファイルは入れ直す＝冪等。0件なら巻き戻す）
# ---------------------------------------------------------------------------
def load(conn: psycopg.Connection, rows: Iterator[list[str]], source_file: str, file_date: date) -> tuple[int, int]:
    loaded_at = datetime.now(timezone.utc)
    cols = ", ".join(COLUMNS + META_COLUMNS)
    inserted = 0
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(f"delete from {SCHEMA}.{TABLE} where _source_file = %s", (source_file,))
            deleted = cur.rowcount
            with cur.copy(f"copy {SCHEMA}.{TABLE} ({cols}) from stdin") as copy:
                for row in rows:
                    copy.write_row([*row, source_file, file_date, loaded_at])
                    inserted += 1
        if inserted == 0:
            raise NoRowError # transaction ブロックを例外で抜ける → delete も含めてロールバック
    return deleted, inserted


def summarize(conn: psycopg.Connection, source_file: str, pref_code: str | None) -> None:
    rows = conn.execute(
        f"""
        select process,
               count(*),
               count(*) filter (where %(pref)s::text is not null and prefecture_code <> %(pref)s)
        from {SCHEMA}.{TABLE}
        where _source_file = %(f)s
        group by process
        order by process
        """,
        {"pref": pref_code, "f": source_file},
    ).fetchall()
    print("処理区分別の件数（うち範囲外）:")
    for process, n, outside in rows:
        print(f" {process}: {n} ({outside})")


# ---------------------------------------------------------------------------
# 7. エントリポイント
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("zip_path", type=Path)
    parser.add_argument("--pref-code", help="都道府県コード2桁（例: 31）")
    parser.add_argument("--city-code", action="append", default=[], help="市区町村コード3桁。複数指定可")
    parser.add_argument("--file-date", help="ファイル日付 YYYY-MM-DD（ファイル名から取れない場合）")
    args = parser.parse_args()

    if not args.zip_path.exists():
        sys.exit(f"ファイルがありません: {args.zip_path}")

    file_date = parse_file_date(args.zip_path, args.file_date)
    source_file = args.zip_path.name
    is_diff = source_file.startswith(DIFF_PREFIX)
    if is_diff and not args.pref_code:
        sys.exit("差分は全国分のため --pref-code を指定してください")

    with connect() as conn:
        ensure_table(conn)
        known: set[str] = set()
        if is_diff:
            check_diff_order(conn, source_file, file_date)
            known = known_corporate_numbers(conn, file_date)

        rows = filter_rows(read_rows(args.zip_path), args.pref_code, set(args.city_code), known)
        try:
            deleted, inserted = load(conn, rows, source_file, file_date)
        except UnicodeDecodeError:
            sys.exit("UTF-8 で読めません。CSV「Unicode」版の zip か確認してください")
        except NoRowError:
            if is_diff:
                print(f"{source_file}: 対象の行が0件のため投入しません（既存データも変更なし）")
                return
            sys.exit(f"{source_file}: 0件のため投入しません。絞り込み条件を確認してください")
        
        print(f"{source_file} (file_date={file_date}): 削除 {deleted} 件 → 投入 {inserted} 件")
        summarize(conn, source_file, args.pref_code)

if __name__ == "__main__":
    main()

