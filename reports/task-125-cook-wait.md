# #125 · Oczekiwanie Cooka po raporcie

Po zapisaniu zarządzanego raportu gotowego do akceptacji Cook otwiera jedno okno oczekiwania w bieżącej turze. W Codex z odpowiednim limitem narzędzia trwa ono cztery minuty. Wariant jednego krótkiego wywołania daje 20 sekund. Chef może w tym czasie odczytać raport i odpowiedzieć przez `mail_send`. Po autoryzowanej integracji Cook zapisuje dokładną rewizję źródłową i tip gałęzi docelowej, prosi Chefa o zamknięcie zadania i kończy turę. Dzięki temu finalizator może zamknąć terminal.

## Zachowanie

| Zdarzenie | Zachowanie Cooka |
| --- | --- |
| Raport dla gotowej wersji lub rewizji | Zapisuje raport i blokująco czeka na pocztę w tej samej turze. Aktywny Lavish zachowuje własny cykl odbioru i przekazania. |
| Wiadomość | Czyta dostępną pocztę i zapisuje ACK po odczycie. Sprawdza nadawcę dyspozycji. Obsługuje pytanie lub autoryzowaną rewizję. Jeśli potrzebuje decyzji, zapisuje raport „Decision needed”. |
| Upływ okna | Kończy turę po pustym wyniku. Spóźniona wiadomość czeka w trwałej kolejce. |
| Przerwanie lub limit narzędzia | W tej samej turze może raz sprawdzić skrzynkę z `--seconds 0`. Przerywa własny proces przez narzędzie, które go uruchomiło, lub pozwala mu dojść do lokalnego terminu. Problem z dostępem raportuje zwykłą ścieżką. |
| Akceptacja i integracja | Chef przekazuje eksplicytną akceptację użytkownika i autoryzację dokładnej akcji oraz celu. Cook sprawdza rekord zarządzanej akceptacji przed działaniami Git. Po integracji raportuje wynik, prosi o zamknięcie i kończy turę przed `finalize`. |

## Weryfikacja

Raport 252 dla runu 68 zachowuje wyniki pierwszej fazy. Na prawdziwym Herdr Core 0.1.21 sprawdzono, że raport jest widoczny podczas `working`, a dyspozycja w tym stanie nie wymaga tekstowego powiadomienia. Syntetyczny Chef zapisał dokładną akceptację, Cook odebrał dyspozycję, a prywatne repozytorium przeszło integrację fast-forward. Finalizator odmówił przy `working`, dokończył po `done` i zwrócił ten sam wynik przy powtórzeniu. Osobna utrata Cooka przed ACK zachowała wiadomość. Test brokera z kontrolowanym zegarem potwierdził ponowną dostawę po wygaśnięciu dzierżawy.

Druga faza używała Codex CLI 0.171.0 bez daemona, prawdziwego Herdr Core 0.1.21, testowego Chefa, rejestru z powiązanymi terminalami i dostawcy Responses API na loopback. Kontrolowane odpowiedzi uruchamiały rzeczywiste `ltc-report` ze staged tree oraz polecenia `ltc-mailbox` w narzędziu `exec_command`. W każdej próbie Chef zobaczył raport przed końcem tury. Po nieudanej weryfikacji Herdr w domyślnym sandboxie klient dostał dostęp do gniazda jednorazowego Herdr w osobnym profilu testowym. Każda instancja miała osobny katalog i sesję. Uprzątnięto serwer, terminale, watchery oraz obserwowane PID-y.

| Scenariusz | Wynik | Czas od zapisu raportu do końca tury |
| --- | --- | --- |
| Wiadomość dostępna na starcie oczekiwania | Odbiór i ACK, jedna ukończona tura | 1,51 s |
| Wiadomość po około 4 sekundach | Odbiór i ACK, brak nowego głównego zapytania modelu przed dostawą, jedna ukończona tura | 5,43 s |
| Przerwanie procesu oczekiwania | Proces Cooka nadal działał. Jedno sprawdzenie z `--seconds 0` odnalazło wiadomość i umożliwiło odbiór oraz ACK. | 5,79 s |
| Brak wiadomości | Jeden pusty wynik, brak powtórzenia oczekiwania, jedna ukończona tura | 20,30 s |

Wszystkie cztery scenariusze zajęły łącznie 42,815 s i przeszły bez wpisania powiadomienia w PTY. Skrypt i log diagnostyczny są w `/tmp/ltc-task125-ready.py` oraz `/tmp/ltc-task125-ready-scoped.log`. Przeszły także 23 testy repozytorium obejmujące składanie i przypinanie instrukcji, wznowienia oraz brokera poczty. W zarejestrowanym runie 68 Chef odebrał raport 256 i jego odpowiedź dotarła w tej samej turze po 11,58 s rzeczywistego oczekiwania. Cook odczytał ją i potwierdził.

W czterominutowej próbie `exec_command` zwrócił ID sesji po początkowym oknie. Jedno `write_stdin` z pustym wejściem czekało na wynik tego procesu. Ten sam izolowany dostawca skryptował wywołania obu narzędzi.

