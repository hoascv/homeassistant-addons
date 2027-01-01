# Changelog

## 1.64.1

- **Fixed: logging anything while Garmin was syncing hung for five seconds and
  then failed.** SQLite takes the write lock at a connection's first write and
  holds it until commit, and the sync committed once, at the very end — so a
  single transaction spanned every HTTP call it made: seven days of wellness
  data, up to ten backfill days, the activities call, and up to eight
  heart-rate days. Python's sqlite3 allows a 5-second wait for a lock, which a
  sync comfortably outlasts, so a weigh-in or a workout saved in that window
  waited the five seconds out and raised "database is locked".
- The sync now commits between fetches — after each wellness day, each
  backfill day, the activities batch, and each heart-rate day — so the lock is
  held for a write at a time instead of for the length of a sync. Nothing about
  what it stores changes.
- A sync that fails partway now keeps the days it already fetched rather than
  relying on the error path's own commit to carry them, which is how that
  happened to work before. Every write in the sync is an idempotent upsert, so
  the next run redoes the window either way.

## 1.64.0

- **Progress photos.** A new card on Home: add a photo, tag it **front**, **side**
  or **back**, and compare any two dates side by side. The weigh-in from each
  day sits underneath, and the line below says what changed — *92 days apart ·
  +1.0 kg · −2.2 pts body fat*. One photo says nothing; two with the numbers
  attached is a measurement.
- **They never leave Home Assistant.** Unlike every other record, these are
  refused on the published API port even with a valid `api_token` — that token
  lives in another add-on's configuration so a data pipeline can read your
  training, and it is the wrong key for photographs of your body. They are also
  absent from the change feed, so neither the images nor the fact of them
  reaches the lakehouse.
- **Reading them for analysis elsewhere**: `tools/extract_photos.py` takes a
  backup and writes the images out as files beside a `manifest.json` carrying
  each one's date, angle, notes and that day's weight and body fat — so a
  script needs one file rather than a join. `--list` shows what is there
  without writing anything.
- **Worth knowing where they live.** The photos are stored in the database, so
  a backup is also the album — convenient for the above, and worth remembering
  before sending a backup anywhere. Each is capped at 1 MB for the same reason.

## 1.63.1

- **A sprawling session no longer lends its average to an exercise.** When an
  exercise's own stretch holds too few heart-rate samples, the session's reading
  stands in — which is right inside a session, and wrong when "the session" is
  two and a half hours long. Exercises chain into one session on a 90-minute
  gap, so an evening of Kegels, a gym session and more Kegels became a single
  155-minute block, and three entries borrowed its average: the same *99 avg ·
  131 max* on a Kegel at 20:29, a pull-up at 22:15 and a Kegel at 22:59 — with
  the barbell work's peak attributed to Kegels done either side of it.
- The stand-in is now only used while the session is **no longer than the gap
  that defines one**. Past that it is a chain of unrelated activity rather than
  a session, and no reading is the honest answer. Inside a real session, a thin
  window still borrows exactly as before.

## 1.63.0

- **Finishing your session now finishes the clock, and says so.** The training
  clock used to close only when *everything due that day* was ticked — which
  looked at every challenge except the one you were training. A gym session
  pinned to Monday and trained on a Saturday is not due, so it was skipped
  entirely, while two outstanding Kegels and an unticked supplement held the
  session open. You finished the thing you came to do and nothing noticed.
- It now follows **what you actually trained**: the session closes when a
  challenge you ticked at least two items of during it is finished. Whether that
  challenge was *due* today is irrelevant — you did it, which is the only claim
  being made.
- **And it is marked.** Completing the session you trained gets its own
  celebration, naming the session and how long it took: *Rebuild — Session A
  done in 54 min 💪*. Previously the only celebration big enough to notice
  required clearing every challenge due that day, which at seven live
  challenges essentially never happens.
- The two-tick threshold is what stops a one-item Plank challenge ending a
  session seconds after it begins. The duration is reported by the add-on rather
  than read from the app's own copy, which mid-session is minutes stale.

## 1.62.0

- **A new schedule: every N days after you last did it.** Pick *Every N days
  after I last did it* when a challenge is something you do on a cadence rather
  than on particular dates — a rotation of gym sessions reached whenever you
  reach the gym.
- **It exists because fixed weekdays were reporting a lie.** A session pinned to
  Monday and trained on Saturday landed on a day the challenge did not consider
  due, so the tick counted as neither a hit nor a miss — three challenges read
  **0% adherence while being trained eleven times between them**. A rolling
  schedule is anchored on your last completion, so the day you actually train is
  always a day that counts.
- **Being late moves the next one along** instead of putting you permanently out
  of step, which is what the existing *Every N days* does (it counts from the
  start date). A rolling challenge stays due until you do it, and doing it early
  still resets the clock.
- Unlike *Every N days*, an interval of **1** is allowed here: counted from the
  last completion, "again the day after" is a real cadence rather than "daily"
  spelled oddly.
- **What adherence means for one of these:** the fraction of days you were *up
  to date*, not the fraction of sessions done. A fortnight away is a fortnight
  of due days, because you were overdue on every one of them.

## 1.61.0

- **A training clock, above the challenge cards.** Press **Start training** when
  you begin and it counts upward; press **Finish** when you are done, or just
  tick the last thing due and it closes itself. The card shows your last
  session's length and your average.
- **The duration is now measured rather than guessed.** A session's length used
  to be the first exercise's tick *minus* `garmin_hr_window_minutes` — a assumed
  thirty minutes before the first thing you logged, which also meant a warm-up
  done beforehand fell outside the session entirely.
- **The same start sharpens the heart rate.** The first exercise of a session
  had nothing before it to bound its window, so it reached back by that same
  guess. It now runs from where training actually began, which both excludes
  the quiet half-hour before you started and includes the warm-up you did after.
  A start left open since the morning is ignored rather than stretching one
  window across the day.
- **A reminder for a session you walked away from.** New
  **training_reminder_enabled**: when a session is part-ticked and nothing has
  been logged for **training_reminder_idle_minutes** (default 25), it asks
  whether you are still going — *Rebuild — Session C — 4 of 7 ticked. Still
  going, or log the rest now?*
- It is deliberately hard to annoy you with: it needs a session you started, it
  needs something actually outstanding, and it speaks **once per session**, so a
  long rest produces one message rather than a stream. A session with nothing
  ticked at all is left to the existing fixed-time reminder.
- Starting a session while one is still open closes the old one rather than
  refusing. A session left open overnight is a forgotten one, and making you
  tidy it up before you can train is the wrong way round.

## 1.60.0

- **A workout's time can be corrected, and its heart rate is read again.** Every
  heart rate is read over the stretch of clock ending when you logged the
  exercise, which is right as long as you log as you finish. Tick the last
  exercise of a session an hour after leaving the gym and the window covers the
  journey home — a confident number about entirely the wrong half-hour. Editing a
  workout now offers a **Time** alongside the date.
- **Moving the time gives up the reading rather than carrying it across**, and
  resets the attempt count so the next Garmin sync treats the entry as never
  having been asked about. The toast says the reading is coming back, so a
  corrected entry does not look like one whose heart rate was deleted.
- **Correcting only the time keeps the challenge tick.** It is the same exercise
  on the same day, which is not a claim you did something else. Moving an entry
  to a different day still detaches it, exactly as before.
- A stated time is exact by definition, so it also replaces the midday
  placeholder a backfilled entry carries. A time in the future is refused:
  a window cannot be read over minutes that have not happened.

## 1.59.1

- **The change feed stops crediting your whole history to a migration.** Every
  change is recorded with who made it, and the upgrade that first added that
  column left existing rows empty — deliberately, since those changes predate
  the record. But the commit ending a migration stamps every unattributed row
  with its own name, and a column added moments earlier is empty on the entire
  table, so the lot was marked *migration*. They now read **unknown**, which is
  what they are. Only the attribution was ever wrong; no change was lost or
  altered.

## 1.59.0

- **An exercise now says how long it has been taking you.** Open an exercise's
  history — tap it in the 🏋️ Library, or **Log a set** from its row — and above
  the entries sits **Time per session**: the last eight sessions as bars, the
  latest and average, and whether it is drifting. *Taking longer — about 2.2 min
  more each session* is the sort of thing it says.
