# ArchiveOCRBench Runner & Queue — Bug Report & Status Log

> **Maintained as a live running log** during high-throughput stress testing (~59,600+ pages / ~3,240+ strata across `gemini`, `codex`, and `claude` on Windows 11, Python 3.12, `colleague-queue-runner-v2.1` → `v2.2`).
> Written to be directly actionable by a developer or coding agent.
>
> **Last updated:** 2027-01-01 14:22 EST
> **Included in this repo:** Official [`run_queue.py`](./run_queue.py) (`v2.2`, synced with upstream; no tokens or private URLs).

---

## Summary Table

### Fixed Upstream (Live in `v2.2` / commit `6cf4ee172`)

| # | Severity | Component | Issue | Status |
| :-: | :--- | :--- | :--- | :--- |
| 1 | **Blocker** | `run_queue.py` (`agy`) | `agy 1.6.4` failed with exit code 2 (`-p took "--model" as its prompt`) | **Fixed in v2.2** (verified) |
| 2 | **Blocker** | `run_queue.py` (`agy`) | Case-sensitive `status` check rejected `agy`'s uppercase `"SUCCESS"` | **Fixed in v2.2** (verified) |
| 3 | **Medium** | `run_queue.py` (`agy`) | `agy conversations delete` did not exist in `1.6.4` (disk leak) | **Fixed in v2.2** (verified) |
| 4 | **Medium** | `run_queue.py` (`agy`) | `agy` invoked without CLI sandbox flags (`--sandbox --disable-slash-commands`) | **Fixed in v2.2** (verified) |
| 5 | **High** | `run_queue.py` (zip) | `MAX_ZIP_EXTRACT_BYTES = 128 MB` rejected valid high-res 40p strata (`N236`) | **Fixed in v2.2** (`512 MB`, verified) |
| 6 | **High** | Apps Script (`stratum_part`) | 21 strata (`N140`, `N120`, `N131`, `N124`, `N264`, etc.) returned HTML error page (`HTTP 200`) | **Fixed server-side** (verified) |
| 7 | **High** | Client + Server | Gemini recitation/copyright filter (`L160`, `L181`) caused infinite re-claim poison-pill loop | **Fixed in v2.2** (terminal refusal handling, verified) |
| 8 | **High** | Client + Server | Apps Script `LockService` contention (`Queue busy; retry shortly.`) crashed runners | **Mitigated in v2.2** (`UPLOAD_BATCH_SIZE = 15` + jittered retries); Cloudflare scaling still recommended long-term |
| 9 | **Low** | `agent_guide` / Docs | Windows PowerShell snippet skipped `--preflight-only`; unpinned remote re-curl | **Fixed** (PowerShell guide updated; GitHub folder link still returns 404 publicly — see #12) |

### New / Remaining Edge Cases Observed in `v2.2`

| # | Severity | Component | Issue | Status |
| :-: | :--- | :--- | :--- | :--- |
| 10 | **Medium** | `run_queue.py` (`codex`) | OpenAI `stream disconnected before completion: Request blocked.` (`N180/gg2-p193`) not matched by `SAFETY_FILTER_RE` → re-claim loop | **Open** |
| 11 | **Low** | `run_queue.py` (`codex`) | `PAGE_TIMEOUT_S = 300` can be tight on very dense strata (`N145`, `N71/p06`, `N658`) with `gpt-6.2-sol medium` / `gpt-6.2-astra medium` | **Open** |
| 12 | **Low** | GitHub Repo | Shared GitHub URL `charlesapetersen/Archive-Lab/tree/main/ops/colleague-ocr-queue` returns `404` publicly (repo appears private) | **Open** |

---

## Open Issues in `v2.2` (Details & Proposed Fixes)

### Bug 10: Codex `"Request blocked."` Not Classified as Terminal Refusal (`N180`)
- **Where:** `run_queue.py` — `SAFETY_FILTER_RE` / Codex error handling in `run_single_page()`.
- **Observed Error (on `gpt-6.2-astra medium`, Phase 3):**
  ```text
  INFRA ERROR on N180/gg2-p193 (NOT submitted; page remains claimable):
  codex failed (exit 1, completed=False): {'message': 'stream disconnected before completion: Request blocked.'}
  ```
- **Impact:** Similar to Bug 7 (Gemini `L160`), `v2.2` treats `Request blocked.` as a retryable infra error rather than a terminal content-policy refusal. Because `N180` was at `19/20` pages done, a worker (`codex-3`) got stuck re-claiming `N180` and failing on `gg2-p193` for ~45 minutes before eventually rotating off.
- **Proposed Fix:** Add `request\s+blocked` (case-insensitive) to `SAFETY_FILTER_RE` so deterministic OpenAI policy blocks submit a terminal refusal/filtered outcome instead of looping.

---

### Bug 11: `PAGE_TIMEOUT_S = 300` Tight for Very Dense Multi-Column Strata
- **Where:** `run_queue.py` (`PAGE_TIMEOUT_S = 300`).
- **Observed Error:** Very dense multi-column / high-character-count pages (e.g., `N145/0787`, `N145/0807`, `N71/p06`, `N658`, some >15k–30k chars) occasionally hit the 300-second timeout on `gpt-6.2-sol medium` and `gpt-6.2-astra medium`, especially during OpenAI midday capacity crunches (~11 AM–2 PM EST).
- **Proposed Fix:** Consider raising `PAGE_TIMEOUT_S` to `450` or `600` seconds for Tier 2/3 (`medium`/`high` reasoning) models, or scaling the timeout by reasoning effort.

---

### Bug 12: Public Access to GitHub Repo Folder
- The link shared for Bug 9 (`https://github.com/charlesapetersen/Archive-Lab/tree/main/ops/colleague-ocr-queue`, commit `6cf4ee172`) currently returns **HTTP 404** when accessed without collaborator permissions (the repository appears to be private).
- **Suggestion:** If intended for external contributors to view/PR, either flip visibility or mirror `ops/colleague-ocr-queue` into a small public repo.

---

## Archive: Bugs 1–9 (Fixed Upstream in `v2.2`)

All 9 bugs reported during the initial `v2.1` stress test were resolved upstream in `v2.2` (commit `6cf4ee172`) and verified across tens of thousands of subsequent pages:

1. **Bug 1–4 (`agy 1.6.4` CLI compatibility & sandboxing):** Fixed `-p=<prompt>` flag placement, case-insensitive `"SUCCESS"` status check, `agy conversations clean --yes <id>` cleanup, and `--sandbox --disable-slash-commands`.
2. **Bug 5 (`MAX_ZIP_EXTRACT_BYTES`):** Raised from `128 MB` to `512 MB`; `N236` and other large 40p strata unpack cleanly.
3. **Bug 6 (21 broken `stratum_part` downloads):** Fixed server-side (`N140`, `N120`, `N131`, `N124`, `N264`, etc. now download cleanly).
4. **Bug 7 (Gemini safety/recitation refusal loop):** `v2.2` classifies content-safety/recitation blocks (`L160`, `L181`, `N60`) as terminal refusals instead of retrying infinitely.
5. **Bug 8 (Apps Script lock contention):** `UPLOAD_BATCH_SIZE = 15` and jittered busy retries eliminated lock-contention crashes under 6–12 concurrent runners. (Moving queue endpoints to Cloudflare Workers + D1 + R2 Free Tier remains a zero-cost option if contributor concurrency grows much further.)
6. **Bug 9 (Windows PowerShell preflight):** PowerShell `agent_guide` now runs `--preflight-only` first.