| Scenariusz | Wynik | Czas od zapisu raportu do końca tury |
| --- | --- | --- |
| Opóźniona wiadomość | Odbiór i ACK w jednej turze, bez kolejnego zapytania w trakcie `write_stdin` | 43,44 s |
| Przerwanie procesu | Jedno `wait --seconds 0` oraz odbiór i ACK w tej samej turze | 6,79 s |
| Pełny pusty termin | Jedno `write_stdin`, jeden pusty wynik i koniec tury | 240,30 s |

Wszystkie trzy próby przeszły, bez powiadomienia w PTY i z weryfikacją zakończenia procesów. Skrypt i log to `/tmp/ltc-task125-long.py` i `/tmp/ltc-task125-long.log`. Przeszło 38 testów poczty, brokera i watchera, w tym sprawdzenie granicy CLI, niezmienionego limitu Chef MCP i braku dzierżawy po samym oczekiwaniu. Dane mierzą integrację narzędzi i statusy przy syntetycznych decyzjach dostawcy.

## Granice i uruchomienie

- Okno czterominutowe dodaje najwyżej jedną kontynuację modelu na przejście z `exec_command` do `write_stdin` względem krótkiego okna. Oba warianty mają kontynuację po wyniku oczekiwania. Narzędzie nasłuchuje kolejki i okresowo ponawia sprawdzenia lokalne, bez cyklicznych wznowień modelu. Weryfikacja mierzyła wywołania kontrolowanego dostawcy. Rzeczywiste zużycie tokenów nie było mierzone.
- Domyślny limit pustego `write_stdin` w Codex CLI 0.171.0 to 300 sekund. Krótsza konfiguracja ogranicza dostępne okno. Cztery minuty dają zapas względem domyślnego limitu i nie obejmują dłuższych przeglądów, przerw w pracy użytkownika ani awarii sesji. [Konfiguracja Codex CLI 0.171.0](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/core/config.schema.json)
- Herdr odczytuje `done` emitowane przez Codex po ukończeniu tury. Projektowy watcher przy Herdr Core 0.1.21 wysyła powiadomienie wyłącznie przy `idle`. Poczta po końcu tury lub utracie procesu wymaga dostępnej ścieżki dostarczenia albo odzyskania. Zapis raportu i trwała kolejka nie przywracają tury.
- Wdrożenie następuje po akceptacji drzewa i integracji przez załadowanie zaktualizowanej instrukcji przy nowym uruchomieniu baseline Cooka. Dla działającej sesji Chef może przekazać samą zmianę zweryfikowanym kanałem. Dla zweryfikowanej zakończonej sesji obowiązuje dotychczasowe wznowienie. Nie wykonywano migracji sesji produkcyjnych. Porównania `short-v1` wymagają przypiętych rewizji instrukcji i procedur.

Procedura jest w [operacjach LetThemCook](../docs/operations.md#wait-for-a-chef-reply-after-reporting). Identyfikator drzewa całego wyniku, wraz z tym dokumentem, jest wiązany z kolejnym raportem `ltc-report --source-tree` w rejestrze.

## Rewizja na podstawie #123

Nowa podstawa to `9d435fc7bf795220d7b3d025c00ef295010ffaa9`. Zaakceptowany w raporcie 259 commit #125 `1b12d866b99a7b7991d48291855d77bad030ed6c` ma wcześniejszego rodzica. Jego diff zastosowano trójstronnie w przypisanym worktree na nowej podstawie. Przed uzupełnieniem tego raportu porównano dodane i usunięte linie w obu kierunkach. Zgadzają się z #123 oraz z zaakceptowanym commitem #125, również w plikach edytowanych przez oba zadania.

Na nowej podstawie przeszły 104 przypadki z zestawu logowania, poczty, brokera, watchera, oczekiwania, wznowień i kontroli Cooka. Jeden z nich, pominięty w domyślnym sandboxie ze względu na loopback, przeszedł przy osobnym lokalnym powtórzeniu. W prywatnej próbie Codex–Herdr opóźniona wiadomość dotarła i została potwierdzona w tej samej turze po 43,49 s. Potwierdzono zatrzymanie procesów. Test pustego okna 240,30 s pochodzi z wcześniejszej podstawy. Zmiany wykonywalne #125 zachowały ten sam zakres.

Stary commit pozostaje w reflogu przypisanego worktree. Przyszła integracja musi uwzględnić jego obecność w historii Cooka. Sam fast-forward do nowego commita opartego na #123 zostawiłby poprzedni commit poza historią celu. Zarządzany finalizator wymaga zachowania tej rewizji w historii docelowej lub zastosowania istniejącej reguły dla amendów z identycznymi rodzicami. Zmiana rodzica wyklucza tę drugą ścieżkę. Nowe drzewo wymaga osobnej akceptacji, a sposób integracji wymaga osobnej dyspozycji Chefa.