- **It is measured from your tick times**, the stretch from the previous
  exercise you logged to this one. That is the only timing this app has, and it
  works because you log as you finish — but it **includes your rest and your
  setup**, so it is not time under load. The card says so every time it shows a
  number, because a generous estimate presented bare would read as a precise one.
- **Two cases carry no measurement, and say which.** The first exercise of a
  session has nothing before it, and exercises ticked within a minute of each
  other were one act rather than two — someone tapping down a list, not resting
  and lifting again. Both are shown with the reason instead of being averaged in.
- **A trend needs three measured sessions.** A slope through two points is
  arithmetic, not evidence, and anything under a minute per session is reported
  as holding steady rather than dressed up as a drift.

## 1.58.1

- **The Sessions card stops reporting your warm-up's heart rate as the whole
  session's.** It took the first reading it found, which was correct while every
  exercise in a session shared one — and wrong the moment 1.58.0 gave each
  exercise its own, because the first one is usually the warm-up and so the
  lowest number of the session. The peak is now the highest peak in the session,
  and the average is weighted by how many samples each reading came from.

## 1.58.0

- **Ticking an exercise can now record what you actually lifted.** A ticked row
  shows two small fields — **kg** and **reps** — and what you type goes into the
  workout the tick already logged. Ticking itself is unchanged: one tap, the row
  goes green immediately, and the numbers are filled in after, while the next
  set is being loaded. Leave them empty and nothing is lost that was not already
  being lost.
- **The weight field starts at the last weight that exercise saw**, as a
  placeholder rather than a value — so a session is confirm-or-nudge instead of
  retyping the same number every week, and an untouched field never claims
  today's load was last week's.
- **The reps you did are no longer overwritten by the reps you planned.** Until
  now a tick copied the item's target, so a programme written 3×8 logged 3×8
  whatever happened on the day. The target is still what a plain tap records —
  it is the best guess available — but a different number now survives.
- **Heart rate is read per exercise instead of per session.** You log each
  exercise as you finish it, so the stretch between one tick and the next *is*
  the exercise that sat between them. A session of six exercises used to report
  one heart rate six times; it now reports six. Squat and lateral raise were
  never the same effort and the database no longer says they were.
- Three rules keep that honest: the first exercise of a session keeps the old
  rule (back by its own duration, or `garmin_hr_window_minutes`); exercises
  ticked in the same second share a window, because nothing in the data says
  which of them the preceding minutes belonged to; and no window reaches back
  further than `garmin_hr_window_minutes`, so a long gap between ticks is read
  as a break rather than a very long set.
- **Readings taken the old way are re-read, once.** The Garmin sync works back
  through your history a few days per sync and recomputes them per exercise. If
  an exercise's own stretch holds too few samples to read, the session reading
  stands in rather than the entry losing its heart rate — and each row now
  records which of the two it holds, because the two are not comparable.

## 1.57.0

- **A challenge's items can be put in the order you actually do them.** Open
  **Edit items** and each row carries **↑** and **↓**. Until now the only order
  available was the order things were added in, which is fine until you add a
  warm-up to a session you have been doing for a month and it lands underneath
  the working sets — where a card meant to be read top to bottom now lies about
  the session.
- **Reordering keeps every tick.** The alternative people were left with was
  deleting the items above and adding them back, which starts them as new items
  and takes their history with them. Moving a row changes its position and
  nothing else: the days it has already earned stay earned.
- The whole order is sent as one request, so a reorder either happens or does
  not — a connection dropped mid-move cannot leave a list nobody ordered. The
  arrows at the top and bottom of the list are shown disabled rather than
  hidden, so a row keeps its shape as it travels.
- The **Edit items** sheet opened for *all* challenges still has no arrows:
  it lists items from several challenges at once, and there is no single order
  to rearrange.

## 1.56.0

- **Sleep score is gone, rather than permanently empty.** This watch's sleep
  response carries no `sleepScores` field anywhere — not in the DTO, not at the
  top level, not on the daily summary — so the column could only ever hold
  nothing. A column that can only be empty is worse than no column: it reads as
  a metric that broke. It is dropped from `garmin_daily` on the next start, and
  the add-on no longer looks for the field.
- **The nights themselves are untouched.** Durations, stages, resting heart
  rate, stress and Body Battery all carry on exactly as before, and existing
  rows keep every one of those values across the migration.
- The Garmin diagnostic drops its four score-shaped lines and reports what the
  sleep response *does* contain, which is what it was useful for.

## 1.55.1

- **Switching a challenge to certain weekdays no longer fails to save.** The
  day row appeared with nothing selected, which is a schedule meaning "never" —
  and the only thing that said so was the save being refused afterwards, in the
  API's own words: *schedule_weekdays must name at least one day (0=Mon…6=Sun)*.
  Today starts selected now, visible before you save and one tap from anything
  else.
- Turning every day off deliberately says *Pick at least one day of the week
  for this schedule* instead, which is the same refusal in words meant for
  somebody tapping buttons.

## 1.55.0

- **A missed day can now cost you something real.** A challenge can carry a
  **forfeit** — a stake per missed day, in whatever you have agreed with
  yourself: kroner into a jar, reps owed, anything. Off by default and set per
  challenge, alongside but separate from scoring: a score is a number on a
  card, a forfeit is money you actually owe, and lumping them together would
  make one of the two a lie.
- **The same two rules as the score.** Today is never charged while it can
  still be won — the card says *20 kr if you don't finish today* — and rest
  days are free.
- **What you owe is derived; what you paid is stored.** The charge is
  recomputed from your ticks every time, so backfilling a day in History takes
  its charge back off the tab and un-ticking one puts it back. Payments are the
  only stored half, because paying is an event in the world that nothing in the
  tick record could ever imply.
- **The home card shows the tab and a Paid up button.** It records that you
  settled, since nothing in the app can see the jar — and it pays off what is
  owed at that moment rather than what the screen last said, in case a day
  settled in between.
- **The tab is allowed to go into credit.** Settle up, then backfill a day you
  were charged for, and the card says you are owed. That is what the record now
  says, and it beats quietly keeping money you no longer owe. A payment entered
  by mistake can be deleted.
- The tab opens the day you switch the forfeit on and never earlier, switching
  it off remembers where it opened, and a repeat starts a clean tab — the same
  rules the score's ledger already follows.
- Payments are in the export and the change feed as
  `challenge_forfeit_payments`, so a pipeline can watch the jar fill up.

## 1.54.0

- **Distance and floors climbed, from the same summary as steps.** Both were
  already in the payload — `totalDistanceMeters` and `floorsAscended` — so
  again there is no extra call to Garmin. Distance is stored in metres and
  floors as whole floors, with `userFloorsAscendedGoal` beside them the way the
  step goal is.
- **The ⌚ sheet gets a Distance and a Floors chart**, floors scaled against
  your floors goal. The chip row wraps now; there are more metrics than fit one
  phone-width row. The home card keeps its four tiles — it is a glance, not a
  dashboard.
- **Distance joins the metrics that mark a day incomplete**, which fills it in
  backwards across your history and, more to the point, covers the days synced
  by 1.53.0 — those have steps and would otherwise have counted as done.
- **Floors deliberately do not.** They need an altimeter, and a watch without
  one would have every day it has ever recorded marked incomplete over a number
  it is not built to produce. That is the sleep score's mistake, one sensor
  along.
- Floors descended is left where it is: the same climb seen from the other end,
  and Garmin's own goal and card only ever speak about the ascent.

## 1.53.0

- **Steps are collected now.** The diagnostic in 1.52.0 settled that this watch
  reports them — `totalSteps` and `dailyStepGoal`, in the daily summary the
  Body Battery sync was already fetching — so they cost no extra call to
  Garmin. The summary is now fetched once per day and read by both.
- **The goal is stored per day, next to the count.** Garmin's step goal is
  adaptive: it moves. Keeping only today's goal would rewrite the meaning of
  every day behind it, and the goal in force on a past day cannot be recovered
  afterwards.
- **Home shows a steps tile, and the ⌚ sheet a Steps chart** — scaled against
  your own goal rather than a round number nobody chose, so a full bar means
  the day was made. Days stored before the goal was fall back to a floor.
- **Your history fills in backwards.** Steps join the metrics that mark a day
  incomplete, because every day already stored has them empty through no fault
  of the watch — so the backfill chases them the way it chased Body Battery.
  A day Garmin genuinely has nothing for is still asked about three times and
  then left alone.
- Zero steps is stored as zero. A day the watch spent on the bedside table is a
  measurement; only an absent field means the watch said nothing.

