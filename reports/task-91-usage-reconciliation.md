# #91 · Bezpieczne scalanie liczników zużycia

Pierwsza wersja powstała na bazie `87a262a` i została zapisana w `786e2b8`. Wersja integracyjna łączy ją z renderem panelu #87 obecnym na bazie `13dc38b`.

| Próba z #90 | Wynik po zmianie |
| --- | --- |
| Codex, kopia odpowiedzi `r1` i `r2` po wznowieniu | 30 świeżych tokenów Sol i 40 Astra. Kopia `r1` jest liczona raz. |
| Codex, migawka w osobnym pliku bez wspólnego punktu kontrolnego | 30 świeżych tokenów potwierdzonej odpowiedzi zamiast 60. API sygnalizuje możliwe nakładanie migawek. |
| Codex, zgodny punkt kontrolny w kopii | 30 świeżych, 8 odczytów cache, 2 zapisy cache i 7 wyjściowych. Znika luka nakładania. |
| Claude, zgodne bloki `m1` i nowa odpowiedź po wznowieniu | Zachowana obserwacja Sonnet 25/9 z luką końca strumienia i bez ceny. Haiku 39/3 zachowuje odrębną wycenę. |
| Claude, sprzeczne bloki `m1` | Konflikt w API, brak wiersza dla `m1`. Przy braku pozostałych danych dashboard pokazuje brak ustalonej sumy i wyceny. |

## Kontrakty i kompromisy

