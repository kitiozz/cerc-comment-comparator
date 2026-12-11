# Regulatory Comment Comparator

A tool that checks whether stakeholder comments on a **draft regulation** were adopted in the **final regulation**. For each comment it returns **Accepted**, **Partially Accepted** or **Rejected**, together with the exact sentence from the final regulation that supports the verdict, so every result can be checked by a person.

## Run the Python comparator

Use Python 3.12 or later. Install the dependencies and copy `.env.example` to `.env`. Set `GEMINI_API_KEY` in the local file. On Windows, the native dependencies require the Microsoft Visual C++ x64 runtime.

```bash
python -m pip install -r requirements.txt
python main.py --comments comments.pdf --draft draft.pdf --final final.pdf --output comparison.json
```

The Python CLI accepts PDFs with selectable text. Run OCR on scanned files before using them. The draft is optional. The parser recognizes numbered submissions and formal comment letters with topic headings and ordered requests, including bold numbered headings and short italic subheadings. Regulation extraction preserves the PDF's text flow across columns. Review extracted comments when working with unfamiliar formats.

PyMuPDF extracts text. The local all-MiniLM-L6-v2 model embeds regulation passages and stakeholder requests. The CLI combines ChromaDB cosine search with SQLite FTS5 keyword ranking, including a search for passages where the regulator explains what it adopted or dropped. The JSON report records each retrieved passage and how it was found.

The CLI checks Gemini's quotes against the full extracted final regulation. A proposed `ACCEPTED` verdict goes through a separate Gemini call that reviews each numbered outcome against the verified quotes and checks the comment for omitted outcomes. The same review checks partial acceptance when only some quotes verify. The CLI keeps full acceptance only when the review accounts for every outcome and supplies a valid reference to supporting evidence. The report records the outcomes, review, and any downgrade.

ChromaDB runs locally in memory by default. Pass `--chroma-dir .chroma/db` to retain a separate collection per comparison on disk. The first run downloads the embedding model into `.chroma/embeddings`. Gemini receives each comment and the retrieved passages for classification. The CLI has no browser interface.

Run `python -m unittest discover -s test -p "test_*.py"` to test comment parsing, retrieval, evidence verification, and verdict downgrades.

## Existing Node.js CLI and API

Use Node.js 22 or later. Install dependencies, then copy `.env.example` to `.env` and set `GEMINI_API_KEY`.

```bash
npm install
npm run verify -- --comments=comments.pdf --final=final.pdf --draft=draft.pdf --output=comparison.json
```

The command uses the bundled CERC benchmark documents. Substitute your own file paths to evaluate another regulation. Pass `--draft=` to omit draft context. The output is a JSON report with verdicts, evidence, and summary counts.

The comparator accepts PDF, DOCX, XLSX, XLS, TXT, MD, CSV, JSON, XML, and HTML. Scanned PDFs must be OCR-processed first. The parser recognizes numbered submissions and formal letters with topic headings and ordered requests. Inspect the results when working with unfamiliar document layouts.

## How it works

The CLI splits the comments file into individual requests and sends them one at a time to Gemini 2.5 Flash. It checks the cited evidence against the full final regulation and downgrades unsupported verdicts. For long regulations it uses BM25 to select relevant clauses for Gemini.

| Environment variable | Purpose |
| --- | --- |
| `GEMINI_API_KEY` | Required for the CLI. Set `GEMINI_API_KEY_2` through `GEMINI_API_KEY_10` to provide fallback keys for rate limits. |
| `MAX_FULL_CONTEXT_CHARS` | Optional. Regulations longer than this threshold use BM25 retrieval. The default is 60,000 characters. |

## Analysis API

Run `npm run dev` to start the Express API on port 3000, or use `npm run build` followed by `npm start`. The API provides health checks, document extraction, comment analysis, and Excel export. If Gemini is unavailable, the API can return a labeled keyword heuristic. That fallback cites no evidence and marks nothing as verified.

## Project structure

- `main.py` runs the Python comparator with PyMuPDF, Gemini embeddings, and ChromaDB.
- `comment_parser.py` extracts and splits stakeholder comments in the Python workflow.
- `verify.ts` runs the comparator from the command line.
- `server.ts` exposes the analysis API.
- `src/services/` contains comment parsing, BM25 retrieval, and evidence verification.
- `test/analysis.test.ts` covers the analysis and retrieval logic.
- `comments.pdf`, `draft.pdf`, and `final.pdf` are the benchmark inputs. `results.json` and `results.xlsx` are example outputs.

Run `npm test` for the unit tests and `npm run lint` for TypeScript checks.

## Limitations

- No labeled test set is available to measure verdict accuracy.
- Evidence verification checks whether the quoted text appears in the final regulation. A matching quote can still support an incorrect interpretation.
- BM25 can miss clauses that use different wording from the comment.
