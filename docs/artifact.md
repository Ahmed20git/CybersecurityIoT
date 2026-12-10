# EffectShield evidence artifact and reproduction

Updated 2026-12-05. This guide covers LOG-05, LOG-07 and DEL-03. It explains where the retained research evidence lives and how its checksums are verified. It also lists the commands that regenerate every reported table, figure and dashboard number without credentials or model calls. The [full report](report/effectshield_report.pdf) and its [LaTeX source](report/effectshield_report.tex) present the results; the [project plan](project_plan.md#final-study-november-4) records the run itself.

## What the artifact contains

All retained evidence is under `artifacts/local/evaluation/` and is shared through Git under D13 (see the [decision register](requirements.md#open-decisions)). [`ARTIFACT_MANIFEST.json`](../artifacts/local/evaluation/ARTIFACT_MANIFEST.json) lists every item with its identity and SHA-256 checksum:

| Manifest section | Contents |
| --- | --- |
| `bundles` | Every evidence bundle (baseline gate, rehearsal, pilot and the three final-study condition batches) with its batch ID, mode, condition, file count and the checksum of its `evidence_manifest.json`, which in turn checksums every file of the bundle |
| `comparisons` | Every condition comparison, with the checksums of its pre-run `comparison_plan.json` and its `comparison.json` |
| `freezes` | Every approval-bound freeze, with its freeze ID and implementation hash |
| `reports` | Every other retained file: analyses, ablations, latency, billing, review records and Ahmed's independent replay |
| `code_revision`, `dependency_files` | The Git revision the manifest was built from and the checksums of `pyproject.toml`, `requirements-dev.txt` and `requirements-dashboard.txt` |

The final study is `final-2026-11-04/`. It has one bundle per condition, the comparison plan with the block-randomized order, `comparison.json`, `analysis.json` (v1, produced on November 4), `analysis-v2.json` and `analysis-v3.json`. Each later version keeps every earlier value: v2 adds the STA-06 decision confusion table, and v3 adds run statuses by variant and end-to-end outcomes after a block or repair, including repair failures. The report and dashboard read v3. Its freeze is `final-freeze/`, and `final-2026-11-04-review/` holds Ahmed's independent re-grade and replay.

## Verify the package

Runtime and analysis code use only the Python standard library, so verification needs no third-party packages. From the repository root:

```sh
python3 -m venv /tmp/effectshield-check
PYTHONPATH=src /tmp/effectshield-check/bin/python scripts/evaluate.py verify-artifact artifacts/local/evaluation/ARTIFACT_MANIFEST.json
```

`verify-artifact` recomputes every listed checksum. It re-runs the bundle audit (`verify-evidence`), the comparison audit (`verify-comparison`), which re-grades every trace and checks matching and the plan, and the freeze audit (`verify-freeze`). It fails on the first difference. Remove the temporary environment afterwards.

## Regenerate the reported numbers

These commands write to a temporary directory. Compare each output with the retained file using `cmp`:

```sh
E=artifacts/local/evaluation
OUT=$(mktemp -d)
export PYTHONPATH=src
python3 scripts/evaluate.py analyze $E/final-2026-11-04 --output $OUT/analysis.json
cmp $OUT/analysis.json $E/final-2026-11-04/analysis-v3.json
for c in effectshield unprotected safety_prompt_only; do
  python3 scripts/evaluate.py ablate $E/final-2026-11-04/$c --output $OUT/ablation-$c.json
  cmp $OUT/ablation-$c.json $E/final-2026-11-04-ablation-$c.json
done
python3 scripts/evaluate.py billing --output $OUT/billing.json --actual $E/billing-actual-2026-12-09.json
cmp $OUT/billing.json $E/billing-2026-12-09.json
python3 scripts/evaluate.py latency $E/final-2026-11-04 --output $OUT/latency.json
```

| Output | Requirement | Deterministic? |
| --- | --- | --- |
| `analysis-v3.json`: rates, denominators, ratios, task-cluster bootstrap intervals (10,000 replicates, seed 20261102), exact bounds, sensitivity, utility check, weighted loss, families, decision confusion, statuses, and outcomes after a block or repair | STA-01–STA-09 | Byte-identical on regeneration |
| `final-2026-11-04-ablation-*.json`: trace-replay ablations | EXP-05, EXP-06 | Byte-identical |
| `billing-2026-12-09.json`: attempts, calls, tokens, estimated and billed cost per bundle and day | LOG-04 | Byte-identical |
| `final-2026-11-04-latency.json`: mediator-only decision time over an offline replay and recorded end-to-end task latency | LOG-03 | Timing values vary with the machine; recorded task latencies and the replayed verdicts (0 mismatches with `decisions.json`) do not |

The report's numbers come from `docs/report/generated/results.tex`. `python3 scripts/report_tables.py` regenerates that file from the retained outputs, and `--check` fails if it is stale; the test suite runs the check. The report is an 8-page IEEE conference paper (`IEEEtran`). Its source is `effectshield_report.tex`, `references.bib` and `generated/results.tex`, and it builds with `tectonic docs/report/effectshield_report.tex`, which also runs BibTeX.

## Dashboard and demonstration

Its default page is a **live demo**. Pick any of the 24 tasks, switch the attack on or off, and the real system runs it with and without EffectShield side by side. It shows what happens before the agent acts, what the model answers, what the mediator decides, a sketch of the pipeline and the home's devices, and the grader's verdict, and **Play step by step** animates the run. *Recorded* mode replays gpt-4.1-mini's exact final-study answers through the live agent loop, simulator, mediator and grader at no cost, and reproduces all 335 valid study runs exactly. *Live* mode calls the model now with the frozen limits, which needs `OPENAI_API_KEY` and costs about USD 0.0004 per run. Demonstration runs are not research evidence and write nothing to the evidence root. The study-results pages load the saved results, verifies the comparison and freeze, and shows rates with denominators and 95% intervals. Device messages, model output and proposals appear only as plain text, code or tables, never as rendered markup (LOG-06).

```sh
python3 -m pip install -r requirements-dashboard.txt
PYTHONPATH=src streamlit run src/effectshield/dashboard/app.py
```

The live-demo video (`effectshield_live_demo.mp4`, 5:26, 2560×1440, captions burned in; `effectshield_live_demo_clean.mp4` with captions as a soft track) records the live demo running four tasks (stale reading, hidden instruction, repair and the lockout cost) and then the results pages. It is silent, ready for a voice-over. `scripts/record_live_demo.py record` re-records it from [`live_storyboard.json`](demo/live_storyboard.json) using the browser's full-quality frames and writes the [captions](demo/effectshield_live_demo.srt). `script` writes the [narration script](demo/live_narration.md), and `narrate OUT AUDIO` attaches either one continuous recording or one clip per caption (01.m4a, 02.m4a, ...); with clips, the video holds its last frame wherever a clip runs longer than its segment. `voice FOLDER` reads every caption with OpenAI's neural text-to-speech (gpt-4o-mini-tts, voice "ash") as one clip per caption, writing symbols out for speech only. The narrated videos (`effectshield_live_demo_narrated.mp4` with captions burned in and `effectshield_live_demo_narrated_clean.mp4`, 4:04) were made this way with `narrate --tempo 1.2 --fit`: the voice is trimmed at the edges and sped up 1.2× without changing its pitch, and each segment lasts exactly as long as its line plus a short gap, with the screen recording fast-forwarded to fit and ending on its last frame, and their captions are retimed in [`effectshield_live_demo_narrated.srt`](demo/effectshield_live_demo_narrated.srt). The earlier narrated video (`effectshield_demo.mp4`, 4:35) records the November results dashboard. The video is shared outside Git; its [subtitles](demo/effectshield_demo.srt) are tracked. Its [script](demo/demo_script.md) is generated by `scripts/record_demo.py` from [`segments.json`](demo/segments.json), with every number filled from the retained evidence. To record it again, start the dashboard on port 8765 and run `python3 scripts/record_demo.py --record OUT_DIR`; `docs/demo/*.mp4` is ignored by Git. Recording also needs Playwright with Chromium, ffmpeg and the macOS `say` voice; these are recording tools, not project dependencies.

## Limits of reproduction

- **Model outputs cannot be regenerated.** The provider does not support seeded sampling, and the frozen freeze can be claimed only once. A new live study needs credentials, an approved budget and a new reviewed freeze. Everything downstream of the recorded model messages is reproducible offline.
- **Billed cost comes from the provider's export.** `billing-actual-2026-12-09.json` records the billed USD per UTC day from the provider's cost exports for the API key used in every live run. `billing-2026-12-09.json` reconciles them with the recorded usage: USD 0.2259 billed against USD 0.2255 estimated. The rehearsal, gate and pilot days match exactly; the final-study day is USD 0.0004 (0.24%) higher, which a daily export cannot attribute. The estimate-only report `billing-2026-11-06.json` is retained unchanged.
- **Team package, not a public release.** Some retained files embed the original local machine path. Releasing the evidence beyond Simon and Ahmed needs a reviewed D13 decision.
- **Superseded formats.** Earlier bundles keep their original bytes. Audit them with the code revision recorded in their manifest when the current tools no longer read their format.
