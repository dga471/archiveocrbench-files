# ArchiveOCRBench Runner & Queue — Bug Report & Proposed Fixes

> **Maintained as a live running log** during high-throughput stress testing (~4,000+ pages across `gemini`, `codex`, and `claude` on Windows 11, Python 3.12, `colleague-queue-runner-v2.1`).
> Written to be directly actionable by a developer or coding agent.
>
> **Last updated:** 2026-12-27 12:34 EST
> **Included in this repo:** Our locally patched [`run_queue.py`](./run_queue.py) (contains all client-side fixes below; no tokens or private URLs).

---

## Summary Table

| # | Severity | Component | Issue | Status (Local) |
| :-: | :--- | :--- | :--- | :--- |
| 1 | **Blocker** | `run_queue.py` (`agy`) | `agy 1.6.4` fails with exit code 2 (`-p took "--model" as its prompt`) | Patched locally |
| 2 | **Blocker** | `run_queue.py` (`agy`) | Case-sensitive `status` check rejects `agy`'s uppercase `"SUCCESS"` | Patched locally |
| 3 | **Medium** | `run_queue.py` (`agy`) | `agy conversations delete` does not exist in `1.6.4` (disk leak) | Patched locally |
| 4 | **Medium** | `run_queue.py` (`agy`) | `agy` invoked without CLI sandbox flags (`--sandbox --disable-slash-commands`) | Patched locally |
| 5 | **High** | `run_queue.py` (zip) | `MAX_ZIP_EXTRACT_BYTES = 128 MB` rejects valid high-res 40p strata (`N236`) | Patched locally (`512 MB`) |
| 6 | **High** | Apps Script (`stratum_part`) | `N140`, `N120`, `N131`, `N124`, `N264` deterministically return HTML error page (`HTTP 200`) | Server-side fix needed |
| 7 | **High** | Client + Server | Recitation/copyright filter (`L160`) causes infinite re-claim poison-pill loop | Server-side fix needed |
| 8 | **High** | Client + Server | Apps Script `LockService` contention (`Queue busy; retry shortly.`) crashes runners | Client backoff patched; backend scaling recommended |
| 9 | **Low** | `agent_guide` / Docs | Windows PowerShell snippet skips `--preflight-only`; unpinned remote re-curl | Suggestion |

---

## Detailed Findings & Proposed Fixes

### Bug 1–4: Antigravity CLI (`agy` v1.6.4) Compatibility & Sandboxing
- **Where:** `run_queue.py` — `build_agy_command()`, `_cleanup_agy_conversation()`, and `run_single_page()` (Gemini branch).
- **Observed Errors (`agy 1.6.4` on Windows):**
  1. **Flag parsing (exit 2):** Passing `["agy", "--log-file", os.devnull, "-p", "--model", model, "--output-format", "json"]` with stdin fails immediately:
     ```text
     Error: -p took "--model" as its prompt, so the intended prompt was left as an argument and ignored.
     Attach the prompt to the flag (-p='your prompt') and move --model elsewhere on the command line.
     ```
  2. **Uppercase status:** `agy 1.6.4 --output-format json` returns `"status": "SUCCESS"` (uppercase), which fails `out_json.get("status") not in (None, "ok", "success", "completed")`.
  3. **Conversation cleanup:** `agy conversations delete <id>` does not exist in `1.6.4` (it is `agy conversations clean --yes <id>`). Because `_cleanup_agy_conversation()` swallows exceptions, every OCR page leaks ~480 KB of saved conversation state on disk.
  4. **Sandboxing:** Unlike `claude` (`--tools Read --allowedTools Read`) and `codex` (`-s read-only`), `agy` is invoked with no CLI-level sandbox flags. Adding `--sandbox --disable-slash-commands` enables terminal restrictions and disables slash-command/skill expansion while keeping `read_file` working on the staged page image.