## 1.52.0

- **Diagnostics report what the watch says about steps.** The daily user
  summary is already fetched for Body Battery, and steps would ride along in
  it for free — but only if this watch and account actually report them, which
  no amount of reading the API can settle. The diagnostic answers that
  outright: `totalSteps` and `dailyStepGoal` as parsed, every summary key
  naming itself after steps with its value, and the rest of the summary by key
  name so a field worth having that isn't called "step" — distance, floors,
  active calories — can be spotted too.
- Nothing collects steps yet. This is the check that comes first, in the same
  spirit as the Body Battery diagnostic: find out what the device answers
  before building a column that assumes it.

## 1.51.0

- **A day can be kept in advance.** *Show the days ahead* in the History sheet
  extends the grid a week forward; ticking a day there credits that day, for
  when you already know you will not be able to do it on the day itself.
- **The session is logged when you did it, not when it counts.** A tick now
  records both: `day` is the day being credited, `done_on` the day the work
  happened. The workout goes to `done_on` with a real timestamp, so the Garmin
  sync can find the heart rate behind it. Filing it under the day it counts for
  would put the entry on a day with no activity behind it and a midday
  placeholder on top — and a placeholder is never given a heart rate, by
  design. Doing the work today and ticking again on the day would have been two
  workouts for one session.
- **A day kept ahead counts for nothing until it arrives.** The streak, the
  score, the adherence figures and the seven dots all stop at today, as they
  already did. Nothing was taught to look forward; the tick simply sits there
  until the day is today, and then reads as kept.
- **The card says which coming days are already done** — *✓ Sep 9 already
  done* — because nothing else on it can: every figure stops at today, and
  without the line the session gets done twice. That day's reminder stays
  quiet too.
- Un-ticking removes the session from the day it was logged on rather than the
  day it counted for, which is what stops an orphaned workout being left behind
  on a day no further tick can reach.
- Ticking more than a month ahead is refused. There is no principled horizon —
  the limit is there to catch a mistyped year, which would otherwise park a
  completion a century out where nothing would ever show it to you again.

## 1.50.0

- **A challenge can keep a score now, and a missed day costs you.** Off by
  default and switched on per challenge: a due day you finish earns its points,
  a due day you miss deducts a penalty, and rest days are worth nothing either
  way. Both weights are yours to set — a penalty of zero makes it a pure reward
  tally, points of zero makes it a pure count of what you dropped.
- **A miss is only charged once the day is over.** Today is neither kept nor
  missed while it is still winnable; the card states the stake instead — *+10 if
  you finish today · −10 if you don't* — and the points land the moment you
  finish. Charging the day from midnight would put its penalty on the board
  before the day had a chance to earn anything, which is both wrong and the most
  discouraging possible moment to be wrong at. It is the same rule the streak and
  the statistics already follow.
- **The score is never stored.** It is recomputed from your ticks every time it
  is shown, which is the whole reason it can be *corrected*: backfill a missed
  day in History and its penalty is repaid; un-tick a day and it is charged back.
  A stored running total drifts away from the record the first time either
  happens, and then nothing on the screen can tell you which of the two is lying.
- **Switching scoring on never backdates a deficit.** The ledger opens that day.
  Turning it on for a habit you have kept for months starts you at zero rather
  than presenting a bill for days nobody was keeping score of. Switching it back
  off remembers where the ledger opened, so an accidental toggle cannot throw the
  score away.
- **The score is allowed to go negative**, and is drawn below a dashed zero line
  when it is. Flooring it at zero would make a bad fortnight and a bad quarter
  read exactly alike.
- Home shows the score, what last moved it, a sparkline of the last 30 scored
  days, and what today is worth. Trends adds it as a fourth tile and splits it
  into the days kept and the days missed — a score of 190 and "kept 24, dropped
  5" are different facts, and the second is the one you can act on.
- Repeating a scored challenge carries the settings but opens a fresh ledger on
  the new run's first day; the old run keeps its own score.
- The colours are never the only signal: every figure carries its own sign, so
  the red and green pair stays readable to someone who cannot tell them apart.

## 1.49.0

- **Twenty-one more stoic quotes**, taking the list from 16 to 37 — enough that
  the daily notification runs five weeks before it repeats rather than a
  fortnight, which is the difference between a habit and a gimmick.
- Marcus Aurelius, Seneca, Epictetus, and one each from Musonius Rufus and
  Zeno, so it does not become a Marcus Aurelius calendar.
- Every one traceable to a surviving text. The popular ones that are not are
  deliberately absent: "luck is what happens when preparation meets
  opportunity" is not Seneca, and "a gem cannot be polished without friction"
  is not anybody. A misattributed line in a daily notification is a small lie
  repeated every day.
- Tests pin the properties that matter for where these appear: no duplicates,
  short enough to survive a lock-screen notification without truncating, every
  one attributed, no single author over half the list, and the known fakes
  absent.

## 1.48.0

- **The weight projection is drawn again when the trend is not established.**
  It used to be hidden entirely, and the chart went silent about the one thing
  people open it to see. Reported twice as a missing line, which is the right
  verdict: an empty panel beside a populated one reads as broken, not careful.
- Drawn is not endorsed. The line is faint, finely dotted and labelled **If
  this holds** rather than **Projected**, inside a wide shaded band.
- **The band is what carries the doubt.** A slope smaller than its own standard
  error produces an enormous 95% band, and its size is the honest statement of
  how little the readings settle — far more informative than an absence, which
  states nothing.
- The card quotes the figure now too. A card saying "no trend to project"
  beside a chart drawing one is worse than either alone: whichever the reader
  believes, the page has lied to them once.

## 1.47.0

- **Fixed: a projection that overshot the target was clipped off the chart.**
  The panel's y-range came from the logged readings and the target alone, so a
  trend heading past the target — or away from it — was scaled outside the
  panel and cut to a stub by its own clip-path. Measured on a +0.6 kg/wk fit
  against a 105 kg target, the far end of the line landed at y = -161 in a
  panel spanning 12 to 148.
- The range now includes the projection and its band, but only by up to the
  span of the real data: a wild extrapolation would otherwise compress every
  actual reading into a flat smear, and the readings keep at least half the
  panel.
- **A panel with no projection now says why, in the panel.** The card explains
  it three lines below the chart, which is not where anybody looks — a weight
  panel with no line beside a body-fat panel that has one reads as something
  broken rather than as a judgement. It now carries a quiet "no trend yet"
  where the line would have started.
- Fixed a test that had drifted into failing: it anchored its logs to a fixed
  date while the goal was relative to today, so the two moved apart by a day
  for every day that passed and the projection eventually landed past the
  target. A test that fails on a Tuesday for no visible reason is worse than no
  test.

## 1.46.0

- **The weight and body-fat projections now state what they jointly imply**, in
  kilograms of fat and lean mass: *"Together these imply −3.4 kg fat, +2.1 kg
  lean."* Percentages are what people mis-reason about; kilograms of tissue are
  what you can check against what you know is possible.
- **And they are checked against each other.** The two trends are fitted
  independently — correct, since they are logged at different rates and fail
  separately — but nothing was verifying that the pair made sense. They can
  imply nonsense: +3.2 kg alongside a fall from 27.6 % to 16.8 % means losing
  10.3 kg of fat while adding 13.5 kg of lean, roughly seven times any rate a
  natural trainee achieves.
- When the implied lean gain exceeds about 1 kg a month, the card says so and
  says **why it is the projection at fault**, not the person: one of the two
  trends is over-reading. A generous ceiling on purpose — this exists to catch
  the arithmetically impossible, not to referee anybody's training.
- Only a fast *gain* is flagged. Losing lean mass quickly is unfortunate and
  entirely possible.
- Nothing is silently corrected. Neither fit is adjusted to make the pair agree,
  because there is no way to know which of the two is wrong — and quietly
  reshaping a number to look reasonable is worse than showing an unreasonable
  one and saying so.

## 1.45.0

- **The projection is now a cone, not a line.** A faint 95% band around the
  dashed trend, narrowest where your readings are and flaring as it
  extrapolates — which is the honest shape. On a noisy series projected four
  months from four weeks of data the band is enormous, and that is the point:
  a straight dashed line had no way of showing how little the number was worth.
- It is a confidence interval for the **trend**, not a prediction interval for
  a single future weigh-in. The narrower one is right here — the question a
  goal asks is "where is this heading", and adding the two or three kilos of
  day-to-day water movement would give a band so wide it says nothing about the
  trend at all.
