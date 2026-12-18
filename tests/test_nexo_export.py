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
        # Only the null-coalescing function differs in this SQL predicate.
        predicate = lines_query.rsplit("\n    WHERE ", 1)[1].replace(
            "ISNULL(", "IFNULL("
        )
        cls.query = f"""
            WITH Dokumenty AS (
                SELECT 1 AS Id, ? AS Symbol, ? AS DataSprzedazy,
                       ? AS DataWydaniaWystawienia,
                       NULL AS DokumentKorygowanyId,
                       ? AS DokumentHandlowy_SprzedazZaliczkowa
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
        self, symbol, sale_date, issue_date, start_date, end_date, advance_type=1
    ):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        return connection.execute(
            self.query,
            (symbol, sale_date, issue_date, advance_type, start_date, end_date),
        ).fetchall()

    def test_december_correction_with_november_sale_belongs_to_november(self):
        for symbol in ("KFS", "KFL"):
            for start, end, expected in (
                ("2026-11-01", "2026-12-01", [("2026-11-24", "2026-12-04")]),
                ("2026-12-01", "2027-01-01", []),
            ):
                with self.subTest(symbol=symbol, start=start):
                    self.assertEqual(
                        self.selected_rows(
                            symbol, "2026-11-24", "2026-12-04", start, end
                        ),
                        expected,
                    )

    def test_all_invoice_types_use_sales_date_with_exclusive_upper_bound(self):
        for symbol in ("FS", "FL", "KFS", "KFL"):
            for sale_date, issue_date, included in (
                ("2026-10-31", "2026-11-15", False),
                ("2026-11-01", "2026-12-04", True),
                ("2026-11-24", "2026-10-31", True),
                ("2026-11-30T23:59:59", "2026-12-04", True),
                ("2026-12-01", "2026-11-15", False),
                ("2026-12-02", "2026-11-15", False),
                (None, "2026-11-15", False),
            ):
                with self.subTest(symbol=symbol, sale_date=sale_date):
                    rows = self.selected_rows(
                        symbol, sale_date, issue_date, "2026-11-01", "2026-12-01"
                    )
                    self.assertEqual(
                        rows, [(sale_date, issue_date)] if included else []
                    )

    def test_regular_advance_invoice_uses_issue_date(self):
        for sale_date, issue_date, included in (
            ("2026-10-31", "2026-11-01", True),
            ("2026-11-15", "2026-12-01", False),
            ("2026-11-15", "2026-10-31", False),
        ):
            with self.subTest(sale_date=sale_date, issue_date=issue_date):
                rows = self.selected_rows(
                    "FL", sale_date, issue_date, "2026-11-01", "2026-12-01", 2
                )
                self.assertEqual(rows, [(sale_date, issue_date)] if included else [])

    def test_final_advance_invoices_use_sales_date(self):
        for advance_type in (3, 4):
            with self.subTest(advance_type=advance_type):
                self.assertEqual(
                    self.selected_rows(
                        "FL", "2026-11-24", "2026-12-04",
                        "2026-11-01", "2026-12-01", advance_type,
                    ),
                    [("2026-11-24", "2026-12-04")],
                )


if __name__ == "__main__":
    unittest.main()
