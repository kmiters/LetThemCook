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

Zwykły `wait` Chefa zwraca również `mail_pending`. Gdy skrzynka jest niedostępna, `wait` nadal obsługuje zdarzenia Cooków i zwraca `mail_error` obok zwykłego statusu. Następne wywołanie może ponownie sprawdzić skrzynkę. Po odczytaniu wiadomości odbiorca ją potwierdza. Po 120 sekundach bez potwierdzenia odbiorca może dostać tę samą wiadomość z nowym pokwitowaniem. Nowe zweryfikowane powiązanie Chefa umożliwia odbiór od razu. Pokwitowania pozostają ważne między procesami narzędzia dla tego samego endpointu. Skrzynka Cooka należy do runu. Świeże wznowienie, które tworzy nowy run, otrzymuje osobny adres. Mechanizm działa przez odbiór w aktywnej turze, bez wybudzania bezczynnego agenta.

Chef używa `mail_send` do follow-upów na `cook:RUN_ID`. Istniejące raporty, ACK startu i kontrola terminali zachowują dotychczasowe ścieżki. Przy aktualizacji pozwól oczekującym startom zachować oryginalny brief do zakończenia, ponieważ nowe instrukcje poczty zmieniają fingerprint polecenia startu.

Jeśli sandbox powłoki Cooka blokuje dostęp do Herdr lub bazy obok rejestru, ponów konkretne wywołanie `ltc-mailbox` przez istniejący mechanizm zatwierdzania harnessu, tak jak przy ACK i raportach. Każda próba ponownie sprawdza przypisanie sesji.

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
