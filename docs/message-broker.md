# Broker wiadomości LetThemCook

Karta #105 realizuje część P2 dotyczącą komunikacji agentów i wymaganie W2. Broker zapisuje komunikaty w lokalnej bazie SQLite. Odbiorcy pobierają je przez narzędzie zaufane, a nadawcy sprawdzają, czy odbiorca potwierdził odbiór.

## Adresy i uprawnienia

| Adres | Tożsamość z rejestru | Odbiorcy |
| --- | --- | --- |
| `cook:RUN_ID` | Uruchomienie Cooka z przypisanym projektem i kartą | Własny Chef oraz zweryfikowani Cookowie projektu, także z innych kart i repozytoriów członkowskich tego samego workspace |
| `chef:PROJECT_ID` | Chef projektu | Cookowie projektu, inni Chefowie i Boss |
| `boss` | Chef zweryfikowanej instalacji LetThemCook | Inni Chefowie i Cookowie projektu LetThemCook |

Ścieżka projektu i dane Herdr pochodzą z istniejącego rejestru i zaufanego launchera. Model wybiera adres docelowy. Broker ustala nadawcę i zakres na podstawie uwierzytelnienia. Może kolejkować wiadomości do wcześniej zarejestrowanego odbiorcy podczas jego nieobecności. Brak adresu i brak dostępu dają ten sam błąd. Skrzynka Cooka należy do runu. Nowy run, również po świeżym wznowieniu karty, ma osobny adres. Naprawa tego samego runu oraz ponowne uruchomienie Chefa zachowują skrzynkę.

Wiadomość `information` jest materiałem do odczytu. Adapter odbiorcy prezentuje ją jako dane, bez automatycznego wywołania narzędzia, modyfikacji karty, dispatchu lub włączenia treści do promptu systemowego. O zmianę w innym projekcie prosi się przez `change_request`. Kanał operatora, po uzyskaniu decyzji użytkownika, wywołuje `approve_change(sender, recipient, request_key, body)`. Zgoda dotyczy obu adresów, klucza żądania i dokładnych bajtów UTF-8 treści. Wygasa po godzinie i jest zużywana wraz z zapisem wiadomości. Odbiorca widzi zakres projektu, treść oraz ustawione przez broker pole `approved`. Integracja nadal stosuje normalne uprawnienia danego działania. Przekazana prośba i potwierdzenie odbioru same nie uruchamiają pracy.

## Wywołania narzędzia

Adapter przekazuje do `dispatch(broker, credential, request)` słownik z polem `operation` i polami z tabeli. Narzędzie operacyjne `bin/ltc-message --db PATH` czyta pojedynczy JSON z polami `credential` i `request` ze standardowego wejścia. Adapter przekazuje sekret bezpośrednio procesowi lub używa funkcji Python. Model nie otrzymuje ścieżki bazy, poświadczenia ani operacji administracyjnych.

| Operacja | Pola | Wynik i ponowienie |
| --- | --- | --- |
| `send` | `recipient`, `request_key`, `kind`, `body`, opcjonalne `approval_id` | Zwraca `id`. Ten sam klucz i identyczne pola zwracają to samo ID, również po utracie odpowiedzi. Zmienione pola powodują konflikt. |
| `receive` | Brak | Najstarsza dostępna wiadomość lub `null`. Wiadomość zawiera ID, nadawcę, odbiorcę, oba projekty, rodzaj, treść, numer próby, potwierdzenie zgody, termin i losowy `receipt`. |
| `acknowledge` | `message_id`, `receipt` | Potwierdza jedną próbę odbioru. Identyczne ponowienie w tej samej generacji kończy się sukcesem. |
| `status` | `message_id` | Tylko nadawca otrzymuje `queued`, `leased` lub `acknowledged`, liczbę prób oraz czas zapisania i potwierdzenia. |

Odbiorca potwierdza po odczycie albo po trwałym zapisaniu do własnego inboxa. Adapter może wystawić modelowi potwierdzenie po samym ID, przechowując `receipt` w procesie narzędzia. Niepotwierdzona wiadomość po 120 sekundach może wrócić z tym samym ID i nowym potwierdzeniem próby. Rotacja sesji odbiorcy udostępnia jej wiadomości natychmiast. Adapter deduplikuje prezentację lub dalszą obsługę po ID. Dostarczenie jest co najmniej jednokrotne po kolejnych próbach odbioru. Aktualnie pobrane pozycje nie blokują nowszych. Stan `acknowledged` opisuje odbiór, więc wynik pracy nadal należy zapisać dotychczasową ścieżką raportową.

## Podłączenie do bieżących agentów

