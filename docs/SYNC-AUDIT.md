# Sync reliability audit

Reviewed 2026-11-26. The default suite passed before changes (57 tests). A temporary two-page PDF and fake Zotero backend reproduced a lost second page after a transient create failure. A late finish event after pruning also reproduced a malformed catalog entry and failure on the next pull.

| ID | Original finding | Acceptance test |
|---|---|---|
| S1 | HTTP acknowledges durable receipt before attempting the Zotero write. No worker replays outstanding work. | Stop after receipt, restart the service, and apply exactly once without a second device upload. Keep dry-run receipts opt-in for replay. |
| S2 | Any successful page completes a whole clip. Failed remote deletes discard ownership. | Fail the second page or delete, invoke import or delete again, and check only outstanding operations are attempted. |
| S3 | A repeated finish after pruning recreates a catalog entry without a filename. | Finish, prune, repeat the finish, and pull again. Also prune an existing malformed entry. |
| S4 | Archived coordinates can refer to an older PDF at the same path. | Insert a cover page under the same attachment key and ensure old coordinates cannot write into the revised PDF. Check the current remote target as well as local bytes. |
| S5 | Automatic file-download redirects can carry the custom Zotero API key header to the storage host. | Simulate a cross-origin redirect and check both requests' headers using a dummy credential. |
| S6 | Pull and progress handlers overwrite whole catalog snapshots. | Pause a rebuild, update another book's progress, resume the rebuild and check both updates survive. Include separate CLI and server processes. |
| S7 | Page and normalized text collapse two occurrences of a phrase on one page. | Select the second occurrence, vary which occurrence already has a Zotero annotation, and verify the selected position and ownership. Exercise the local text-search writer separately. |

## Audit status

All seven findings have implementations and regression tests. Progress and finish retries are also implemented. The sections below record the changes, remaining limitations, and verification.

## Feature backlog

- Add a per-page view to the existing per-document receipts command. It currently reports operation status and the latest error.
- Preview highlightable text and image-only regions using the existing provenance.
- Support a new reading session for a previously finished book while preserving completion history.
- Extend the synthetic two-page restart fixture through reverse sync back to the reader.

## First implementation

The offline regressions live in [test_sync_audit.py](../tests/test_sync_audit.py). They create a two-page PDF at test time and use a fake Zotero backend.

- **S7, occurrence matching.** On the same page, require matching quote text (clean EPUB or PDF text), intersecting geometry and the same set of covered PDF word occurrences. Compare normalized Unicode and whitespace while retaining mathematical operators. A single matching highlight can be linked. Several matching keys, or an intersecting candidate with uncertain word coverage, produce a diagnostic and leave that page eligible for retry. The Web API can place a new highlight at the second occurrence even when the first already has one. The local CLI accepts text for a highlight. Its preflight checks where PyMuPDF finds that text and defers visibly ambiguous creates. The CLI uses its own search implementation, so this preflight is a conservative filter. It cannot guarantee identical behavior on unusual PDFs. See [clippings.py](../src/xteiro/clippings.py).
- **S2, page checkpoints.** Each successful create or link gets a page entry in the existing ledger immediately. An explicit repeat import skips completed pages. Failed deletes retain the outstanding owned keys. Prior-format entries retain their whole-clip behavior because the old records do not identify completed pages. A historical partial entry therefore still needs review. A process crash between a remote create and saving its key can recover a matching annotation as linked, with uncertain ownership. Only recorded creations are eligible for deletion. Device IDs that share a selection are recorded together. When different clip offsets map to the same owned annotation, deletion transfers ownership to a remaining reference until the last clip is removed.
- **S3, repeated finish.** A late finish for an item outside the catalog leaves it outside the catalog. Pruning removes old malformed records without trying to unlink a directory. See [library.py](../src/xteiro/library.py).
- **S5, file redirects.** Web requests use Zotero's bearer authentication. HTTPX drops that header on a cross-origin storage redirect. The regression checks both outgoing requests. See [Zotero authentication](https://www.zotero.org/support/dev/web_api/v3/basics#authentication) and [zotero.py](../src/xteiro/zotero.py).

