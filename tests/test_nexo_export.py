import ast
import sqlite3
import unittest
from pathlib import Path


class NexoSalesDateFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Load the production SQL without importing database drivers or FastAPI.
        module = ast.parse(
            (Path(__file__).resolve().parents[1] / "main.py").read_text(
                encoding="utf-8"
            )
        )
        query = next(
            ast.literal_eval(statement.value)
            for statement in module.body
            if isinstance(statement, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "NEXO_EXPORT_QUERY"
                for target in statement.targets
            )
        )
        lines_query = query.split("\nLinie AS (", 1)[1].split(
            "\n),\nDokProdukt AS (", 1
        )[0]
        # SQLite equivalents: IFNULL, plain string literals and a single % (%% is the pymssql escape).
        predicate = (
            lines_query.rsplit("\n    WHERE ", 1)[1]
            .replace("ISNULL(", "IFNULL(")
            .replace("N'", "'")
            .replace("%%", "%")
        )
        cls.query = f"""
            WITH Dokumenty AS (
                SELECT 1 AS Id, ? AS Symbol, ? AS DataSprzedazy,
                       ? AS DataWydaniaWystawienia,
                       NULL AS DokumentKorygowanyId,
                       ? AS DokumentHandlowy_SprzedazZaliczkowa,
                       ? AS NumerWewnetrzny_PelnaSygnatura
            ),
            Zal AS (
                SELECT IFNULL(DokumentHandlowy_SprzedazZaliczkowa, 1) AS Typ FROM Dokumenty
            )
            SELECT d.DataSprzedazy, d.DataWydaniaWystawienia
            FROM Dokumenty d
            LEFT JOIN Dokumenty dk ON dk.Id = d.DokumentKorygowanyId
            CROSS JOIN Zal zal
            CROSS JOIN (SELECT ? AS DataOd, ? AS DataDo) c
            WHERE {predicate}
        """

    def selected_rows(
        self, symbol, sale_date, issue_date, start_date, end_date, advance_type=1,
        number="FS 1/11/2026",
    ):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        return connection.execute(
            self.query,
            (symbol, sale_date, issue_date, advance_type, number, start_date, end_date),
        ).fetchall()

    def test_n_series_is_excluded(self):
        for number, expected in (
            ("N/ 292/11/2026", []),
            ("FS 292/11/2026", [("2026-11-15", "2026-11-15")]),
            (None, [("2026-11-15", "2026-11-15")]),
        ):
            with self.subTest(number=number):
                self.assertEqual(
                    self.selected_rows(
                        "FS", "2026-11-15", "2026-11-15",
                        "2026-11-01", "2026-12-01", number=number,
                    ),
                    expected,
                )

    def test_document_crossing_months_is_in_both_exports(self):
        for symbol in ("FS", "FL", "KFS", "KFL"):
            for start, end in (
                ("2026-11-01", "2026-12-01"),
                ("2026-12-01", "2027-01-01"),
            ):
                with self.subTest(symbol=symbol, start=start):
                    self.assertEqual(
                        self.selected_rows(
                            symbol, "2026-11-24", "2026-12-04", start, end
                        ),
                        [("2026-11-24", "2026-12-04")],
                    )

    def test_sales_or_issue_date_in_range_with_exclusive_upper_bound(self):
        for symbol in ("FS", "FL", "KFS", "KFL"):
            for advance_type in (1, 2, 3, 4):
                for sale_date, issue_date, included in (
                    ("2026-10-31", "2026-11-15", True),
                    ("2026-11-24", "2026-10-31", True),
                    ("2026-11-30T23:59:59", "2026-12-04", True),
                    ("2026-10-31", "2026-12-01", False),
                    ("2026-12-01", "2026-10-31", False),
                    (None, "2026-11-15", True),
                    (None, "2026-12-01", False),
                ):
                    with self.subTest(
                        symbol=symbol, advance_type=advance_type,
                        sale_date=sale_date, issue_date=issue_date,
                    ):
                        rows = self.selected_rows(
                            symbol, sale_date, issue_date,
                            "2026-11-01", "2026-12-01", advance_type,
                        )
                        self.assertEqual(
                            rows, [(sale_date, issue_date)] if included else []
                        )

    def test_receipts_and_other_advance_types_are_excluded(self):
        for symbol, advance_type in (("PA", 1), ("FL", 5)):
            with self.subTest(symbol=symbol, advance_type=advance_type):
                self.assertEqual(
                    self.selected_rows(
                        symbol, "2026-11-15", "2026-11-15",
                        "2026-11-01", "2026-12-01", advance_type,
                    ),
                    [],
                )

if __name__ == "__main__":
    unittest.main()
