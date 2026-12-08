"""PDX Tracker app: one window with buttons to switch between graphs, averages and campaigns."""
import tkinter as tk
from datetime import datetime
from tkinter import ttk, simpledialog, messagebox

import matplotlib.dates as mdates
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

import json
from pathlib import Path

import themes
from archive import Archive, default_data_dir
from averages import NORMALIZE, average_curve
from graphs import HOVER_PIXELS, STATS, X_MODES
from tracker import DEFAULT_SAVE_DIR, SCAN_INTERVAL_SECONDS, scan_once


def _tooltip(ax):
    return ax.annotate("", xy=(0, 0), xytext=(12, 12), textcoords="offset points",
                       bbox=dict(boxstyle="round", fc="white", ec="gray"), fontsize=9, visible=False)


class PlotView(ttk.Frame):
    """Shared plot area with toolbar and hover readout."""

    def __init__(self, master):
        super().__init__(master)
        self.controls = ttk.Frame(self, padding=8)
        self.controls.pack(side="left", fill="y")
        right = ttk.Frame(self)
        right.pack(side="left", fill="both", expand=True)
        self.fig = Figure(figsize=(9, 6))
        self.ax = self.fig.add_subplot(111)
        self.canvas = FigureCanvasTkAgg(self.fig, master=right)
        self.toolbar = NavigationToolbar2Tk(self.canvas, right)
        self.toolbar.pack(side="top", fill="x")
        self.canvas.get_tk_widget().pack(side="top", fill="both", expand=True)
        self.canvas.mpl_connect("motion_notify_event", self._on_hover)
        self.lines = []   # (name, xs, ys) in plotted coordinates
        self.tip = None

    def _start_plot(self):
        t = themes.current()
        self.ax.clear()
        self.lines = []
        self.fig.patch.set_facecolor(t["plot_bg"])
        self.ax.set_facecolor(t["plot_bg"])
        self.ax.tick_params(colors=t["plot_fg"])
        for spine in self.ax.spines.values():
            spine.set_color(t["plot_fg"])
        self.ax.set_prop_cycle(color=t["series"])
        self.tip = _tooltip(self.ax)
        self.tip.get_bbox_patch().set_facecolor(t["plot_bg"])
        self.tip.get_bbox_patch().set_edgecolor(t["grid"])
        self.tip.set_color(t["plot_fg"])

    def _style_labels(self, title, xlabel, ylabel):
        t = themes.current()
        self.ax.set_title(title, color=t["plot_fg"])
        self.ax.set_xlabel(xlabel, color=t["plot_fg"])
        self.ax.set_ylabel(ylabel, color=t["plot_fg"])
        self.ax.grid(alpha=0.3, color=t["grid"])

    def _legend(self):
        t = themes.current()
        leg = self.ax.legend(loc="upper left", fontsize=8)
        leg.get_frame().set_facecolor(t["plot_bg"])
        leg.get_frame().set_edgecolor(t["grid"])
        for text in leg.get_texts():
            text.set_color(t["plot_fg"])

    def restyle(self):
        t = themes.current()
        self.canvas.get_tk_widget().configure(background=t["bg"])
        self.toolbar.configure(background=t["bg"])

    def _on_hover(self, event):
        if event.inaxes is not self.ax or not self.lines:
            self._hide_tip()
            return
        best = None
        for name, xs, ys, extra in self.lines:
            for i, (x, y) in enumerate(zip(xs, ys)):
                xn = mdates.date2num(x) if isinstance(x, datetime) else x
                px, py = self.ax.transData.transform((xn, y))
                d = ((px - event.x) ** 2 + (py - event.y) ** 2) ** 0.5
                if d <= HOVER_PIXELS and (best is None or d < best[0]):
                    best = (d, xn, y, name, x, extra[i] if extra else None)
        if best is None:
            self._hide_tip()
            return
        _, xn, y, name, x, extra = best
        xtext = x.strftime("%Y-%m-%d %H:%M") if isinstance(x, datetime) else (f"{x:.0f}" if isinstance(x, (int, float)) else str(x))
        lines = [name, f"x: {xtext}", f"y: {y:.3f}"]
        if extra is not None:
            lines.append(f"campaigns: {extra}")
        self.tip.xy = (xn, y)
        self.tip.set_text("\n".join(lines))
        self.tip.set_visible(True)
        self.canvas.draw_idle()

    def _hide_tip(self):
        if self.tip and self.tip.get_visible():
            self.tip.set_visible(False)
            self.canvas.draw_idle()


