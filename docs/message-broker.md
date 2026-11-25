# Lokalna poczta Chefów i Cooków

Poczta działa na istniejącym koncie macOS, z przypisanym rejestrem LetThemCook i weryfikacją terminali Herdr. Każdy rejestr ma osobną bazę skrzynek w `REGISTRY.mail/messages.sqlite`. Narzędzia tworzą ją przy pierwszym zweryfikowanym użyciu. Uruchomienie nie wymaga daemona ani portu sieciowego.

| Adres | Tożsamość i trasy |
| --- | --- |
| `cook:RUN_ID` | Zweryfikowany run. Może rozmawiać z Chefem i Cookami własnego projektu, również z innych kart i repozytoriów członkowskich tego workspace. |
| `chef:PROJECT_ID` | Chef przypisanego projektu. Może pisać do Cooków projektu, do innych Chefów i do Bossa. |
| `boss` | Chef rejestracji kanonicznej instalacji LetThemCook. Ma trasy do pozostałych Chefów i Cooków swojego projektu. |

## Normalny odbiór i wysyłka

Chef otwiera skrzynkę po udanym `bind` lub przy pierwszym wywołaniu narzędzia pocztowego. Cook otwiera ją po zapisaniu ACK startu. Już działający Cook może zarejestrować się pierwszym uruchomieniem klienta z worktree. Adresy poznaje się przez `mail_peers` lub `ltc-mailbox --db REGISTRY peers`. Wiadomość można zakolejkować do znanego adresu podczas nieobecności odbiorcy.

| Operacja Chef MCP | Odpowiednik w CLI Cooka | Wynik |
| --- | --- | --- |
| `mail_send` | `send RECIPIENT REQUEST_KEY` | Kolejkuje treść. MCP przyjmuje `body`, CLI czyta ją ze stdin. Powtórzenie tej samej treści i pól z tym samym kluczem zwraca to samo ID. |
| `mail_receive` | `receive` | Pobiera jedną dostępną wiadomość i pokwitowanie aktualnej próby. |
| `mail_acknowledge` | `acknowledge MESSAGE_ID RECEIPT` | Potwierdza odbiór. Identyczne ponowienie działa w tej samej generacji odbiorcy. |
| `mail_status` | `status MESSAGE_ID` | Nadawca widzi stan `queued`, `leased` lub `acknowledged` i liczbę prób. |
| `mail_wait` | `wait --seconds 30` | Sprawdza, czy jest dostępna wiadomość. Samo sprawdzenie nie zajmuje wiadomości ani nie pokazuje jej treści. |

Zwykły `wait` Chefa zwraca również `mail_pending`. Gdy skrzynka jest niedostępna, `wait` nadal obsługuje zdarzenia Cooków i zwraca `mail_error` obok zwykłego statusu. Następne wywołanie może ponownie sprawdzić skrzynkę. Po odczytaniu wiadomości odbiorca ją potwierdza. Po 120 sekundach bez potwierdzenia odbiorca może dostać tę samą wiadomość z nowym pokwitowaniem. Nowe zweryfikowane powiązanie Chefa umożliwia odbiór od razu. Pokwitowania pozostają ważne między procesami narzędzia dla tego samego endpointu. Skrzynka Cooka należy do runu. Świeże wznowienie, które tworzy nowy run, otrzymuje osobny adres.

### Sygnał i wybudzanie

Na macOS zapis w skrzynce budzi aktywny `wait` przez powiadomienie systemu plików. Trwałym źródłem informacji jest zatwierdzony zapis wiadomości w SQLite. Każde wznowienie sprawdza kolejkę, a okresowe sprawdzenie w procesie narzędzia obsługuje również wygaśnięcie pokwitowania i brak zdarzenia.

Zwykły `bind` Chefa uruchamia `ltc-watch` we własnym terminalu Herdr. Proces nadzorujący ponawia zakończony worker po 2 sekundach. Przy cyklicznej obserwacji worker wychodzi po wykryciu aktualizacji załadowanego kodu, żeby nadzorca wczytał aktualne pliki.

