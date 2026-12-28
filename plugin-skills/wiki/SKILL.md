---
name: wiki
description: Compile raw sessions into wiki articles.
argument-hint: "[ARGUMENTS]"
---

Run the KennisBank `wiki` workflow for the active coding agent.
Use the active KENNISBANK_VAULT from the agent configuration; do not fall back to `~/KennisBank` when that environment variable exists.

Compileer recente raw sessie-logs tot wiki-artikelen in $VAULT/. Optioneel onderwerp: $ARGUMENTS

## Vault-root bepalen (VERPLICHT — lees dit eerst)

Bepaal de vault-root ÉÉN keer aan het begin van dit command en gebruik die overal:
`VAULT="${KENNISBANK_VAULT:-$HOME/KennisBank}"`

Gebruik `$VAULT` voor ELK pad hieronder. Gebruik NOOIT een letterlijk `~/KennisBank`- of `C:\...\KennisBank`-pad: dat negeert de `KENNISBANK_VAULT`-env-var en schrijft naar de verkeerde vault (de oorzaak van een eerdere skeleton-misser).


## Doel
Patroonherkenning over sessies heen — destilleer herbruikbare kennis als wiki-artikelen met backlinks. Dit is compilatie, geen samenvatting.

## Stappen

1. Draai de deterministische kandidaten-scan over de recente sessielogs in
   $VAULT/01-raw/sessies/ (TASK-89: dit vervangt de vrije identificatie —
   het systeem stelt voor, jij voert uit en rapporteert):
   ```
   python3 $VAULT/.claude/scripts/wiki-scan.py --days 7
   ```
   - Als $ARGUMENTS is opgegeven: voeg `--topic "$ARGUMENTS"` toe.
   - De uitvoer is JSON: `candidates[]` met `topic`, `source_kind`
     (marker|cluster|recurrent), `evidence` (bronpaden), `similar`
     (find-similar-resultaat) en `suggested_action` ∈ herschrijf|nieuw|overslaan
     met `reason`; plus `scanned_logs` en `window_days`.
   - `scanned_logs: 0` betekent een configuratieprobleem (geen recente logs
     gevonden) — meld dat expliciet; het is iets anders dan "geen kandidaten
     uit N logs".
   - Lege kandidatenlijst bij `scanned_logs > 0`: rapporteer "Geen
     wiki-kandidaten in de laatste N dagen." en stop.

2. Volg per kandidaat de `suggested_action`:
   - **herschrijf** → stap 3.5 (het `similar.path`-artikel bijwerken)
   - **nieuw** → stap 4 (nieuw artikel via template; stap 3.5 hervalideert
     eerst met find-similar als `similar` in de scan-uitvoer null was)
   - **overslaan** → noteer voor de rapportage (stap 5), geen actie
   - Afwijken van de suggestie mag uitsluitend gemotiveerd: noem de reden in
     de rapportage. Voeg NOOIT eigen kandidaten toe buiten de scan om; ontbreekt
     er structureel iets, dan is dat een verbetering aan `wiki-scan.py`, niet
     aan deze stap.

3. Check bestaande wiki in $VAULT/02-wiki/
   - Bestaat er al een artikel? Update het. Zo nee: schrijf nieuw artikel via template.

3.5. Bestaand artikel herschrijven
   - Voer per kandidaat-onderwerp uit:
     ```
     python3 $VAULT/.claude/scripts/find-similar.py "<onderwerp-titel>"
     ```
     (of `scripts/find-similar.py` als je al in de repo-root werkt)
   - Parseer de JSON-uitvoer `{path, score, above_threshold}`.

   **Als `above_threshold` true is (match gevonden):**
   - Lees het bestaande artikel op `path`.
   - Stel de verbeterde volledige artikeltekst op: herschrijf/breid de body en kernpunten uit.
     - **Frontmatter:** kopieer het frontmatter-blok LETTERLIJK (knip-plak, niet overtypen)
       uit het gelezen bestand. Behoud `type`, `created`, `tags`, `status` ongewijzigd.
       Wijzig uitsluitend `updated` naar de huidige datum.
     - **Backlinks** (in de body): behoud alle bestaande backlinks ongewijzigd.
     - **Sessie-herkomst:** behoud alle bestaande regels onder `## Sessie-herkomst`
       ongewijzigd en voeg per nieuw of gewijzigd kernpunt een regel toe in het
       verplichte formaat (zie stap 4). Verwijder nooit bestaande herkomst-regels.
   - Schrijf de volledige nieuwe inhoud naar een tijdelijk bestand via het file-write tool:
     ```
     /tmp/wiki-rewrite-<slug>.md
     ```
     Gebruik daarna `safe-edit.py` met dat pad als invoer:
     ```
     python3 $VAULT/.claude/scripts/safe-edit.py <path> --new /tmp/wiki-rewrite-<slug>.md --message "wiki-rewrite: <onderwerp>"
     ```
     > **GEEN `echo "..." | ...` gebruiken.** De body bevat aanhalingstekens, backticks en
     > `$`/`\` die de shell corrumpeert. Schrijf altijd eerst naar een temp-bestand.
   - Als `safe-edit.py` afsluit met code 2 (action `needs-confirm`, grote wijziging):
     - Toon de afgedrukte diff aan de gebruiker.
     - Vraag expliciete bevestiging voordat je opnieuw uitvoert met `--confirm`.
     - Overschrijf **nooit** stil met `--force`.
   - Noteer het resultaat als **herschreven** (pad + score) voor de rapportage.

   **Als `above_threshold` false is (geen match):**
   > **Let op:** een leeg resultaat kan ook betekenen dat de embed-index nog niet gebouwd is. Herstel met `python3 $VAULT/.claude/scripts/build-embed-index.py` en probeer opnieuw.
   - Val door naar stap 4 (nieuw artikel aanmaken via template).

4. Per wiki-artikel:
   - YAML frontmatter: type: wiki, tags, status, created, updated
   - Backlinks naar gerelateerde artikelen (in `## Verbanden`)
   - Kernpunten met toelichting, geen essay
   - **`## Sessie-herkomst` (verplicht):** per kernpunt een regel in dit formaat:
     ```
     - <kernpunt, kort>: [[raw-sessie-YYYY-MM-DD-slug]]
     ```
     Altijd een wikilink naar de raw-sessie, nooit een backtick-pad of alleen
     proza: pad-tekst is onzichtbaar voor backlinks en de kennisgraaf. Leg de
     koppeling op destillatiemoment — dan is de bron nog bekend; achteraf
     reconstrueren kan niet. Komt een kernpunt uit meerdere sessies, geef dan
     meerdere links op één regel.
   - **`## Bronnen`:** alleen externe bronnen (APA7), geen sessieverwijzingen.

