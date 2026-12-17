# Ridgeline Quote Desk
## Repository

https://github.com/estebanr92/fullstack-pipeline-challenge

## How to Run

Run these from the repository root. Tested on Python 3.13.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env                 # then put your ANTHROPIC_API_KEY in .env (it is gitignored)

.venv/bin/python pipeline.py         # reads rfqs/, writes outputs/<rfq>.json
.venv/bin/python evaluation.py       # reads outputs/ and answer_key/, prints the metrics, writes evaluation/results.json
```

- `pipeline.py --only rfq_01_email` runs a single RFQ.
- The pipeline calls the Claude API (about 10 seconds and $0.04 per RFQ). `evaluation.py` makes no API calls, so it is free and gives the same result every time.

## Approach

Two phases, run for every file in `rfqs/` by `pipeline.py`:

- **Extraction** (`extraction.py`): Claude reads the RFQ and returns the line items in a fixed JSON schema (what the customer wrote, quantity, unit, any part code, description, flags).
  - Text goes in as text, Excel as a cell dump, and PDFs and photos natively.
  - It handles forwarded email chains, "same as above" lines and vague quantities.
  - Code checks the answer. The customer id must exist in `customers.csv`, units are normalized, impossible quantities become null, and each line's words must appear in the source (text and Excel). A bad line is kept with a flag, never dropped.
- **Matching** (`matching.py`): plain code, no LLM. It tries three stages in order and stops at the first match:
  1. An `RL` part number that is in the catalog.
  2. The cross-reference sheet. A discontinued part is replaced by its successor with a flag, and a code listed twice takes the first row, also flagged.
  3. Keyword scoring of the description against `products.csv`. Every number in the description must match.
- Every match gets a confidence score. A line needs review when there is no match, the confidence is below 0.85, or it carries a risk flag.
- Output is one JSON file per RFQ in `outputs/`. The model never produces a price.

**The decision that matters most:** the model reads the RFQ, but it never chooses the Ridgeline part. Matching is deterministic code over the catalog. When it cannot be sure (a tie between two products, "same as last order", an unknown code), it returns no part number and a flag, so a person decides. This keeps invented parts out of the quotes and makes every match traceable to a row in `products.csv` or the cross-reference. The cost is that the description matcher is simpler than an LLM, so it will miss some synonyms. I left an LLM step out and would add one only if the evaluation shows a gap.

**Model provider and region:** Anthropic's Claude API with `claude-opus-5-5`. Every request sets `inference_geo="us"` (US-only inference), and extraction fails if the response does not report `us`. The API names a geography, not a specific region. RFQ files are sent inline in the request, and nothing is uploaded. For production on AWS I would use Bedrock in a US region (see Production).

## Evaluation

Scored against the three answer keys only (`rfq_01`, `rfq_02`, `rfq_03`: 19 lines). `rfq_04` to `rfq_06` have no key, so they are not scored. Lines are paired by line number.

| Metric | How it is computed | Result |
|---|---|---|
| `extraction_accuracy` | Share of key lines where quantity and unit are both right. The unit is Ridgeline's unit for the matched part, as in the key. | 1.00 |
| `match_precision` | Correct part numbers divided by part numbers returned. A part returned where the key expects none counts as wrong. | 1.00 (17 of 17) |
| `match_recall` | Correct part numbers divided by the part numbers the key expects. | 1.00 (17 of 17) |

`evaluation/results.json` also holds customer id, line count, quantity and unit accuracy, `as_written` coverage, match-method agreement, "left unmatched when it should be", the key's expected flags, review load, the threshold sweep and a list of errors (empty).

**These results are a development result, not an unbiased estimate.** Before two fixes, unit accuracy was 0.84 (16 of 19 lines) and precision was 0.94. I made both fixes after reading the key: the output unit became the catalog unit, and a tie between two products now returns no part number. Only 19 lines were scored.

**Threshold: 0.85.**
- **The gap.** The correct matches that carry a known risk scored 0.80 or lower: a replaced discontinued part, a "check thickness" note, and an unknown code matched by description at 0.68. Clean matches scored 0.88 or higher. 0.85 sits in that gap.
- **The sweep.** From 0.50 to 0.85 the result is identical: 14 lines accepted, none wrong, 3 correct matches sent to review. At 0.90, 6 correct matches go to review, and at 0.95, 9. That adds review work without catching a single error, because there are none to catch.
- **The limit.** With zero errors, the data cannot say how low the threshold can safely go. 0.85 is the highest value that does not send clean matches to review. Flags already route the known risks, so the threshold is a backstop for lines that have no flag. It should be recalibrated on the larger set below.

**How I would grow the evaluation set:**
- **Source:** past RFQs paired with the quote the specialist finally sent. The part on the approved quote is the label, because a person already confirmed it. Include the competitor-code lines that were matched from memory, since they are the hardest.
- **Sampling:** 100 to 200 RFQs across formats (email, PDF, Excel, photo), customers and competitors. Oversample rare cases: discontinued parts, duplicate codes, unknown codes, forwarded chains, vague quantities and items Ridgeline does not carry.
- **Label quality:** a second specialist labels a sample, and disagreements are reviewed. Keep "no match" as a valid label.
- **Split:** a development set for tuning prompts, weights and the threshold, and a held-out test set used only for the final report. Today the same 19 lines served both purposes.
- **Keep it growing:** reviewer corrections from production (see Production, point 4) add new cases every week, and every change is re-scored before it ships.

## Production

A person approves every quote. The model only prepares the draft: prices and stock come from the existing systems and are shown next to it in the review app. Everything runs in US regions.

```mermaid
flowchart LR
    CUST["Customer RFQ<br/>email, PDF, Excel or photo"] --> SES["Amazon SES<br/>quotes@ inbox"]

    subgraph AWS["AWS, US regions only"]
        SES --> RAW[("S3 raw RFQs<br/>KMS encrypted")]
        RAW --> Q["SQS queue"]
        Q --> EXT

        subgraph SFN["Step Functions: one run per RFQ"]
            EXT["1. Extraction (Lambda)<br/>Claude on Bedrock, US inference"]
            CHK{"Valid result?"}
            MAT["2. Matching (Lambda)<br/>RL number, cross-reference,<br/>description, confidence"]
            EXT --> CHK
            CHK -->|"yes"| MAT
            CHK -->|"no: retry with backoff"| EXT
        end

        CAT[("Catalog and cross-reference<br/>DynamoDB")] --> MAT
        MAT -->|"lines, confidence,<br/>needs_review"| DRAFT[("Draft quotes<br/>DynamoDB")]
        CHK -->|"no: retries used up"| DLQ["SQS dead-letter queue"]
        DLQ --> MANUAL["Manual queue<br/>raw RFQ, no draft"]

        DRAFT --> UI["Review app<br/>quote specialist"]
        MANUAL --> UI
        UI -->|"corrections"| FB[("S3 corrections<br/>and labeled set")]
        FB --> JOB["Weekly job (Lambda)<br/>cross-reference proposals,<br/>regression evaluation"]
        JOB -->|"approved rows"| CAT

        SFN --> CW["CloudWatch metrics<br/>and alarms"]
        DLQ --> CW
        UI -->|"override rate"| CW
        CW --> SNS["SNS to Slack<br/>and on-call"]
    end

    ERP["Existing pricing<br/>and stock systems"] --> UI
    UI -->|"specialist approves"| QUOTE["Existing quoting system<br/>sends quote to customer"]