## Recovery and concurrency implementation

- **S4, PDF revisions.** Builder 13 fingerprints the source bytes and checks for changes during conversion. Applied imports and Zotero-to-reader mapping open a verified snapshot and compare it with the current Zotero attachment (Web API MD5 or desktop file contents). Legacy provenance can use its stored attachment MD5. A missing or mismatched fingerprint raises an error before an annotation write. Rebuilding from a replacement PDF supports future reading sessions. It cannot validate a quote from an earlier PDF. SD import identifies the EPUB on the card by its binary hash, including a renamed copy of an archived build. If the file is missing, fallback requires a unique exact filename or title and author, and a single known build. The target check precedes the API write, so a concurrent remote file replacement during that interval remains possible.
- **S1, durable receipts.** The HTTP handler saves the device revision and its import state in one SQLite transaction before replying. An apply-mode worker runs at startup and on new uploads. It resumes at page checkpoints, records the failure reason and backs off retries. The receipts command shows the current revision of each eligible clipping. Dry-run receipts need explicit promotion by document hash. Migration holds live device clips and excludes old tombstones and Zotero-origin clips. Import, deletion and reverse-sync reads share a per-attachment cross-process lock. A process-level HTTP test kills the server after page one succeeds and page two fails, then restarts it and observes exactly one successful create per page across both runs.
- **S6, catalog concurrency.** Pulls serialize across processes. Conversion runs outside the catalog lock. Each completed build merges its metadata into the latest catalog entry. Reading updates write only their own fields and preserve pruning. An independent Python process saves progress while a test build is in flight.

**Progress and completion recovery.** For cataloged items in apply mode, the same transaction now stores the KOSync position and enqueues independent progress and finish receipts. The latest percentage wins per Zotero item across EPUB builds. An accepted finish survives subsequent lower percentages. A failed operation retries after restart, including when the other operation succeeded and the next pull pruned the item. New uploads for a pruned item cannot recreate its catalog entry. The worker preserves upload timestamps for date fields and uses current finish settings. Dry runs and historical progress snapshots have no queued Zotero side effects.

**Books without a build.** A receipt whose document matches no build record becomes `unmatched` instead of retrying forever, for highlights and deletions alike. The worker compares the build records on disk (path, mtime, size) on each pass and looks unmatched documents up again when they change, and once after startup, so a build written or copied in after its highlights still picks them up. The list is taken before the lookups, so a record landing in between causes another pass. A document with an applied receipt or a Zotero-origin clip was matched once, so a missing record there keeps retrying and alerting. A lost record for a book that never had either is indistinguishable from an outside ebook and shows only as `unmatched`. Any other failure, including an unreadable record or Zotero being down, still retries.

**Crash recovery.** A live API call and a local page checkpoint cannot commit atomically. Replay checks the existing Zotero geometry after an interrupted write, and can preserve a recovered annotation as linked when ownership is uncertain.

**Deduplication limits.** Identical geometry and text establish a location. They cannot establish authorship, choose between multiple existing annotations at that location, or recover the original words after the PDF changes. The existing ledger's position-and-text key also cannot distinguish every collision across EPUB rebuilds. Legacy links are preserved. Hardware testing should include a double-column paper and a PDF with an imperfect math text layer.

## Verification on 2026-11-26

| Suite | Result |
|---|---|
| Default pytest suite | 79 passed, including HTTP clipping and completion recovery across restart and cross-process catalog updates |
| Real-PDF corpus | 105 passed across 15 documents |
| CrossNext simulator at `cff0f52` | 2 passed with temporary SD cards, covering highlight upload and finish reporting |

The write-path tests used a fake Zotero backend. The simulator exercised the device protocol in dry-run mode. Physical hardware and live Zotero writes remain separate checks.