- **The chart and the card now agree.** When the trend is not established the
  card already said "no trend to project yet", but the chart went on drawing a
  confident dashed line to the target date. It no longer does — and the line is
  the more persuasive of the two, so it was the one contradicting the text.
- Small samples are not given the confidence of large ones: the t value comes
  from a lookup by degrees of freedom, so four readings widen the band where
  forty would not. A table rather than a dependency — scipy would be the
  largest thing in the image, for one number.
- A band needs three readings. Through two points the line passes exactly,
  there are no residuals, and an interval would be fabricated rather than
  computed. A perfectly collinear series gives a zero-width band, which is
  correct and never happens with real readings.
- Body fat gets the same band, in its own colour.

## 1.44.0

- **Trends are now fitted over the last 28 days**, not over everything ever
  logged. A projection four months out is a claim about the current trend, and
  a fit spanning months let a long-abandoned starting point pull on an answer
  about December.
- Sparse data widens the window rather than losing the forecast: below four
  points nothing is dropped, and if 28 days does not hold four readings the
  most recent four are used whatever their age. Body fat, logged far less often
  than weight, mostly takes that path.
- The dashed projection now starts where the fit starts, rather than being drawn
  back through data it was never fitted on.
- **A new verdict: "Too early".** Shortening the window exposed something the
  longer fit was hiding — on a series with three kilos of day-to-day water
  movement and a weekly signal of about ninety grams, the *sign* of the trend
  is not established by the data. The badge would have flipped between "Behind"
  and "Off track" week to week on nothing at all.
- So the slope is now compared against its own standard error, and when it is
  smaller the card says so instead of picking a verdict: *"Weight is moving less
  than the scatter in the readings (−0.09 kg/wk over 26 days). No trend to
  project yet — keep logging."* No projected figure is quoted, deliberately —
  naming one would give a number about to change sign the authority of a
  printed forecast.
- The guard needs three readings. Through two points the line passes exactly,
  so its uncertainty is unknown rather than zero.
- Body fat gets the same treatment, and the badge is the quietest on the card:
  it is a statement about the data, not bad news about the body.
- The response carries `fit_days`, `fit_points` and `trend_unclear` so the page
  can state its basis rather than implying the trend describes the whole chart.

## 1.43.0

- **A forecast line for body fat**, under the weight one and reading the same
  way: *"Behind — body fat trending −0.33 %/wk, projected 23.6 % by target.
  Need −0.74 %/wk to reach 15 %."* The trend was already drawn on the chart;
  now it says what it means.
- Same four verdicts as the weight forecast — ahead, on track, behind, off
  track — and the same shape of advice: the required rate when behind, the
  crossing date when ahead.
- **A wider band than the weight forecast's 0.3.** Half a percentage point
  either side, because bioimpedance drifts with hydration by more than a few
  tenths across a single morning. A band tuned for kilograms would flip the
  badge on water rather than on progress.
- The required rate is measured **from the latest reading**, not from the
  fitted line — what has to happen from here, rather than from where a
  regression believes you are.
- With no body-fat target the trend is still drawn and stated, but no verdict
  is given: there is nothing to be behind. With no body-fat goal at all the
  line is hidden entirely rather than nagging under a goal nobody set.

## 1.42.0

- **Skipped meals are marked on the weight chart.** A short tick at the foot of
  the weight panel for every day with an explicit skip, so a dip in the line
  sits directly above the thing that might account for it. Hovering a tick says
  which meals.
- Drawn as a rug rather than as full-height lines: skips come in runs, and
  vertical lines through the plot would compete with the series they exist to
  explain.
- **Only explicitly skipped days are drawn.** A day nobody recorded produces no
  mark, so a gap in the rug means "not known", never "ate" — the same rule the
  rest of the meal feature follows. Reading a gap as compliance is exactly the
  inference the three-state design refuses to make.
- The card says how many marked days there are, rather than putting a legend on
  the chart: a legend under the weight panel collides with the x-axis labels
  when there is no body-fat panel below it.

## 1.41.0

- **Meal adherence.** A card on Home with a row per meal and two taps: *Ate* or
  *Skipped*. No calories, no portions, no food database — this records whether
  you ate, not what.
- **Three states, not two.** Eaten, skipped, and *nothing recorded* are kept
  distinct, and the third is never inferred as either. A day nobody logged
  contributes to neither side of any figure. The alternative — treating a
  missing row as a skip, which is how the daily challenge next door works — would
  make a fortnight's holiday the worst adherence in the history and poison
  exactly the correlation this exists to support.
- Because of that, every figure states its denominator: *2 of 3 recorded*,
  and a skip rate out of what was recorded rather than out of what was
  possible. `coverage` is reported separately so you can see how much the
  numbers are worth.
- Tapping the button that is already on **clears** the record, which is the way
  back to "not recorded" without a third button. Distinct from logging a skip:
  one says the record was a mistake, the other says the meal did not happen.
- An optional **note** per meal — "skipped lunch, long meeting" — because a run
  of skips is uninterpretable months later without one.
- Meals are configurable and free text (`meals` in the add-on options). Renaming
  or dropping one keeps its history, shown as retired rather than lost.
- `meal_logs` joins the change feed, `/api/stats` and `/api/export`, so it
  reaches the lakehouse like everything else.
- New `meals.py` rather than more of `app.py`, which is already 5,000 lines.

## 1.40.0

- **The exercise picker now puts what you actually do at the top.** Within each
  equipment group, exercises are ordered by how many times they have been
  logged, most first. An alphabet put "Arnold press" above the squat done three
  times a week; now the handful you really use rise to the top of their group.
- Everything never logged keeps its alphabetical order, and the equipment
  grouping itself is unchanged — only the order inside each group moves, so the
  list stays recognisable.
- Ordering is by **count, not recency**: a one-off yesterday does not displace
  something done every week.
- `/api/exercises` now returns `log_count` per exercise.
- The picker's cached list is invalidated after logging a set, so a set that
  changes the ranking is reflected without reloading the page.

## 1.39.1

- **The routine player went see-through once a routine started.** Its work and
  rest tints are translucent by design, but each was set as the background on
  its own, replacing the player's opaque one — so the app behind showed through
  and the two screens looked stacked. The tints are now layered over the page
  background: same colours, nothing showing through.

## 1.39.0

- **Challenge templates.** A new **Start from a template** button under the
  challenge list offers ready-made challenges. Starting one builds the whole
  thing: the challenge, its items, the routines behind them, and any exercises
  those routines need. Anything you already have — matched by name — is reused
  untouched, so a routine you have tuned keeps your steps.
- **The first template is Advanced Kegel**: a 30-day daily challenge with a
  fast-pulse warm-up (10 × 1s/1s), two endurance sets (10 × 10s hold / 10s
  rest), and a 20-round cool-down, with the technique notes attached.
- **A routine run more than once now says so.** A challenge item pointing at a
  routine reads "2 sets · 3m 20s · 10 rounds" instead of dropping the set count
  — the player counts a single run, so a two-set item that didn't mention its
  second set was hiding half the work.

## 1.38.1

- **The routine player wasn't keeping the screen awake.** The wake lock was
  requested a moment before the routine timer started, and the request declines
  when no routine is running — so it was refused every time and the screen slept
  mid-routine. It's now taken once the timer is running. Switching away from the
  page and back used to mask this by re-requesting the lock through a path that
  did hold it.

## 1.38.0

- **A stoic quote every morning at 07:00.** A new option, `stoic_quote_enabled`
  (on by default) with `stoic_quote_time`, sends one stoic line a day through
  your notify service. The quotes are walked in order rather than picked at
  random, so the same one never lands two mornings running — you see all of
  them before any repeats.
- The quote list now lives in the app rather than only in the browser, so the
  morning notification and the end-of-challenge celebration draw on one list.

## 1.37.0

- **Renamed to Goal Tracker.** The add-on name, sidebar entry, page title,
  notification titles, and log prefix now all say "Goal Tracker" — the app had
  grown well past the gym. Nothing about the install changed: the add-on slug
  is still `gym-tracker`, so your database, options, ingress URL, and the data
  pipeline keep working untouched across the update.

## 1.36.0

- **Added a Profile section** (Settings → Profile) to record the age, sex,
  and activity level set on your scale — for reference, since the app never
  reimplements a scale's own body-fat formula.