Po utracie całego terminala watchera istniejący job logowania Chefa próbuje odtworzyć go w kolejnym cyklu, nominalnie co 30 sekund. Wymaga działającego Herdr Desktop, zweryfikowanej karty Chefa i zgodnego powiązania w rejestrze. Pole `watcher` w `ltc-login --db REGISTRY status` pokazuje ostatni wynik, a przy blokadzie `watcher_error` podaje przyczynę. Jeżeli job jest niedostępny, wysyłka zweryfikowanego nadawcy do projektu, również ponowienie z tym samym kluczem niepotwierdzonej wiadomości, oraz `bind` uruchamiają tę samą rekonsyliację. SQLite zachowuje kolejkę podczas niedostępności Herdr. Odtworzenie terminala jest serializowane dla projektu, a sam worker wymaga wyłącznej blokady projektu.

Automatyczne odzyskiwanie, obserwacja watchera i sygnalizacja poczty łączą się bezpośrednio z istniejącym, lokalnym socketem UNIX zapisanej sesji Herdr. Gdy socketu nie ma lub Core przestał nasłuchiwać, odzyskiwanie czeka na dostępność Core. Obsługiwana jest domyślna ścieżka socketu sesji z katalogów XDG. Jeśli istnieje plik konfiguracji Core, do jego odczytu potrzeba Pythona 3.11 lub nowszego. Własne ustawienie `socket` wstrzymuje automatyczne odzyskiwanie do czasu przywrócenia domyślnej ścieżki. Jawne `bind` oraz dotychczasowe otwarcie Desktop przy logowaniu zachowują własny cykl uruchamiania.

Starszy worker uruchomiony bez nadzorcy może zajmować blokadę i zapisywać obserwacje bez dostarczania poczty. Job logowania odnotowuje blokadę, a wysyłka nadal zapisuje wiadomości w kolejce. `bind` wywołane z dotychczasowego zweryfikowanego terminala Chefa może wymienić taki watcher. Sprawdza nazwę, etykiety, checkout, polecenie i instancję starego watchera, po czym wysyła Ctrl+C wyłącznie do tego programu i czeka na jego wyjście oraz zwolnienie blokady. Po potwierdzonej wymianie wynik wskazuje stary adres w `replaced`. Rozbieżność tożsamości lub brak potwierdzenia wyjścia wymaga sprawdzenia przez operatora.

`ltc-watch` sprawdza kolejkę własnego projektu po starcie, po zdarzeniu zapisu i przy cyklicznej obserwacji. Watcher weryfikuje przypisanie odbiorcy i stan terminala. Agenta zgłaszającego `idle` budzi stałym komunikatem bez treści poczty, używając `hc send --if idle`. Odbiorca pobiera i potwierdza całą dostępną partię. Dla terminala aktywnego sygnał pozostaje w kolejce i może od razu wrócić przez jego `wait`.

Watcher zapisuje zakres partii i czas ponowienia przed próbą wysyłki do Herdr. Gdy partia nadal jest gotowa do odbioru, obowiązuje 120 sekund przerwy przed ponowieniem. Zapis utrzymuje się po restarcie watchera i obejmuje również próbę przerwaną tuż przed wysłaniem. Po obsłużeniu wcześniejszej partii nowa poczta może wybudzić odbiorcę od razu. Niepewny wynik wysyłki i równoległy odbiór mogą skutkować powtórzonym sygnałem. Odbiór i potwierdzenie wiadomości zachowują dotychczasowe pokwitowania.

Herdr Core 0.1.21 odróżnia `done` od `idle` i nie oferuje `send --if done`. Dla zarejestrowanego Cooka z Codexem, Claude Code lub Pi watcher może wykonać jedną próbę wybudzenia z `done` po sprawdzeniu rejestracji, właściwej instancji terminala i rozpoznawalnego pustego pola wpisywania. Przygotowanie obejmuje odczyt ekranu przed i po rezerwacji próby oraz ponowną weryfikację rejestracji tuż przed wysłaniem. Znane harnessy są sprawdzane również przy `idle`, ponieważ samo rozpoczęcie szkicu może zmienić stan terminala na `idle`. W tym stanie wysyłka zachowuje warunek `--if idle`. Przy `done` jest to pojedyncze żądanie Core bez predykatu i bez `force`, więc między ostatnim sprawdzeniem, wklejeniem i Enter proces, stan lub szkic może się zmienić. Przy nieznanym stanie, nierozpoznawalnym ekranie lub zmianie tożsamości watcher nie podejmuje próby.

