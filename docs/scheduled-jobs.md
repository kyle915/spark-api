# Scheduled jobs

Google Cloud Scheduler starts Spark's scheduled jobs. GitHub used to, but it skips most of them: the ten-minute job once ran 4 times in a day instead of 144.

- `scripts/sync_cloud_scheduler.py` holds the list. `GOOGLE_JOBS` says what may run on Google, when, and in which group. `LEFT_ON_GITHUB` gives the reason for every job that may not. Run it with no arguments to see both.
- `digest/cron_google_auth.py` holds the exact settings Google may send. A job with other settings is refused, so change both files together. A test compares them.
- `digest/management/commands/check_cron_health.py` (`EXPECTED_MAX_HOURS`) says when a job counts as late. A test compares it with the plans.

Times in the plans are UTC, so a job runs an hour later on the clock in summer.

## Before the first group

1. Deploy: the live server must know a job's settings before Google sends them. Do it just after a ten-minute run (minutes 1, 11, 21 and so on), and not on a Monday morning or on the 1st. For a few minutes both versions run, and the old one does not see which messages the new one wrote down.
2. Bring the workflow files to `main` too, before January 1, 2027. GitHub starts schedules from `main` only. Until then the monthly client emails would still go out on the 1st, and the jobs the owner stopped still start. This must print nothing:

   ```
   git fetch origin && git grep -n "^    - cron:" origin/main -- .github/workflows/send-scheduled-client-reports.yml .github/workflows/monthly-executive-snapshot.yml .github/workflows/daily-retail-rollup.yml .github/workflows/sync-tenant-to-sheet-incremental.yml
   ```

   Three more retired jobs keep their schedule on `main` until all of GitHub's schedules go: `activation-autopilot`, `recap-nudges` and `daily-payment-notifications`. They still start as they do today.
3. Before `shifts`, check that quiet hours are on for the live server. This prints that one setting and must say `['true']`:

   ```
   gcloud run services describe spark-api-new --region=us-central1 --project=spark-479222 --format=json | python3 -c "import json,sys; print([e.get('value') for e in json.load(sys.stdin)['spec']['template']['spec']['containers'][0]['env'] if e['name'] == 'TEXT_QUIET_HOURS_ENABLED'])"
   ```

## Switch the jobs on

Take one group at a time, in this order. Look at the preview, create the jobs (they start paused), then start them.

| Order | Group | Who gets messages |
| --- | --- | --- |
| 1 | `first` | already on; nobody by text or email |
| 2 | `photos`, `comments`, `places`, `sheets`, `writing` | nobody |
| 3 | `shifts` | ambassadors about their own shifts, and staff |
| 4 | `staff` | Ignite staff |
| 5 | `clients` | people at a brand, on that brand's own switches |
| 6 | `health` | Ignite staff, when a job is late or failing |
| after the owner's yes | `shelf`, `monthly` | people at a brand; see [below](#two-groups-wait-for-the-owner) |

```
python3 scripts/sync_cloud_scheduler.py --group shifts                    # preview, changes nothing
python3 scripts/sync_cloud_scheduler.py --group shifts --apply            # create, paused
python3 scripts/sync_cloud_scheduler.py --group shifts --resume --apply   # start
```

Undo a group:

```
python3 scripts/sync_cloud_scheduler.py --group staff --pause --apply    # stop, keep the jobs
python3 scripts/sync_cloud_scheduler.py --group staff --delete --apply   # remove them
```