1. **Instalacja i nadzór (#104).** W zaufanym katalogu operatora utwórz osobny katalog z uprawnieniami `0700` i stałą ścieżkę bazy dla danego rejestru. Uruchom `Broker(path).initialize()` przed udostępnieniem narzędzi. Migracja startowa zapisuje osobną wersję schematu i pozostawia rejestr bez zmian. Wznowienie otwiera tę samą bazę i utrzymuje adresy, kolejki, potwierdzenia oraz historię. Nie potrzeba osobnego procesu brokera ani portu sieciowego.
2. **Chef i Boss (#103).** Po udanym `ltc-watch start` zainicjalizuj w procesie zaufanego `ltc_chef_tools.serve` jeden uchwyt `bind_chef(broker, registry, project_id, checkout, expected_generation=...)` z `ltc_message_binding`. Zwrócone wywołanie przyjmuje wyłącznie publiczne operacje. Weryfikuje ten sam projekt, aktywne powiązanie Herdr i rejestr przed każdym wywołaniem. Udostępnij operacje jako osobne, wąskie narzędzia MCP i podłącz odbiór do zaufanej ścieżki inbox/wait. Boss przechodzi tę samą weryfikację, a rolę dostaje z kanonicznej ścieżki instalacji. Zapis zgody operatora należy wywołać z kontrolowanej ścieżki decyzji użytkownika.
3. **Cook (#100 oraz launch/resume).** Po wiarygodnym starcie i ACK zbuduj `bind_cook(broker, registry, run_id, expected_generation=...)` w zaufanym narzędziu sesji. Używaj runu przekazanego przez launcher. Adapter weryfikuje przypisanie runu, bieżący Space, najnowsze powiązanie terminala, członka workspace i etykiety Herdr. Udostępnij ten sam zestaw czterech operacji. Dla komunikacji Chef–Cook i Cook–Cook kieruj follow-upy do brokera i odbieraj je w narzędziu Cooka. Przy przełączeniu usuń bezpośrednią wysyłkę `ltc-cook-control send` z narzędzi agentów i ogranicz ją do zaufanej ścieżki operatora, także na poziomie uprawnień powłoki. Utrzymaj istniejące ścieżki raportu, ACK startu i kontroli terminala.
4. **Cykl życia.** Zaufany launcher po weryfikacji bieżącego endpointu odczytuje `generation(address)` i przekazuje tę wartość do aktywacji. Po przerwaniu aktywacji odczytuje aktualną generację i ponawia z weryfikacją endpointu. Każda nowa aktywacja zmienia poświadczenie, więc przechowuj uchwyt na czas życia tej instancji narzędzia. Zaufane zamknięcie może wywołać `revoke(address, expected_generation=...)` dla generacji, która do niego należy. Wycofanie zachowuje historię i zmienia generację. Błąd CAS wymaga ponownej weryfikacji aktualnego właściciela. Nie ponawiaj zamknięcia na generacji następcy.

Adaptery Chef i Cook są gotowe do importu. Wdrożenie wymaga zmian w launcherach i MCP po uzgodnieniu kolejności z właścicielami równoległych zadań. Bramką jest wysłanie z normalnego narzędzia Chef/Cook w dwóch lokalnych projektach, potwierdzenie odbioru po restarcie i odmowa tras obcych. Przed włączeniem dla Cooka z powłoką sprawdź również, że ta powłoka nie odczyta pliku bazy, dziennika SQLite ani pamięci narzędzia i nie uruchomi ścieżki administracyjnej. W tej karcie test integracyjny uruchamia prawdziwe komendy rejestru i funkcje weryfikacji na izolowanym rejestrze. Herdr odpowiada przez lokalny dubler `hc`.

## Granica zaufania i audyt

Model komunikuje się wyłącznie przez ograniczone narzędzie. Operator, chroniony proces narzędzia, rejestr i Herdr są zaufane. Konto macOS z uprawnieniami operatora lub dowolna powłoka działająca jako właściciel bazy może ją odczytać i modyfikować. Do izolacji również przed taką powłoką potrzebny jest osobny użytkownik systemowy i chroniona usługa. Broker nie ma nasłuchu sieciowego ani mechanizmu odbudowy danych po utracie pliku bazy.

Tabela `events` przechowuje czas, typ operacji, adres aktora i powiązane ID wiadomości lub zgody. Operator może powiązać wpisy o zgodzie z parą adresów w `approvals` oraz z projektami w `principals`. Wpis po zakolejkowaniu wskazuje przesłany zakres przez `messages`. Dziennik nie zawiera treści, kluczy żądań, sekretów ani pokwitowań. Baza skrzynek zawiera jawną treść wiadomości oraz hasze poświadczeń, pokwitowań i zaakceptowanej treści. Traktuj całą bazę i jej kopie jako prywatne. W obecnej wersji wiadomości i audyt są zachowywane bez automatycznej retencji. Katalog oraz przyjęte kopie zabezpiecza operator.