- **Added a body-fat calibration tool.** If you've changed your scale's
  activity-level setting, enter a few back-to-back readings (old setting vs.
  new) and the app computes the average offset between them, with a spread so
  you can judge how consistent it is.
- **Added a reversible bulk correction** for historical body-fat % entries
  recorded under the old setting: pick a cutoff date, apply the calibrated
  offset, and every affected entry shows its original value alongside the
  corrected one. Correction history is kept, and any correction can be
  reverted.

## 1.35.2

- **The daily-completion quote toast stays up 2x as long** — up to 14s for a
  full quote plus a streak line, instead of racing the same up-to-7s clock
  every other toast in the app uses. Scoped to that one message: `toast()`
  gained an opt-in `multiplier`, so "Set logged.", error messages, and
  everything else keep their existing, shorter timing.

## 1.35.1

- **The quote toast was gone before it could be read.** Toasts now stay up
  longer the more there is to read, instead of every message racing the same
  fixed 2.6s clock — a short one still clears quickly, a full quote gets up to
  7s.
- Fixed alongside: `APP_VERSION` in `app.py` had not been bumped with 1.35.0,
  so the app's own version endpoint still reported 1.34.0.

## 1.35.0

- **Finishing a challenge's day now leaves you with a line, not just a
  checkmark.** The toast that used to say "Day done 🎉" now carries a short
  Stoic quote — Marcus Aurelius, Seneca, Epictetus — alongside the streak,
  picked so the same one never shows twice in a row.
- **Clearing every challenge due on a given day gets a bigger moment.** When
  the last item across *all* of today's challenges gets ticked, a full-screen
  card replaces the small toast: a heavier confetti burst, a count of how much
  got done, and its own quote. It only fires on the tick that actually
  finishes the day, never on the way back down.
- Completing a routine through the ▶ player now shares this instead of its own
  separate "Done — streak" toast, so the moment is the same whether you tick
  the row by hand or count yourself through it.

## 1.34.0

- **An exercise can now be a routine, and the app counts you through it.** Give
  one steps in the 🏋️ Library — *30s jumping jacks, 15s rest, 45s plank* — set a
  round count, and press **▶** on its challenge card. The screen fills with the
  countdown, what you are doing, what is next, and a bar for the step and one for
  the whole thing. A step borrows an exercise you already have, with its name and
  picture, or is just something you type; rests need neither.
- **Finishing ticks the item and logs the workout**, with the seconds it actually
  took rather than the seconds it was designed to take. The guidance replaces the
  tap — you do not do both. Tapping the row still ticks by hand.
- **Stopping halfway logs what you did and leaves the item unticked.** The effort
  was real so it is kept; the day was not finished so nothing claims it was. It is
  logged as a manual entry on purpose: as a challenge entry a later un-tick would
  delete it, and work you genuinely did would vanish because of something you did
  afterwards.
- **A flash, a sound and a vibration** at every change, plus a countdown beep for
  the last three seconds. Each is a toggle, remembered per device. On an iPhone
  there is no vibration at all so that toggle is absent, and the ringer switch
  silences the beeps — which is why the player holds the screen awake while it
  runs.
- **The timer reads the clock rather than counting.** Look away, take a call, let
  the screen dim: coming back shows the right number immediately instead of
  however far behind the app fell — and it will not replay the beeps it missed
  while it was in the background.
- The **Tabata** button fills in 8 rounds of 20 seconds' work and 10 seconds'
  rest, which is the fastest way to see what a routine is. Every step runs
  including the last rest, so the total is always rounds × the round.
- Durations everywhere now read as *4m* rather than *240s*.
- Fixed alongside: deleting an exercise that is only used as a step in somebody's
  routine now archives it rather than hard-deleting it and leaving the step
  pointing at nothing.
- Needs `pipeline-airflow` 2.15.0, which carries the new table.

## 1.33.0

- **The challenges that owe you something today come first.** With several
  running, the ones resting today used to sit wherever they were created, and the
  card you actually opened the app to tick was the one you had to scroll for.
  Order is now: due today and unfinished, then due today and done, then resting,
  then not yet started. Stable within each group, so it does not reshuffle
  between visits.
- **A resting challenge folds its items away.** On a rest day the list is a wall
  of things you are *not* being asked to do; it now collapses to
  `3 items · nothing due today`, with the streak, the week dots and the next due
  date still on show. It only folds — a bonus session on a rest day is still
  worth ticking, so the items are one tap away, and unfolding survives the tick.

- Dropped `build.yaml` and named the base image directly in the `Dockerfile`.
  Supervisor 2026.04.0 stopped passing `BUILD_FROM` and now warns the file is
  deprecated — and an ARG that never arrives makes `FROM $BUILD_FROM` an *empty*
  base, so the next rebuild of this add-on would have failed. The file named the
  same `python:3.12-slim-bookworm` for both architectures, which one multi-arch
  tag already does.

## 1.32.2

- **Editing a challenge item's reps no longer wipes its sets.** The inline
  fields in **Edit items** each send one value, and the handler read anything
  absent as "clear it" — so changing a `3 × 40` item to 50 reps saved it as
  `50 reps`, with the sets silently gone. Duration behaved correctly already;
  sets and reps did not. Every target now keeps whatever was not sent, and an
  empty field still clears deliberately.

## 1.32.1

- **A workout's exercise can be changed when editing it.** It could not before:
  the form offered the choice and sent it, and the server quietly ignored that
  field — so picking a different exercise looked like it saved and changed
  nothing. Reported against a workout a challenge had created, but it affected
  every workout.
- Editing a **challenge-created** workout's exercise or date now detaches it
  from the challenge: it becomes an ordinary manual entry. It has to. Un-ticking
  the challenge deletes its row by item and day, so a row that was edited and
  left attached would be silently deleted later — and until then the log would
  claim a different exercise than the item it pointed at. Changing only the sets,
  reps or weight leaves it attached, because that is not a claim that it was a
  different exercise. The confirmation says which happened.
- Opening the edit form now shows the right fields for the exercise being
  edited. Selecting an exercise in script does not fire the `change` event the
  form listened for, so a timed exercise could open with a reps box, or a
  counted one without it.

## 1.32.0

- **`api_token` now actually protects the published port.** It never did. The
  docs have always said it "is the only thing protecting the API once you publish
  the port", but the token was only ever a *bypass* of the `restrict_to_user_ids`
  allowlist — and with that option at its default (empty), every endpoint
  answered an unauthenticated caller. Anyone who followed the documented advice
  and mapped a host port had `GET /api/export`, `GET /api/backup` (the entire
  database) and `POST /api/restore` open to whoever could route to it.
- The rule is now the one the docs described: a request that did not come through
  Home Assistant's ingress must carry a valid bearer token, **including when no
  `api_token` is configured** — "no credential is set" cannot mean "no check is
  needed". Refusals are `401` with a body saying what to set.
- **Ingress is unchanged.** The web UI, the sidebar panel and `restrict_to_user_ids`
  all behave exactly as before; the Supervisor has already authenticated the user.
- **If you use the Add-on Watchdog, copy this add-on's `api_token` into its
  `api_tokens` option**, or its Records column will go blank. The add-on still
  reports healthy — a 401 proves something is alive and enforcing — and the
  watchdog names the fix in its own log. Add-on Watchdog 1.10.3 recognises the
  401 for this.

## 1.31.1

- Documentation fixes. A code fence closed on the same line as the sentence that
  followed it, so that sentence rendered inside the code block.
- The dumbbell preset is "floor press", not "floor bench press".

## 1.31.0

- `/api/stats` now counts **every** table, not only the tracked ones, split into
  `counts` and `other_counts` with `total_all` alongside. Reporting a row count
  beside a whole-file size invited a division that did not hold — `change_log`
  and `app_state` take real space and appeared nowhere.
- `total` keeps its original meaning (tracked tables only), so a consumer
  written against 1.29.0 keeps its number.

## 1.30.0

- Dropped `armhf`, `armv7` and `i386` from `arch`. Supervisor now reports all
  three as deprecated; `aarch64` and `amd64` remain. If you run this on a
  32-bit ARM or x86 box, stay on 1.29.0.

## 1.29.0

- New `/api/stats`: row counts per tracked table, the database size and the
  current `max_seq`. `/api/export` already answered this, but only by
  serialising every row — megabytes to learn a dozen integers, which is no way
  to poll on a timer. The Add-on Watchdog reads it every scan.