`shifts` needs one more step, because `shift-ops-tick` took over another job: see [how to go back](#the-ten-minute-job-takes-over-from-clock-links-sync).

The same can be done from GitHub, without a Google sign-in on your computer:

```
gh workflow run sync-cloud-scheduler.yml --ref develop -f group=shifts -f action=resume -f apply=true
```

After `shifts` starts, open the link in the first "are you still coming?" message in a private browser window. It must show a page about the shift, not Spark's sign-in.

A job that has never run is not reported by itself. So the day after each group starts, open System health in Spark and check that each of its jobs shows a run. For `monthly`, do that on the 2nd.

Start `health` a day after the others. It would report a job that is not running yet. First look in System health for `send-scheduled-client-reports` and `send-monthly-executive-snapshots`. The version before this one counted a practice run as a run. If one of them shows a run while `monthly` is off, staff would get an email about it every day, starting a month after that run. Delete that job's `CronRun` row in the database first. Practice runs of this version are not counted.

The version before this one kept no record of the weekly and monthly emails. So in the week this version goes live, do not start one of those jobs by hand: it could send a second copy.

### If this version is taken back

The version before this one does not read what this one wrote down, so some messages can go out a second time: the backup alerts of shifts that are under way (the old version also asks backup ambassadors by itself), and the weekly and monthly emails of the current week or month. So first pause the groups `shifts`, `staff`, `clients` and `monthly`, take the version back, and start them again just after a ten-minute run and not on a Monday or the 1st. That does not stop GitHub's schedules, which can start most of the same jobs: while they are still on, disable `shift-ops-tick.yml` and the weekly email workflows on GitHub for that time too.

## Two groups wait for the owner

- `shelf` reads shelf photos, and can email the shelf alert that a brand set up. GitHub goes on starting it until then.
- `monthly` is the monthly client report and the monthly executive snapshot. Neither has ever gone out by itself, and nobody has counted who signed up. GitHub's schedule for both is off, or it would send them for the first time on January 1, 2027. A practice run lists who would get them and sends nothing: `gh workflow run send-scheduled-client-reports.yml -f dry_run=true` and `gh workflow run monthly-executive-snapshot.yml -f dry_run=true`. The list is in Google's logs, not on GitHub; each run prints the filter that finds it. The button on GitHub does a practice run too, unless `dry_run` is set to `false`.

When `shelf` runs on Google, take the schedule out of `read-shelf-photos.yml` and set its limit in `EXPECTED_MAX_HOURS` to 16.

If the answer is no, move the job from `GOOGLE_JOBS` to `LEFT_ON_GITHUB` and take it out of the two other lists. The tests name what is left.

## The ten-minute job takes over from clock-links-sync

`shift-ops-tick` also does the work of `clock-links-sync`. Both are planned for the same minutes and share one lock, so while both are on, one of them does that work and the other passes. That is why no slot is missed:

1. Start `shifts`. `clock-links-sync` stays on.
2. Wait for one good run: this shows a time and no error code.
   `gcloud scheduler jobs describe shift-ops-tick --location=us-central1 --project=spark-479222 --format="value(lastAttemptTime,status.code)"`
3. Stop the old one: `python3 scripts/sync_cloud_scheduler.py --jobs clock-links-sync --pause --apply`

To go back, start the old one first: `--jobs clock-links-sync --resume --apply`, then `--jobs shift-ops-tick --pause --apply`. A group never starts `clock-links-sync` again; only its own name does. When `shift-ops-tick` is stopped while the old one is off, the script prints the command that starts it.

One of its steps, `no-show-alerts`, sends nothing while the phone app is off. It marks who has not checked in 45 minutes after the start, and the leaderboard and the ranking of backup ambassadors read that mark. Without it a missed shift counts as worked.

Each step of `shift-ops-tick` waits for the one before it. After eight minutes (five for the open-shift offers) it starts no new step, and `not_started` in its answer counts those it left for the next tick.

## When the mail service does not answer

Nobody can tell then whether the email went out, so the next run sends it again and the mail service keeps it from arriving twice. It remembers an email for a day.

- A reminder or a late-shift email whose words changed in between (the shift moved, the store was corrected) goes out as a new email.
- A report counts as the same one whatever it says. When its numbers changed, the mail service refuses the second copy, and staff get an error that names the report and asks them to look in Resend.
- After a day a report is not sent again. Every start of the job then fails and names the brand. Look in Resend whether the report arrived. If it did not, start the job by hand with `tenant`, `only_email` and `dry_run=false`. The job goes on failing until the next week starts.

## GitHub's schedules

They stay on as a backup until the jobs are seen working on Google, except for `monthly` and the jobs that stay off. A job that runs twice does its work once, and each message is recorded before it goes. The branch `chore/github-schedules-off` then takes the schedule lines out and keeps the start by hand.

## Jobs that stay off

The owner keeps these off: `daily-retail-rollup`, `daily-admin-digest`, `check-pilot-lifecycle`, `send-overdue-invoice-reminders`, `generate-faq-proposals`. `ai-batch-overnight` only practises, and only by hand. `sales-assist` stays on GitHub. Retired jobs are listed in [retired_workflows](retired_workflows/README.md).

## Quiet hours

`TEXT_QUIET_HOURS_ENABLED` is on for the live server (`deploy-cloud-run.yml`). From 9 PM to 8 AM where the shift is, open-shift offers and missing-recap messages wait, by text and email. An open shift that starts within three hours is still offered. Shift reminders always go out on time.
