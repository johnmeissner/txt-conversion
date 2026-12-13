# txt-conversion

A Docker container that watches a directory, picks out **text files and PDFs**, converts the text files into a form paperless-ngx accepts, reads the **story codes** at the top of each document, and uploads each document to paperless-ngx with those codes as **tags**.

## What it does

1. **Scans** `SOURCE_DIR` (recursively by default) every `SCAN_INTERVAL` seconds. It skips hidden files and folders, and any file modified in the last `MIN_FILE_AGE` seconds, because that file may still be being written.
2. **Keeps only text files and PDFs.** It decides by content (libmagic), not by file extension. Images, Office files and other binaries are skipped. Set `IMPORT_PDF=false` to skip PDFs too.
3. **Converts** each file to something paperless-ngx accepts:

   | Source | Uploaded as |
   |---|---|
   | `text/plain` | UTF-8 `.txt` (any encoding is converted to UTF-8) |
   | `text/csv` | UTF-8 `.csv` |
   | **HTML** (`text/html`, XHTML, `.htm/.html`, or plain text that contains HTML markup) | **Searchable PDF** rendered from the HTML (`HTML_MODE=pdf`, default), or tag-stripped `.txt` (`HTML_MODE=text`) |
   | Other text types (markdown, XML, JSON, source code, etc.) | UTF-8 `.txt` |
   | **PDF** | Uploaded unchanged |

   Paperless also sniffs every upload with libmagic. If a converted `.txt` would still be detected as something Paperless rejects (for example a text file that looks like HTML or C code), it is rendered to a PDF instead, so no text file is refused.
   HTML rendering is sandboxed: scripts are never run, and external images and stylesheets (http, file and so on) are never fetched. Only inline `data:` URIs are used.
4. **Extracts story codes** from the top of the document. For HTML, it reads the visible text, not the markup. For PDFs, it reads the text layer of the first `PDF_HEADER_PAGES` pages (default 2). If a PDF has no text layer (a scan) or no codes are found there, the container waits for Paperless to process the document, reads the OCR text Paperless produced, and then adds the tags. The codes become tags, and any tag that doesn't exist yet is created. New tags use Paperless matching "None", so Paperless won't auto-assign them to other documents.
5. **Uploads** each file through `POST /api/documents/post_document/` with a title and the tags, then waits for the Paperless task to finish.
6. **Remembers** what it imported in `/data/state.db`, so later scans skip unchanged files. If a file changes, it is imported again. Files with identical content are imported only once. If Paperless reports a duplicate, the story-code tags are added to the existing document instead.

## Story-code detection

The container looks at the first `HEADER_LINES` (default 10) non-blank lines. It takes the first line that looks like a code line, plus any code lines directly below it. The block ends at a blank line or a normal text line, so the headline and body aren't searched.

* A **code** matches `STORY_CODE_REGEX`. The default is 2–8 uppercase letters or digits, starting with two letters: `WX`, `SP`, `GOV`, `LOCAL`, `AB12`.
* A **code line** is a line where at least half the words are codes (`STORY_CODE_LINE_MIN_RATIO`). Normal sentences are ignored.
* Common uppercase words (`THE`, `AND`, `AM`, `PM`, time zones, etc.) are never treated as codes. Add your own with `STORY_CODE_STOPWORDS`.

**Recommended: set an allowlist.** Without one, an all-caps headline directly under the code line can be read as codes (for example `SP` / `THE TEAM WINS AGAIN`). If you give it the list of real codes with `STORY_CODE_ALLOWLIST`, either inline (`WX,SP,PO`) or as a file with one code per line, only those codes become tags.

If your documents label the codes (for example `Codes: WX SP`), set
`STORY_CODE_LINE_REGEX=^(?:Codes?|Category):\s*(.+)$` so only that line is read.

### Testing detection before importing

```bash
# Show the detected type, the conversion and the codes for specific files
docker compose run --rm txt-conversion --test-codes /source/some-story.txt /source/page.html

# Walk the whole folder without uploading anything
docker compose run --rm -e DRY_RUN=true txt-conversion --once
```

## Setup

```bash
git clone https://github.com/johnmeissner/txt-conversion
cd txt-conversion
cp .env.example .env          # set PAPERLESS_URL and PAPERLESS_TOKEN
# edit docker-compose.yml: point /path/to/your/documents at your folder
docker compose up -d --build
docker compose logs -f
```

Get an API token in Paperless from the profile menu → **My Profile** → **API Auth Token**. You can use `PAPERLESS_USERNAME` and `PAPERLESS_PASSWORD` instead.

If Paperless runs in the same compose project or on the same Docker network, use its service name, for example `PAPERLESS_URL=http://webserver:8000`, and add the network to `docker-compose.yml`.

## Configuration

All settings are environment variables. See `.env.example` for the full list and defaults. The main ones:

| Variable | Default | Purpose |
|---|---|---|
| `PAPERLESS_URL` | – | Base URL of the Paperless instance |
| `PAPERLESS_TOKEN` | – | API token (or `PAPERLESS_USERNAME`/`PAPERLESS_PASSWORD`) |
| `SCAN_INTERVAL` | `300` | Seconds between scans; `0` = scan once and exit |
| `HTML_MODE` | `pdf` | `pdf` keeps the HTML layout; `text` uploads stripped text |
| `HEADER_LINES` | `10` | Number of lines at the top to check for story codes |
| `STORY_CODE_ALLOWLIST` | – | Codes to accept (list or file path) |
| `STORY_CODE_REGEX` | see above | Pattern for one code |
| `STORY_CODE_LINE_REGEX` | – | Read codes only from lines that match this |
| `TAG_PREFIX` | – | For example `story:` makes tags like `story:WX` |
| `TAG_CASE` | `upper` | `upper`, `lower` or `keep` |
| `EXTRA_TAGS` | – | Tags added to every imported document |
| `AFTER_IMPORT` | `keep` | `keep`, `move` (to `DONE_DIR`) or `delete` |
| `IMPORT_PDF` | `true` | Import PDFs as well as text files |
| `DRY_RUN` | `false` | Log what would happen without uploading anything |

## Notes

* Tagging scanned PDFs from OCR needs `WAIT_FOR_TASK=true` (the default), because the tags are added after Paperless finishes the document.
* PDFs that an older version skipped are picked up automatically on the first scan after upgrading.
* The source folder can be mounted read-only unless `AFTER_IMPORT` is `move` or `delete`.
* Keep the `/data` volume. Without it, every file is re-sent on the next start. Text files are then caught by Paperless as duplicates, but HTML files rendered to PDF are not, because each render produces slightly different bytes.
* A file that fails is retried on later scans up to `MAX_ATTEMPTS` times. Errors are stored in the `message` column of `state.db`:
  `sqlite3 data/state.db "select path,status,message from files where status!='imported'"`
