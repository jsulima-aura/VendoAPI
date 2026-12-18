# Vendo CSV Export API

Proste API w FastAPI eksportujace sprzedaz do pliku CSV z dwoch systemow:

- Vendo (zewnetrzny PostgreSQL) – okres przed data graniczna,
- InsERT nexo (SQL Server) – okres od daty granicznej (`NEXO_START_DATE`, domyslnie `2026-11-01`).

Serwer sam kieruje zapytanie do wlasciwego systemu. Jesli zakres przechodzi przez date graniczna (np. `2026-10-15`–`2026-11-15`), jest dzielony na dwie czesci (pazdziernik z Vendo, listopad z nexo) i zwracany jako jeden plik CSV. Jesli ktorakolwiek czesc sie nie uda, API zwraca blad `502` i nie zwraca pliku. Kazdy wiersz ma w ostatniej kolumnie `Zrodlo` wartosc `Vendo` lub `nexo`. Sumy produktowe (np. `Sprzedaz netto [PLN]`) sa liczone osobno dla kazdego zrodla.

Po wylaczeniu Vendo ustaw `VENDO_ENABLED=false` – zapytania obejmujace okres sprzed daty granicznej zwroca wtedy blad `409`.

## Wymagania

- Docker
- Docker Compose
- dostep sieciowy kontenera do serwera PostgreSQL

PostgreSQL nie jest uruchamiany przez ten projekt. Serwer bazy musi akceptowac polaczenia z hosta Dockera (ustawienia `listen_addresses`, `pg_hba.conf` i zapory sieciowej).

## Konfiguracja

Utworz plik `.env` na podstawie `.env.example`:

```powershell
Copy-Item .env.example .env
```

Uzupelnij dane polaczenia. Zmienna `POSTGRES_HOST` musi wskazywac adres osiagalny z kontenera. Nie uzywaj `localhost`, poniewaz wewnatrz kontenera oznacza on sam kontener API.

Dla nexo uzupelnij `MSSQL_HOST`, `MSSQL_DB`, `MSSQL_USER` i `MSSQL_PASSWORD` (moze byc pusty). `MSSQL_HOST` moze zawierac nazwana instancje, np. `192.168.1.190\INSERTNEXO` – wtedy zostaw `MSSQL_PORT` pusty.

## Uruchomienie

```powershell
docker compose up --build -d
```

API bedzie dostepne pod adresem `http://localhost:8001` lub pod adresem IP komputera, np. `http://192.168.0.11:8001`. Port hosta ustawiasz zmienna `API_PORT` w pliku `.env`.

## Cloudflare Tunnel w osobnym kontenerze

Compose tworzy stala siec Docker o nazwie `vendoapi_network`. Istniejacy kontener
`cloudflared` podlacz do niej na serwerze:

```bash
docker network connect vendoapi_network NAZWA_KONTENERA_CLOUDFLARED
```

W Cloudflare Zero Trust ustaw usluge tunelu na:

```text
http://api:8000
```

Nie uzywaj `localhost`, poniewaz z perspektywy kontenera Cloudflare oznacza on
sam kontener tunelu. Po zmianie konfiguracji przebuduj API:

```bash
docker compose up -d --build
```

Sprawdz, czy oba kontenery sa w tej samej sieci:

```bash
docker network inspect vendoapi_network
```

Endpoint eksportu wymaga naglowka `Authorization: Bearer API_TOKEN`.

## Endpointy

### Sprawdzenie stanu

```powershell
Invoke-RestMethod http://192.168.0.11:8001/health
```

Odpowiedz:

```json
{"status":"ok"}
```

### Eksport poprzedniego tygodnia

```powershell
Invoke-WebRequest `
  -Uri http://192.168.0.11:8001/export/weekly `
  -OutFile eksport.csv
```

Aby uzyc innego portu, zmien `API_PORT` w `.env`, a nastepnie uruchom ponownie kontener:

```powershell
docker compose up -d --build --force-recreate
```

Endpoint wyznacza poprzedni pelny tydzien w strefie z `TIMEZONE`: od poprzedniego poniedzialku 00:00 (wlacznie) do biezacego poniedzialku 00:00 (wylacznie). Zwracany plik ma kodowanie UTF-8, separator `;`, naglowki kolumn oraz nazwe `eksport_YYYY-MM-DD_YYYY-MM-DD.csv`.

### Eksport poprzedniego dnia

```powershell
Invoke-WebRequest `
  -Uri http://192.168.0.11:8001/export/daily `
  -OutFile eksport.csv