- Counts cover the same tables as the change feed, so a number here and a
  number in the lakehouse are counting the same thing.

## 1.28.0

- **Finishing is celebrated.** Two moments, weighted differently so the frequent
  one doesn't wear out:
  - **The day** — ticking the last item sets off a short confetti burst and says
    what the streak is now. Only on the tick that completes the day, and never
    on the way back down: un-ticking is not an achievement.
  - **The challenge** — completing one that has an end date brings up the name
    and what you actually did: days completed, the rate, the longest streak.
- The end-of-challenge moment counts **the last day the moment it is finished**,
  not the following morning — finishing a 31-day challenge on the 31st should be
  congratulated while it still feels like one.
- It is also shown **once**, and is not lost if you were away. The server records
  when it was displayed rather than when the challenge ended, so a challenge that
  ran out while the app was closed is still celebrated next time you open it,
  and a reload doesn't replay it.
- Challenges that had already ended before this existed are not queued up: the
  migration marks them as already celebrated, or upgrading would have set off a
  run of them at once.
- Confetti is skipped for anyone whose system asks for reduced motion. The
  message and the numbers still appear — the celebration is the point, the
  animation is the decoration.

## 1.27.0

- **The add-on log now says whether token auth is usable.** A data pipeline that
  presents a bearer token gets the same 403 whether the token is wrong or no
  `api_token` is configured here at all — the two are indistinguishable from the
  caller's side. Startup now states which it is, with the token's length so it
  can be compared against the caller's copy. The value itself is never logged.
- `/api/debug` reports the same as `api_token_set`, `api_token_length` and
  `restrict_to_user_ids_set`.

## 1.26.0

- **Today is no longer counted as a missed day before it's over.** A challenge
  done yesterday and untouched this morning read *50% · 1 of 2 days*, with today
  already drawn as missed. The same card showed 100% at bedtime and half that at
  midnight, having done nothing wrong in between — an error that only ever ran
  in the discouraging direction, worst first thing in the morning.

  A due day that is today and unfinished is now **pending**: left out of the
  completion rate and out of each item's rate until it closes. The streak
  already worked this way; the rest of the card now agrees with it. Missing a
  day still costs, from tomorrow rather than from midnight.
- The adherence chart draws today in its own style — a dashed outline, with a
  **today** key in the legend. It is neither a miss nor a rest day: something is
  owed and there is still time, and all three now look different. The caption
  says *today still open* so the count explains itself.
- Volume is unaffected: a plank held this morning shows in the totals straight
  away, whether or not the day is finished.

## 1.25.1

- **Un-ticking something you've already done now asks first.** A challenge is a
  list you tap at speed, and clearing a tick throws away the day's credit — and
  for an exercise, the workout it logged along with any heart rate matched to
  it. The prompt says which of those applies. Ticking something still happens
  straight away.
- The same applies in the challenge history when clearing a past day.

## 1.25.0

- **Every recorded change now says who made it**: `user` for something done in
  the app, `automation` for the add-on's own background work, `migration` for an
  upgrade or one-off fix. It comes through on the change feed, so a pipeline can
  tell a figure you entered from one the software wrote.
- Changes recorded before this leave it empty rather than being guessed at.

## 1.24.0

- **Exercises can be timed rather than counted.** Each one in the 🏋️ Library
  now has a **reps / time** toggle. A timed exercise asks for a hold instead of
  repetitions everywhere: logging a set, setting a challenge target, and in the
  labels — *Plank · 1m 30s* or *3 × 45s* rather than *1×60*.
- **Plank is timed out of the box**, and an existing timed target that had to be
  written as reps is moved across on upgrade, so the number keeps meaning what
  you meant by it.
- Ticking a timed challenge item now logs the **hold**, so an auto-logged
  workout matches one you entered by hand — previously it recorded seconds in
  the reps field.
- Challenge volume counts held time alongside reps, instead of a plank
  contributing nothing.

## 1.23.2

- **Fix a token with non-ASCII characters breaking authentication.** A
  passphrase with an accent in it made every authenticated request fail with a
  server error rather than being accepted, because of how the comparison was
  done. Any characters work now.
- Documented that the token has no required length or format, with a note on
  generating a strong one — it's the only thing protecting the API if you
  publish the port.

## 1.23.1

- **The change feed's snapshot now names the column that identifies each row.**
  Without it a consumer had to guess, and guessing "the first column" is wrong:
  the JSON has its keys sorted alphabetically, so the id is rarely first. Rows
  would have been merged together on the wrong column.

## 1.23.0

- **A change feed, for loading this data somewhere else.** Every insert, update
  and delete on the tables worth analysing is recorded with a sequence number,
  so an external pipeline can ask "what changed since X?" instead of reloading
  everything. `/api/export` gives a full snapshot to start from, `/api/changes`
  the deltas after it.
- Deletes are included, which is the part a "last modified" column can't do —
  and this data deletes plenty: un-ticking a challenge item removes both the
  tick and the workout it logged.
- Reading it needs an **api_token** (Configuration tab) sent as
  `Authorization: Bearer …`, since a pipeline has no Home Assistant session.
  Optionally publish the port to reach it from outside Home Assistant.
- **Backups are now taken through SQLite's own snapshot mechanism** rather than
  streaming the file off disk, which could catch a background sync mid-write.

## 1.22.0

- **The weigh-in reminder can now run every day**, not just once a week. Set
  **weighin_reminder_weekday** to `daily` on the Configuration tab. It still
  stays quiet on any day you've already logged, and still only asks once.

## 1.21.0

- **Resting heart rate**, from Garmin, as a fourth metric in the ⌚ history
  alongside sleep, stress and Body Battery. It arrives in the same response the
  sleep data comes from, so it costs nothing extra, and past days are filled in.
- **The sleep score is no longer attempted beyond its one documented place.**
  The diagnostics settled it: some devices — including the one this was tested
  against — send no sleep score at all, anywhere in the response. Pretending
  otherwise meant re-asking Garmin about months of days for something that was
  never coming. Where a device does report one it's still read; where it
  doesn't, the field stays empty and the add-on stops asking.
- **Fix Copy in the Diagnostics panel.** The clipboard API only exists on a
  secure connection, which Home Assistant over a local address isn't — so it
  silently did nothing. It now falls back to the older copy command, and
  failing that selects the text so you can copy it yourself.

## 1.20.0

- **Diagnostics button in the ⌚ Garmin sheet.** Shows what Garmin actually
  answers for a day — the shape of it, not your data — so an empty metric can
  be worked out from evidence instead of guesswork. Previously this meant
  hand-editing a long URL.
- **Sleep score: the parser now looks inside lists too**, which it wasn't
  doing. That was a real gap — Garmin nests some of this structure in lists,
  and skipping them may be why the score was never found.
- **Days are no longer re-fetched forever over a missing sleep score.** Treating
  it as required meant every day without one counted as incomplete, so the
  backfill would keep re-asking Garmin about months of days for something some
  devices never report. If the diagnostics show the score is available, it goes
  back to being required.

## 1.19.0

- **Say when an item joined a challenge.** Each item in the items sheet now has
  an *In this challenge since* date. Days before it aren't expected to include
  that item, so adding one part-way through no longer marks every earlier day
  incomplete.
- This matters for challenges that predate the app recording when items were
  created: those items look like they were there from day one, so any day
  before you actually started doing them counts against you. Setting the date
  fixes it — and clearing the field goes back to the worked-out date, shown as
  the field's placeholder.
- The date you set wins over anything inferred, including an earlier tick.

## 1.18.1

- **Heart rates that were never really measured are now removed.** Before
  timestamps were recorded properly, an exercise filed at midday had its heart
  rate read over 11:30–12:00 — a real measurement of the wrong window. Those
  readings sit in the resting range and are indistinguishable from correct ones
  once stored, which makes them worse than no reading at all. They're cleared
  once, on upgrade; readings taken over a real window are untouched, and the
  sync was already refusing to make new ones.
- **Fix the sleep score never being recorded.** It was read from one fixed
  place in Garmin's response, which for some accounts holds nothing — so it
  came back empty every single day while sleep durations, stress and Body
  Battery all arrived fine. It's now looked for wherever Garmin puts it, falling
  back to the daily summary, and a day missing its score counts as incomplete so
  past days get filled in.
- `/api/garmin/diagnose` now reports sleep alongside Body Battery.

## 1.18.0