class GraphView(PlotView):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.stat = tk.StringVar(value="ducats")
        self.x_mode = tk.StringVar(value="year")
        self.camp_vars = {}
        ttk.Label(self.controls, text="Stat", font=("", 10, "bold")).pack(anchor="w")
        for key, label in STATS.items():
            ttk.Radiobutton(self.controls, text=label, value=key, variable=self.stat,
                            command=self.refresh).pack(anchor="w")
        ttk.Label(self.controls, text="X axis", font=("", 10, "bold")).pack(anchor="w", pady=(10, 0))
        for key, label in X_MODES.items():
            ttk.Radiobutton(self.controls, text=label, value=key, variable=self.x_mode,
                            command=self.refresh).pack(anchor="w")
        ttk.Label(self.controls, text="Campaigns", font=("", 10, "bold")).pack(anchor="w", pady=(10, 0))
        self.camp_frame = ttk.Frame(self.controls)
        self.camp_frame.pack(anchor="w", fill="x")

    def rebuild_campaigns(self):
        previous = {cid: v[0].get() for cid, v in self.camp_vars.items()}
        for w in self.camp_frame.winfo_children():
            w.destroy()
        self.camp_vars = {}
        for cid, name, tag, _ in self.app.archive.campaigns_full():
            var = tk.BooleanVar(value=previous.get(cid, True))
            self.camp_vars[cid] = (var, name, tag)
            ttk.Checkbutton(self.camp_frame, text=f"{name} ({tag})", variable=var,
                            command=self.refresh).pack(anchor="w")

    def _series(self, cid):
        if self.x_mode.get() == "year":
            return [(x, y) for x, y in self.app.archive.series(cid, self.stat.get())]
        return [(datetime.fromisoformat(ts).replace(tzinfo=None), y)
                for ts, y in self.app.archive.series_real(cid, self.stat.get())]

    def refresh(self):
        self._start_plot()
        stat = self.stat.get()
        for cid, (var, name, tag) in self.camp_vars.items():
            if not var.get():
                continue
            pts = self._series(cid)
            if not pts:
                continue
            xs, ys = zip(*pts)
            self.ax.plot(xs, ys, marker="o", markersize=4, label=f"{name} ({tag})")
            self.lines.append((f"{name} ({tag})", list(xs), list(ys), None))
        self._style_labels(STATS[stat],
                           "Game year" if self.x_mode.get() == "year" else "Real time (first seen)",
                           STATS[stat])
        if self.lines:
            self._legend()
        self.canvas.draw_idle()


class AveragesView(PlotView):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.stat = tk.StringVar(value="ducats")
        self.normalize = tk.StringVar(value="raw")
        self.camp_vars = {}
        ttk.Label(self.controls, text="Stat", font=("", 10, "bold")).pack(anchor="w")
        for key, label in STATS.items():
            ttk.Radiobutton(self.controls, text=label, value=key, variable=self.stat,
                            command=self.refresh).pack(anchor="w")
        ttk.Label(self.controls, text="Scale", font=("", 10, "bold")).pack(anchor="w", pady=(10, 0))
        for key, label in NORMALIZE.items():
            ttk.Radiobutton(self.controls, text=label, value=key, variable=self.normalize,
                            command=self.refresh).pack(anchor="w")
        ttk.Label(self.controls, text="Include in average", font=("", 10, "bold")).pack(anchor="w", pady=(10, 0))
        self.camp_frame = ttk.Frame(self.controls)
        self.camp_frame.pack(anchor="w", fill="x")

    def rebuild_campaigns(self):
        for w in self.camp_frame.winfo_children():
            w.destroy()
        self.camp_vars = {}
        for cid, name, tag, avg in self.app.archive.campaigns_full():
            var = tk.BooleanVar(value=bool(avg))
            self.camp_vars[cid] = var
            ttk.Checkbutton(self.camp_frame, text=f"{name} ({tag})", variable=var,
                            command=lambda c=cid: self._toggle(c)).pack(anchor="w")

    def _toggle(self, cid):
        self.app.archive.set_in_average(cid, self.camp_vars[cid].get())
        self.refresh()

    def refresh(self):
        self._start_plot()
        stat, norm = self.stat.get(), self.normalize.get()
        ids = [cid for cid, var in self.camp_vars.items() if var.get()]
        curve = average_curve(self.app.archive, stat, ids, norm)
        if curve:
            xs = [c[0] for c in curve]
            ys = [c[1] for c in curve]
            self.ax.plot(xs, ys, marker="o", markersize=3, label="Average")
            self.lines.append(("Average", xs, ys, [c[2] for c in curve]))
            self._legend()
        ylabel = STATS[stat] + (" per 100 years played" if norm == "per100" else "")
        self._style_labels(f"Average across campaigns: {ylabel}", "Game year", ylabel)
        self.canvas.draw_idle()


