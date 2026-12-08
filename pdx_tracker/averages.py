"""Averages window: average of one stat across campaigns at each game year."""
import sys

import matplotlib.pyplot as plt
from matplotlib.widgets import CheckButtons, RadioButtons

from archive import Archive
from graphs import STATS, HOVER_PIXELS

NORMALIZE = {"raw": "Raw values", "per100": "Per 100 years played"}
YEAR_TOLERANCE = 1.0      # a campaign counts at year X if it has a save within this many years of X
MIN_YEARS_PLAYED = 1.0    # avoids dividing by ~0 right after a campaign starts


def campaign_value_at(points, year, normalize, start_year):
    """Value of one campaign at a game year, or None if it has no nearby save."""
    if not points:
        return None
    nearest = min(points, key=lambda p: abs(p[0] - year))
    if abs(nearest[0] - year) > YEAR_TOLERANCE:
        return None
    value = nearest[1]
    if normalize == "per100":
        played = max(year - start_year, MIN_YEARS_PLAYED)
        value = value / played * 100
    return value


def average_curve(archive, stat, campaign_ids, normalize):
    """Returns sorted list of (year, average, count) using only campaigns with data."""
    data = {cid: archive.precise_series(cid, stat) for cid in campaign_ids}
    data = {cid: pts for cid, pts in data.items() if pts}
    if not data:
        return []
    starts = {cid: min(y for y, _ in pts) for cid, pts in data.items()}
    first = int(min(starts.values()))
    last = int(max(pts[-1][0] for pts in data.values()))
    curve = []
    for year in range(first, last + 1):
        vals = [campaign_value_at(pts, year, normalize, starts[cid]) for cid, pts in data.items()]
        vals = [v for v in vals if v is not None]
        if vals:
            curve.append((year, sum(vals) / len(vals), len(vals)))
    return curve


class AveragesWindow:
    def __init__(self, archive):
        self.archive = archive
        self.campaigns = archive.campaigns_full()           # (id, name, tag, in_average)
        self.included = {c[0]: bool(c[3]) for c in self.campaigns}
        self.stat = "ducats"
        self.normalize = "raw"

        self.fig, self.ax = plt.subplots(figsize=(11, 6))
        self.fig.subplots_adjust(left=0.32, bottom=0.1, right=0.97, top=0.92)
        self.tip = None

        ax_stat = self.fig.add_axes([0.01, 0.55, 0.26, 0.4])
        self.radio_stat = RadioButtons(ax_stat, list(STATS.values()), active=list(STATS).index(self.stat))
        self.radio_stat.on_clicked(self._on_stat)

        ax_norm = self.fig.add_axes([0.01, 0.36, 0.26, 0.14])
        self.radio_norm = RadioButtons(ax_norm, list(NORMALIZE.values()), active=0)
        self.radio_norm.on_clicked(self._on_norm)

        ax_camp = self.fig.add_axes([0.01, 0.08, 0.26, 0.22])
        labels = [f"{name} ({cid[:8]})" for cid, name, _, _ in self.campaigns] or ["No campaigns yet"]
        self.checks = CheckButtons(ax_camp, labels, [self.included[c[0]] for c in self.campaigns] or [False])
        self.checks.on_clicked(self._on_campaign)

        self.fig.canvas.mpl_connect("motion_notify_event", self._on_hover)
        self.draw()

    def draw(self):
        self.ax.clear()
        ids = [cid for cid, *_ in self.campaigns if self.included[cid]]
        self.curve = average_curve(self.archive, self.stat, ids, self.normalize)
        if self.curve:
            xs = [c[0] for c in self.curve]
            ys = [c[1] for c in self.curve]
            self.ax.plot(xs, ys, marker="o", markersize=3, label="Average")
            self.ax.legend(loc="upper left", fontsize=8)
        ylabel = STATS[self.stat] + (" per 100 years played" if self.normalize == "per100" else "")
        self.ax.set_title(f"Average across campaigns: {ylabel}")
        self.ax.set_xlabel("Game year")
        self.ax.set_ylabel(ylabel)
        self.ax.grid(alpha=0.3)
        self.tip = self.ax.annotate("", xy=(0, 0), xytext=(12, 12), textcoords="offset points",
                                    bbox=dict(boxstyle="round", fc="white", ec="gray"),
                                    fontsize=9, visible=False)
        self.fig.canvas.draw_idle()

    def _on_stat(self, label):
        self.stat = next(k for k, v in STATS.items() if v == label)
        self.draw()

    def _on_norm(self, label):
        self.normalize = next(k for k, v in NORMALIZE.items() if v == label)
        self.draw()

    def _on_campaign(self, label):
        idx = [t.get_text() for t in self.checks.labels].index(label)
        cid = self.campaigns[idx][0]
        self.included[cid] = not self.included[cid]
        self.archive.set_in_average(cid, self.included[cid])
        self.draw()

    def _on_hover(self, event):
        if event.inaxes is not self.ax or not self.curve:
            if self.tip and self.tip.get_visible():
                self.tip.set_visible(False)
                self.fig.canvas.draw_idle()
            return
        best = None
        for year, avg, n in self.curve:
            px, py = self.ax.transData.transform((year, avg))
            d = ((px - event.x) ** 2 + (py - event.y) ** 2) ** 0.5
            if d <= HOVER_PIXELS and (best is None or d < best[0]):
                best = (d, year, avg, n)
        if best is None:
            if self.tip.get_visible():
                self.tip.set_visible(False)
                self.fig.canvas.draw_idle()
            return
        _, year, avg, n = best
        self.tip.xy = (year, avg)
        self.tip.set_text(f"x: {year}\ny: {avg:.3f}\ncampaigns: {n}")
        self.tip.set_visible(True)
        self.fig.canvas.draw_idle()


def main():
    AveragesWindow(Archive(sys.argv[1] if len(sys.argv) > 1 else None))
    plt.show()


if __name__ == "__main__":
    main()
