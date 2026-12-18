import csv
import os
import secrets
from datetime import date, datetime, timedelta
from io import StringIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
import pymssql
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


app = FastAPI(title="Vendo/nexo CSV Export API")
bearer_scheme = HTTPBearer(auto_error=False)

SOURCE_VENDO = "Vendo"
SOURCE_NEXO = "nexo"
DEFAULT_NEXO_START_DATE = date(2026, 11, 1)

VENDO_EXPORT_QUERY = """
WITH cfg AS (
    SELECT
        %s::date AS data_od,
        %s::date AS data_do,
        'SKLEP1'::text AS sklep1_seria,
        'SKLEP2'::text AS sklep2_seria,
        6::numeric AS liczba_miesiecy
),
rodzaje_sprzedazy AS (
    SELECT tr_rodzaj, MIN(trt_skrot) AS trt_skrot
    FROM tg_rodzajtransakcji
    WHERE trt_skrot IN ('FV', 'KFV', 'PR', 'KPR')
    GROUP BY tr_rodzaj
),
dok_sprzedazy AS (
    SELECT
        t.tr_idtrans,
        t.tr_fullnumer,
        COALESCE(t.tr_datasprzedaz, t.tr_data4)::date AS data_sprzedazy,
        COALESCE(t.tr_datawystaw, t.tr_data4)::date AS data_wystawienia,
        TRIM(COALESCE(t.tr_seria, '')) AS seria,
        rs.trt_skrot AS typ_dokumentu,
        t.tr_zamknieta,
        t.k_idklienta,
        COALESCE(k.k_nazwa, t.tr_knazwa, '(brak klienta)') AS klient_nazwa,
        COALESCE(rk.rk_typrodzaju, '(brak segmentu klienta)') AS segment_klienta,
        CASE
            WHEN pr.p_imie IS NULL AND pr.p_nazwisko IS NULL THEN NULL
            ELSE CONCAT_WS(
                '.',
                NULLIF(LEFT(BTRIM(pr.p_imie), 1), ''),
                NULLIF(LEFT(BTRIM(pr.p_nazwisko), 1), '')
            ) || '.'
        END AS sprzedawca_inicjaly
    FROM tg_transakcje t
    JOIN rodzaje_sprzedazy rs ON rs.tr_rodzaj = t.tr_rodzaj
    LEFT JOIN tb_klient k ON k.k_idklienta = t.k_idklienta
    LEFT JOIN ts_rodzajklienta rk ON rk.rk_idrodzajklienta = k.rk_idrodzajklienta
    LEFT JOIN tb_pracownicy pr ON pr.p_idpracownika = t.tr_zaliczonedla
    CROSS JOIN cfg c
    WHERE COALESCE(t.tr_datasprzedaz, t.tr_data4) >= c.data_od
      AND COALESCE(t.tr_datasprzedaz, t.tr_data4) < c.data_do
),
linia_raw AS (
    SELECT
        d.tr_idtrans,
        d.tr_fullnumer,
        d.data_sprzedazy,
        d.data_wystawienia,
        d.seria,
        d.typ_dokumentu,
        d.k_idklienta,
        d.klient_nazwa,
        d.segment_klienta,
        d.sprzedawca_inicjaly,
        te.ttw_idtowaru,
        tw.ttw_klucz AS produkt_kod,
        tw.ttw_nazwa AS produkt_nazwa,
        tw.ttw_ean AS ean,
        grp.tgr_nazwa AS grupa_i,
        tw.ttw_aktywny,
        COALESCE(tw.ttw_usluga, false) AS ttw_usluga,
        tw.ttw_rtowaru,
        ROUND(te.tel_iloscf, 4) * mnoznikkorekt(d.tr_zamknieta)::numeric AS ilosc,
        ROUND(
            getwartoscnetto(
                te.tel_ilosc,
                te.tel_cenawal,
                te.tel_cenabwal,
                te.tel_flaga,
                te.tel_stawkavat::numeric
            )::mpq * te.tel_kurswal,
            2
        )::numeric AS linia_netto,
        ROUND(
            getwartoscbrutto(
                te.tel_ilosc,
                te.tel_cenawal,
                te.tel_cenabwal,
                te.tel_flaga,
                te.tel_stawkavat::numeric
            )::mpq * te.tel_kurswal,
            2
        )::numeric AS linia_brutto,
        te.tel_kosztnabycia AS linia_koszt
    FROM dok_sprzedazy d
    JOIN tg_transelem te ON te.tr_idtrans = d.tr_idtrans
    JOIN tg_towary tw ON tw.ttw_idtowaru = te.ttw_idtowaru
    LEFT JOIN tg_grupytow grp ON grp.tgr_idgrupy = tw.tgr_idgrupy
),
linia_full AS (
    SELECT lr.*, ROUND(lr.linia_netto - lr.linia_koszt, 2) AS linia_marza
    FROM linia_raw lr
),
dok_produkt AS (
    SELECT
        tr_idtrans,
        tr_fullnumer,
        data_sprzedazy,
        data_wystawienia,
        seria,
        typ_dokumentu,
        ttw_idtowaru,
        produkt_kod,
        produkt_nazwa,
        ean,
        grupa_i,
        k_idklienta,
        klient_nazwa,
        segment_klienta,
        sprzedawca_inicjaly,
        SUM(ilosc) AS ilosc_dokumentu,
        SUM(linia_netto) AS netto_dokumentu,
        SUM(linia_brutto) AS brutto_dokumentu,
        SUM(linia_koszt) AS koszt_dokumentu,
        SUM(linia_marza) AS marza_dokumentu
    FROM linia_full
    GROUP BY
        tr_idtrans, tr_fullnumer, data_sprzedazy, data_wystawienia, seria, typ_dokumentu,
        ttw_idtowaru, produkt_kod, produkt_nazwa, ean, grupa_i, k_idklienta, klient_nazwa,
        segment_klienta, sprzedawca_inicjaly
),
prod_suma AS (
    SELECT
        dp.ttw_idtowaru,
        dp.produkt_kod,
        dp.produkt_nazwa,
        dp.ean,
        dp.grupa_i,
        dp.segment_klienta,
        SUM(dp.ilosc_dokumentu) AS ilosc_ogolem,
        SUM(dp.netto_dokumentu) AS netto_ogolem,
        SUM(dp.brutto_dokumentu) AS brutto_ogolem,
        SUM(dp.koszt_dokumentu) AS koszt_ogolem,
        SUM(dp.marza_dokumentu) AS marza_ogolem,
        SUM(CASE WHEN dp.seria = c.sklep1_seria THEN dp.netto_dokumentu ELSE 0 END) AS sklep1_netto,
        SUM(CASE WHEN dp.seria = c.sklep2_seria THEN dp.netto_dokumentu ELSE 0 END) AS sklep2_netto
    FROM dok_produkt dp
    CROSS JOIN cfg c
    GROUP BY dp.ttw_idtowaru, dp.produkt_kod, dp.produkt_nazwa, dp.ean, dp.grupa_i, dp.segment_klienta
),
stan_mag AS (
    SELECT
        p.ttw_idtowaru,
        SUM(s.ptm_stanmag) AS stan_ogolny
    FROM tg_partie p
    JOIN tg_partietm s ON s.prt_idpartii = p.prt_idpartii
    GROUP BY p.ttw_idtowaru
)
SELECT
    ps.produkt_kod AS "Kod",
    ps.produkt_nazwa AS "Nazwa",
    ps.ean AS "EAN",
    ps.grupa_i AS "Grupa I",
    ps.segment_klienta AS "Segment klienta",
    ROUND(ps.brutto_ogolem, 2) AS "Brutto (*)",
    ROUND(ps.netto_ogolem, 2) AS "Sprzedaz netto [PLN]",
    ROUND(ps.marza_ogolem, 2) AS "Marza [PLN]",
    ROUND(
        CASE
            WHEN ps.netto_ogolem = 0 THEN NULL
            ELSE ps.marza_ogolem * 100.0 / ps.netto_ogolem
        END, 2
    ) AS "%% marzy",
    ROUND(ps.ilosc_ogolem, 3) AS "Ilosc",
    ROUND(COALESCE(sm.stan_ogolny, 0), 3) AS "Stan ogolny:Dane rozszerzone",
    ROUND(ps.netto_ogolem / NULLIF(c.liczba_miesiecy, 0), 2) AS "Srednia sprzedaz netto [PLN]",
    ROUND(ps.koszt_ogolem, 2) AS "Koszt [PLN]",
    dp.typ_dokumentu AS "Typ dokumentu",
    dp.tr_fullnumer AS "Numer dokumentu",
    dp.data_sprzedazy AS "Data sprzedazy",
    dp.data_wystawienia AS "Data wystawienia",
    dp.klient_nazwa AS "Klient",
    dp.sprzedawca_inicjaly AS "Handlowiec - inicjaly",
    ROUND(dp.ilosc_dokumentu, 3) AS "Ilosc dokumentu",
    ROUND(dp.netto_dokumentu, 2) AS "Sprzedaz netto dokumentu [PLN]",
    ROUND(dp.brutto_dokumentu, 2) AS "Brutto dokumentu [PLN]",
    ROUND(dp.koszt_dokumentu, 2) AS "Koszt dokumentu [PLN]",
    ROUND(dp.marza_dokumentu, 2) AS "Marza dokumentu [PLN]",
    -- Brak danych o zaliczkach i rozliczeniach w eksporcie z Vendo.
    NULL AS "Rodzaj sprzedazy",
    NULL AS "Rozliczony"
FROM dok_produkt dp
JOIN prod_suma ps ON ps.ttw_idtowaru = dp.ttw_idtowaru
                 AND ps.segment_klienta = dp.segment_klienta
LEFT JOIN stan_mag sm ON sm.ttw_idtowaru = dp.ttw_idtowaru
CROSS JOIN cfg c
ORDER BY
    ps.produkt_nazwa,
    ps.produkt_kod,
    dp.data_sprzedazy,
    dp.tr_fullnumer;
"""
# Źródło: InsERT nexo (SQL Server). Dokumenty: FS, KFS oraz faktury zaliczkowe FL/KFL (bez paragonów).
# Faktury zaliczkowe jak w ERP: pozycje pokazują całe zamówienie, więc wartość bierzemy z kwoty
# zaliczki (AspektZaliczkiPozycje) – zwykła zaliczka = kwota zaliczki (ilość i koszt 0, towar nie wydany),
# faktura końcowa = dopłata ponad zaliczki (z pełną ilością i kosztem).
# Dokument trafia do eksportu, gdy w zakresie jest data sprzedaży LUB data wystawienia – aplikacja
# korzystająca z API sama wybiera, po której dacie filtruje. Kwoty w PLN po kursie VAT
# (jak rejestr VAT w ERP), a gdy go brak – po kursie dokumentu.
# Pozycje z asortymentem jednorazowym (np. koszt transportu) liczone pod nazwą z dokumentu.
# Koszt = koszt magazynowy z dokumentu + korekty kosztów (KKH), jak w raporcie
# nexo_raport_sprzedaz_wg_asortymentow_z_korektami.sql.
# Segment klienta / handlowiec = aktualny opiekun podstawowy klienta.
NEXO_EXPORT_QUERY = """
WITH Cfg AS (
    SELECT CAST(%s AS date) AS DataOd,
           CAST(%s AS date) AS DataDo,
           CAST(6 AS decimal(9, 2)) AS LiczbaMiesiecy
),
Korekty AS (
    SELECT kp.PozycjaDokumentuId,
           SUM(kp.KorektaKosztuMagazynowegoWWalucieSystemowej) AS KorektaKosztu
    FROM ModelDanychContainer.KorektyKosztowPozycji kp
    GROUP BY kp.PozycjaDokumentuId
),
-- FL końcowe bez skutku magazynowego: koszt z WZ do tego samego zamówienia ZK, niezafakturowanej żadną fakturą.
WzDlaKoncowych AS (
    SELECT DISTINCT p.Id AS PozycjaId, pw.Id AS WzPozycjaId, pw.IloscWJednostceBazowej AS Ilosc, pw.KosztMagazynowy
    FROM ModelDanychContainer.Dokumenty d
    JOIN ModelDanychContainer.PozycjeDokumentu p ON p.Dokument_Id = d.Id
    JOIN (SELECT DISTINCT p2.Dokument_Id, pz.Dokument_Id AS ZkId
          FROM ModelDanychContainer.PozycjeDokumentu p2
          JOIN ModelDanychContainer.RealizacjePozycji rz ON rz.PozycjaRealizujacaId = p2.Id
          JOIN ModelDanychContainer.PozycjeDokumentu pz ON pz.Id = rz.PozycjaRealizowanaId
          JOIN ModelDanychContainer.Dokumenty dz ON dz.Id = pz.Dokument_Id AND dz.Symbol = 'ZK') zk ON zk.Dokument_Id = d.Id
    JOIN ModelDanychContainer.PozycjeDokumentu pzk ON pzk.Dokument_Id = zk.ZkId AND pzk.AsortymentAktualnyId = p.AsortymentAktualnyId
    JOIN ModelDanychContainer.RealizacjePozycji r2 ON r2.PozycjaRealizowanaId = pzk.Id
    JOIN ModelDanychContainer.PozycjeDokumentu pw ON pw.Id = r2.PozycjaRealizujacaId
    JOIN ModelDanychContainer.Dokumenty dw ON dw.Id = pw.Dokument_Id AND dw.Symbol = 'WZ'
    WHERE d.Symbol = 'FL' AND d.DokumentHandlowy_SprzedazZaliczkowa = 3 AND p.KosztMagazynowy = 0
      AND NOT EXISTS (SELECT 1
                      FROM ModelDanychContainer.RealizacjePozycji r3
                      JOIN ModelDanychContainer.PozycjeDokumentu pf ON pf.Id = r3.PozycjaRealizujacaId
                      JOIN ModelDanychContainer.Dokumenty df ON df.Id = pf.Dokument_Id
                      WHERE r3.PozycjaRealizowanaId = pw.Id AND df.__MdmDiscriminator__ IN ('DokumentDS', 'DokumentKDS'))
),
KosztyZWZ AS (
    SELECT w.PozycjaId,
           SUM(w.KosztMagazynowy) / NULLIF(SUM(w.Ilosc), 0) AS KosztJedn,
           SUM(ISNULL(k.KorektaKosztu, 0)) / NULLIF(SUM(w.Ilosc), 0) AS KorektaJedn
    FROM WzDlaKoncowych w
    LEFT JOIN Korekty k ON k.PozycjaDokumentuId = w.WzPozycjaId
    GROUP BY w.PozycjaId
),
Linie AS (
    SELECT d.Id AS DokumentId,
           d.Symbol AS TypDokumentu,
           d.NumerWewnetrzny_PelnaSygnatura AS NumerDokumentu,
           CAST(d.DataSprzedazy AS date) AS DataSprzedazy,
           CAST(d.DataWydaniaWystawienia AS date) AS DataWystawienia,
           p.AsortymentAktualnyId AS AsortymentId,
           ISNULL(CAST(p.AsortymentAktualnyId AS nvarchar(20)), N'J:' + ISNULL(ah.Nazwa, N'')) AS ProduktKlucz,
           CASE WHEN p.AsortymentAktualnyId IS NULL THEN ISNULL(ah.Nazwa, N'(pozycja bez asortymentu)') END AS NazwaJednorazowa,
           ISNULL(f.Nazwa, ISNULL(pd.NazwaSkrocona, N'(brak klienta)')) AS Klient,
           ISNULL(u.Nazwa, N'(brak opiekuna)') AS Segment,
           CASE
               WHEN NULLIF(LTRIM(os.Imie), N'') IS NOT NULL OR NULLIF(LTRIM(os.Nazwisko), N'') IS NOT NULL
                   THEN CONCAT(LEFT(LTRIM(os.Imie), 1), N'.', LEFT(LTRIM(os.Nazwisko), 1), N'.')
               WHEN u.Nazwa IS NOT NULL
                   THEN CONCAT(LEFT(LTRIM(u.Nazwa), 1), N'.',
                               SUBSTRING(LTRIM(u.Nazwa), NULLIF(CHARINDEX(N' ', LTRIM(u.Nazwa)), 0) + 1, 1), N'.')
           END AS HandlowiecInicjaly,
           zal.Typ AS TypSprzedazy,
           CASE WHEN zal.Typ = 2 THEN 0
                WHEN pk.Id IS NULL THEN p.IloscWJednostceBazowej ELSE pk.IloscRoznicaWJednostceBazowej END AS Ilosc,
           ROUND(CASE WHEN az.Id IS NOT NULL THEN az.ZaliczkaRoznica_Netto
                      WHEN pk.Id IS NULL THEN p.Wartosc_NettoPoRabacie ELSE pk.WartoscRoznica_NettoPoRabacie END * kurs.Kurs, 2) AS Netto,
           ROUND(CASE WHEN az.Id IS NOT NULL THEN az.ZaliczkaRoznica_Brutto
                      WHEN pk.Id IS NULL THEN p.Wartosc_BruttoPoRabacie ELSE pk.WartoscRoznica_BruttoPoRabacie END * kurs.Kurs, 2) AS Brutto,
           CASE WHEN zal.Typ = 2 THEN 0 ELSE
           CASE WHEN kz.PozycjaId IS NOT NULL THEN ROUND(kz.KosztJedn * p.IloscWJednostceBazowej, 2)
                ELSE ROUND(p.KosztMagazynowy * CASE WHEN p.WalutaKosztowId = d.Dokument_Waluta_Id THEN kurs.Kurs ELSE 1 END, 2)
           END
           + ISNULL(k.KorektaKosztu, 0) + ISNULL(ROUND(kz.KorektaJedn * p.IloscWJednostceBazowej, 2), 0) END AS Koszt
    FROM ModelDanychContainer.Dokumenty d
    JOIN ModelDanychContainer.PozycjeDokumentu p ON p.Dokument_Id = d.Id
    LEFT JOIN ModelDanychContainer.KursyWalutyDokumentu kd ON kd.Id = ISNULL(d.Dokument_KursWalutyVat_Id, d.Dokument_KursWalutyDokumentu_Id)
    CROSS APPLY (SELECT CAST(CASE WHEN kd.Kurs > 0 THEN kd.Kurs / ISNULL(NULLIF(kd.LiczbaJednostek, 0), 1) ELSE 1 END AS decimal(18, 6)) AS Kurs) kurs
    LEFT JOIN ModelDanychContainer.PozycjeDokumentu_PozycjaKorekty pk ON pk.Id = p.Id
    LEFT JOIN ModelDanychContainer.AspektZaliczkiPozycje az ON az.PozycjaDokumentu_Id = p.Id
    LEFT JOIN ModelDanychContainer.AsortymentyHistoria ah ON ah.Id = p.AsortymentWybranyId AND p.AsortymentAktualnyId IS NULL
    LEFT JOIN Korekty k ON k.PozycjaDokumentuId = p.Id
    LEFT JOIN KosztyZWZ kz ON kz.PozycjaId = p.Id
    LEFT JOIN ModelDanychContainer.Podmioty pd ON pd.Id = d.PodmiotId
    LEFT JOIN ModelDanychContainer.Firmy f ON f.Firma_Podmiot_Id = d.PodmiotId
    OUTER APPLY (SELECT TOP (1) o2.UzytkownikId
                 FROM ModelDanychContainer.OpiekunowiePodmiotu o2
                 WHERE o2.PodmiotOpiekunaPodstawowego_Id = d.PodmiotId
                 ORDER BY o2.Id) op
    LEFT JOIN ModelDanychContainer.Uzytkownicy u ON u.Id = op.UzytkownikId
    LEFT JOIN ModelDanychContainer.Osoby os ON os.Id = u.Osoba_Id
    LEFT JOIN ModelDanychContainer.Dokumenty dk ON dk.Id = d.DokumentKorygowanyId
    -- 1 = zwykła sprzedaż, 2 = zwykła zaliczka, 3 = faktura zaliczkowa końcowa, 4 = końcowa częściowa;
    -- korekty wg dokumentu korygowanego
    CROSS APPLY (SELECT ISNULL(ISNULL(dk.DokumentHandlowy_SprzedazZaliczkowa, d.DokumentHandlowy_SprzedazZaliczkowa), 1) AS Typ) zal
    CROSS JOIN Cfg c
    WHERE zal.Typ IN (1, 2, 3, 4)
      AND d.Symbol IN ('FS', 'FL', 'KFS', 'KFL')
      -- Seria N/ jest pomijana (nie wchodzi do sprzedaży w ERP).
      AND ISNULL(d.NumerWewnetrzny_PelnaSygnatura, N'') NOT LIKE N'N/%%'
      AND (   (d.DataSprzedazy >= c.DataOd AND d.DataSprzedazy < c.DataDo)
           OR (d.DataWydaniaWystawienia >= c.DataOd AND d.DataWydaniaWystawienia < c.DataDo))
),
DokProdukt AS (
    SELECT DokumentId, TypDokumentu, NumerDokumentu, DataSprzedazy, DataWystawienia,
           AsortymentId, ProduktKlucz, NazwaJednorazowa, Klient, Segment, HandlowiecInicjaly, TypSprzedazy,
           SUM(Ilosc) AS Ilosc,
           SUM(Netto) AS Netto,
           SUM(Brutto) AS Brutto,
           SUM(Koszt) AS Koszt,
           SUM(Netto - Koszt) AS Marza
    FROM Linie
    GROUP BY DokumentId, TypDokumentu, NumerDokumentu, DataSprzedazy, DataWystawienia,
             AsortymentId, ProduktKlucz, NazwaJednorazowa, Klient, Segment, HandlowiecInicjaly, TypSprzedazy
),
ProdSuma AS (
    SELECT ProduktKlucz, Segment,
           SUM(Ilosc) AS Ilosc,
           SUM(Netto) AS Netto,
           SUM(Brutto) AS Brutto,
           SUM(Koszt) AS Koszt,
           SUM(Marza) AS Marza
    FROM DokProdukt
    GROUP BY ProduktKlucz, Segment
),
-- Stan = przyjęcia minus rozchody (bez samych rezerwacji), wszystkie magazyny, w jednostce podstawowej.
StanMag AS (
    SELECT pr.Asortyment_Id AS AsortymentId,
           SUM(pr.Ilosc - ISNULL(r.Wydano, 0)) AS Stan
    FROM ModelDanychContainer.Przychody pr
    OUTER APPLY (SELECT SUM(x.Ilosc) AS Wydano
                 FROM ModelDanychContainer.Rozchody x
                 WHERE x.PrzychodZrodlowy_Id = pr.Id
                   AND NOT (x.Wydanie_Id IS NULL AND x.Rezerwacja_Id IS NOT NULL)) r
    WHERE pr.Asortyment_Id IN (SELECT AsortymentId FROM DokProdukt)
    GROUP BY pr.Asortyment_Id
)
SELECT
    a.Symbol AS [Kod],
    ISNULL(a.Nazwa, dp.NazwaJednorazowa) AS [Nazwa],
    ean.Kod AS [EAN],
    ga.Nazwa AS [Grupa I],
    ps.Segment AS [Segment klienta],
    CAST(ps.Brutto AS decimal(18, 2)) AS [Brutto (*)],
    CAST(ps.Netto AS decimal(18, 2)) AS [Sprzedaz netto [PLN]]],
    CAST(ps.Marza AS decimal(18, 2)) AS [Marza [PLN]]],
    CAST(CASE WHEN ps.Netto = 0 THEN NULL ELSE ps.Marza * 100.0 / ps.Netto END AS decimal(18, 2)) AS [%% marzy],
    CAST(ps.Ilosc AS decimal(18, 3)) AS [Ilosc],
    CAST(ISNULL(sm.Stan, 0) AS decimal(18, 3)) AS [Stan ogolny:Dane rozszerzone],
    CAST(ps.Netto / NULLIF(c.LiczbaMiesiecy, 0) AS decimal(18, 2)) AS [Srednia sprzedaz netto [PLN]]],
    CAST(ps.Koszt AS decimal(18, 2)) AS [Koszt [PLN]]],
    -- Typy jak w Vendo: FL (faktura zaliczkowa) to faktura VAT, KFL jej korekta.
    CASE WHEN dp.TypDokumentu IN ('FS', 'FL') THEN 'FV' ELSE 'KFV' END AS [Typ dokumentu],
    dp.NumerDokumentu AS [Numer dokumentu],
    dp.DataSprzedazy AS [Data sprzedazy],
    dp.DataWystawienia AS [Data wystawienia],
    dp.Klient AS [Klient],
    dp.HandlowiecInicjaly AS [Handlowiec - inicjaly],
    CAST(dp.Ilosc AS decimal(18, 3)) AS [Ilosc dokumentu],
    CAST(dp.Netto AS decimal(18, 2)) AS [Sprzedaz netto dokumentu [PLN]]],
    CAST(dp.Brutto AS decimal(18, 2)) AS [Brutto dokumentu [PLN]]],
    CAST(dp.Koszt AS decimal(18, 2)) AS [Koszt dokumentu [PLN]]],
    CAST(dp.Marza AS decimal(18, 2)) AS [Marza dokumentu [PLN]]],
    -- Dla korekt rodzaj wg dokumentu korygowanego.
    CASE dp.TypSprzedazy WHEN 2 THEN 'zaliczka'
                         WHEN 3 THEN 'zaliczka koncowa'
                         WHEN 4 THEN 'zaliczka koncowa czesciowa'
                         ELSE 'sprzedaz' END AS [Rodzaj sprzedazy],
    -- Stan na moment eksportu: 'nie', gdy rozrachunek dokumentu ma jeszcze kwotę pozostałą do zapłaty
    -- (dokumenty bez rozrachunku mają zerową wartość, więc są rozliczone).
    CASE WHEN EXISTS (SELECT 1
                      FROM ModelDanychContainer.Rozrachunki r
                      WHERE r.Dokument_Id = dp.DokumentId AND r.KwotaPozostala <> 0)
         THEN 'nie' ELSE 'tak' END AS [Rozliczony]
FROM DokProdukt dp
JOIN ProdSuma ps ON ps.ProduktKlucz = dp.ProduktKlucz AND ps.Segment = dp.Segment
LEFT JOIN ModelDanychContainer.Asortymenty a ON a.Id = dp.AsortymentId
LEFT JOIN ModelDanychContainer.GrupyAsortymentu ga ON ga.Id = a.Grupa_Id
OUTER APPLY (SELECT TOP (1) kk.Kod
             FROM ModelDanychContainer.KodyKreskowe kk
             JOIN ModelDanychContainer.JednostkiMiarAsortymentow jma ON jma.Id = kk.JednostkaMiaryAsortymentuZKodemPodstawowym_Id
             WHERE jma.AsortymentPodstawowej_Id = a.Id
             ORDER BY kk.Id) ean
LEFT JOIN StanMag sm ON sm.AsortymentId = dp.AsortymentId
CROSS JOIN Cfg c
ORDER BY ISNULL(a.Nazwa, dp.NazwaJednorazowa), a.Symbol, dp.DataSprzedazy, dp.NumerDokumentu;
"""
CSV_HEADERS = (
    "Kod", "Nazwa", "EAN", "Grupa I", "Segment klienta", "Brutto (*)", "Sprzedaz netto [PLN]",
    "Marza [PLN]", "% marzy", "Ilosc", "Stan ogolny:Dane rozszerzone",
    "Srednia sprzedaz netto [PLN]", "Koszt [PLN]", "Typ dokumentu",
    "Numer dokumentu", "Data sprzedazy", "Data wystawienia", "Klient",
    "Handlowiec - inicjaly", "Ilosc dokumentu",
    "Sprzedaz netto dokumentu [PLN]", "Brutto dokumentu [PLN]",
    "Koszt dokumentu [PLN]", "Marza dokumentu [PLN]", "Zrodlo",
    "Rodzaj sprzedazy", "Rozliczony",
)
# Zapytania zwracają kolumny bez "Zrodlo"; jest ono wstawiane w tym miejscu.
SOURCE_COLUMN_INDEX = CSV_HEADERS.index("Zrodlo")


