# #86 · Zgodność short-v1 i routingu P0

Worktree #86, pierwotna baza porównania `87a262a`. Pierwsza wersja testowa składała się z dwóch niezatwierdzonych propozycji i rozwiązań opisanych poniżej. Po lokalnej integracji #83 i poleceniu Chefa commit do późniejszego review przygotowano na bazie `22845da`. Zmiana dotyczy CLI i rejestru, więc nie ma podglądu UI ani procesu do utrzymania. Dostępność istniejącej lokalnej karty sprawdzono przez `curl`. Kartę zadania #86 znajdziesz po numerze w rejestrze projektu LetThemCook. [Obsługa tablicy](../docs/operations.md#board-service)

## Commit przygotowany do przeglądu

Commit `1328c4f99f16e515f22a575ffeec015b0595ef38` ma jednego rodzica `22845da33478134c8acec47892f759e48ac472a5` (#83). Zmienia 17 plików. Zakres zawiera prompty #82, połączenie launcherów i narzędzia Chefa, sprawdzanie kohorty, zweryfikowany rollback z nową trasą, instrukcje operacyjne oraz testy przecięcia. Raport pozostał nieśledzonym plikiem do przeglądu. Zawartość commita porównano z drzewem z testowanej kopii. `git show --check` i porównanie jawnej listy ścieżek przeszły.

Po równoległym wejściu fundamentu paneli #84 na `main` (`9e7948a`) próbny `git merge-tree` na dokładnym commicie przeszedł. Zmiany paneli mają rozłączną listę ścieżek. Jedyny wspólny plik z niezacommitowanym `main`, `bin/ltc_chef_tools.py`, przeszedł trójstronny dry-run w pliku tymczasowym. HEAD, status i treść zmian `main`, #82 i #83 są identyczne ze stanem zapisanym przed commitem. Commit pozostał wyłącznie w worktree #86, gotowy do późniejszej integracji.

Na dokładnym drzewie commita przeszło 18/18 testów launcherów (34,797 s). Pełne `python3 -m unittest discover -s tests` z dostępem do loopback zakończyło się kodem 0 (147,299 s). Z 176 testów zaliczono 174, a dwa natywne testy CLI pozostały pominięte. Zmiany na `main` sprawdzono w próbie połączenia. Pełny zestaw dotyczył drzewa commita #82/#86.

## Integracja na lokalnym `main`

Commit `1328c4f99f16e515f22a575ffeec015b0595ef38` przeniesiono na lokalny `main` jako `d276fa476abd96c517773d9eb39d8e1388a541c6`, z rodzicem `b7b9b8efcb475ccad9992f6fb91cc1c713fe0cc9`. Drzewo 17 zmienionych plików było identyczne z przetestowanym cherry-pickiem w izolowanej kopii. Porównanie diffów przed i po integracji potwierdziło zachowanie wszystkich 14 ówczesnych zmian roboczych, w tym dopisania narzędzia `metrics` w `bin/ltc_chef_tools.py`. Indeks pozostał pusty, a worktree #82 i #83 zachowano.

Na drzewie commita `python3 -m unittest discover -s tests` wykonał 183 testy w 131,048 s. Zaliczył 178 i pominął 5 natywnych testów CLI. Kopia z ówczesnymi zmianami roboczymi wykonała 186 testów w 130,557 s. Zaliczyła 179, pominęła 5, a dwa testy otrzymały `Token usage unavailable`: `test_summary_fallback_probes_only_current_project_previews_and_links_cards` i `test_board_cli_opens_the_workspace_from_member_and_linked_worktree`. Oba błędy odtworzono na rodzicu `b7b9b8e` z tymi samymi zmianami roboczymi. Raport #89 zadania #83 odnotował je również na `87a262a`.

## Rozwiązanie konfliktów

| Plik | Porównanie z bazą 87a262a i rozwiązanie |
| --- | --- |
| `bin/ltc` | Cztery konflikty tekstowe. Zachowano wyznaczanie trasy i obsługę odmów z #83. Po weryfikacji Chefa, zadania i checkoutu krótki wariant sprawdza przydział względem wyznaczonej trasy i pobiera brief z rejestru. Zapis runu, decyzji routingu, skrótu briefu i danych pomiarowych pozostaje w jednej transakcji. |
| `bin/ltc-cook` | Jeden konflikt przy przekazywaniu opcji. Launcher przekazuje mapowanie routingu, notatkę i niezależną flagę `--short-prompts`. |
| `bin/ltc_chef_tools.py` | Jeden konflikt w schemacie dispatch/resume. Złączono opcje obu propozycji z zachowaniem typów, dozwolonych kategorii i zakresu przypisanego projektu. |
| `bin/ltc_resume.py` | Pięć konfliktów. Na ścieżce #83 zachowano sprawdzanie najnowszego zakończonego runu, tożsamości, konwersacji oraz pochodzenia tego samego worktree. Dodano odtworzenie wariantu i dowodów #82 przed utworzeniem runu. Short-v1 oraz rollback wymuszają nową konwersację. |
| `bin/ltc-pilot`, `tests/test_harness.py` | Połączenie tekstowe było czyste. Wspólna semantyka wymaga zmiany testu #82: próba short-v1 bez przydziału pozostawia odmowę w rejestrze #83, więc tej samej próby nie można legalnie zaliczyć do później utworzonej kohorty. Test używa drugiego zadania do sprawdzenia kolejności i potwierdza odmowę późnego przydziału. |

Pozostałe przejęte pliki #82 to `bin/ltc-chef`, `bin/ltc_pilot_evidence.py`, `bin/ltc_prompt.py`, `docs/metrics-baseline.md`, `docs/prompt-pilot.md`, cztery pliki `prompts/short-v1/` i `tests/test_chef.py`. Pozostałe przejęte pliki #83 to `bin/ltc_harness.py`, `bin/ltc_measurements.py`, `bin/ltc_routing.py`, `bin/ltc_worktree.py`, `docs/operations.md`, `docs/routing-pilot.md` i `tests/test_chef_tools.py`. Oba dokumenty pilotażu uzupełniono o zasady współdziałania. Raport jest osobnym plikiem #86.

## Scenariusze

| Scenariusz | Oczekiwany i sprawdzony wynik w fixture |
| --- | --- |
| Dispatch bez opcji pilotażowych | Domyślny prompt, role, ustawienia CLI i jawne profile zachowują poprzednią ścieżkę. Testy używają atrap Codex, Pi, Claude i Herdr. |
| Routing z bazowym promptem | Trzy poziomy, jawny profil z pierwszeństwem, wymagany powód dla wyjątkowego programowania i brak automatycznej zmiany modelu po odmowie CLI. Raport wiąże decyzję z żądanymi ustawieniami oraz odróżnia preflight od przydzielonego runu. |
| Routing razem z short-v1 | Wywołanie dispatch w narzędziu Chefa z kategorią `routine_programming` uruchamia Claude z zaplanowaną trasą i regułami short-v1 dla developera. Kategoria `small_checked` daje inny profil i zatrzymuje start przed alokacją. Inny projekt, brak przydziału promptów i próba powtórnego dispatchu po alokacji w opt-in routingu są odrzucane. |
| Wznowienie baseline | Plain resume bierze poprzednią trasę z runu. Claude może odzyskać tę samą konwersację po weryfikacji. Zmiana profilu wymaga `--fresh`, powodu, uzasadnienia i zweryfikowanego znacznika pochodzenia. Przypadki aktywnego terminala, podmienionego znacznika i niezgodnego modelu odmawiają kontynuacji. Praca pozostaje w worktree. |
| Wznowienie short-v1 | To samo worktree, rola i trasa, nowy UUID Claude. Brak zgody na `--native`, aktywnego poprzednika, zmianę przypiętej konfiguracji i zmianę zaplanowanego profilu. Nowy prompt otrzymuje stan zmiany briefu i identyfikator raportu z tego samego łańcucha. Treść raportu pozostaje w rejestrze i nie daje uprawnień. |
| Rollback i zmiana profilu | Samo `--baseline-prompts` wymaga poprzednika short-v1 i zachowuje trasę. Po zakończeniu runu z bazowym promptem można wykonać standardową eskalację. Dla niedostępnej trasy osobny przypadek odzyskiwania opisano poniżej. |
| Raporty `ltc-pilot report` i `ltc-report` | Fixture zapisuje raport z działającego Cooka i czyta go po ID. W kohorcie promptów trzy próby short-v1 pasują do przydziału, rollback i późniejsza eskalacja pozostają w kohorcie jako dwie rozbieżności. Decyzje routingu i odmowy są dostępne również w raporcie promptów. Kohorta routingowa uruchamia się z bazowym promptem, jej raport odróżnia zweryfikowaną zmianę profilu, nieudaną próbę i kontynuację na tej samej trasie. Treść uzasadnienia jest pominięta. |
| Zachowanie starszych runów | Testy pokrywają wznowienie ze snapshotu po usunięciu profilu oraz starsze runy bez UUID Claude. Zmiana profilu wymaga potwierdzonego pochodzenia worktree także dla starszych runów. Brak danych pozostaje widoczny. |

## Proponowana kolejność przed integracją #83

1. Odbierz #83 oddzielnie i oprzyj na nim ścieżkę zweryfikowanego wznowienia oraz księgę prób. Po jego zgodzie porównaj aktualny stan lokalnego main z bazą i uzgodnij, gdzie bezpiecznie przygotować integrację przy zachowaniu bieżącej pracy.
2. Po osobnej zgodzie na #82 nałóż wersjonowane prompty na tę podstawę, razem z rozwiązaniami czterech plików z konfliktami, korektą testu kolejności enrollmentu i testami przecięcia z #86. Zweryfikuj ponownie aktualny cel i trzy pełne ścieżki CLI `ltc-cook`, `ltc-resume` i `ltc-pilot report`.
3. Po integracji zachowaj ustawienia domyślne. W ewentualnych osobno zatwierdzonych eksperymentach zmieniaj jedną zmienną. Zamroź wersję i regułę wyboru routingu w obu ramionach eksperymentu promptów, a dla eksperymentu routingu przypnij bazowe prompty. Rejestr dopuszcza jedno niezmienne przypisanie na zadanie. Eksperyment mierzący obie zmienne na jednym zadaniu wymaga osobno uzgodnionego projektu pomiaru i zmian w pierwotnym rozwiązaniu.

Zgodnie z #83 pierwsza próba obejmuje zapisane odmowy przed alokacją. Zwykły rollback zachowuje trasę. Wyjątek dla niedostępnej trasy podlega odbiorowi w ramach #86. Cofnięcie binariów do pojedynczej propozycji grozi utratą interpretacji dowodów drugiej propozycji. Dla short-v1 trzeba użyć rollbacku w launcherze znającym zapisany wariant.

## Odzyskiwanie po niedostępności poprzedniej trasy

`ltc-resume RUN_ID --baseline-prompts --fresh --profile PROFILE --escalation-reason model_unavailable --routing-note NOTE` przygotowuje bazowe instrukcje i nowy profil w jednym zweryfikowanym przekazaniu. Dotyczy ostatniego zakończonego runu short-v1 w tym samym worktree. Sprawdza tożsamość Chefa i poprzednika, rejestrację Git i znacznik utworzenia worktree, historyczny zapis startu odpowiadający kandydatowi i odcisk sparowanych instrukcji bazowych. Zmiana zachowuje rolę i harness oraz nadaje świeży UUID Claude. Bieżący brief i odnośnik do właściwego raportu przekazują potrzebny kontekst.

Przydział kohorty pozostaje w rejestrze. W tej samej transakcji co nowy run zapisywane są dowód zmiany profilu, link do poprzednika i dane pomiarowe. Raport pokazuje odstępstwo. Uzasadnienie pozostaje deklaracją Chefa po sprawdzeniu błędu w terminalu. Rejestr przechowuje kategorię i fakt podania uzasadnienia. Gdy nie da się zweryfikować poprzednika, worktree, przydziału albo bazowych instrukcji, ścieżka odmawia alokacji. Brak obsługiwanej alternatywy w tym samym harnessie nadal wymaga decyzji Chefa.

Zmiana uzupełniająca obejmuje `bin/ltc_resume.py`, `bin/ltc_pilot_evidence.py`, `tests/test_harness.py`, oba dokumenty pilotażu i ten raport. Test używa konfiguracji z usuniętym poprzednim profilem i atrapy odrzucającej poprzedni model. Obejmuje odmowy przy próbie użycia `--native`, innym powodzie, tym samym profilu, aktywnym lub obcym terminalu, podmienionym znaczniku, brakującym dowodzie zgodności kandydata, odmiennych instrukcjach bazowych oraz powtórce ze starszego runu lub poprzednika bazowego. Po sukcesie sprawdza zwykłą kontynuację, zachowanie pliku w indeksie, jego zmian w katalogu roboczym, pliku nieśledzonego i znacznika, a także treść raportu kohorty.

Ponowna weryfikacja po uzupełnieniu dała 18/18 w zestawie launcherów (62,096 s). Pełne `python3 -m unittest discover -s tests` w #86 z dostępem do loopback zakończyło się kodem 0 po 234,892 s. Z 176 testów zaliczono 174, a dwa natywne testy uprawnień CLI pozostały pominięte. `git diff --check` przeszedł. Porównanie z zapisanym stanem początkowym ponownie potwierdziło identyczny HEAD, status i treść zmian dla main, #82 i #83.

## Brudny main i ograniczenia

Główny checkout, #82 i #83 czytano wyłącznie do porównania. Dry-run trójstronny względem `87a262a` z bieżącym main dał zero konfliktów tekstowych w trzech wspólnych plikach: `bin/ltc_chef_tools.py`, `docs/operations.md` i `tests/test_chef_tools.py`. W przyszłej integracji trzeba zachować narzędzie `metrics`, jego test oraz aktualne reguły wyboru profilu, Whatsup i dokumentację zamykania w main. Opisy profili w niezacommitowanym `config.json` nie wpływają na fingerprint tras. Zmiany `prompts/chef.md` i procedur nadal mogą zmienić ekspozycję Chefa na instrukcje, więc wymagają przypięcia instalacji w porównaniu. Dry-run main obejmował analizę nakładania zmian. Pełną weryfikację wykonano na bazie zadania, bez dołączania zmian main.

Sprawdzono kod CLI z atrapami harnessów i Herdr oraz osobnymi testowymi rejestrami SQLite. Wyniki nie ustalają rzeczywistego modelu, tokenów, kosztu, jakości, przestrzegania reguł przez żywy model ani odbioru. W raportach te braki są jawne. Kategoria routingu jest deklaracją Chefa. Ogólny mechanizm rezerwacji dla zwykłego dispatchu, w tym krótkiego promptu bez opcji lub przydziału routingowego, pozostaje poza tą zmianą. Nie uruchamiano pilotażu, modeli ani podglądu przeglądarkowego.

## Wyniki poleceń

- Zestaw skupiony `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p test_harness.py` w #86. 17 testów przeszło.
- Pełne `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests` z dostępem do loopback:

  | Wersja | Wynik | Czas |
  | --- | --- | --- |
  | Oryginalne #82, izolowana kopia Git | 172 testy, 170 zaliczonych, 2 pominięte | 563,345 s |
  | Oryginalne #83, izolowana kopia Git | 173 testy, 171 zaliczonych, 2 pominięte | 567,663 s |
  | Połączone #86, przypisane worktree | 175 testów, 173 zaliczone, 2 pominięte | 564,956 s |

  Wszystkie trzy polecenia zakończyły się kodem 0. W każdym zestawie pominięto testy uprawnień natywnych CLI Codex i Claude, domyślnie wyłączone przez `LTC_TEST_NATIVE_CHEFS`. Pierwsze próby na archiwach bez metadanych Git ujawniły zależność testów onboardingu od Git. Próby w kopiach Git bez dostępu do loopback napotkały cztery błędy testów tablicy i podglądu. Końcowe przebiegi użyły kopii Git i zatwierdzonego dostępu do loopback. Python 3.14 zgłaszał ostrzeżenia `ResourceWarning` dotyczące połączeń SQLite.

- `ltc-pilot fingerprint` dla trzech harnessów i trzech ról. We wszystkich dziewięciu kombinacjach baseline jest zgodny z obiema kopiami i konfiguracją main, a short-v1 z #82. W parze promptów zmienia się tylko skrót promptu.
- `git diff --check` przeszło, brak znaczników konfliktu. Porównanie HEAD, statusu i bajtów śledzonych zmian przed i po dało identyczny wynik dla main, #82 i #83. Porównanie objęło też treść nieśledzonych plików w #82 i #83.
