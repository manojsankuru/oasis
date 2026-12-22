# Cohort transcripts

Each file went through `src/experiments/redact.py` when the run finished. After the cohort ended,
the owner's home folder (`C:\Users\<name>`) was replaced by `<home>` in 27 transcripts
(338 places), where sandbox error messages had printed temporary file paths.
No other text changed, and every measure in `outputs/paper/numbers.json` was recomputed and found
identical before and after.