```

**Model hosting.** The code in this repo was tested against the Claude API with `inference_geo="us"`, and it rejects any response that does not report US inference. On AWS I would use Claude on Amazon Bedrock in a US region (IAM instead of an API key, nothing leaves AWS). My reference does not list `inference_geo` for Bedrock, so there residency rests on the region and inference-profile settings. I would confirm that with invocation logs and re-run `evaluation.py` before switching over.

### 1. When extraction fails or a new RFQ format appears

- **Transient errors** (rate limit, timeout, 5xx): the SDK and Step Functions retry with backoff.
- **Retries used up, refusal, cut-off output, or non-US inference**: the RFQ goes to the dead-letter queue and shows up in the review app's manual queue with the original file attached. The specialist types it as today, so no RFQ is lost. An alarm fires.
- **No partial drafts**: a failed RFQ never overwrites a previous result (`pipeline.py` already works this way), and one bad RFQ never blocks the others.
- **Bad lines**: they are kept with an `invalid_line` flag and `needs_review: true`, never dropped.
- **New layout**: there are no templates to break. One prompt and one schema read any layout, and only the file loader depends on the format.
- **New file type** (.docx, .xls, .msg): it fails with an `unsupported file type` error, goes to the manual queue and is counted by type, so we know which loader to add first.
- **Early warning of drift**: more `as_written_not_in_source`, `hard_to_read` or `no_match` flags, or RFQs with zero lines. A weekly sample of these goes into the labeled set.

### 2. What to monitor and when to alert

- **Pipeline health**
  - Alert if the dead-letter queue is not empty for 15 minutes.
  - Alert if the extraction failure rate is above 5% in an hour.
  - Alert if p95 time per RFQ is above 2 minutes (the sample took 6 to 13 seconds).
  - Alert if nothing is processed for 4 business hours.
- **Residency and safety**
  - Page immediately on any response whose `inference_geo` is not `us`.
  - Alert if the refusal rate is above 1%.
- **Quality, measured from reviewer behavior**
  - Alert if more than 2% of auto-accepted lines are later changed by a reviewer, over a week. On the 19-line answer key, 0 of the 14 auto-accepted lines were wrong.
  - Track the change rate by match method.
  - Alert if the review rate moves more than 10 points from its baseline (26% on the key).
  - Alert on a rising no-match rate.
- **Cost**
  - Alert if tokens per RFQ are above twice the baseline (about 4,000).
  - Alert if daily spend goes over a cap.
- **Data quality**
  - Cross-reference rows with no `last_verified` date or older than 2 years (today 9 rows have no date and one maps to a discontinued part).
  - Duplicate codes (today `NF-610338` maps to two parts).

### 3. Rough cost and latency per RFQ

- **Measured on the 6 sample RFQs** (Opus 5.5, effort `high`): about 2,850 input and 1,140 output tokens each.
- **Cost:** about $0.034 at list price ($4 / $20 per million tokens), or about $0.04 with US-only inference (the docs list a 1.1x multiplier). At 400 RFQs a week that is roughly $15 a week, about $800 a year.
- **Large RFQs:** output grows with the number of lines (roughly 200 tokens per line here), so a 50-line RFQ would be about $0.25. This is an extrapolation, not a measurement.
- **Infrastructure:** SES, S3, SQS, Lambda, Step Functions and DynamoDB should cost little at 80 RFQs a day. I have not priced it.
- **Next to the human cost:** the model cost is negligible against the 75 minutes a specialist spends today (35 retyping plus 40 matching).
- **Latency:** 6 to 13 seconds per RFQ on the sample, almost all of it the model call. Matching takes under 10 ms. With ingest and queueing, I expect under a minute end to end for typical RFQs, longer for very large ones.
- **Levers:** try effort `medium` once the labeled set can prove it holds quality, or use batch processing at half price for non-urgent RFQs.

### 4. How reviewer corrections improve the system

- **Capture:** the review app saves each line as accepted, changed or rejected, with the final part number, quantity and unit, next to the extraction output and the source file.
- **Fix the cross-reference at the source:** when a reviewer repeatedly maps a competitor code to a part, the weekly job proposes a new row with today's `last_verified`. The product team approves it, and the next RFQ hits at 0.95 instead of falling back to description matching. Duplicates and discontinued targets get queued for cleanup the same way.
- **Grow the labeled set:** corrected RFQs are added to the evaluation set, balanced across formats and flags.
- **Gate every change:** any change to the prompt, the rules or the threshold must pass `evaluation.py` on that set before it ships.
- **Recalibrate the threshold:** pick the lowest confidence at which auto-accepted lines stay under an agreed override rate. Today 0.85 is a starting point from 19 lines.
- **Learn vocabulary:** frequent corrections become new entries in the synonym list (such as "brgs" for bearings).

### 5. With two more weeks

- **Week 1: a real evaluation set.** Label 100 to 200 past RFQs, using the accepted quote as the answer for each line. Cover every format. Measure precision and recall by match method, then recalibrate confidence and the threshold on that set.
- **Week 1: review app.** Highlight lines that need review and capture corrections. Show price and stock from the existing systems.
- **Week 2: "same as last order".** Look up each customer's order history, so lines that refer to a past order get a proposed match for the reviewer to confirm.
- **Week 2: better description matching.** Add embeddings plus an optional LLM step that picks only among the top catalog candidates. Turn it on only if it beats the current matcher on the new set.
- **More formats:** .docx, .xls, .msg, several attachments in one email and scanned multi-page PDFs.
- **Hardening:** infrastructure as code, load test, alarms wired to on-call, and a choice between Bedrock and the direct API based on the residency check above.