- **Pictures for your exercises.** Tap the thumbnail beside any exercise in the
  🏋️ Library to choose a photo; tap an existing one to replace or remove it.
  They show in the Library and beside exercise items on your challenge cards.
- Pictures are **resized in your browser** before upload (longest side 512 px,
  JPEG) — nothing large is ever sent or stored, and no image library is needed
  on the add-on side.
- They are stored **in the database, not as files**, so they ride along in a
  backup and come back on restore. A picture never leaves your Home Assistant
  instance.
- Uploads are checked by their actual bytes rather than their filename, so a
  file merely *named* `.png` can't be stored and served back.

## 1.17.0

- **Challenges can have a schedule.** As well as every day, a challenge can run
  **every N days** or on **certain days of the week** — Mon/Wed/Fri, weekdays,
  whatever you pick. Existing challenges are unchanged: they stay daily.
- Days it isn't scheduled are **rest days**. Nothing is owed, the streak
  survives them, the reminder stays quiet, and they're left out of the
  statistics. A Mon/Wed/Fri challenge kept perfectly now reads **100%** where
  it used to read 43% and nag four times a week.
- The card stays on Home on a rest day, marked **Rest day · next Wed**, with
  its items still tickable — a bonus session is recorded but can't move the
  numbers in either direction.
- Rest days are drawn as hatched gaps in the week dots and the adherence chart,
  the same way a Garmin day with no data is: nothing owed is not the same as
  nothing done.

## 1.16.0

- **Repeat a challenge.** Finished a 30-day run and want another? **Repeat this
  challenge** on its Trends card clones its items into a new challenge of the
  same length starting today, with the dates editable first. The original is
  untouched — this is a new run with its own record, not a reset.
- **Heart rate is now read over a training session, not per exercise.** Logging
  five exercises after one workout used to produce five overlapping windows
  over roughly the same period, each a slightly different answer to the same
  question. Exercises logged within 90 minutes of each other are now one
  session with one window, and every exercise in it reports that reading.
- **New Sessions card on Trends**: your last 14 days of sessions, each with the
  exercises in it, how long it ran, total reps and the session's heart rate.

## 1.15.0

