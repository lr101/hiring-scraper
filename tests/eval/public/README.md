# Public composite evaluation set

A committed, offline evaluation set for the Radius job matcher. Everything here is **fictional**.

## Use

```bash
python -m tests.eval.run                 # public set (default)
python -m tests.eval.run --dataset private
python -m tests.eval.public.check        # validate the dataset
python -m unittest tests.test_eval_regression
```

`tests/eval/baseline.json` holds the baselines of this public set only. The private real-CV
set stays outside the repository (`data/eval/cv`, gitignored, or `RADIUS_PRIVATE_EVAL_DIR`)
with its own baseline, and the regression tests skip its gates when it is absent.

For optional absolute acceptance checks, set `RADIUS_EVAL_TARGET_MATCHERS=v3`. See the [rubric](RUBRIC.md) for grading and visibility rules. Keep translated pairs in the same split with identical grades, tags and visibility.

## Sources and independence

Job facts were written from general knowledge of how such postings read, then varied to hit
specific matcher behaviours (keyword traps, company boasts, OR alternatives, qualitative
language wording, seniority gaps, metadata-only on-site flags, sponsorship alternatives,
long clauses, and hard hide conditions). The check refuses any six-word run shared with the
private profiles, any public profile that shares more than three calendar years with a private
one, and any eight-word run shared with a private job, whenever the private set is present.
