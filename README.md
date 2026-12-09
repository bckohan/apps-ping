# apps-ping results

This branch holds the results of the hourly
[APPS ping](https://github.com/bckohan/apps-ping) checks. It is written by the
workflow on `main`. Don't commit to it by hand.

* `data/<processor>/<year>/<mm>.csv`: one row per check, with the columns
  `checked_at,processor,status,detail`. See the
  [main README](https://github.com/bckohan/apps-ping#results-data) for what
  they mean.
* `uptime/`: the uptime images shown in the main README.

Finished months are also published as
[releases](https://github.com/bckohan/apps-ping/releases).
