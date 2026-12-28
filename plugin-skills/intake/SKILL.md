---
name: intake
description: Process files from the KennisBank inbox.
argument-hint: "[ARGUMENTS]"
---

Run the KennisBank `intake` workflow for the active coding agent.
Use the active KENNISBANK_VAULT from the agent configuration; do not fall back to `~/KennisBank` when that environment variable exists.

Verwerk de bestanden in $VAULT/00-inbox/.

## Vault-root bepalen (VERPLICHT — lees dit eerst)

Bepaal de vault-root ÉÉN keer aan het begin van dit command en gebruik die overal:
`VAULT="${KENNISBANK_VAULT:-$HOME/KennisBank}"`

Gebruik `$VAULT` voor ELK pad hieronder. Gebruik NOOIT een letterlijk `~/KennisBank`- of `C:\...\KennisBank`-pad: dat negeert de `KENNISBANK_VAULT`-env-var en schrijft naar de verkeerde vault (de oorzaak van een eerdere skeleton-misser).


## Stap 1: Scan
Draai: python3 $VAULT/.claude/scripts/intake-scan.py
Als de output "empty": true is: rapporteer "00-inbox is leeg" en stop.

## Stap 2: Verwerk per bestand
Voor elk bestand, voer de suggested_action uit:

**add_frontmatter**: Voeg YAML frontmatter toe, verplaats naar $VAULT/01-raw/
**move_to_raw**: Verplaats naar $VAULT/01-raw/
**convert_to_markdown**: Schrijf als .md met frontmatter naar $VAULT/01-raw/
**fetch_and_convert**: Haal URL op via WebFetch, sla op als $VAULT/01-raw/raw-[datum]-[slug].md
**parse_with_liteparse**: Parse PDF/Office/spreadsheet/presentation naar markdown met:
`python3 "$VAULT/.claude/scripts/parse-document.py" "<pad>" --vault "$VAULT" --json`
Dit schrijft citeerbare bron-markdown naar `$VAULT/05-bronnen/liteparse/`. OCR staat standaard uit; gebruik alleen `--ocr` als lokale Tesseract/tessdata beschikbaar is of als het om een scan gaat. Als LiteParse ontbreekt: installeer lokaal met `python3 -m pip install "liteparse>=2.0,<3"` of rapporteer de dependency-fout; gebruik geen cloudparser.
**parse_with_offline_parser**: Verwerk `.srt`, `.vtt`, `.eml` en `.mbox` lokaal zonder LiteParse of netwerk:
`python3 "$VAULT/.claude/scripts/parse-document.py" "<pad>" --vault "$VAULT" --json`
Ondertitels behouden timestamps en cues; `.mbox` wordt één outputbestand per bericht. Het resultaat gaat naar `$VAULT/05-bronnen/liteparse/`.

## Stap 3: Verwijder verwerkte bestanden uit 00-inbox

## Bevestiging
Rapporteer per bestand: pad, actie, resultaat.