def require_api_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> None:
    expected_token = os.environ.get("API_TOKEN", "")
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not expected_token
        or not secrets.compare_digest(credentials.credentials, expected_token)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Nieprawidlowy lub brakujacy token API",
            headers={"WWW-Authenticate": "Bearer"},
        )


def previous_full_week(now: datetime | None = None) -> tuple[datetime, datetime]:
    timezone_name = os.environ.get("TIMEZONE", "Europe/Warsaw")
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError(f"Nieznana strefa czasowa: {timezone_name}") from exc

    local_now = now.astimezone(timezone) if now else datetime.now(timezone)
    current_monday = (local_now - timedelta(days=local_now.weekday())).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    previous_monday = current_monday - timedelta(days=7)
    return previous_monday, current_monday


def previous_full_day(now: datetime | None = None) -> tuple[datetime, datetime]:
    timezone_name = os.environ.get("TIMEZONE", "Europe/Warsaw")
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError(f"Nieznana strefa czasowa: {timezone_name}") from exc

    local_now = now.astimezone(timezone) if now else datetime.now(timezone)
    current_day = local_now.replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    previous_day = current_day - timedelta(days=1)
    return previous_day, current_day


def nexo_start_date() -> date:
    value = os.environ.get("NEXO_START_DATE", "").strip()
    if not value:
        return DEFAULT_NEXO_START_DATE
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise RuntimeError(f"Nieprawidlowa data NEXO_START_DATE: {value}") from exc


