# Comparing V2.1 team research with the control

This is a live comparison procedure. It reports no live results. Use the same release with
team support for both runs. Record the revision, model, Strata fingerprint, browser setup,
route settings and limits. Keep them fixed and run one arm at a time. The web and model
responses can vary between runs.

**Both commands auto-approve requests.** The eval sets approval mode to `ask` and answers
yes. Use an isolated test environment with disposable profiles, no personal accounts or
credentials, and permission to use the tasks' routes and live services. Use a fresh private
directory outside the checkout for each pair. Keep records, logs and libraries private.

The control can update `evals/strata_pin.json` on a passing run of at least three repeats
with a fingerprint and one measured model, even with a filtered task set. Use a clean,
disposable checkout for the control and keep that local change out of the team run.
The team arm never writes a pin.

From the respective checkouts, with `PRIVATE_RUN` set to the same fresh absolute directory,
run the control first and then the team arm. Keep the two Scout homes separate so learned
route notes, site profiles and API recipes cannot pass from one arm to the other. Remove
any environment overrides pointing to shared state and use equivalent fresh browser
profiles for each arm.

```sh
umask 077
mkdir "${PRIVATE_RUN:?}/home-control" "${PRIVATE_RUN:?}/home-team"
SCOUT_HOME="$PRIVATE_RUN/home-control" python -m evals.phase_tasks --phase 4 --phase-only --repeats 3 --out "${PRIVATE_RUN:?}/control"
SCOUT_HOME="$PRIVATE_RUN/home-team" python -m evals.phase_tasks --phase 4 --phase-only --repeats 3 --team --out "${PRIVATE_RUN:?}/team"
```

Compare all seven tasks in each repeat by ID, checks, status, steps and elapsed time.
Check the answering models and fingerprints match. Flag skips, partial reports and
missing repeats. Filtered runs are diagnostics. The team arm uses the same scoring and
exit status as the control. Its `results.jsonl` rows and `summary.md` label the outcome
as comparison only. A pass establishes no new gate result.

`--team` sets `state.team_mode` on each parent from the first save. It does not force the
model to call `research_subtasks`. The summary counts successful calls and failed calls
that returned parts, child records linked to those parents (including retries), and children
strictly over `SUB_STEPS`. It counts entries in parents' `state.deferred_candidates.items`
as pending leads only. A parent without a bucket has zero retained candidates.
Missing or unreadable records make the observations incomplete. Elapsed seconds sum the recorded
parent run times, which already include child work. Interrupted or missing records can
undercount activity. Without an observed fan-out the comparison cannot demonstrate a
benefit from coordination.
