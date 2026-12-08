"""Charts for /sq-stats: squadron score, player points and the nearby-squadron comparison.

Each function draws one PNG under /tmp and returns its path; the caller sends
and deletes it.
"""
import re
import time as time_module
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.patheffects as path_effects  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.collections import LineCollection  # noqa: E402
from matplotlib.colors import TwoSlopeNorm  # noqa: E402

# Dark mode color scheme for graphs
GRAPH_COLORS = {
    'bg': '#1e1e2e',           # Background color
    'plot_bg': '#2b2b3c',      # Plot area background
    'text': "#16c52e",         # Text color
    'grid': "#6d6d6d",         # Grid line color
    'squadron_line': "#12ed2f", # Squadron total line
}


def draw_score_chart(squadron_name: str, timestamps: list, total_scores: list):
    """Squadron total score over time.

    Returns (png path, dates as matplotlib numbers, tick positions, tick labels);
    the player chart reuses the dates and ticks.
    """
    # Create line chart with dark mode
    fig, ax = plt.subplots(figsize=(12, 6), facecolor=GRAPH_COLORS['bg'])
    ax.set_facecolor(GRAPH_COLORS['plot_bg'])

    # Convert timestamps to datetime objects for better formatting
    dates = [datetime.fromtimestamp(ts) for ts in timestamps]
    # Convert to matplotlib numeric format for type compatibility
    dates_numeric = [mdates.date2num(d) for d in dates]

    # Plot squadron total with dark mode color
    ax.plot(dates_numeric, total_scores, marker='o', linestyle='-', linewidth=2.5, markersize=5, color=GRAPH_COLORS['squadron_line'])

    # Formatting with dark mode colors
    ax.set_xlabel('Time', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_ylabel('Total Squadron Score', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_title(f'{squadron_name}', fontsize=14, fontweight='bold', color=GRAPH_COLORS['text'])
    ax.grid(True, alpha=0.2, color=GRAPH_COLORS['grid'])
    ax.tick_params(colors=GRAPH_COLORS['text'])
    ax.spines['bottom'].set_color(GRAPH_COLORS['text'])
    ax.spines['top'].set_color(GRAPH_COLORS['text'])
    ax.spines['left'].set_color(GRAPH_COLORS['text'])
    ax.spines['right'].set_color(GRAPH_COLORS['text'])

    # Add padding to y-axis to prevent annotation clipping
    y_min, y_max = ax.get_ylim()
    y_range = y_max - y_min
    ax.set_ylim(y_min, y_max + y_range * 0.15)  # Add 15% padding to top for arrow annotations

    # Determine timeslot region by hour: NA ~01:00-07:00, EU ~14:00-22:00
    def get_timeslot_region(dt):
        """Return 'NA' or 'EU' region label based on UTC hour, or None if outside SQB hours."""
        if 0 <= dt.hour <= 9:
            return 'NA'
        elif dt.hour >= 13:
            return 'EU'
        return None

    # Only show ticks where the score changed, with one label per timeslot
    # A timeslot instance is identified by (date, region) e.g. ("02/15", "EU")
    # The label goes on the first change within that timeslot
    filtered_ticks = []   # date_num values for tick placement
    filtered_labels = []  # label strings ('' for unlabeled ticks)
    filtered_scores = []  # scores at each filtered tick (for annotations)
    labeled_timeslots = set()

    for i, (dt, date_num, score) in enumerate(zip(dates, dates_numeric, total_scores)):
        # Always include the first data point as a tick
        if i == 0:
            region = get_timeslot_region(dt)
            if region:
                date_str = dt.strftime('%m/%d')
                filtered_ticks.append(date_num)
                filtered_labels.append(f'{date_str} {region}')
                filtered_scores.append(score)
                labeled_timeslots.add((dt.strftime('%Y-%m-%d'), region))
            else:
                filtered_ticks.append(date_num)
                filtered_labels.append('')
                filtered_scores.append(score)
            continue

        # Skip points where the score didn't change
        if score == total_scores[i - 1]:
            continue

        filtered_ticks.append(date_num)
        filtered_scores.append(score)

        # Check if this timeslot instance needs a label
        region = get_timeslot_region(dt)
        if region:
            timeslot_key = (dt.strftime('%Y-%m-%d'), region)
            if timeslot_key not in labeled_timeslots:
                date_str = dt.strftime('%m/%d')
                filtered_labels.append(f'{date_str} {region}')
                labeled_timeslots.add(timeslot_key)
            else:
                filtered_labels.append('')
        else:
            filtered_labels.append('')

    # Set x-axis ticks to only show where changes occurred
    ax.set_xticks(filtered_ticks)
    ax.set_xticklabels(filtered_labels, rotation=45, ha='right', color=GRAPH_COLORS['text'])

    # Add score annotations on labeled tick points (first change per timeslot)
    # Skip annotations that would overlap with any previously placed annotation
    labeled_annotations = [(tick, score) for tick, label, score in
                           zip(filtered_ticks, filtered_labels, filtered_scores)
                           if label]  # Only annotate points that have a visible label

    if labeled_annotations:
        # Convert axis limits to figure out data-per-pixel ratios
        x_range = ax.get_xlim()[1] - ax.get_xlim()[0]
        y_range_axis = ax.get_ylim()[1] - ax.get_ylim()[0]
        fig_width, fig_height = fig.get_size_inches()
        dpi = fig.dpi
        # Approximate text box size in data coords (font 11 ~ 15px height, ~60px width)
        text_h = y_range_axis * 40 / (fig_height * dpi)
        text_w = x_range * 80 / (fig_width * dpi)

        placed = []  # list of (text_x, text_y) in data coords for placed annotations

        for ann_idx, (date_num, score) in enumerate(labeled_annotations):
            # First annotation goes upper-right to avoid clipping against y-axis
            if ann_idx == 0:
                x_offset, y_offset, h_align = 20, 30, 'left'
            else:
                x_offset, y_offset, h_align = -20, 30, 'right'

            # Approximate where the text will land in data coords
            text_x = date_num + (x_range * x_offset / (fig_width * dpi))
            text_y = score + (y_range_axis * y_offset / (fig_height * dpi))

            # Check if this would overlap with any previously placed annotation
            too_close = False
            for px, py in placed:
                if abs(text_x - px) < text_w and abs(text_y - py) < text_h:
                    too_close = True
                    break

            if too_close:
                continue

            ax.annotate(f'{score:,}',
                       xy=(float(date_num), float(score)),
                       xytext=(x_offset, y_offset),
                       textcoords='offset points',
                       ha=h_align,
                       fontsize=11,
                       fontweight='bold',
                       color=GRAPH_COLORS['text'],
                       alpha=1.0,
                       zorder=10,
                       arrowprops=dict(
                           arrowstyle='->',
                           color=GRAPH_COLORS['text'],
                           alpha=0.9,
                           lw=1.5
                       ))
            placed.append((text_x, text_y))

    plt.tight_layout()

    # Save to temporary file
    temp_path = Path(f"/tmp/sq_stats_{squadron_name.replace(' ', '_')}_{int(time_module.time())}.png")
    plt.savefig(temp_path, dpi=150, bbox_inches='tight', facecolor=GRAPH_COLORS['bg'])
    plt.close(fig)
    return temp_path, dates_numeric, filtered_ticks, filtered_labels


def draw_player_chart(squadron_name: str, player_data: dict, dates_numeric: list,
                      filtered_ticks: list, filtered_labels: list, refined: bool) -> Path:
    """Every player's points over time, each segment colored by its change.

    `refined` (a picked subset of players) labels lines that sit closer together.
    """
    # Create player stats chart with dark mode
    fig, ax = plt.subplots(figsize=(16, 8), facecolor=GRAPH_COLORS['bg'])
    ax.set_facecolor(GRAPH_COLORS['plot_bg'])

    # Collect all point changes to determine color scale range
    all_changes = []
    for uid, p_data in player_data.items():
        points = p_data["points"]
        if len(points) == len(dates_numeric) and len(points) > 1:
            for i in range(1, len(points)):
                change = points[i] - points[i-1]
                all_changes.append(change)

    # Determine color scale bounds using percentiles to avoid extreme outliers
    if all_changes:
        # Use 5th and 95th percentiles to avoid outliers dominating the scale
        p5 = float(np.percentile(all_changes, 5))
        p95 = float(np.percentile(all_changes, 95))

        # Ensure we have negative and positive bounds for diverging colormap
        # But don't force them to be symmetric - use actual data distribution
        vmin = float(min(p5, -abs(p95) * 0.1)) if p5 >= 0 else p5  # Allow negative even if all gains
        vmax = float(max(p95, abs(p5) * 0.1)) if p95 <= 0 else p95  # Allow positive even if all losses

        # TwoSlopeNorm requires vmin < vcenter(0) < vmax strictly
        # When all changes are 0, both vmin and vmax become 0, causing ValueError
        if vmin >= 0:
            vmin = -1.0
        if vmax <= 0:
            vmax = 1.0
    else:
        vmin, vmax = -1.0, 1.0

    # Create colormap: Red for decreases, Yellow for neutral, Green for increases
    # Use TwoSlopeNorm to ensure 0 is always at the center (yellow)
    cmap = matplotlib.colormaps['RdYlGn']
    norm = TwoSlopeNorm(vmin=vmin, vcenter=0.0, vmax=vmax)

    # Collect endpoint positions for smart labeling
    endpoints = []
    for uid, p_data in player_data.items():
        points = p_data["points"]
        if len(points) == len(dates_numeric) and len(points) > 1:
            # Create line segments with colors based on point change
            segments = []
            colors = []

            for i in range(len(points) - 1):
                # Create segment from point i to point i+1
                segment = [(dates_numeric[i], points[i]),
                          (dates_numeric[i+1], points[i+1])]
                segments.append(segment)

                # Calculate change and map to color
                change = points[i+1] - points[i]
                color = cmap(norm(change))
                colors.append(color)

            # Create and add LineCollection
            lc = LineCollection(segments, colors=colors, linewidths=1.5, alpha=0.7)
            ax.add_collection(cast(Any, lc))

            # Clean special characters from nickname (keep ASCII, Cyrillic, Chinese/CJK, spaces, underscores, hyphens)
            clean_nick = re.sub(r'[^a-zA-Z0-9\u0400-\u04FF\u4E00-\u9FFF\s_-]', '', p_data["nick"])
            # Use average color for endpoint label (based on overall trend)
            avg_change = (points[-1] - points[0]) / (len(points) - 1) if len(points) > 1 else 0
            avg_color = cmap(norm(avg_change))
            endpoints.append((points[-1], clean_nick, avg_color))

    # Sort endpoints by Y position
    endpoints.sort(key=lambda x: x[0])

    # Set axis limits based on data (LineCollection doesn't auto-scale)
    if dates_numeric and endpoints:
        all_y_values = []
        for uid, p_data in player_data.items():
            if len(p_data["points"]) == len(dates_numeric):
                all_y_values.extend(p_data["points"])

        if all_y_values:
            ax.set_xlim(min(dates_numeric), max(dates_numeric))
            ax.set_ylim(min(all_y_values) - 50, max(all_y_values) + 50)

    # Extend x-axis to make room for labels on the right
    x_min, x_max = ax.get_xlim()
    x_range = x_max - x_min
    ax.set_xlim(x_min, x_max + x_range * 0.08)  # Add 8% padding to right

    # Set minimum separation based on whether this is a refined view or all players
    # Non-refined (all players): 50 points minimum separation
    # Refined (filtered players): 25 points minimum separation
    min_separation = 25 if refined else 50

    # Only label players with enough vertical separation
    last_labeled_y = None
    for y_pos, nick, color in endpoints:
        if last_labeled_y is None or abs(y_pos - last_labeled_y) >= min_separation:
            ax.annotate(nick,
                       xy=(dates_numeric[-1], y_pos),
                       xytext=(5, 0),
                       textcoords='offset points',
                       fontsize=7,
                       color=GRAPH_COLORS['text'],
                       va='center',
                       alpha=0.9)
            last_labeled_y = y_pos

    # Formatting with dark mode colors
    ax.set_xlabel('Time', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_ylabel('Player Points', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_title(f'{squadron_name}', fontsize=14, fontweight='bold', color=GRAPH_COLORS['text'])
    ax.grid(True, alpha=0.2, color=GRAPH_COLORS['grid'])
    ax.tick_params(colors=GRAPH_COLORS['text'])
    ax.spines['bottom'].set_color(GRAPH_COLORS['text'])
    ax.spines['top'].set_color(GRAPH_COLORS['text'])
    ax.spines['left'].set_color(GRAPH_COLORS['text'])
    ax.spines['right'].set_color(GRAPH_COLORS['text'])

    # Set x-axis ticks to only show where changes occurred
    ax.set_xticks(filtered_ticks)
    ax.set_xticklabels(filtered_labels, rotation=45, ha='right', color=GRAPH_COLORS['text'])

    plt.tight_layout()

    # Save to temporary file
    temp_path = Path(f"/tmp/sq_stats_players_{squadron_name.replace(' ', '_')}_{int(time_module.time())}.png")
    plt.savefig(temp_path, dpi=150, bbox_inches='tight', facecolor=GRAPH_COLORS['bg'])
    plt.close(fig)
    return temp_path


def draw_comparison_chart(squadron_name: str, squadron_histories: dict) -> Path:
    """Total score of the squadron and its leaderboard neighbours, marking overtakes."""
    # Create comparison chart with dark mode
    fig, ax = plt.subplots(figsize=(16, 10), facecolor=GRAPH_COLORS['bg'])
    ax.set_facecolor(GRAPH_COLORS['plot_bg'])

    # Convert timestamps to datetime for formatting

    # Find squadrons that have overtaken ours (their score crossed above ours at some point)
    overtaking_squadrons = set()
    our_data_pre = next((data for ln, data in squadron_histories.items()
                         if ln.lower() == squadron_name.lower()), None)
    if our_data_pre:
        our_dates_numeric_pre = [mdates.date2num(datetime.fromtimestamp(ts)) for ts in our_data_pre["timestamps"]]
        our_scores_pre = our_data_pre["scores"]
        for long_name, data in squadron_histories.items():
            if long_name.lower() == squadron_name.lower():
                continue
            other_dates = [mdates.date2num(datetime.fromtimestamp(ts)) for ts in data["timestamps"]]
            other_scores = data["scores"]
            common_times = sorted(set(our_dates_numeric_pre) & set(other_dates))
            if len(common_times) < 2:
                continue
            our_at_common = [our_scores_pre[our_dates_numeric_pre.index(t)] for t in common_times]
            other_at_common = [other_scores[other_dates.index(t)] for t in common_times]
            for i in range(1, len(common_times)):
                diff_prev = our_at_common[i-1] - other_at_common[i-1]
                diff_curr = our_at_common[i] - other_at_common[i]
                if diff_prev * diff_curr < 0 and diff_curr < 0:  # other crossed above us
                    overtaking_squadrons.add(long_name)
                    break

    # Assign colors: our squadron = green, overtakers = red, rest = grey
    grey_shades = ['#888888', '#999999', '#aaaaaa', '#777777', '#bbbbbb',
                   '#666666', '#cccccc', '#555555', '#dddddd', '#444444']
    grey_idx = 0

    # Store our squadron's data for crossover detection
    our_dates_numeric = None
    our_scores = None

    endpoints = []
    for long_name, data in squadron_histories.items():
        dates = [datetime.fromtimestamp(ts) for ts in data["timestamps"]]
        dates_numeric = [mdates.date2num(d) for d in dates]
        scores = data["scores"]

        is_ours = long_name.lower() == squadron_name.lower()
        has_overtaken = long_name in overtaking_squadrons

        if is_ours:
            color = GRAPH_COLORS['squadron_line']
            linewidth = 3.5
            alpha = 1.0
            zorder = 100
            marker = 'o'
            our_dates_numeric = dates_numeric
            our_scores = scores
        elif has_overtaken:
            color = '#e84040'
            linewidth = 2.5
            alpha = 0.9
            zorder = 50
            marker = None
        else:
            color = grey_shades[grey_idx % len(grey_shades)]
            grey_idx += 1
            linewidth = 1.2
            alpha = 0.4
            zorder = 1
            marker = None

        ax.plot(dates_numeric, scores,
               marker=marker,
               linestyle='-',
               linewidth=linewidth,
               markersize=4,
               color=color,
               alpha=alpha,
               zorder=zorder)

        # Store endpoint for labeling
        display_name = data["short_name"] if data["short_name"] else long_name[:15]
        if is_ours:
            display_name = f"★ {display_name}"
        endpoints.append((scores[-1], display_name, color, data["position"], is_ours, has_overtaken))

    # Detect and highlight crossover points (where our squadron crosses another)
    if our_dates_numeric and our_scores:
        for long_name, data in squadron_histories.items():
            if long_name.lower() == squadron_name.lower():
                continue
            other_dates = [mdates.date2num(datetime.fromtimestamp(ts)) for ts in data["timestamps"]]
            other_scores = data["scores"]

            # Interpolate both to common timestamps for comparison
            common_times = sorted(set(our_dates_numeric) & set(other_dates))
            if len(common_times) < 2:
                continue

            our_at_common = [our_scores[our_dates_numeric.index(t)] for t in common_times]
            other_at_common = [other_scores[other_dates.index(t)] for t in common_times]

            # Find crossover points (sign change in difference)
            for i in range(1, len(common_times)):
                diff_prev = our_at_common[i-1] - other_at_common[i-1]
                diff_curr = our_at_common[i] - other_at_common[i]
                if diff_prev * diff_curr < 0:  # sign changed = crossover
                    cross_x = common_times[i]
                    cross_y = our_at_common[i]
                    # Green if we crossed above them, red if we fell below
                    cross_color = GRAPH_COLORS['squadron_line'] if diff_curr > 0 else '#e84040'
                    ax.plot(cross_x, cross_y, marker='X', markersize=14,
                           color=cross_color, zorder=200, markeredgecolor='#000000',
                           markeredgewidth=1.5)

    # Sort endpoints by Y position for labeling
    endpoints.sort(key=lambda x: x[0])

    # Extend x-axis to make room for labels
    if endpoints:
        x_min, x_max = ax.get_xlim()
        x_range = x_max - x_min
        ax.set_xlim(x_min, x_max + x_range * 0.12)

        # Label squadrons with smart spacing
        last_labeled_y = None
        min_separation = (max(e[0] for e in endpoints) - min(e[0] for e in endpoints)) / 30
        for y_pos, name, color, position, is_ours, has_overtaken in endpoints:
            if last_labeled_y is None or abs(y_pos - last_labeled_y) >= min_separation:
                label_color = color if (is_ours or has_overtaken) else GRAPH_COLORS['text']
                ax.annotate(f"#{position+1} {name}",
                           xy=(x_max, y_pos),
                           xytext=(5, 0),
                           textcoords='offset points',
                           fontsize=9,
                           color=label_color,
                           va='center',
                           alpha=1.0 if (is_ours or has_overtaken) else 0.6,
                           fontweight='bold' if (is_ours or has_overtaken) else 'normal')
                last_labeled_y = y_pos

    # Formatting with dark mode colors
    ax.set_xlabel('Time', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_ylabel('Total Squadron Score', fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_title('Leaderboard Comparison (±5 positions)', fontsize=14, fontweight='bold', color=GRAPH_COLORS['text'])
    ax.grid(True, alpha=0.2, color=GRAPH_COLORS['grid'])
    ax.tick_params(colors=GRAPH_COLORS['text'])
    ax.spines['bottom'].set_color(GRAPH_COLORS['text'])
    ax.spines['top'].set_color(GRAPH_COLORS['text'])
    ax.spines['left'].set_color(GRAPH_COLORS['text'])
    ax.spines['right'].set_color(GRAPH_COLORS['text'])

    # Format x-axis with dates
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%m/%d'))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator())
    plt.setp(ax.xaxis.get_majorticklabels(), rotation=45, ha='right', color=GRAPH_COLORS['text'])

    plt.tight_layout()

    # Save to temporary file
    temp_path = Path(f"/tmp/sq_comparison_{squadron_name.replace(' ', '_')}_{int(time_module.time())}.png")
    plt.savefig(temp_path, dpi=150, bbox_inches='tight', facecolor=GRAPH_COLORS['bg'])
    plt.close(fig)
    return temp_path


# Roster composition colours (separate from the line-chart palette).
ROSTER_COLORS = {
    'core':   '#5cb85c',  # green: top WR slice and at least the median games
    'active': '#f0ad4e',  # amber: the next WR slice, relaxed activity floor
    'weak':   '#d9534f',  # red: everyone else
}


def draw_roster_chart(squadron_name: str, blocks: dict, labels: dict) -> Path:
    """One bar per member, height = WR %, in core, active and weak blocks.

    `blocks` is what /sq-info-graph's _roster_blocks returns; `labels` holds
    the translated texts (`header(block, count, average WR)` gives a block's
    heading). Returns the PNG path; the caller deletes it.
    """
    core, active, weak = blocks["core"], blocks["active"], blocks["weak"]
    core_wr_threshold, active_wr_threshold = blocks["core_wr"], blocks["active_wr"]
    ordered = core + active + weak
    n = len(ordered)

    fig, ax = plt.subplots(figsize=(16, 8), facecolor=GRAPH_COLORS['bg'])
    ax.set_facecolor(GRAPH_COLORS['plot_bg'])

    x_positions = list(range(n))
    heights = [r["wr"] for r in ordered]
    colors = (
        [ROSTER_COLORS['core']] * len(core)
        + [ROSTER_COLORS['active']] * len(active)
        + [ROSTER_COLORS['weak']] * len(weak)
    )

    if n > 0:
        # Faint ghost stubs first so 0-WR / 0-game members are still visible as
        # an occupied slot rather than invisible empty space. Drawn under the
        # real WR bars.
        ghost_height = 2.5
        ax.bar(
            x_positions,
            [ghost_height] * n,
            width=1.0,
            color='#3a3a48',
            edgecolor=GRAPH_COLORS['bg'],
            linewidth=0.5,
            align='center',
            zorder=1,
        )
        ax.bar(
            x_positions,
            heights,
            width=1.0,
            color=colors,
            edgecolor=GRAPH_COLORS['bg'],
            linewidth=0.5,
            align='center',
            zorder=2,
        )

        # Per-bar vertical labels: "{nick} · {games}g" rotated 90°, drawn inside
        # the coloured portion when there's room, or above the bar otherwise.
        # Black text with a thin white halo keeps it readable on both green and
        # red fills.
        for i, r in enumerate(ordered):
            label = f"{r['nick']} · {r['games']}g"
            # Truncate to keep extreme nicks from overflowing the plot top.
            if len(label) > 28:
                label = label[:27] + "…"
            wr_val = r["wr"]
            if wr_val >= 12:
                y_text = wr_val / 2.0
                color = '#0b0b0b'
                va = 'center'
            else:
                # Stack label above bar (or above the ghost stub for 0-game members).
                y_text = max(wr_val, ghost_height) + 1.5
                color = GRAPH_COLORS['text']
                va = 'bottom'
            txt = ax.text(
                i, y_text, label,
                rotation=90, ha='center', va=va,
                fontsize=6, color=color, alpha=0.95,
                clip_on=True,
                zorder=3,
            )
            txt.set_path_effects([
                path_effects.withStroke(linewidth=1.2, foreground='#ffffff' if color == '#0b0b0b' else '#000000'),
            ])

    # 50% WR reference line (absolute "winning vs losing" baseline).
    ax.axhline(50, color=GRAPH_COLORS['text'], linestyle=':', linewidth=1, alpha=0.3)

    # CORE WR boundary — the lowest WR in the top-30% rank slice. Anyone at or
    # above this WR is a CORE candidate (still gated on games ≥ median).
    if core_wr_threshold > 0:
        ax.axhline(
            core_wr_threshold,
            color=ROSTER_COLORS['core'],
            linestyle='--', linewidth=1.2, alpha=0.75, zorder=4,
        )
        ax.text(
            n - 0.5 if n > 0 else 0.5, core_wr_threshold + 1.2,
            labels["core_threshold"],
            ha='right', va='bottom',
            color=ROSTER_COLORS['core'],
            fontsize=9, fontweight='bold', alpha=0.9, zorder=5,
        )

    # WEAK WR boundary — the lowest WR in the top-45% rank slice. Below this
    # by WR alone puts a member in WEAK.
    if active_wr_threshold > 0 and active_wr_threshold < core_wr_threshold:
        ax.axhline(
            active_wr_threshold,
            color=ROSTER_COLORS['weak'],
            linestyle='--', linewidth=1.2, alpha=0.75, zorder=4,
        )
        ax.text(
            n - 0.5 if n > 0 else 0.5, active_wr_threshold + 1.2,
            labels["weak_threshold"],
            ha='right', va='bottom',
            color=ROSTER_COLORS['weak'],
            fontsize=9, fontweight='bold', alpha=0.9, zorder=5,
        )

    # Vertical dividers between blocks.
    if core and (active or weak):
        ax.axvline(len(core) - 0.5, color=GRAPH_COLORS['text'], linewidth=1, alpha=0.7)
    if (core or active) and weak:
        ax.axvline(len(core) + len(active) - 0.5, color=GRAPH_COLORS['text'], linewidth=1, alpha=0.7)

    def _block_avg_wr(bucket: list[dict]) -> float:
        total_games = sum(b["games"] for b in bucket)
        total_wins = sum(b["wins"] for b in bucket)
        return (total_wins / total_games * 100.0) if total_games > 0 else 0.0

    if n > 0:
        if core:
            cx = (len(core) - 1) / 2.0
            ax.text(
                cx, 105,
                labels["header"]("core", len(core), f"{_block_avg_wr(core):.1f}"),
                ha='center', va='bottom',
                color=ROSTER_COLORS['core'], fontweight='bold', fontsize=11,
            )
        if active:
            ax_x = len(core) + (len(active) - 1) / 2.0
            ax.text(
                ax_x, 105,
                labels["header"]("active", len(active), f"{_block_avg_wr(active):.1f}"),
                ha='center', va='bottom',
                color=ROSTER_COLORS['active'], fontweight='bold', fontsize=11,
            )
        if weak:
            wx = len(core) + len(active) + (len(weak) - 1) / 2.0
            ax.text(
                wx, 105,
                labels["header"]("weak", len(weak), f"{_block_avg_wr(weak):.1f}"),
                ha='center', va='bottom',
                color=ROSTER_COLORS['weak'], fontweight='bold', fontsize=11,
            )

    ax.set_ylim(0, 118)
    ax.set_xlim(-0.5, max(n - 0.5, 0.5))
    ax.set_ylabel(labels["y_label"], fontsize=12, color=GRAPH_COLORS['text'])
    ax.set_title(
        labels["title"],
        fontsize=14, fontweight='bold', color=GRAPH_COLORS['text'],
    )
    ax.grid(True, alpha=0.2, color=GRAPH_COLORS['grid'], axis='y')
    ax.tick_params(colors=GRAPH_COLORS['text'])
    for spine in ax.spines.values():
        spine.set_color(GRAPH_COLORS['text'])
    ax.set_xticks([])
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.set_yticklabels(['0%', '25%', '50%', '75%', '100%'])

    plt.tight_layout()

    safe_squadron = re.sub(r'[^A-Za-z0-9_-]+', '_', squadron_name) or 'squadron'
    temp_path = Path(f"/tmp/sq_info_graph_{safe_squadron}_{int(time_module.time())}.png")
    plt.savefig(temp_path, dpi=150, bbox_inches='tight', facecolor=GRAPH_COLORS['bg'])
    plt.close(fig)
    return temp_path