def vendo_enabled() -> bool:
    return os.environ.get("VENDO_ENABLED", "true").strip().lower() not in ("0", "false", "no", "nie", "off")


def split_range_by_source(start_date: date, end_date: date) -> list[tuple[str, date, date]]:
    # Okres przed data graniczna zawsze z Vendo, od daty granicznej zawsze z nexo.
    cutoff = nexo_start_date()
    parts = []
    if start_date < cutoff:
        parts.append((SOURCE_VENDO, start_date, min(end_date, cutoff)))
    if end_date > cutoff:
        parts.append((SOURCE_NEXO, max(start_date, cutoff), end_date))
    return parts


def vendo_connection() -> psycopg.Connection:
    required_variables = (
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    )
    missing_variables = [name for name in required_variables if not os.environ.get(name)]
    if missing_variables:
        raise RuntimeError(
            f"Brak wymaganych zmiennych srodowiskowych: {', '.join(missing_variables)}"
        )

    return psycopg.connect(
        host=os.environ["POSTGRES_HOST"],
        port=os.environ["POSTGRES_PORT"],
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
    )


def nexo_connection() -> pymssql.Connection:
    # MSSQL_HOST moze zawierac nazwana instancje, np. 192.168.1.190\INSERTNEXO (wtedy bez MSSQL_PORT).
    # MSSQL_PASSWORD moze byc pusty (login nexo bez hasla).
    required_variables = ("MSSQL_HOST", "MSSQL_DB", "MSSQL_USER")
    missing_variables = [name for name in required_variables if not os.environ.get(name)]
    if missing_variables:
        raise RuntimeError(
            f"Brak wymaganych zmiennych srodowiskowych: {', '.join(missing_variables)}"
        )

    connection_args = {
        "server": os.environ["MSSQL_HOST"],
        "database": os.environ["MSSQL_DB"],
        "user": os.environ["MSSQL_USER"],
        "password": os.environ.get("MSSQL_PASSWORD", ""),
        "login_timeout": 15,
        "timeout": 300,
        "charset": "UTF-8",
    }
    if os.environ.get("MSSQL_PORT"):
        connection_args["port"] = os.environ["MSSQL_PORT"]

    return pymssql.connect(**connection_args)


