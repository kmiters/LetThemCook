# Archiwum robocze #93

Punkt odniesienia audytu to lokalny `main` na `633576f2f7cec2a0eb331f66992cf5fe2e871360`. Archiwum przechowuje starszy szkic short-v1 oraz materiały ze sprawdzania paneli. Skrypty, patche i raporty w tym katalogu są materiałem historycznym. Instrukcje i adresy zapisane w oryginalnych raportach opisują ich ówczesne środowisko.

## Odtworzenie szkicu #82

[Patch szkicu](task-82/draft.patch) zawiera komplet 11 zmian w śledzonych plikach i pięć dodanych plików, czyli `docs/prompt-pilot.md` oraz cztery pliki w `prompts/short-v1/`. Stary indeks był pusty. Przypięta baza to `87a262adfeb88d0b901ea8d1d6c84b38cb510415`, osiągalna z `main`. Wariant różni się od implementacji short-v1 zintegrowanej w `d276fa4`.

Uruchom z katalogu głównego repozytorium. Polecenia tworzą osobny klon i stosują patch wyłącznie w nim.

```sh
(
  set -eu
  repo=$(pwd)
  base=87a262adfeb88d0b901ea8d1d6c84b38cb510415
  archive="$repo/reports/task-93-archive"
  patch="$archive/task-82/draft.patch"
  scratch=$(mktemp -d "${TMPDIR:-/tmp}/ltc-task82.XXXXXX")
  (cd "$archive" && shasum -a 256 -c SHA256SUMS)
  git clone --quiet --no-hardlinks --no-checkout "$repo" "$scratch/checkout"
  git -C "$scratch/checkout" checkout --quiet --detach "$base"
  git -C "$scratch/checkout" apply --check --index --unidiff-zero "$patch"
  git -C "$scratch/checkout" apply --index --unidiff-zero "$patch"
  git -C "$scratch/checkout" diff --cached --check
  test "$(git -C "$scratch/checkout" write-tree)" = cfe9c31174652f2b99a19c439c7c15e2c3b1ae64
  git -C "$scratch/checkout" diff --cached --name-status
  printf 'Kopia do przeglądu: %s\n' "$scratch/checkout"
)
```

Odtworzone 16 plików porównano bajt po bajcie i sprawdzono ich tryby wykonywalności względem oryginalnego worktree. `SHA256SUMS` obejmuje wszystkie pliki dowodowe i patche w podkatalogach.

## Historia i stan źródeł

