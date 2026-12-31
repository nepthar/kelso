from pages.host import _plot
from timeline import HEIGHT as LANE_H
from timeline import ticks as _ticks


def _percent(share):
  return f"{share:.0%}"


def test_a_series_is_plotted_on_a_600_by_100_box():
  points = [{"t": 100, "v": 0.2}, {"t": 600, "v": 0.4}]
  plot = _plot(points, 0, 1000, _percent)
  assert plot["line"] == "60.0,80.0 360.0,60.0"
  assert plot["area"] == "60.0,100 60.0,80.0 360.0,60.0 360.0,100"
  assert plot["band"] == ""
  figures = [plot[k] for k in ("last", "low", "mean", "peak")]
  assert figures == ["40%", "20%", "30%", "40%"]
  assert _plot([], 0, 1000, _percent) is None


def test_points_that_cover_a_range_get_a_band_and_its_figures():
  points = [
    {"t": 100, "v": 0.2, "min": 0.1, "max": 0.9},
    {"t": 600, "v": 0.4, "min": 0.3, "max": 0.5},
  ]
  plot = _plot(points, 0, 1000, _percent)
  # The highs left to right, then the lows back again.
  assert plot["band"] == "60.0,10.0 360.0,50.0 360.0,70.0 60.0,90.0"
  assert (plot["low"], plot["mean"], plot["peak"]) == ("10%", "30%", "90%")


def test_a_plot_stays_in_its_box_and_one_point_runs_to_now():
  early = _plot([{"t": -50, "v": 1.5}, {"t": 500, "v": -1}], 0, 1000, _percent)
  assert early["line"] == "0.0,0.0 300.0,100.0"
  assert _plot([{"t": 500, "v": 0.5}], 0, 1000, _percent)["line"] == (
    "300.0,50.0 600.0,50.0"
  )


def _run(t, routine=False, failed=False):
  return {"t": t, "routine": routine, "failed": failed}


def test_the_lane_marks_each_column_by_what_ran_in_it():
  # 120 columns across 1200 seconds: ten seconds and five units a column.
  runs = [
    _run(5),
    _run(8, routine=True),
    _run(100, routine=True),
    _run(205, failed=True),
    *[_run(300 + i) for i in range(6)],
  ]
  plain, routine, failed, busy = _ticks(runs, 0, 1200)
  # One notable run is two fifths of the lane; a cron run beside it adds nothing.
  assert plain == ("1", LANE_H - 4, "3", 4, "")
  assert routine == ("51", LANE_H - 3, "3", 3, "routine")
  assert failed[0] == "101" and failed[4] == "failed"
  assert busy[3] == LANE_H