def fetch_vendo(start_date: date, end_date: date) -> list[tuple]:
    with vendo_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(VENDO_EXPORT_QUERY, (start_date, end_date))
            return cursor.fetchall()


def fetch_nexo(start_date: date, end_date: date) -> list[tuple]:
    with nexo_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(NEXO_EXPORT_QUERY, (start_date.isoformat(), end_date.isoformat()))
            return cursor.fetchall()


FETCHERS = {SOURCE_VENDO: fetch_vendo, SOURCE_NEXO: fetch_nexo}


def fetch_rows(start_date: date, end_date: date) -> list[tuple]:
    parts = split_range_by_source(start_date, end_date)
    if not vendo_enabled() and any(source == SOURCE_VENDO for source, _, _ in parts):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Pobieranie z Vendo jest wylaczone; dostepne sa tylko dane od {nexo_start_date()}",
        )

    # Wszystkie czesci sa pobierane przed zbudowaniem CSV: blad dowolnej czesci = brak pliku.
    rows: list[tuple] = []
    for source, part_start, part_end in parts:
        try:
            part_rows = FETCHERS[source](part_start, part_end)
        except (psycopg.Error, pymssql.Error) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Nie udalo sie pobrac danych z {source} ({part_start} - {part_end})",
            ) from exc
        rows.extend(
            (*row[:SOURCE_COLUMN_INDEX], source, *row[SOURCE_COLUMN_INDEX:])
            for row in part_rows
        )
    return rows


def export_for_range(start_date: date, end_date: date) -> Response:
    rows = fetch_rows(start_date, end_date)

    output = StringIO(newline="")
    writer = csv.writer(output, delimiter=";", lineterminator="\n")
    writer.writerow(CSV_HEADERS)
    writer.writerows(rows)

    filename = f"eksport_{start_date}_{end_date}.csv"
    return Response(
        content=output.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/export/weekly", dependencies=[Depends(require_api_token)])
def export_weekly() -> Response:
    start_date, end_date = previous_full_week()
    return export_for_range(start_date.date(), end_date.date())


@app.get("/export/daily", dependencies=[Depends(require_api_token)])
def export_daily() -> Response:
    start_date, end_date = previous_full_day()
    return export_for_range(start_date.date(), end_date.date())


@app.get("/export/range", dependencies=[Depends(require_api_token)])
def export_range(data_od: date, data_do: date) -> Response:
    if data_od >= data_do:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="data_do musi byc pozniejsza niz data_od",
        )

    return export_for_range(data_od, data_do)