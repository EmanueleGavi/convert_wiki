# ConvertWiki

Knowledge base Markdown in stile Obsidian, con server e client **MCP**, **webhook**, conversione di
**qualsiasi file in Markdown**, sincronizzazione con **Google Drive**, **OneDrive / SharePoint** e
**Zoho WorkDrive**, **statistiche di ricerca** e un **chunker ottimizzato per sistemi RAG**.

![Nota](docs/ui-note.png)

| Area | Cosa fa |
| --- | --- |
| **Vault / wiki** | Cartella di file `.md` compatibile con Obsidian: `[[wikilink]]`, `[[nota#sezione\|alias]]`, embed `![[img.png]]`, front matter YAML, `aliases`, `#tag` (anche annidati), backlink, link non risolti, rinomina con aggiornamento automatico dei link, cestino. |
| **Grafo e generazione wiki** | Grafo globale e locale (nodi = note, tag, link non risolti), hub, orfani, componenti connesse, densità. Il *wiki builder* crea nodi tra i documenti: trasforma le menzioni testuali in `[[link]]`, aggiunge sezioni *Related* per similarità TF-IDF e genera note indice (MOC) per tag o cartella. |
| **Conversione → Markdown** | 30+ convertitori (vedi tabella sotto) con regole CommonMark/GFM/Obsidian: titoli, grassetto/corsivo/barrato/sottolineato/evidenziato, apici/pedici, liste annidate ordinate e non, task list, tabelle con allineamento, blocchi di codice con linguaggio, citazioni e callout, note a piè di pagina, link, immagini estratte come allegati, metadati nel front matter. |
| **Sync cloud** | Google Drive (incl. Shared Drive ed export di Docs/Sheets/Slides), OneDrive personale/business, SharePoint (sito + raccolta documenti, auth app-only), Zoho WorkDrive (tutti i data center, export Writer/Sheet/Show), cartelle locali/NAS. Modalità pull/push/bidirezionale, rilevamento conflitti, gestione cancellazioni, storico esecuzioni. |
| **MCP** | *Server* (stdio e Streamable HTTP su `/mcp`) con 19 tool, risorse `note://` e prompt. *Client* verso server MCP esterni (stdio o HTTP) con salvataggio dei risultati come note. |
| **Webhook** | In uscita su ogni evento (`note.*`, `file.converted`, `sync.completed`, `search.performed`, `wiki.linked`) con firma HMAC-SHA256 e retry. In ingresso su `/hooks/<azione>` (crea nota, append, import, sync, ricerca, build wiki) con verifica della firma. |
| **Ricerca + statistiche** | BM25F con pesi per campo (titolo, heading, tag, alias, corpo), stemming leggero IT/EN, ricerca senza accenti, sintassi `"frase"`, `-escludi`, `OR`, `tag:`, `folder:`, `title:`, `prefisso*`, autocompletamento. Analytics: volume per giorno/ora, latenza p50/p95, tasso zero-risultati (lacune di contenuto), CTR, abbandono, MRR, posizione media del click, termini e note più cercate, CTR per nota, note mai trovate, export CSV. |
| **RAG** | Chunking strutturale: non spezza mai blocchi di codice, tabelle, liste o citazioni (se troppo grandi li divide sui confini naturali, ripetendo l'intestazione delle tabelle e riaprendo i fence), sezioni delimitate dagli heading, breadcrumb `Titolo > Sezione > Sottosezione` nel testo da embeddare, budget in token (tiktoken se installato), overlap allineato alle frasi, fusione dei frammenti troppo piccoli, ID stabili, hash per de-duplicazione/indicizzazione incrementale, offset e righe sorgente per le citazioni, tag/link/metadati per i filtri. Export JSONL. |

## Installazione

```bash
pip install -e ".[converters,dev]"      # + ".[ocr]" per OCR, ".[tokens]" per tiktoken
convertwiki --vault ~/wiki init
convertwiki --vault ~/wiki serve        # http://127.0.0.1:8765
```

Requisiti opzionali: `soffice` (LibreOffice) per i formati legacy `.doc/.xls/.ppt/.pages/...`,
`tesseract` + `pytesseract` per l'OCR di immagini e PDF scansionati, `extract_msg` per `.msg` di Outlook.

## Eseguibili per Windows, macOS e Linux

Non serve installare Python: scarica l'archivio per il tuo sistema dalla pagina **Releases** (versioni
taggate `v*`) oppure dagli artifact del workflow **Build executables** in GitHub Actions.