- Sprawdziłem wersje lokalnych poleceń przez `--version`. W źródle Codex **0.171.0** `response_id` opisuje pojedynczą odpowiedź, `thread_id` wskazuje wątek pochodzenia, a `thread_token_usage` dodaje zużycie do ostatniego punktu strukturalnego. Migawki `token_count` mają osobną ścieżkę i są także emitowane przy zmianie stanu kontekstu lub limitu. Przy tej samej tożsamości, czasie i wektorach liczników można pominąć migawkę jako redundantną. Przy innym czasie albo braku punktu kontrolnego pozostaje luka, również gdy w rzeczywistości to ten sam zapis. [Rekord odpowiedzi](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/core/src/state/session.rs#L239-L275) · [Ścieżki zapisu](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/core/src/session/mod.rs#L5523-L5663)
- W starszych danych zachowujemy różnice rozłącznych przedziałów kumulacji i starszy prefiks powiązany z granicą pierwszej odpowiedzi. Gdy kopie dają przecinające się zakresy, sprzeczne delty albo brakuje granicy skopiowanego forka, zachowujemy informację o luce. Prefiks forka z Codex 0.171.0 kończy marker ustawień z ID potomka. Starsze forki bez takiego dowodu mogą pokazać mniej ustalonego wolumenu. Rzadka kolizja powtórzonych punktów po resecie również może dać lukę. Różnica z nieznaną liczbą odpowiedzi zachowuje wolumen z datą obserwacji, bez modelu i kwoty. [Zapis skopiowanego forka](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/core/src/session/mod.rs#L1811-L1854)
- Lokalny Claude Code zgłosił **2.1.226**. Publiczny kontrakt Messages API dotyczy kumulatywnych liczników zdarzeń `message_delta`. Dla lokalnego JSONL kwalifikujemy wyłącznie zgodne obserwacje jednego ID, z uwzględnieniem dostępnych `sessionId` i `requestId`. Wzrost wymaga wspólnego żądania lub przebiegu w jednym pliku. Zachowujemy istniejący cały blok z najwyższym zgodnym licznikiem i klasyfikujemy strumień jako niepełny. Zgodne identyczne kopie zachowują wcześniejszą wycenę jako estymatę obserwowanego rekordu. Publiczna dokumentacja API nie gwarantuje końcowych wartości ani kompletności lokalnego JSONL Claude Code 2.1.226. [Kontrakt Messages API](https://platform.claude.com/docs/en/build-with-claude/streaming#event-types)
- Brak ID lub wymaganych liczników daje lukę. Jawne liczniki zero nadal są obserwacją. Jawny model Codex ma pierwszeństwo przed dopasowanym kontekstem tury. Brak rozpoznanego modelu pozostawia wolumen bez ceny. Stawki i progi cennika są takie same. Jeżeli dostępna jest retencja cache w spójnym zapisie, wchodzi do wyceny. Pozostałe zapisy używają dotychczasowego krótszego wariantu z widocznym oznaczeniem założenia. [Reguły dashboardu i API](../docs/token-usage.md)
- API zachowuje układ i pola dotychczasowych wierszy. Dodaje `gaps` i `undated_gaps` do stanu źródła oraz `unpriced_observations` do wiersza. Luki nie zwiększają mianownika wyceny obserwowanego wolumenu i obejmują każdy filtr modelu w danym źródle. Samo `priced_tokens` nie potwierdza pokrycia całego okresu. Indeks w pamięci zachowuje metadane rozliczeniowe, w tym zahaszowane identyfikatory. API publikuje agregaty i kody przyczyn. Próby czytały wyłącznie katalogi syntetyczne.

Atrybucja do zadań pilotażu nadal zależy od P1, identyfikacji generacji i zakresu odpowiedzi dla każdego runu oraz jawnego powiązania tur Chefa. Startery harnessów, rejestr pomiarów i rozliczenia pozostają poza zakresem #91. Testy nie uruchamiały rzeczywistych generacji ani nie odpytywały dostawców.

## Diff i weryfikacja

`/tmp/ltc-task-91-review.patch` zawiera diff do przeglądu. Kod zmieniono w `bin/ltc_usage.py` i `usage/usage.js`. Regresje są w `tests/test_usage.py` i `tests/usage-trend.cjs`, a kontrakt w `docs/token-usage.md`.

```sh
git diff --check
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tests python3 -m unittest test_usage
node --test tests/usage-trend.cjs
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
```

Fixture #90 uruchomiłem na bazie i ponownie z parserem #91 po zmianie oczekiwanych wyników wyłącznie w pamięci. Przypadki są utrwalone jako `test_mixed_codex_copies_from_task_90` i `test_claude_task_90_replay_growth_then_conflict`. Zestaw zakresowy obejmuje też niepełny wiersz, rotację, ponowny odczyt, starsze migawki, fork, nieznany model i cenę, brak ID/liczników, niezgodny cache i `requestId`. 17 testów zakresowych przeszło także na Pythonie 3.9.6. Test Node przeszedł. Pełny zestaw Python 3.14.7 uruchomił 179 testów z wynikiem OK i dwoma pominięciami, po automatycznie zatwierdzonym dostępie do lokalnych gniazd testowych. Pierwsza próba w ograniczonym środowisku zakończyła się czterema błędami i porażkami związanymi z otwarciem gniazd loopback. Pełny zestaw emitował ostrzeżenia `ResourceWarning` dla połączeń SQLite w testach spoza zakresu.

## Odtworzenie podglądu po integracji

```sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/preview_usage.py --port 30291 --no-open --reconciliation
```

Podgląd tworzy syntetyczne zapisy z bieżącą datą. Otwórz [widok klasyczny](http://127.0.0.1:30291/) i [widok panelu](http://127.0.0.1:30291/?renderer=shared). Ctrl-C kończy proces i usuwa dane testowe.

1. W filtrze **Wszystkie** dzień bieżący pokazuje 194 500 zaobserwowanych tokenów i częściową wycenę. W sekcji źródeł widać możliwe nakładanie migawek oraz sprzeczne zapisy.
2. Filtr **Claude Code · wszystkie modele** pokazuje **Brak wyceny** i **Niepełne dane · brak ustalonej sumy**.
3. Filtr **model-test** pokazuje 109 700 tokenów i **Brak wyceny**. W `/api/usage` dzisiejszy Codex ma 46 500 świeżych tokenów dla Sol i 63 500 dla modelu z fixture, z osobnymi kodami luk dla Codex i Claude.
4. W panelu rozwiń **Dane wykresu**. Wiersz z luką bez ustalonego wolumenu pokazuje **Niepełne dane** i **Brak wyceny**. Przy częściowym podsumowaniu etykieta częściowej wyceny występuje raz.

Sprawdzono oba renderery w izolowanym Chrome headless oraz HTTP 200 dla lokalnego fontu. Na zwykłym fixture panelu test porównał 30 kombinacji filtrów i sprawdził klawiaturę wykresu, tabelę, błąd i ponowienie oraz powrót do widoku klasycznego. Trzy próby axe nie wykazały naruszeń. Sesje Chrome zostały zamknięte.