- **Proposed Fix (verified working on `agy 1.6.4`):**
```diff
 def build_agy_command(cli: str, model: str, img_path: Path, prompt_text: str) -> tuple[list[str], str]:
     full_prompt = (
         f"First call read_file on the page image at {img_path} so you can transcribe it. "
         f"Do not call any other tools, delegate, or add commentary.\n\n{prompt_text}"
     )
     cmd = [
         cli,
         "--log-file",
         os.devnull,
-        "-p",
         "--model",
         model,
         "--output-format",
         "json",
+        "--sandbox",
+        "--disable-slash-commands",
+        f"-p={full_prompt}",
     ]
-    return cmd, full_prompt
+    return cmd, ""

 def _cleanup_agy_conversation(cli: str, conv_id: str | None, env: dict[str, str]) -> None:
     if not conv_id:
         return
     try:
-        subprocess.run(
-            [cli, "--log-file", os.devnull, "conversations", "delete", conv_id],
+        proc = subprocess.run(
+            [cli, "--log-file", os.devnull, "conversations", "clean", "--yes", conv_id],
             env=env,
             stdin=subprocess.DEVNULL,
             capture_output=True,
             timeout=20,
         )
+        if proc.returncode != 0:
+            subprocess.run(
+                [cli, "--log-file", os.devnull, "conversations", "delete", conv_id],
+                env=env,
+                stdin=subprocess.DEVNULL,
+                capture_output=True,
+                timeout=20,
+            )
     except Exception:
         pass

-                    elif out_json.get("status") not in (None, "ok", "success", "completed"):
+                    elif str(out_json.get("status") or "").lower() not in ("", "ok", "success", "completed"):
                         envelope_err = f"agy terminal status={out_json.get('status')}"
```

---

### Bug 5: `MAX_ZIP_EXTRACT_BYTES = 128 MB` Rejects Valid Large Strata (`N236`)
- **Where:** `run_queue.py` (`MAX_ZIP_EXTRACT_BYTES = 128 * 1024 * 1024` and `download_and_unpack_stratum()`).
- **Observed Error:** Stratum `N236` (Japanese, print, 40p) deterministically fails extraction (affects all families — Gemini, Codex, and Claude):
  ```text
  RuntimeError: Stratum unpacked size exceeds safety cap.
  ```
- **Root Cause:** 40 high-resolution scanned pages legitimately exceed 128 MB uncompressed. Because the runner crashes and releases the lease, `N236` loops indefinitely at the head of the queue.
- **Proposed Fix:** Raise `MAX_ZIP_EXTRACT_BYTES` to `512 * 1024 * 1024` (512 MB), or unpack one page image at a time rather than unpacking the entire stratum upfront.

---

### Bug 6: `action=stratum_part` Returns Empty / Non-JSON Body on Specific Strata (`N140`, `N120`, `N131`)
- **Where:** Apps Script `doGet` (`action=stratum_part`) + `run_queue.py` (`QueueClient.get_json()`).
- **Observed Error:** Claiming `N140` (Old Georgian, 10p), `N120` (Hausa, 23p), `N131` (Nepali, 13p), or `N124` (Fulfulde, 11p) deterministically fails during `download_and_unpack_stratum()` (affects all families). Logging the raw HTTP body confirmed Google Apps Script returns an **HTTP 200 ~5.6 KB HTML error page** instead of JSON:
  ```text
  RuntimeError: Non-JSON GET response (HTTP 200, 5646 chars): '<!DOCTYPE html><html><head><script nonce="...">window[\'ppConfig\'] = {productName: ...'
  ```
- **Likely Root Cause:** Either the Drive zip part for these strata exceeds Apps Script's response/memory ceiling (~50 MB after base64 encoding), or Apps Script throws an uncaught error / returns an empty or HTML error response for those specific `file_id`s. Because the lease is released in `finally`, multiple runners repeatedly claim these 3 strata and crash in tight loops (amplifying Apps Script lock contention).
- **Proposed Fixes:**
  - **Server:** Inspect the staged zip part sizes and `file_id`s for `N140`, `N120`, and `N131` (split large strata into smaller zip parts under ~20 MB raw, or serve zips via direct binary storage like Cloudflare R2).
  - **Client:** Log HTTP status code + response preview (`body[:300]`) when `json.loads` fails instead of a bare `JSONDecodeError`, and avoid tight crash loops on deterministic download errors.

---

### Bug 7: Content/Recitation Safety Filter Poison-Pill Loop (`L160`)
- **Where:** `run_queue.py` (`run_single_page()` / main page loop) + Apps Script (`submit_batch` / `claim`).
- **Observed Error:** Stratum `L160` (`doddington1756`, a public-domain 1756 English book) triggers Gemini's recitation/copyright filter on 6 of its 13 pages (`f006`, `f018`, `f020`, `f030`, etc.):
  ```text
  agy failed (exit 3): agent executor error: generating and executing: A response attempt was blocked by content safety filters: The generated content was filtered because it may contain material that resembles existing copyrighted works.
  ```