class RealTotalsView(PlotView):
    """A stat added up across campaigns, plotted against real-world time."""

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.stat = tk.StringVar(value="wars_fought")
        self.camp_vars = {}
        ttk.Label(self.controls, text="Stat", font=("", 10, "bold")).pack(anchor="w")
        for key, label in STATS.items():
            ttk.Radiobutton(self.controls, text=label, value=key, variable=self.stat,
                            command=self.refresh).pack(anchor="w")
        ttk.Label(self.controls, text="Include campaigns", font=("", 10, "bold")).pack(anchor="w", pady=(10, 0))
        self.camp_frame = ttk.Frame(self.controls)
        self.camp_frame.pack(anchor="w", fill="x")
        ttk.Label(self.controls, wraplength=220, justify="left",
                  text="Each point adds up the latest value of every selected campaign at that save. "
                       "Best for totals like wars and provinces.").pack(anchor="w", pady=(12, 0))

    def rebuild_campaigns(self):
        previous = {cid: v[0].get() for cid, v in self.camp_vars.items()}
        for w in self.camp_frame.winfo_children():
            w.destroy()
        self.camp_vars = {}
        for cid, name, tag in self.app.archive.campaigns():
            var = tk.BooleanVar(value=previous.get(cid, True))
            self.camp_vars[cid] = (var, name, tag)
            ttk.Checkbutton(self.camp_frame, text=f"{name} ({tag})", variable=var,
                            command=self.refresh).pack(anchor="w")

    def refresh(self):
        self._start_plot()
        stat = self.stat.get()
        ids = [cid for cid, (var, _, _) in self.camp_vars.items() if var.get()]
        points = self.app.archive.combined_real(stat, ids)
        if points:
            xs = [datetime.fromisoformat(ts).replace(tzinfo=None) for ts, _ in points]
            ys = [y for _, y in points]
            self.ax.plot(xs, ys, marker="o", markersize=3, label="Total")
            self.lines.append(("Total", xs, ys, None))
            self._legend()
        self._style_labels(f"{STATS[stat]}: total across campaigns",
                           "Real time (when saved)", STATS[stat])
        self.canvas.draw_idle()