| Sistema | File | Avvio |
| --- | --- | --- |
| Windows x64 | `convertwiki-<ver>-windows-x86_64.zip` → `convertwiki.exe` | doppio clic |
| macOS Apple Silicon / Intel | `convertwiki-<ver>-macos-arm64.zip` / `…-macos-x86_64.zip` → `ConvertWiki.app` o `convertwiki` | doppio clic (al primo avvio: clic destro → *Apri*, l'app non è firmata) |
| Linux x64 | `convertwiki-<ver>-linux-x86_64.tar.gz` → `convertwiki` | `./convertwiki` |

Avviato **senza argomenti** l'eseguibile crea/apre il vault in `Documenti/ConvertWiki` (o `$CONVERTWIKI_VAULT`),
avvia il server su una porta libera a partire da 8765 e apre il browser. **Con argomenti** si comporta come la CLI:
`convertwiki.exe convert file.pdf -o out`, `convertwiki --vault D:\wiki mcp` (server MCP stdio per Claude Desktop), ecc.

Per compilare in locale (PyInstaller non fa cross-compilazione: va eseguito su ogni sistema operativo):

```bash
pip install -e ".[converters,build]"
python scripts/build_executable.py      # build + smoke test + archivio in dist/
```

Le dipendenze esterne opzionali (LibreOffice per `.doc/.xls/.ppt`, Tesseract per l'OCR) non sono incluse
negli eseguibili e vanno installate a parte se servono.

## Interfaccia web

Editor/anteprima con wikilink cliccabili, callout ed embed; albero cartelle, tag, backlink, link non risolti,
suggerimenti di collegamento e grafo locale; grafo globale interattivo (zoom, pan, drag); dashboard statistiche;
import drag & drop o da URL; anteprima dei chunk RAG; pannelli Sync, Webhook e MCP. Scorciatoie: `Ctrl+S` salva,
`Ctrl+E` modifica/anteprima.

![Grafo](docs/ui-graph.png)
![Statistiche](docs/ui-stats.png)

## CLI

```bash
convertwiki convert report.pdf slides.pptx -o out/ --frontmatter   # file -> .md (+ allegati)
convertwiki convert ./documenti --import --folder archivio          # importa una cartella nel vault
convertwiki formats                                                  # formati supportati
convertwiki search 'tag:progetto "data pipeline" -bozza'
convertwiki stats --days 7            # statistiche di ricerca (JSON)  | --csv per il log grezzo
convertwiki graph                     # statistiche del grafo
convertwiki wiki build --moc tag      # collega menzioni + Related + indici MOC
convertwiki wiki suggest --note Roadmap
convertwiki chunk --max-tokens 400 --overlap 50 -o chunks.jsonl     # | --stats
convertwiki sync auth gdrive          # ottiene il refresh_token OAuth
convertwiki sync run gdrive --dry-run
convertwiki mcp                       # server MCP su stdio
convertwiki mcp-call filesystem read_file -a '{"path":"/data/x.txt"}' --save-as "Da MCP"
```

## Formati supportati

| Categoria | Estensioni |
| --- | --- |
| Office | `docx docm dotx` · `pptx pptm ppsx potx` · `xlsx xlsm xltx` · `odt ods odp` · legacy `doc xls ppt pages numbers key …` (via LibreOffice) |
| PDF | `pdf` – titoli da dimensione font, grassetto/corsivo, tabelle, liste, riflusso paragrafi, de-sillabazione, rimozione header/footer ripetuti, OCR di fallback |
| Web / e-book | `html htm xhtml mhtml` · `epub` · `rss atom opml` |
| Testo | `md markdown mdx` (normalizzazione) · `txt log` · `rst` · `tex` · `org` · `rtf` |
| Dati | `json jsonl ndjson geojson` · `yaml yml` · `toml` · `xml plist kml gpx …` · `csv tsv psv` |
| Codice | 80+ estensioni (`py js ts java go rs sql …`) → blocco con linguaggio; `mermaid` |
| Altro | `ipynb` · `eml mbox emlx msg` · `ics` · `vcf` · `srt vtt` · immagini (metadati EXIF + OCR) · audio/video (embed) · `zip` (conversione ricorsiva) |

Il tipo viene riconosciuto anche senza estensione (magic bytes / contenuto).

## Configurazione

`<vault>/.convertwiki/config.yaml` (esempio completo in [`config.example.yaml`](config.example.yaml)).
Variabili d'ambiente: `CONVERTWIKI_VAULT`, `CONVERTWIKI_HOST`, `CONVERTWIKI_PORT`, `CONVERTWIKI_API_TOKEN`,
`CONVERTWIKI_WEBHOOK_SECRET`.

### Sync

```yaml
sync:
  gdrive:      {provider: google_drive, folder_id: "...", client_id: "...", client_secret: "...", refresh_token: "..."}
  sharepoint:  {provider: sharepoint, site_hostname: contoso.sharepoint.com, site_path: sites/KB, library: Documents,
                folder: Procedure, tenant_id: "...", client_id: "...", client_secret: "...", mode: pull}
  zoho:        {provider: zoho_workdrive, folder_id: "...", data_center: eu, client_id: "...", client_secret: "...", refresh_token: "..."}
```

Comportamento:

* **pull** – i file remoti `.md` diventano note, tutti gli altri vengono convertiti in Markdown (`Report.docx` →
  `<cartella>/Report (docx).md`) con `remote_id`, `remote_path` e `remote_modified` nel front matter; gli allegati
  estratti finiscono in `attachments/` (`keep_originals: true` conserva anche il file originale).
* **push** – le note Markdown nuove o modificate vengono caricate; i documenti convertiti restano one-way.
* **conflitti** – se cambiano entrambe le versioni vince quella locale, la remota viene salvata come
  `Nota (conflict <target> <data>)`.
* **cancellazioni** – `delete_policy: trash | keep | delete` in entrambe le direzioni.

### Copia del vault nel cloud e sync automatico

Se usi i documenti su **Google Drive** o **OneDrive/SharePoint** (funziona anche con Zoho WorkDrive e cartelle
locali/NAS) puoi creare una **copia completa del vault** in una cartella del cloud (predefinita
`ConvertWiki Vault`, dentro la cartella sincronizzata). Da quel momento:

* i documenti caricati nel cloud vengono **convertiti automaticamente** (a ogni intervallo, predefinito 300 s) e
  compaiono nella web app **senza ricaricare la pagina** (aggiornamento live via Server-Sent Events, pallino verde
  accanto al logo); la nota aperta si aggiorna da sola se non la stai modificando;
* le note convertite, quelle scritte nella web app e gli allegati finiscono nella copia cloud: una modifica nella
  web app viene caricata dopo circa 10 s (`push_delay`);
* le modifiche fatte direttamente sui file `.md` della copia (da un altro PC, dal telefono, da Drive) tornano nel vault;
* conflitti: vince la versione locale, quella del cloud viene salvata come `Nota (conflict <target> <data>)`;
  le cancellazioni si propagano nei due sensi secondo `delete_policy` (`trash` predefinito);
* prima della prima copia viene creato un **backup zip** del vault in `.convertwiki/backups/`.

Attivazione: pannello **Sync → Copia del vault nel cloud → Crea copia del vault**, oppure

```bash
convertwiki sync copy gdrive --folder "ConvertWiki Vault" --interval 120   # crea la copia e la sincronizza
convertwiki sync status                                                    # stato dello scheduler
convertwiki sync watch                                                     # sync automatico senza web app
convertwiki backup                                                         # backup manuale del vault
```

oppure in `config.yaml` (`vault_copy: true`, `auto_sync: true`, `interval: 300`, `push_delay: 10`). Le opzioni
modificate dalla UI/CLI sono salvate in `.convertwiki/sync_overrides.json`, senza riscrivere `config.yaml`.

### MCP

Configurazione per Claude Desktop / Claude Code:

```json
{"mcpServers": {"convertwiki": {"command": "convertwiki", "args": ["--vault", "/percorso/wiki", "mcp"]}}}
```

oppure via HTTP: `http://host:8765/mcp` (Streamable HTTP, header `Authorization: Bearer <api_token>` se configurato).

Tool: `search_notes`, `read_note`, `list_notes`, `create_note`, `write_note`, `append_to_note`, `rename_note`,
`get_backlinks`, `get_graph`, `graph_stats`, `list_tags`, `suggest_links`, `build_wiki`, `convert_document`,
`get_chunks`, `search_stats`, `sync_run`, `list_sync_targets`, `call_external_mcp`.
Risorse: `note://{id}`, `search://{query}`. Prompt: `answer_from_wiki`, `summarize_note`.

### Webhook

Uscita: `POST` JSON `{"id", "event", "timestamp", "data"}` con header `X-ConvertWiki-Event`,
`X-ConvertWiki-Timestamp` e `X-ConvertWiki-Signature: sha256=HMAC(secret, "<timestamp>.<body>")`.

Ingresso: `POST /hooks/{create_note|append|write_note|import|sync|search|build_wiki}` firmato con lo stesso schema
usando `webhook_secret` (oppure con `api_token` se il secret non è impostato):

```bash
TS=$(date +%s); BODY='{"title":"Da Zapier","content":"testo","tags":["inbox"]}'
SIG=$(printf "%s.%s" "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | cut -d' ' -f2)
curl -X POST localhost:8765/hooks/create_note -H "X-ConvertWiki-Timestamp: $TS" \
     -H "X-ConvertWiki-Signature: sha256=$SIG" -d "$BODY"
```

## API REST (estratto)

Documentazione interattiva su `/docs`.

| Metodo | Percorso | Descrizione |
| --- | --- | --- |
| GET/PUT/DELETE | `/api/notes/{id}` | leggi / scrivi / cestina una nota |
| POST | `/api/notes`, `/api/notes/{id}/append`, `/api/notes/{id}/rename` | crea, aggiungi, rinomina |
| GET | `/api/search?q=`, `/api/search/suggest?q=` | ricerca e autocompletamento |
| POST | `/api/search/click` | registra il click su un risultato (per CTR/MRR) |
| GET | `/api/stats/search?days=30`, `/api/stats/search/export.csv` | statistiche di ricerca |
| GET | `/api/graph`, `/api/graph/stats`, `/api/wiki/suggestions/{id}` | grafo e suggerimenti |
| POST | `/api/wiki/build`, `/api/wiki/link-mentions` | generazione wiki |
| POST | `/api/convert` (multipart), `/api/convert/url` | conversione / import |
| GET | `/api/rag/chunks`, `/api/rag/export.jsonl`, `/api/rag/stats` | chunk RAG |
| POST | `/api/sync/{target}` | esegue una sincronizzazione |
| POST/DELETE | `/api/sync/{target}/vault-copy` | attiva / disattiva la copia del vault nel cloud |
| POST | `/api/sync/{target}/auto` | attiva / sospende il sync automatico, intervallo |
| GET | `/api/sync/status` | stato dello scheduler (ultimo/prossimo sync, modifiche in attesa) |
| GET/POST | `/api/vault/backups` | elenco / creazione backup (download: `/api/vault/backups/{nome}`) |
| GET | `/api/events` | stream Server-Sent Events per l'aggiornamento live della UI |
| * | `/api/webhooks…`, `/api/mcp/servers…` | gestione webhook e server MCP esterni |

## Formato dei chunk RAG

```json
{"id": "9f2c…", "note_id": "progetti/Roadmap", "index": 2, "title": "Roadmap",
 "heading_path": ["Roadmap", "Q1"], "text": "…", "embedding_text": "Roadmap > Q1\n\n…",
 "tokens": 412, "block_types": ["paragraph", "table"], "start": 1830, "end": 3410,
 "line_start": 41, "line_end": 77, "content_hash": "…", "tags": ["progetto"], "links": ["Python"],
 "metadata": {"source": "roadmap.docx", "folder": "progetti", "backlinks": 3},
 "prev_id": "…", "next_id": "…"}
```

Strategie: `markdown` (strutturale, predefinita), `sentence`, `fixed` (finestra scorrevole).

## Sviluppo

```bash
pip install -e ".[all]"
pytest
```

Struttura: `convertwiki/vault` (parser, indice, grafo, wiki builder) · `converters` · `search` (BM25F + analytics) ·
`rag` · `sync` · `integrations` (MCP server/client, webhook) · `api` (FastAPI) · `web` (UI) · `cli.py`.

`convertwiki/web/vendor/marked.min.js` è [marked](https://github.com/markedjs/marked) v12.0.2 (licenza MIT, vedi
`marked.LICENSE.md`), incluso per far funzionare l'anteprima anche offline.