4.4. Deterministische post-pass (TASK-90 E3) — draai na ELK geschreven of
   herschreven artikel, vóór de lint:
   ```
   python3 $VAULT/.claude/scripts/kb-normalize.py <artikelpad>
   ```
   Dit normaliseert vorm, geen inhoud: padgeprefixte wikilinks worden kale
   stems (05-bronnen-paden blijven staan), backslashes worden forward slashes,
   een kale tags-regel wordt een lijst. Vertrouw hierop in plaats van het
   zelf in de prompt "goed te doen" — deterministisch wint altijd van
   geïnstrueerd (llm_wiki #576-les).

4.5. Valideer de herkomst met de lint — FAIL-CLOSED op niet-herleidbare herkomst:
   ```
   python3 $VAULT/.claude/scripts/kb-lint.py --strict
   ```
   **Harde stop (verplicht):** `--strict` geeft exit 2 zodra ÉÉN artikel een
   `missing`- of `dangling`-herkomst heeft (geen resolvende `[[raw-sessie-...]]`-
   of `[[05-bronnen/...]]`-link). Een niet-herleidbaar artikel is niet
   auditeerbaar — een destillatie-hallucinatie zou anders een duurzaam "feit"
   worden dat nooit tegen de bron te checken valt. Rond dit command NIET af
   zolang exit 2: los de missing/dangling-herkomst van de zojuist geschreven of
   herschreven artikelen op en draai opnieuw tot exit 0.
   - Exit 2 → herkomst kapot: FIX EERST, niet afronden.
   - Exit 1 → operationele fout (geen `02-wiki/`): kon niet controleren, meld het.
   - Exit 0 → schoon of alleen advisory (`path-only`): afronden mag.

   **Onderscheid jouw artikelen van pre-existing schuld.** `--strict` is
   vault-globaal en neemt geen bestand-argumenten; een exit 2 door OUDERE dangling
   artikelen (bijvoorbeeld een aparte provenance-taak) mag jouw run niet gijzelen.
   Bewijs dat je zojuist geschreven of herschreven artikelen schoon zijn met de
   JSON-modus en check dat ze niet in `warnings` voorkomen:
   ```
   python3 $VAULT/.claude/scripts/kb-lint.py --json
   ```
   Staan alleen pre-existing artikelen als hard (`missing`/`dangling`) in de lijst
   en die van jou niet, dan is je run herkomst-schoon: rond af en MELD de
   pre-existing schuld (verwijs naar de betreffende taak) in plaats van globale
   exit 0 te forceren. Staat JOUW artikel als hard in de lijst, dan geldt de harde
   stop hierboven: fix eerst.

   `path-only`-waarschuwingen (herkomst bestaat wel, maar als pad-tekst i.p.v.
   wikilink) blijven advisory: los ze op voor de zojuist geraakte artikelen,
   maar ze blokkeren niet. Waarschuwingen over oudere artikelen mag je laten
   staan; meld ze wel in de rapportage.

5. Rapporteer per artikel één van de drie uitkomsten:
   - **herschreven** — bestaand artikel bijgewerkt via safe-edit; vermeld pad en similarity-score
   - **nieuw** — nieuw artikel aangemaakt via template
   - **overgeslagen** — kandidaat voldeed niet aan criteria; vermeld reden

## Regels
- Compilatie, niet kopieer-en-plak
- Sessie-herkomst per kernpunt, altijd als wikilink (zie stap 4); kb-lint.py is de scheidsrechter
- Bij twijfel: status: concept
- Taal: volgt de bron
- Dagelijkse graphify-batch respecteert de `daily_graphify`-toggle in `kennisbank-settings.json`: staat die uit, werk alleen `$VAULT/graphify-out/.needs-rebuild` bij en draai geen automatische `/graphify --update`. Lezen: `python3 -c "import sys; sys.path.insert(0,'$VAULT/.claude/scripts'); import _settings; print(_settings.get('daily_graphify', True))"`.

## Bronnen: `promote_candidate`-memories

De autonome capture-sweep (`memory-sweep.py`) markeert memories in `09-memory/` met `promote_candidate: true` als ze deel uitmaken van een cluster van minstens twee verwante current-memories (cosine > 0.80). Deze memories zijn bij compilatie van wiki-artikelen bij uitstek bruikbare bronnen: ze vertegenwoordigen onderwerpen die in meerdere sessies terugkomen. Geef ze voorrang als er keuze is tussen vergelijkbare bronnen.
