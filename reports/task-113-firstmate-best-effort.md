# Zadanie #113. Wybudzanie Cooka po zakończeniu tury

Watcher może automatycznie wysłać stały sygnał do zarejestrowanego Cooka w stanie `done`. Używa tej samej skrzynki i pokwitowań dla Codexa, Claude Code i Pi. Wynik `acknowledged` nadal wymaga odbioru wiadomości i potwierdzenia jej aktualnym pokwitowaniem. Kod realizuje zaakceptowany wariant best-effort. Herdr Core 0.1.21 nie umożliwia powiązania warunku `done` i instancji procesu z operacją wejścia.

## Przebieg próby

1. Watcher pobiera gotową partię z brokera oraz weryfikuje przypisanie runu do rejestru, projektu, sesji i terminala. Dla `done` wymaga zarejestrowanego, zgodnego harnessu, żywego PID, czasu utworzenia terminala, zgodnego katalogu roboczego i spójnego statusu.
2. Łączy się z już działającym Core i sprawdza pełny bieżący ekran. Gdy ekran nie wykazuje rozpoznawalnego pustego pola wpisywania, niczego nie wysyła. Sprawdza także `idle` tych samych harnessów, ponieważ pisanie szkicu w Codexie może zmienić raportowany stan z `done` na `idle`.
3. Przed wysłaniem rezerwuje próbę w trwałej bazie, ponownie odczytuje ekran i sprawdza rejestrację oraz stan i instancję terminala. Wysyła jednokrotnie stały sygnał bez treści wiadomości. Dla `idle` dodaje natywny warunek Core. Dla `done` wysyła jedno `terminal.send` bez warunku i bez `force`, na tym samym połączeniu z Core. Nie powtarza klawisza Enter.
4. Gdy Core zwraca błąd lub wynik, który nie pozwala potwierdzić próby, zapis pozostaje w kolejce. Watcher zachowuje trwałą rezerwację i ograniczenie częstości kolejnych prób. W dzienniku pojawiają się przyczyny odroczenia, odmowy i niepewnego wyniku, bez treści czy pokwitowania.