```

Endpoint wyznacza poprzedni pelny dzien w strefie z `TIMEZONE`: od wczoraj 00:00 (wlacznie) do dzisiaj 00:00 (wylacznie). Format pliku jest taki sam jak dla eksportu tygodniowego.

### Eksport wybranego zakresu

```powershell
Invoke-WebRequest `
  -Uri "http://192.168.0.11:8001/export/range?data_od=2026-08-01&data_do=2026-08-19" `
  -OutFile eksport.csv
```

Parametr `data_od` jest wlaczny, a `data_do` wylaczny. Daty nalezy podawac w formacie `YYYY-MM-DD`.

Dla nexo dokument (faktury FS/FL w CSV jako FV, korekty KFS/KFL jako KFV) trafia do
eksportu, gdy w zakresie `data_od <= data < data_do` jest jego data sprzedazy LUB data
wystawienia. Obie daty sa w kolumnach `Data sprzedazy` i `Data wystawienia`, a
aplikacja korzystajaca z API sama filtruje po wybranej dacie. Ten sam dokument moze
wiec pojawic sie w dwoch eksportach, np. korekta z data sprzedazy `2026-11-24`
wystawiona `2026-12-04` jest i w eksporcie listopada, i grudnia. Kolumny sum
produktowych (np. `Sprzedaz netto [PLN]`) obejmuja wszystkie zwrocone dokumenty, wiec
po filtrowaniu wg jednej daty nalezy liczyc sumy z kolumn dokumentu
(`Sprzedaz netto dokumentu [PLN]` itd.).

Zwykle faktury zaliczkowe FL maja jako wartosc kwote zaliczki, a ilosc i koszt 0 (towar nie zostal wydany).
Dokumenty z numerem zaczynajacym sie od `N/` sa pomijane (nie wchodza do sprzedazy w ERP).
Kwoty dokumentow w walutach sa przeliczane na PLN po kursie VAT (jak w rejestrze VAT w ERP),
a gdy dokument go nie ma – po kursie dokumentu.

Ostatnie kolumny CSV (po `Zrodlo`) sa wypelniane tylko dla nexo, dla Vendo sa puste:

- `Rodzaj sprzedazy` – `sprzedaz`, `zaliczka`, `zaliczka koncowa` lub
  `zaliczka koncowa czesciowa`; korekty (KFV) maja rodzaj dokumentu korygowanego.
- `Rozliczony` – `nie`, gdy dokument ma jeszcze kwote pozostala do zaplaty (dla korekt:
  do zwrotu), w przeciwnym razie `tak`. To stan na moment pobrania eksportu, wiec
  zmienia sie po zaksiegowaniu platnosci – aby go odswiezyc, trzeba ponownie pobrac okres.

Nieoplacone zaliczki to wiersze z `Rodzaj sprzedazy = zaliczka` i `Rozliczony = nie`.
Faktura zaliczkowa koncowa pokazuje tylko doplate ponad wczesniejsze zaliczki,
z pelna iloscia i kosztem. Pozycje bez asortymentu w kartotece (np. koszt
transportu) trafiaja do eksportu pod nazwa z dokumentu, z pustym `Kod`.

Przykladowe zapytanie dla calego roku 2025:

```powershell
$headers = @{ Authorization = "Bearer API_TOKEN" }
Invoke-WebRequest `
  -Uri "http://localhost:8001/export/range?data_od=2025-01-01&data_do=2026-01-01" `
  -Headers $headers `
  -OutFile eksport_2025.csv
```

W tym przykladzie `2026-01-01` jest granica wylaczona, wiec eksport obejmuje okres od 1 stycznia do 31 grudnia 2025.

## Testy

Testy regresji filtra nexo dzialaja bez polaczenia z baza i bez dodatkowych pakietow:

```powershell
python -m unittest discover -s tests -v
```

Wykonuja rzeczywisty warunek `WHERE` z zapytania nexo na danych testowych w SQLite
(z zamiana `ISNULL` na odpowiednik `IFNULL`); nie zastepuja testu na SQL Server.

## Zatrzymanie

```powershell
docker compose down
```