Stały sygnał zaczyna się od `:` i zawiera jeden dosłownie cytowany argument. Cały wiersz jest poleceniem bez skutku w pustej powłoce POSIX. Ta właściwość zależy od dostarczenia całego wiersza bez wcześniejszego tekstu. Dziennik watchera pokazuje stały kod przyczyny bez treści wiadomości. `composer_unverified` dotyczy szkicu lub nierozpoznanego ekranu. `endpoint_unverified` i `endpoint_changed` odnoszą się do weryfikacji odbiorcy. `guard_refused` oznacza potwierdzoną odmowę Core przed wejściem, a `send_uncertain` obejmuje wynik, którego nie da się rozstrzygnąć. Źródłem potwierdzenia odbioru pozostaje `acknowledged` w skrzynce, a zakres i czas kolejnego podejścia wyznacza trwała rezerwacja.

Chef używa `mail_send` do follow-upów na `cook:RUN_ID`. Istniejące raporty, ACK startu i kontrola terminali zachowują dotychczasowe ścieżki. Watcher musi działać z aktualnym kodem, aby wybudzać terminal. Przy aktualizacji pozwól oczekującym startom zachować oryginalny brief do zakończenia, ponieważ nowe instrukcje poczty zmieniają fingerprint polecenia startu.

Gdy Herdr zwróci potwierdzoną odmowę dostępu do blokady, `ltc-mailbox` podaje kod `herdr_core_lock_access_denied` i wskazuje ścieżkę ponowienia. Ponów to samo wywołanie z przypisanego terminala i worktree przez istniejący mechanizm zatwierdzania harnessu, tak jak przy ACK i raportach. `endpoint_unavailable` ma szersze znaczenie. Sprawdź przypisanie terminala, katalog roboczy i dostęp do rejestru oraz bazy poczty. Każda próba ponownie sprawdza przypisanie sesji.

## Zgoda na zlecenie zmian w innym projekcie

Chefowie mogą przesyłać `information` w celu wymiany informacji lub ustalenia zależności. Treść wiadomości jest materiałem do odczytu i sama nie daje uprawnień do wykonania pracy. Zlecenie zmiany przekazuje się jako `change_request`. Po wyraźnej decyzji użytkownika operator zapisuje zgodę na konkretną wiadomość. Przykład:

```sh
printf '%s' 'Update the README section about setup.' |
  bin/ltc-mail-approve --db /path/to/registry.sqlite3 chef:1 chef:2 update-readme
```

Operator przekazuje zwrócone `approval_id` nadawcy w zaufanym kanale. Nadawca wywołuje `mail_send` z `kind=change_request`, wskazanym odbiorcą, tym samym `request_key` i identyczną treścią. Broker sprawdza zgodę w trakcie zapisu wiadomości. Zgoda wygasa po godzinie i jest zużywana jednokrotnie. Odbiorca widzi `approved` oraz zakres projektu. Pośrednik dostarcza prośbę, a decyzja o wykonaniu i normalne uprawnienia pozostają po stronie właściwego Chefa.

## Granica ochrony

Wspierane narzędzia ustalają nadawcę z rejestracji, sesji i etykiet żywego Herdr. Jeśli Herdr zwraca PID terminala, klient sprawdza również linię rodziców procesu w systemie. Chef jest dodatkowo związany z checkoutem i czasem utworzenia terminala, jeśli Herdr go zwraca. W przypadku Cooka klient sprawdza bieżący katalog względem worktree, ostatni zarejestrowany terminal, przypisanie do projektu i członka workspace oraz dowód ACK dla nowych startów. Baza sprawdza uprawnienia przy każdej operacji. Audyt zapisuje adres, operację, czas i identyfikator wiadomości albo zgody. Treść, poświadczenia i pokwitowania pozostają poza audytem.

Ten model ufa wspólnemu kontu systemowemu i lokalnemu środowisku wykonania narzędzi. Proces z pełną powłoką na tym UID może czytać lub modyfikować rejestr i bazę brokera, podszyć kontekst wywołania, uruchomić narzędzie operatora albo ominąć broker, używając Herdr bezpośrednio. Uprawnienia plików `0700/0600` odgradzają inne użytkowniki systemowe. Dziennik jest użyteczny operacyjnie przy tej granicy zaufania i może być zmieniony przez właściciela bazy. Baza zawiera jawną treść wiadomości i hasze używane do ich weryfikacji. [Wcześniejsze próby twardej izolacji Seatbelt](../reports/task-105/seatbelt.md)