Pełny stały wiersz zaczyna się od `:` i niesie jeden literalnie cytowany argument. Potwierdzono kod 0 i pusty stdout/stderr dla pustej powłoki POSIX. Prefiks nie chroni wcześniejszego tekstu ani części sygnału podanych nowemu procesowi po ostatnim sprawdzeniu. Szkic lub proces może się zmienić również między wklejeniem a Enter. Rozpoznanie wizualne jest ograniczone do sprawdzonych układów i może odroczyć sygnał w innej wersji, przy innym motywie, zmienionej szerokości lub zasłoniętym widoku. Stan `started` z Core nie potwierdza odbioru w brokerze. [Herdr Core 0.1.21](https://github.com/herdrdev/herdr-core/blob/v0.1.21/crates/herdr-core/src/input.rs)

Wzorem Firstmate treść pozostaje w skrzynce, a terminal otrzymuje niezależny sygnał. Firstmate używa innego Herdr i dopuszcza niektóre niepewne stany pola wpisywania. W tej implementacji niepewne stany odraczają próbę. Wymiana danych, rezerwacja i ACK pozostają w dotychczasowym brokerze SQLite. [Firstmate, backend Herdr](https://github.com/kunchenguid/firstmate/blob/main/docs/herdr-backend.md#current-transport-behavior) · [Firstmate, skrzynka](https://github.com/kunchenguid/firstmate/blob/main/bin/fm-task-inbox-lib.sh)

## Próby

Wykorzystano rzeczywisty Herdr Core 0.1.21, osobne sesje, testowy rejestr, checkouty oraz prywatne ustawienia harnessów. Rzeczywiste klienty używały deterministycznego dostawcy HTTP na losowym porcie loopback. Syntetyczna odpowiedź zlecała wyłącznie stały odbiór poczty. Właściwy `ltc-mailbox` potwierdzał tożsamość, pobierał rekord i zapisywał ACK. Wyniki nie przesądzają, jak produkcyjny model zinterpretuje sygnał.

| Harness | Stan początkowy i wynik |
| --- | --- |
| Codex CLI 0.171.0 w trybie `--no-daemon` | Watcher sam wybudził z `done`. Cook odebrał dotychczasowe ID i treść oraz zapisał ACK w jednej próbie. Potwierdzono zwykły tryb ekranu i tryb bez zmiany ekranu. Po ponownym starcie watchera szkic pozostał prywatny w stanie `idle`; po jego skasowaniu wiadomość dotarła. |
| Claude Code 2.1.330 | Watcher sam wybudził z `done`. Cook odebrał dotychczasowe ID i treść oraz zapisał ACK w jednej próbie. Po restarcie watchera szkic pozostał prywatny w `done`; po jego skasowaniu wiadomość dotarła. |
| Pi 1.5.2 | Watcher sam wybudził z `done`. Cook odebrał dotychczasowe ID i treść oraz zapisał ACK w jednej próbie. Po restarcie watchera szkic pozostał prywatny w `done`; po jego skasowaniu wiadomość dotarła. |

W przypadku Codexa celowo pominięto ACK po pierwszym odbiorze. Po restarcie watchera przyspieszono wygaśnięcie tylko testowej dzierżawy. Trwała rezerwacja zapobiegła wcześniejszej ponownej wysyłce. Po przyspieszeniu wygaśnięcia rezerwacji ten sam rekord ponownie odebrano i potwierdzono przy `attempts=2`. W osobnej próbie testowy Codex ustąpił powłoce o nowym PID pod tym samym adresem `--keep`. Preflight odrzucił nieaktualny obraz terminala, a wiadomość pozostała `queued`. Nie podano powłoce sygnału.

Dwie równoległe próby dostarczenia do tego samego Codexa w `done` dały jedną nową turę i jeden ACK. Testy kontrolują też zmianę na `working`, PID i szkic przed wysłaniem oraz nieznany wynik Core po rezerwacji. Przeszło 49 testów ukierunkowanych, w tym trzy istniejące próby PTY. Próby harnessów korzystały z testowej rejestracji runu i prywatnej konfiguracji dostawcy oraz uprawnień do odbioru. Nie zmieniano produkcyjnej polityki akceptacji. Sprawdzono wyjście własnych watcherów, terminali, Core, holderów i dostawców.

Przed przeniesieniem zmiany na aktualny main pełna seria `python3 -m unittest discover -s tests` zakończyła się pomyślnie. Uruchomiono 346 testów, w tym 13 pominiętych.

## Wersja na aktualnym main

Podstawą odłączonego HEAD zadania jest `9d435fc7bf795220d7b3d025c00ef295010ffaa9`. Do przeglądu przeniesiono sygnał best-effort, odczyt istniejącego Core, weryfikację odbiorcy, diagnostykę i ich testy. Wcześniejszy wariant z osobnym zadaniem macOS jest dostępny do odczytu w archiwum pracy. W aktualnym wyniku ścieżki rejestracji, uruchamiania i odtwarzania watchera pochodzą z bazy.

Poprzedni indeks `33bcf2df7c61e11a214af905d7080742238367a8` i poprzedni stan plików `28644946575a39dd0bb73d1d25f64402b540ebb5` zachowano pod prywatnymi odwołaniami Git `refs/worktree/ltc-113/prior-index` i `refs/worktree/ltc-113/prior-checkout`. W tym samym katalogu odwołań zachowano `prior-head` i drzewa raportów `report-266`, `report-268` oraz `report-270`.

Broker aktualnego main zwraca potwierdzenie rezerwacji jako wartość logiczną. Zaakceptowany #124 zwraca pełne pokwitowanie rezerwacji, dzięki któremu potwierdzona odmowa `status_mismatch` pozwala skrócić backoff. Warstwa wysyłki obsługuje oba kontrakty. Krótsze ponowienie wywołuje tylko dla pełnego pokwitowania i potwierdzonej odmowy Core. Niejednoznaczny wynik zachowuje pełny odstęp. Próba zgodności w prywatnej kopii dokładnego commita #124 `7c2df933c25a060687b1dac742dd0889f6e56e16` zachowała jego migrację, sprawdzenia i harmonogram watchera oraz broker. Przeszło 28 testów, w tym test realnej odmowy i ponowienia z #124. Kopia służyła wyłącznie testom. Osobny przegląd po złożeniu obu zmian powinien zachować jedną ścieżkę wysyłki i istniejącą politykę #124.

Na aktualnej bazie ponownie sprawdzono rzeczywiste klienty Codex, Claude Code i Pi pod prywatnym Core 0.1.21. Zwykły watcher odebrał zmianę skrzynki po `mail_send`, każdy Cook rozpoczął turę z `done`, odebrał dokładne ID i treść, a nadawca zobaczył jeden ACK. Oddzielna wiadomość pozostała w kolejce podczas pisania szkicu. Próby korzystały z syntetycznego dostawcy loopback i testowego rejestru. Ukierunkowana regresja objęła 58 testów, w tym istniejącą próbę PTY watchera. Zakończenie procesów należących do prób potwierdziły ich procedury sprzątania.

Na tej bazie pełna seria `python3 -m unittest discover -s tests` objęła 349 testów, w tym 11 pominiętych, i zakończyła się bez błędów.