Zbadano 16 starszych odłączonych worktree (#41, #42, #54, #80–#92). Tabela podaje liczbę commitów po stronie `main` i po stronie worktree dla `main...HEAD` na początku audytu. Równoważność commitów sprawdzono przez `git log --left-right --cherry-mark`.

| Worktree | Tylko main / tylko worktree | Pokrycie historii i stan roboczy |
| --- | --- | --- |
| #41, #42 | każde 23 / 0 | HEAD w historii `main`, bez zmian roboczych. |
| #54 | 24 / 0 | HEAD w historii `main`, lokalny HTML Lavish. |
| #80 | 19 / 0 | HEAD w historii `main`, bez zmian roboczych. |
| #81, #82 | każde 17 / 0 | Wspólny HEAD w historii `main`. #81 bez zmian, #82 ma 11 modyfikacji i 5 plików nieśledzonych. |
| #83, #84 | każde 16 / 0 | HEAD w historii `main`, bez zmian roboczych. |
| #85 | 17 / 1 | `2821ad1` równoważny `b7b9b8e`, bez zmian roboczych. |
| #86 | 16 / 1 | `1328c4f` równoważny `d276fa4`, lokalny raport Markdown. |
| #87, #88, #89 | odpowiednio 15 / 0, 14 / 0, 13 / 0 | HEAD w historii `main`, bez zwykłych zmian roboczych. #87 i #89 mają ignorowane materiały walidacji. |
| #90 | 17 / 3 | `8f96fa5`, `6a5b6a7` i `74e54e5` odpowiadają kolejno `1900122`, `eefad08` i `d833d50`. Bez zmian roboczych. |
| #91, #92 | odpowiednio 5 / 0, 1 / 0 | HEAD w historii `main`, bez zmian roboczych. |

### Plan #54 i raport #86

- [Plan Paperclip #54](../../docs/task-54-paperclip-plan.html) zawiera treść lokalnego HTML. Zmiany względem pliku Lavish obejmują nawigację, odnośniki do kodu i kart oraz instrukcje odczytu przy rewizji `acde245`. Bieżące archiwum na `main` jest przenośne.
- [Raport zgodności #86](../task-86-compatibility.md) zawiera opis porównania, wyniki testów, konflikty i integrację. Lokalna kopia różni się redakcją, ścieżką checkoutu i adresem lokalnej karty. W kopii na `main` zapisano też wynik późniejszej integracji.
- Oryginalne pliki pozostały w swoich checkoutach. Otwarty terminal `t47` związany z #54 miał wcześniej wynik weryfikacji „nieznany”. Audyt nie podejmował działań na tym terminalu ani w sesji Lavish.

### Walidacja #87 i #89

| Zadanie | Zachowane | Pominięte i dlaczego |
| --- | --- | --- |
| #87 · Usage | Trzy historyczne zrzuty syntetycznej próbki, oryginalne relacje [z review](task-87/task87-outcome.txt) i [z walidacji](task-87/task87-validation.txt) z próbkami pomiarów oraz dwa pomocnicze skrypty testów pierwszego ładowania i awaryjnego renderera. [Patch wariantów testów](task-87/review-test-variants.patch) zachowuje dwa pliki testowe z kopii budowania. | Reszta `task87-build` poza zależnościami i cache odpowiada bajtowo plikom na `main`, w historii #87 lub starszym wersjom `usage.css` z `acde245` i `usage.js` z `5dca7cb`. Pominięto surowe logi pełnego unittest oraz odcisk roboczego drzewa przed integracją. Logi z końca pracy, z dołączonym fundamentem i po połączeniu podają odpowiednio 173 (2 pominięte), 177 (2 pominięte) i 185 (5 pominiętych) testów, wszystkie z wynikiem OK. |
| #89 · Raport Cooka | Cztery historyczne zrzuty obu trybów na danych syntetycznych, [próbki LCP](task-89/cold-samples.json) i [skrypt pomiaru](task-89/cold_check.py.txt). [Patch samodzielnej wersji](task-89/standalone-source-variants.patch) zachowuje trzy warianty źródłowe pierwotnego zestawu budowania i testowania. | Obie pary HTML są bajtowo identyczne z plikami odtworzonymi przez `python3 tests/preview_report.py KATALOG` na audytowanym `main`. Zrzuty drzewa dostępności są odtwarzalne z tej syntetycznej próbki. `tracked.patch`, `operations.patch`, kopia instrukcji i 12 pozostałych plików źródłowych dublują zmiany lub pliki dostępne w Git. Pominięto log budowania, logi unittest i plik z identyfikatorem merge `13dc38b`. Logi podają 187 (2 pominięte) i 198 (5 pominiętych) testów, oba z wynikiem OK. [Opis walidacji i jej ograniczeń](../../panels/REPORT.md#review-evidence-for-89). |

Patche #87 i #89 odtwarzają konkretne warianty plików. Użyj tego samego sposobu z osobną kopią i `git apply --check --index --unidiff-zero` co dla #82, podstawiając poniższe wartości. Po nałożeniu `git write-tree` powinno zwrócić wskazane drzewo.

| Patch | Przypięta baza | Oczekiwane drzewo |
| --- | --- | --- |
| `task-87/review-test-variants.patch` | `f8449c19bd4b1e34b097850008b1f0789747feb5` | `6c429bb287a1615e1f3bf5966ddce6b0cde85299` |
| `task-89/standalone-source-variants.patch` | `2726bb72d3616009a347767fe3d1cac4c83615fe` | `063aca3830e8859a96896fa5df0960bbaf41da4f` |

Spis ignorowanych katalogów był ograniczony. Pominięto zależności `node_modules`, cache `__pycache__` oraz lokalne bazy `update-check.sqlite3` w #42, #81 i #85. Nie odczytywano zawartości tych baz. Sprawdzono tekst archiwum pod kątem typowych formatów poświadczeń oraz treść zrzutów pod kątem danych prywatnych. Oryginalne checkouty i materiały lokalne pozostawiono na miejscu. Wyniki dawnych testów przytoczono z zapisanych raportów i logów.