- **Root Cause:** `run_queue.py` treats this as an `INFRA ERROR (NOT submitted; page remains claimable)`, retries each blocked page twice (×4 internal `agy` retries), aborts after `MAX_CONSECUTIVE_INFRA_ERRORS = 3`, and releases the lease — putting `L160` right back at the head of the queue for another runner to waste 2–3 minutes repeating.
- **Proposed Fixes:**
  - **Client:** Classify provider safety/recitation refusals (`content safety filters`, `copyrighted works`, `RECITATION`, `content_filter`) separately from infra errors, skip retrying them, and submit a terminal record with `"status": "filtered"` and the filter message.
  - **Server:** Accept `"status": "filtered"` as a completed outcome (valuable benchmark data on false-positive refusals!) and/or auto-quarantine any `(page_key, model)` after 2–3 failed attempts across runners.

---

### Bug 8: Apps Script Lock Contention (`Queue busy; retry shortly.`) & Backend Scaling
- **Where:** Apps Script `LockService` + `run_queue.py` (`claim`, `flush_uploads`, `UPLOAD_BATCH_SIZE`).
- **Observed Error:** With ~10–15 concurrent runners (across all families, since all families share one Apps Script mutex), `claim` and `submit_batch` regularly return `{"ok": false, "error": "Queue busy; retry shortly."}`. Stock `run_queue.py` treats this as a fatal `RuntimeError` and exits.
- **Proposed Fixes:**
  - **Immediate client fix:** Add jittered backoff retries (e.g., up to 6 attempts) on `"Queue busy"` in `claim`, `submit_batch`, and `replay_pending_batches`.
  - **Short-term Apps Script reduction:** Increase `UPLOAD_BATCH_SIZE` from `5` to `15–20` (or upload once per stratum) to cut lock acquisitions by 3–4×.
  - **Long-term scaling ($0/month on Cloudflare Free Tier):** Move `status` / `claim` / `submit_batch` / `release` from Apps Script to **Cloudflare Workers + D1 (SQLite)**:
    - Workers Free: 100,000 requests/day, no 30-simultaneous-execution cap.
    - D1 Free: 5M reads/day, 100K writes/day, 5 GB storage — atomic SQLite leases take <5 ms and handle 100+ concurrent runners cleanly. (The entire 669-stratum benchmark across 3 families is ~30K–40K API calls over 3 weeks.)
    - Stratum ZIPs: Optional **Cloudflare R2 Free** (10 GB storage, 10M reads/mo, $0 egress) serving raw zip bytes/presigned URLs instead of base64-encoding zips in JSON (also keeps Workers well under the Free plan's 10 ms CPU-time limit).

---

### Bug 9: Distribution & Onboarding Hygiene
- **Host runner/server code on GitHub** (excluding scanned archival pages) so contributors can pin versions, verify SHA-256 hashes, and submit PRs directly rather than re-curling an unpinned Apps Script endpoint on every run.
- **Windows PowerShell snippet in `agent_guide`:** Unlike the macOS/Linux steps, the PowerShell one-liner launches the live loop directly without running `--preflight-only` first.

---

## Live Log of Problematic Strata Observed

| Stratum | Family / Model | Failure Mode | Details |
| :--- | :--- | :--- | :--- |
| `L160` | Gemini (`gemini-helium-low`) | Recitation / copyright filter | 6 of 13 pages (`doddington1756`) blocked by safety filter; re-claim loop |
| `L181` | Gemini | Recitation / copyright filter | `L181/p062` (and possibly others) blocked by copyright safety filter |
| `N60` | Gemini | Recitation / copyright filter | `N60/tsdavo-0425cda8-0aef-4c01-a241-1c66e73a2153` blocked by copyright safety filter |
| `N236` | All families (obs. Gemini) | `MAX_ZIP_EXTRACT_BYTES` | 40p Japanese print exceeds 128 MB unpacked cap (fixed locally at 512 MB) |
| `N140` | All families (obs. Gemini) | `stratum_part` `JSONDecodeError` | 10p Old Georgian handwriting; empty/non-JSON response on download |
| `N120` | All families (obs. Gemini) | `stratum_part` `JSONDecodeError` | 23p Hausa handwriting; empty/non-JSON response on download |
| `N131` | All families (obs. Gemini) | `stratum_part` `JSONDecodeError` | 13p Nepali handwriting; empty/non-JSON response on download |
| `N124` | All families (obs. Gemini) | `stratum_part` `JSONDecodeError` | 11p Fulfulde handwriting; HTTP 200 HTML error page on download |
| `N264` | All families (obs. Gemini) | `stratum_part` `JSONDecodeError` | 12p Sindhi print; HTTP 200 HTML error page on download |