class CampaignsView(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=12)
        self.app = app
        self.tree = ttk.Treeview(self, columns=("name", "tag", "id", "avg"), show="headings", selectmode="browse")
        for col, text, width in [("name", "Name", 260), ("tag", "Tag", 70), ("id", "Campaign ID", 280),
                                 ("avg", "In averages", 110)]:
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True)
        buttons = ttk.Frame(self, padding=(0, 10, 0, 0))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Rename selected", command=self.rename).pack(side="left")
        ttk.Button(buttons, text="Toggle in averages", command=self.toggle_avg).pack(side="left", padx=8)

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        for cid, name, tag, avg in self.app.archive.campaigns_full():
            self.tree.insert("", "end", iid=cid, values=(name, tag, cid, "yes" if avg else "no"))

    def _selected(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def rename(self):
        cid = self._selected()
        if not cid:
            messagebox.showinfo("PDX Tracker", "Select a campaign first.")
            return
        current = self.tree.item(cid, "values")[0]
        name = simpledialog.askstring("Rename campaign", "New name:", initialvalue=current, parent=self)
        if name and name.strip():
            self.app.archive.rename_campaign(cid, name.strip())
            self.app.refresh_all()

    def toggle_avg(self):
        cid = self._selected()
        if not cid:
            messagebox.showinfo("PDX Tracker", "Select a campaign first.")
            return
        now = self.tree.item(cid, "values")[3] == "yes"
        self.app.archive.set_in_average(cid, not now)
        self.app.refresh_all()


class MergeView(ttk.Frame):
    """Suggested merges of campaigns that look like one game, grouped by the real date they were seen."""

    def __init__(self, master, app):
        super().__init__(master, padding=12)
        self.app = app
        self.items = {}
        ttk.Label(self, text="These campaigns look like the same game at different save points. "
                             "Merge them, or mark them as different games.",
                  wraplength=900).pack(anchor="w", pady=(0, 8))
        self.tree = ttk.Treeview(self, columns=("game", "similarity", "dates"), show="tree headings",
                                 selectmode="browse")
        self.tree.heading("#0", text="Save date / merge")
        self.tree.heading("game", text="Campaigns")
        self.tree.heading("similarity", text="Province match")
        self.tree.heading("dates", text="Game dates")
        self.tree.column("#0", width=160)
        self.tree.column("game", width=340)
        self.tree.column("similarity", width=120, anchor="center")
        self.tree.column("dates", width=200)
        self.tree.pack(fill="both", expand=True)
        buttons = ttk.Frame(self, padding=(0, 10, 0, 0))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Merge", command=self.merge_selected).pack(side="left")
        ttk.Button(buttons, text="Different games", command=self.dismiss_selected).pack(side="left", padx=8)

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        self.items = {}
        groups = {}
        for c in self.app.archive.merge_candidates():
            groups.setdefault(c["real_seen"], []).append(c)
        for date, cands in groups.items():
            parent = self.tree.insert("", "end", text=date, open=True)
            for c in cands:
                iid = self.tree.insert(parent, "end", text="", values=(
                    f"{c['source_name']} ({c['source'][:8]}) → {c['target_name']} ({c['target'][:8]})",
                    f"{c['similarity'] * 100:.0f}%",
                    f"{c['source_date']} → {c['target_date']}"))
                self.items[iid] = c

    def _selected(self):
        sel = self.tree.selection()
        if not sel or sel[0] not in self.items:
            messagebox.showinfo("PDX Tracker", "Select a suggestion first.")
            return None
        return self.items[sel[0]]

    def merge_selected(self):
        c = self._selected()
        if not c:
            return
        if not messagebox.askyesno("Merge campaigns",
                                   f"Merge {c['source_name']} ({c['source'][:8]}) into "
                                   f"{c['target_name']} ({c['target'][:8]})?\n\n"
                                   "All saves from the first will be moved into the second."):
            return
        self.app.archive.merge_campaigns(c["source"], c["target"])
        self.app.refresh_all()
        self.refresh()

    def dismiss_selected(self):
        c = self._selected()
        if not c:
            return
        self.app.archive.dismiss_merge(c["source"], c["target"])
        self.refresh()


class WarsView(ttk.Frame):
    """Provinces gained and lost in each war, for one campaign."""

    def __init__(self, master, app):
        super().__init__(master, padding=12)
        self.app = app
        self.campaign_ids = []
        top = ttk.Frame(self)
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Campaign:").pack(side="left")
        self.campaign = tk.StringVar()
        self.picker = ttk.Combobox(top, textvariable=self.campaign, state="readonly", width=40)
        self.picker.pack(side="left", padx=6)
        self.picker.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        self.tree = ttk.Treeview(self, columns=("start", "end", "side", "enemies", "gained", "lost"),
                                 show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="War")
        for col, text, width in [("start", "Started", 100), ("end", "Ended", 100), ("side", "Your side", 100),
                                 ("enemies", "Enemies", 300), ("gained", "Provinces gained", 130),
                                 ("lost", "Provinces lost", 130)]:
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w")
        self.tree.column("#0", width=260)
        self.tree.pack(fill="both", expand=True)
        self.note = ttk.Label(self, wraplength=900, justify="left")
        self.note.pack(anchor="w", pady=(8, 0))

    def refresh(self):
        campaigns = self.app.archive.campaigns()
        self.campaign_ids = [c[0] for c in campaigns]
        self.picker["values"] = [f"{name} ({cid[:8]})" for cid, name, _ in campaigns]
        if not self.campaign.get() and campaigns:
            self.picker.current(0)
        idx = self.picker.current()
        self.tree.delete(*self.tree.get_children())
        if idx < 0 or idx >= len(self.campaign_ids):
            self.note.config(text="No campaigns yet.")
            return
        rows, unattributed = self.app.archive.war_breakdown(self.campaign_ids[idx])
        for r in rows:
            self.tree.insert("", "end", text=r["name"], values=(
                r["start"], r["end"] or "ongoing", r["side"], ", ".join(r["enemies"]),
                r["gained"], r["lost"]))
        if not rows:
            self.note.config(text="No wars yet. Wars appear here once a save with war records has been archived.")
        else:
            self.note.config(text=(
                f"Not linked to a war: {unattributed['gained']} gained and {unattributed['lost']} lost "
                "(changes with countries you were not at war with, or wars not in the save). "
                "Only changes between saves archived with this version are counted."))


class App(tk.Tk):
    def __init__(self, data_dir=None, save_dir=None):
        super().__init__()
        self.title("PDX Tracker")
        self.geometry("1200x720")
        self.archive = Archive(data_dir)
        self.save_dir = save_dir or DEFAULT_SAVE_DIR

        nav = ttk.Frame(self, padding=(8, 8))
        nav.pack(side="top", fill="x")
        self.container = ttk.Frame(self)
        self.container.pack(side="top", fill="both", expand=True)
        self.container.grid_rowconfigure(0, weight=1)
        self.container.grid_columnconfigure(0, weight=1)

        self.views = {
            "graphs": GraphView(self.container, self),
            "averages": AveragesView(self.container, self),
            "campaigns": CampaignsView(self.container, self),
            "merges": MergeView(self.container, self),
            "wars": WarsView(self.container, self),
            "totals": RealTotalsView(self.container, self),
        }
        for v in self.views.values():
            v.grid(row=0, column=0, sticky="nsew")

        labels = [("Campaign graphs", "graphs"), ("Averages", "averages"), ("Campaigns", "campaigns"),
                  ("Merge suggestions", "merges"), ("Wars", "wars"), ("Real-time totals", "totals")]
        for text, key in labels:
            ttk.Button(nav, text=text, command=lambda k=key: self.show(k)).pack(side="left", padx=(0, 6))
        ttk.Button(nav, text="Scan now", command=self.scan_now).pack(side="right")
        self.theme_var = tk.StringVar(value=themes.DEFAULT)
        skin = ttk.Combobox(nav, textvariable=self.theme_var, values=list(themes.THEMES),
                            state="readonly", width=10)
        skin.pack(side="right", padx=(0, 12))
        skin.bind("<<ComboboxSelected>>", lambda e: self.set_theme(self.theme_var.get()))
        ttk.Label(nav, text="Skin:").pack(side="right", padx=(0, 4))

        self.status = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.status, padding=(8, 4), relief="sunken", anchor="w").pack(side="bottom", fill="x")

        self.set_theme(self._load_settings().get("theme", themes.DEFAULT), save=False)
        self.refresh_all()
        self.show("graphs")
        self.after(SCAN_INTERVAL_SECONDS * 1000, self._auto_scan)
        self.set_status(f"Data: {data_dir or default_data_dir()}   Saves: {self.save_dir}")

    def _settings_path(self):
        return Path(self.archive.path) / "settings.json"

    def _load_settings(self):
        try:
            return json.loads(self._settings_path().read_text())
        except (OSError, ValueError):
            return {}

    def set_theme(self, name, save=True):
        if name not in themes.THEMES:
            return
        themes.set_current(name)
        self.theme_var.set(name)
        themes.apply_ttk(self, themes.current())
        for view in self.views.values():
            if hasattr(view, "restyle"):
                view.restyle()
        if save:
            settings = self._load_settings()
            settings["theme"] = name
            self._settings_path().write_text(json.dumps(settings))
            self.refresh_all()

    def set_status(self, text):
        self.status.set(text)

    def show(self, key):
        self.views[key].tkraise()

    def refresh_all(self):
        self.views["graphs"].rebuild_campaigns()
        self.views["averages"].rebuild_campaigns()
        self.views["campaigns"].refresh()
        self.views["merges"].refresh()
        self.views["wars"].refresh()
        self.views["totals"].rebuild_campaigns()
        self.views["totals"].refresh()
        self.views["graphs"].refresh()
        self.views["averages"].refresh()

    def scan_now(self):
        messages = []
        added, skipped = scan_once(self.save_dir, self.archive, log=messages.append)
        stamp = datetime.now().strftime("%H:%M:%S")
        detail = f"  Note: {messages[0]}" if messages else ""
        self.set_status(f"Last scan {stamp}: {added} new save(s), {skipped} skipped.{detail}")
        if added:
            self.refresh_all()

    def _auto_scan(self):
        self.scan_now()
        self.after(SCAN_INTERVAL_SECONDS * 1000, self._auto_scan)


if __name__ == "__main__":
    App().mainloop()