- **Weight under each challenge's adherence bars.** The Trends card now draws
  your weigh-ins over exactly the days the bars cover, on the same positions,
  with the change across the period — so you can see what the scale did while
  you were (or weren't) keeping the challenge. Shown side by side, never as
  cause and effect: a handful of weigh-ins over a few weeks can't establish
  that one moved the other.
- **Items can be moved between challenges**, from the items sheet. A move ends
  the item's membership where it was and starts a fresh one in the destination,
  so the days you already ticked stay with the challenge that earned them
  rather than being dragged across. Targets and doses come with it, and the new
  item records which one it continues.

## 1.14.0

- **A weigh-in's date can be edited.** The date field in the edit form was
  being ignored — the update never touched the timestamp — so a weigh-in filed
  against the wrong day could not be corrected. Workout entries had the same
  defect in reverse: editing one that was logged today restamped it with the
  time you did the editing. Both now re-date only when the date actually
  changes, and leave the recorded time alone otherwise.
- **How far back Garmin gaps are chased is now configurable**, via
  **garmin_backfill_days** (7–730, default 60). Garmin keeps your history
  indefinitely, so raising this is how you pull in days from before the add-on
  was installed — it fills in over the following syncs, ten days at a time.
  The ⌚ sheet shows the reach it is currently using.

## 1.13.2

- **A challenge that finished on a perfect run no longer reports a streak of
  zero.** The streak was counted back from today, which for a finished
  challenge is past its end date; it is now counted from the challenge's last
  day.
- **Fix two crashes**: a non-numeric `challenge_id` on `/api/challenge/items`
  or `/api/challenge/history` returned a 500 instead of a 400.
- **Challenge volume is bounded by the challenge's own period**, like every
  other figure on the card — a finished challenge no longer keeps accruing
  reps from workouts logged after it ended.
- Challenge names are capped at 80 characters, and the heart-rate sync no
  longer re-reads the add-on options once per logged exercise.

## 1.13.1

- **Fix adding an item wiping a challenge's history.** Statistics judged every
  past day against the challenge's *current* items, so adding one today made
  every earlier day incomplete — a challenge with ten perfect days dropped from
  100% to 0%. Each day is now judged against the items that were part of the
  challenge *that day*.
  - An item added after the challenge was set up counts only from the day it
    was added. Items that were there at setup count from the start date, so a
    backdated challenge still covers the history you backfill into it.
  - Ticking an item on an earlier day says it applied then, and pulls its
    membership back to that day.
  - An **archived item keeps the days it was part of** instead of vanishing
    from the record, via a new `archived_at`. Items archived before this
    version have no archive time, so they stay excluded rather than being
    allowed to rewrite past days.
- Per-item rates are now measured over the days that item was actually part of
  the challenge (`days_member`), not over the challenge's whole run.

## 1.13.0

- **Run several challenges at once.** A challenge is now a named thing with its
  own items, its own streak and its own card on Home. Your existing items were
  moved into one called **Daily challenge**, backdated to your earliest tick so
  its statistics cover the history you already have.
- **Challenges can be time-boxed.** Give one a **start** and an optional **end
  date** — a 30-day run shows *day 12 of 30*, finishes on its own, and drops off
  Home while keeping its statistics. Leave the end date empty for an open-ended
  daily habit, which is how the existing one behaves.
- **Per-challenge statistics on Trends**: completion rate, current and longest
  streak, an adherence bar per day for the last 30 (all done / partly / missed,
  where a missed day is an empty track rather than a zero-height bar), a
  per-item breakdown showing which items you actually keep up with, and the
  volume logged through the challenge including heart rate.
- The daily reminder now names whichever challenges are still outstanding, and
  stays quiet about ones that have finished or haven't started.

## 1.12.0

- **Exercises, supplements and challenge items now record when they were
  created and last changed** (`created_at` / `updated_at`), including when they
  were archived. Rows that already existed keep both as empty: their real
  creation time was never recorded, and a made-up one would be worse.
- **Goal changes are kept.** The goal is a single row that edits overwrote, so
  changing your target left no trace it had ever been different. Every version
  is now appended to a `goal_history` table, readable at `/api/goal/history`.
  Re-saving the same numbers isn't recorded as a change.

## 1.11.0

- **Weigh-ins and workouts logged today now record the time**, not a midday
  placeholder. Both forms pre-fill today's date, and any entry carrying a date
  was stored at `T12:00:00` — so in practice *every* entry had a made-up time,
  which is no use for heart rate or for any analysis of when you train.
- **Entries filed against an earlier day still keep the midday placeholder**,
  because there's no way to know when they happened — and they're now marked as
  such with a new **`ts_exact`** column on `weight_logs` and `workout_logs`
  (`1` = the time is real, `0` = date only). Existing rows are marked on
  upgrade: everything at midday becomes `0`, anything else `1`, and the seeded
  starting weight `0` since it's a stand-in rather than a weigh-in.
- **Heart rate is no longer guessed for entries with a placeholder time.**
  Before, an entry stamped midday got a heart rate read from 11:30–12:00 — a
  real number for the wrong window. Those entries are now skipped outright
  rather than filled with something plausible but wrong.

## 1.10.0

- **Heart rate for the exercises you log.** Each logged exercise now shows the
  heart rate Garmin recorded while you were doing it — `♥ 131 avg · 141 max` —
  taken from the window ending when you logged it and running back by that
  entry's duration, or by **garmin_hr_window_minutes** (default 30) when it has
  none. You don't have to start anything on the watch: this reads Garmin's
  all-day heart rate.
- **It backfills.** If your watch hasn't uploaded yet, the exercise simply has
  no heart rate — never a zero — and later syncs fill it in, going back 21
  days. Entries are re-checked a few times and then wait for your watch to
  upload again.
- **Challenge ticks now record when you ticked them.** They were being written
  at a hardcoded midday, so there was no record of when anything was actually
  done and no window to read a heart rate from. Ticking today stores the
  moment; ticking an earlier day keeps the midday placeholder, since there's no
  way to know when it happened.

## 1.9.0

- **Trends tab.** The app now has **Home** and **Trends** tabs. The weight and
  body-fat chart, its projection and the on-track line have moved to Trends,
  leaving the Goal card on Home as the quick read: progress bars, lean mass, to
  target, days left and Log weight. The tab you were last on is remembered.

## 1.8.1

- **Fix Body Battery always reading "no data".** It was only ever read from
  Garmin's body-battery series, taking the level from a fixed column of each
  row. Accounts whose rows are laid out differently yielded nothing, so every
  Body Battery value was stored empty while sleep and stress worked fine. It is
  now read from Garmin's daily summary — the same numbers the Garmin app shows
  — and only falls back to the series if that comes up empty, honouring the
  column layout the response declares.
- **Existing days repair themselves.** The backfill used to chase only days
  with nothing stored, so days that already had sleep and stress would have
  kept their empty Body Battery forever. It now also revisits days missing a
  metric, filling them in over the next few syncs.
- **A day that synced without a metric no longer reads "not synced"** in the
  history — that wording is now only used for days your watch hasn't uploaded.
- New `/api/garmin/diagnose?day=YYYY-MM-DD` reports what each Body Battery
  source returns for a day, for when a metric goes quiet again.

## 1.8.0

- **Garmin history, and honest handling of a watch that hasn't synced.** Your
  watch only reaches Garmin when it syncs with the phone app, which can lag by
  days. Three things went wrong with that before: a day Garmin had nothing for
  was stored as a row of blanks that **overwrote data already synced**; days
  that arrived more than 7 days late were never picked up at all; and the sheet
  only showed when the *add-on* last talked to Garmin, not when the *watch*
  last uploaded.
  - Only metrics Garmin actually returns are written, so an unsynced watch can
    no longer erase history you already have.
  - Each sync now chases holes up to 60 days back (nearest first), so a
    fortnight off the charger fills in rather than being lost.
  - Days with nothing are remembered as holes instead of stored as zeros, and
    are re-checked until your watch uploads again.
- **Last 14 days in the ⌚ sheet.** Sleep, stress or Body Battery as a bar per
  day. Days with nothing are drawn as hatched gaps, not zero-length bars, and
  say which kind of gap they are: **not synced** (after your watch's last
  upload) or **no data** (a day it wasn't worn).
- **The sheet now shows when your watch last uploaded**, with a nudge when it's
  been over ~36 hours, and the home card says **As of ‹date›** when the newest
  numbers aren't from today.

## 1.7.0

- **Expand the goal chart.** A ⤢ button on the chart opens it in a near
  fullscreen sheet, with extra gridlines and dates that only fit at that size.
  Turning the phone to landscape redraws it wider. The expanded chart is drawn
  at its real pixel size rather than scaled up from the card, so the extra room
  becomes more chart instead of bigger text.

## 1.6.0

- **Body-fat forecast on the goal chart.** The chart now has a second panel
  under the weight one, plotting logged body fat with its own least-squares
  trend projected to the same goal date, plus your body-fat target line. Both
  panels share one time axis and one hover crosshair, so weight and body fat
  read together; the tooltip shows both for a weigh-in that has them. Body fat
  gets its own panel rather than a second y-axis on the weight chart, because
  kg and % have no common scale — overlaid, where the two lines cross would be
  an artifact of the scaling. The panel only appears once you've logged body
  fat, and the trend needs two readings on different days.

## 1.5.0

- **Record which scale/device a weigh-in came from.** The Log weight form now
  has a **Scale / device** field (with suggestions from devices you've used
  before, pre-filled with your most recent one). It shows on each entry in the
  weight history and is editable there — so when you later weigh in on a more
  accurate machine, you can see the difference per device and correct earlier
  readings.

## 1.4.1

- **Fix Garmin connect failing with a 502 error.** Connecting saved the login
  token through the wrong internal object (`garmin.garth`), which doesn't exist
  in the current `garminconnect` library, so every successful sign-in (and every
  2FA completion) crashed. Tokens are now persisted via the library's own client
  and detected from the correct `garmin_tokens.json` file, so connecting — and
  staying connected across restarts — works.

## 1.4.0

- **Garmin Connect integration.** Connect your Garmin account (⌚ sheet) to
  pull in **sleep**, **stress**, **Body Battery** and **activities**. Sign in
  with email/password — including a **2-factor** code step when your account
  needs it — and only the refreshing login token is stored locally under
  `/data`; your password is never saved. Data syncs automatically in the
  background (`garmin_sync_interval_hours`, default 6h) plus a **Sync now**
  button, and a new home **Garmin** card shows your latest sleep/stress/Body
  Battery and recent activities. Two new options: **garmin_auto_sync** and
  **garmin_sync_interval_hours**. This is the only feature that contacts an
  external service.

## 1.3.2

- **Instant, optimistic challenge check-off.** Ticking a challenge item now
  updates the check, streak dots and **Recent workouts** the moment you tap —
  before the server replies — then reconciles with the server (and rolls back
  with a message if the request fails). The same applies to the **History**
  grid when backfilling past days.
- **Notes in Recent workouts.** Each entry in the **Recent workouts** card now
  shows its notes when present.

## 1.3.1

- **Recent workouts updates instantly.** Ticking off an exercise in the
  daily challenge logs a workout — that entry now appears in **Recent
  workouts** straight away, instead of only after a refresh. Un-ticking
  removes it just as quickly, and the same applies when backfilling past
  days from **History**.

## 1.3.0

- **Richer supplements.** A supplement now has a structured **dosage**
  (amount + unit, e.g. 500 mg), a **quantity per serving** (e.g. 2
  capsules), a **timing** tag (morning, pre-workout, …), and a **brand /
  notes** field — instead of a single free-text dose. The dose shown in the
  challenge is built from these (e.g. "2× 500 mg"). Editing a supplement now
  uses a proper form rather than pop-up prompts.
- Existing supplements upgrade automatically: the old free-text dose is
  parsed into amount + unit where possible.
- Fixed hidden "Cancel" buttons showing when they shouldn't in some forms.

## 1.2.1

- **Backfill any past day.** The challenge **History** view now has
  **From**/**To** date pickers, so you can look back past the default two
  weeks and tick off older days — handy for importing records you kept
  elsewhere. Range is capped at about a year at a time.

## 1.2.0

- **Weight forecast.** The goal card now projects your weigh-in trend to the
  target date and tells you whether you're **on track** — a badge (On track
  / Ahead / Behind / Off track) plus the weekly rate, the projected weight,
  and, when you're heading the right way, roughly when you'll hit the
  target. The chart draws a dashed **projection** line so you can see the
  trend meet (or miss) your target line. Needs at least two weigh-ins.
- Fixed the **Date** and **Note** fields overlapping in the *Log a set*
  sheet on iPhone/Safari.

## 1.1.0

- **Editable libraries.** The 🏋️ button now opens a **Library** with two
  tabs: **Exercises** and a new **Supplements** list (Creatine, protein
  powder, …). Add, rename, and remove entries in either.
- **Structured daily challenge.** Challenge items are no longer free text —
  each one is built from your libraries: pick an **exercise** (with a
  rep/set target) or a **supplement** (with a dose). This keeps the data
  clean and links the challenge back to your libraries, so renaming an
  exercise updates it everywhere.
- **Ticking an exercise logs a workout.** Checking off an exercise
  challenge item (e.g. 40 push-ups) now also records it in your workout
  history; un-checking removes that entry.
- **Edit your history.** A new **History** view on the challenge card lets
  you tap any past day to mark items done or not — handy for backfilling or
  fixing your streak. Workout entries can now be **edited** (sets, reps,
  weight, date), not just deleted.
- Existing installs upgrade automatically: the old default items become
  typed (Creatine, Push-up ×40, Squat ×40), and any earlier free-text
  items are set aside.

## 1.0.0

- First release. Track a body-weight / body-fat goal, a library of home
  workouts with per-session logging, and an editable daily challenge —
  all from your phone through Home Assistant ingress.
- **Goal:** set a target weight, body-fat %, and date; the home screen
  shows progress bars, lean mass, days remaining, and a weight chart with
  your target line.
- **Daily challenge:** tick off each item (starts as *5 g creatine,
  40 push-ups, 40 squats*); items are editable, and a streak counts the
  days you completed everything.
- **Exercises:** a preset library grouped by equipment (bodyweight,
  pull-up bar, dumbbells) that you can extend as you buy gear, plus
  set/rep/weight logging with history.
- **Two reminders** through a Home Assistant notify service: a daily
  challenge nudge and a weekly weigh-in reminder (configurable weekday and
  time). Both are off by default and set on the Configuration tab.
- **Per-user access control** (`restrict_to_user_ids`) and **backup /
  restore** of the database, mirroring the Coop Tracker add-on.
