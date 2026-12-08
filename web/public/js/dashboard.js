// Signed-in dashboard. One request to /api/dashboard, then plain DOM and
// small inline SVG charts: no chart library.
(function() {
    var root = document.getElementById('dashboardRoot');
    if (!root) return;

    var DAY = 86400;
    var T = function(key, fallback) {
        var v = typeof window.__t === 'function' ? window.__t('dashboard.' + key) : null;
        return v && v !== 'dashboard.' + key ? v : (fallback || key);
    };
    var lang = window.__lang || 'en';

    function esc(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }
    function fmt(n, digits) {
        if (n == null || !isFinite(n)) return '–';
        return Number(n).toLocaleString(lang, { minimumFractionDigits: digits || 0, maximumFractionDigits: digits || 0 });
    }
    function pct(n) { return n == null ? '–' : fmt(n, 1) + '%'; }
    function signed(n) { return n == null ? '–' : (n > 0 ? '+' : '') + fmt(n); }
    function wrClass(wr) { return wr >= 55 ? 'db-pos' : wr < 45 ? 'db-neg' : ''; }
    // K/D to colour: 0.5 red, 1.0 amber, 2.0+ green.
    function kdColor(kd) {
        var t = Math.min(1, Math.max(0, ((kd || 0) - 0.5) / 1.5));
        return 'hsl(' + Math.round(4 + t * 116) + ',62%,56%)';
    }
    function kdClass(kd) { return kd >= 1.2 ? 'db-pos' : kd < 0.8 ? 'db-neg' : ''; }
    function dateOf(ts, opts) { return new Date(ts * 1000).toLocaleDateString(lang, opts || { day: 'numeric', month: 'short', year: 'numeric' }); }
    function timeOf(ts) { return new Date(ts * 1000).toLocaleTimeString(lang, { hour: '2-digit', minute: '2-digit' }); }
    function ago(ts) {
        var s = Math.max(0, Date.now() / 1000 - ts);
        var rtf = window.Intl && Intl.RelativeTimeFormat ? new Intl.RelativeTimeFormat(lang, { numeric: 'auto' }) : null;
        var pick = s < 3600 ? [Math.round(s / 60), 'minute'] : s < DAY ? [Math.round(s / 3600), 'hour'] : [Math.round(s / DAY), 'day'];
        return rtf ? rtf.format(-pick[0], pick[1]) : dateOf(ts);
    }
    function duration(sec) {
        var h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
        return h ? h + 'h ' + m + 'm' : m + 'm';
    }
    function card(span, title, hint, body, extra) {
        return '<section class="db-card db-span-' + span + '"' + (extra || '') + '>' +
            '<div class="db-card-title"><h2>' + esc(title) + '</h2>' + (hint ? '<span class="db-hint">' + hint + '</span>' : '') + '</div>' +
            body + '</section>';
    }
    function stat(label, value, cls) {
        return '<div><div class="db-stat-label">' + esc(label) + '</div><div class="db-stat-value db-num ' + (cls || '') + '">' + value + '</div></div>';
    }

    // ── Sections ───────────────────────────────────────────────────────

    function header(d) {
        var sq = d.squadron;
        var chip = sq ? '<a class="db-chip" href="/squadrons/' + encodeURIComponent(sq.clan_id) + '"><i class="fas fa-shield-halved"></i><span class="db-glyph">' + esc(sq.tag || sq.short_name) + '</span></a>' : '';
        return '<div class="db-head"><div>' +
                        '<div class="db-nick db-glyph">' + esc(d.nick) + '</div>' +
            '<div class="db-meta">' + fmt(d.totals.games) + ' ' + esc(T('trackedSince')) + ' ' + esc(dateOf(d.first_game)) +
            ' · ' + esc(T('updated')) + ' ' + esc(timeOf(d.generated_at)) + '</div>' +
            '</div><div class="flex items-center gap-2">' + chip +
            '<a class="db-chip" style="color:#F5F5DC;border-color:rgba(245,245,220,.18);background:rgba(245,245,220,.05)" href="/players/' + encodeURIComponent(d.uid) + '"><i class="fas fa-user"></i>' + esc(T('viewProfile')) + '</a>' +
            '</div></div>';
    }

    function kpis(d) {
        var t = d.totals, s = d.streaks;
        var streak = s.day_streak > 0 ? s.day_streak + ' ' + T(s.day_streak === 1 ? 'day' : 'days') : '–';
        var cells = [
            [T('games'), fmt(t.games), ''],
            [T('winRate'), pct(t.win_rate), wrClass(t.win_rate)],
            [T('kd'), fmt(t.kd, 2), kdClass(t.kd)],
            [T('kps'), fmt(t.kps, 2), ''],
            [T('dayStreak'), esc(streak), s.day_streak > 1 ? 'db-pos' : ''],
        ];
        return '<div class="db-kpis">' + cells.map(function(c) {
            return '<div class="db-kpi"><div class="db-kpi-label">' + esc(c[0]) + '</div><div class="db-kpi-value db-num ' + c[2] + '">' + c[1] + '</div></div>';
        }).join('') + '</div>';
    }

    function session(d) {
        var s = d.session;
        if (!s) return '';
        var when = dateOf(s.start, { weekday: 'short', day: 'numeric', month: 'short' }) + ', ' + timeOf(s.start) + '–' + timeOf(s.end) +
            ' · ' + duration(s.end - s.start);
        var body = '<div class="db-stat-row">' +
            stat(T('games'), fmt(s.games)) +
            stat(T('winRate'), pct(s.win_rate), wrClass(s.win_rate)) +
            stat(T('kd'), fmt(s.kd, 2), kdClass(s.kd)) +
            stat(T('kps'), fmt(s.kps, 2)) +
            stat(T('cpChange'), signed(s.cp_change), s.cp_change > 0 ? 'db-pos' : s.cp_change < 0 ? 'db-neg' : '') +
            '</div>';
        body += '<div class="db-pips" aria-label="' + esc(s.wins + ' / ' + s.losses) + '">' + s.results.map(function(w) {
            return '<span class="db-pip' + (w ? ' w' : '') + '" title="' + esc(w ? T('win') : T('loss')) + '"></span>';
        }).join('') + '</div>';
        body += '<div class="db-sub-title">' + esc(T('vehiclesUsed')) + '</div><div class="db-tags">' + s.vehicles.map(function(v) {
            return '<span class="db-tag">' + esc(v.vehicle) + '<b class="db-num">' + v.games + '</b></span>';
        }).join('') + '</div>';
        if (s.best_game) {
            var b = s.best_game;
            body += '<div class="db-sub-title" style="margin-top:.9rem">' + esc(T('bestGame')) + '</div>' +
                '<a href="/games/' + encodeURIComponent(b.session_id) + '" class="db-tag" style="display:inline-block;text-decoration:none">' +
                esc(b.kills + ' ' + T('kills')) + ' · ' + esc(b.vehicle) + (b.map ? ' · ' + esc(b.map) : '') +
                ' <span class="' + (b.win ? 'db-pos' : 'db-neg') + '">' + esc(b.win ? T('win') : T('loss')) + '</span></a>';
        }
        return card(7, T('lastSession'), esc(when), body);
    }

    function squadron(d) {
        var sq = d.squadron;
        if (!sq) return card(5, T('squadron'), '', '<p class="db-dim text-sm">' + esc(T('noSquadron')) + '</p>');
        var l = sq.last30;
        var body = '<a href="/squadrons/' + encodeURIComponent(sq.clan_id) + '" style="text-decoration:none">' +
            '<div class="text-lg font-bold text-accent">' + esc(sq.long_name || sq.tag) + '</div>' +
            '<div class="db-hint db-glyph" style="margin-bottom:.9rem">' + esc(sq.tag || '') + '</div></a>' +
            '<div class="db-stat-row">' +
            stat(T('position'), sq.position ? '#' + fmt(sq.position) : '–') +
            stat(T('rating'), fmt(sq.rating)) +
            stat(T('members'), fmt(sq.members)) +
            '<div style="grid-column:span 2;white-space:nowrap">' + stat(T('yourPoints'), fmt(sq.my_points) + (sq.my_rank ? ' <span class="db-dim" style="font-size:12px;font-weight:500">' + esc(T('rank')) + ' #' + sq.my_rank + '</span>' : '')) + '</div>' +
            '</div>' +
            '<div class="db-l30" style="margin-top:1rem">' +
            '<span class="db-l30-h">' + esc(T('last30')) + '</span><span class="db-l30-h">' + esc(T('games')) + '</span><span class="db-l30-h">WR</span>' +
            '<span>' + esc(T('squadron')) + '</span><span class="db-num">' + fmt(l.games) + '</span><span class="db-num ' + wrClass(l.win_rate) + '">' + pct(l.win_rate) + '</span>' +
            '<span>' + esc(T('you')) + '</span><span class="db-num">' + fmt(l.my_games) + '</span><span class="db-num ' + wrClass(l.my_win_rate) + '">' + pct(l.my_win_rate) + '</span>' +
            '</div>' +
            '<div class="db-list" style="margin-top:.6rem">' +
            '<div class="db-meter" style="margin-top:.2rem"><span style="width:' + (l.my_share > 0 ? Math.max(2, Math.min(100, l.my_share)) : 0) + '%"></span></div>' +
            '<div class="db-hint">' + fmt(l.my_share, 1) + '% ' + esc(T('ofSquadGames')) + '</div>' +
            '</div>';
        return card(5, T('squadron'), '', body);
    }

    function stacks(d) {
        var list = d.stacks.stacks;
        var body;
        if (!list.length) {
            body = '<p class="db-dim text-sm">' + esc(T('noStacks')) + '</p>';
        } else {
            body = '<div class="db-stacks">' + list.map(function(s, i) {
                return '<div class="db-stack">' +
                    '<div class="db-stack-head"><span class="db-stack-name">' + esc(T('stack')) + ' ' + String.fromCharCode(65 + i) + '</span>' +
                    '<span class="db-stack-wr db-num ' + wrClass(s.win_rate) + '">' + pct(s.win_rate) + '</span></div>' +
                    '<div class="db-stack-sub db-num"><span>' + fmt(s.games) + ' ' + esc(T('games').toLowerCase()) + ' ' + esc(T('together')) +
                    '</span><span>' + s.share + '% ' + esc(T('ofGames')) + '</span><span>' + esc(T('kd')) + ' ' + fmt(s.kd, 2) +
                    '</span><span>' + esc(T('lastPlayed')) + ' ' + esc(ago(s.last_played)) + '</span></div>' +
                    '<div class="db-member db-member-head"><span></span><span></span><span>WR</span><span>' + esc(T('kd')) + '</span><span>' + esc(T('kps')) + '</span></div>' +
                    s.members.map(function(m) {
                        return '<div class="db-member' + (m.me ? ' db-me' : '') + '"><a href="/players/' + encodeURIComponent(m.uid) + '" class="db-glyph">' + esc(m.nick) + (m.me ? ' <span class="db-you">' + esc(T('you')) + '</span>' : '') + '</a>' +
                            '<div class="db-meter" title="' + esc(m.games + ' / ' + s.games + ' ' + T('games').toLowerCase()) + '"><span style="width:' + Math.max(3, m.win_rate || 0) + '%;background:' + kdColor(m.kd) + '"></span></div>' +
                            '<span class="db-num ' + wrClass(m.win_rate) + '">' + fmt(m.win_rate, 0) + '%</span>' +
                            '<span class="db-num ' + kdClass(m.kd) + '">' + fmt(m.kd, 2) + '</span>' +
                            '<span class="db-num db-dim">' + fmt(m.kps, 2) + '</span></div>';
                    }).join('') +
                    '</div>';
            }).join('') + '</div>';
        }
        return card(12, T('stacks'), esc(T('stacksHint')), body);
    }

    function vehicles(d) {
        var list = d.vehicles;
        if (!list.length) return '';
        var total = (d.totals && d.totals.games) || 1;
        var top = list[0].games || 1; // the most played vehicle fills the row
        var body = '<table class="db-table"><thead><tr><th>' + esc(T('vehicle')) + '</th><th>' + esc(T('games')) + '</th><th>' + esc(T('winRate')) +
            '</th><th>' + esc(T('kd')) + '</th><th>' + esc(T('kps')) + '</th></tr></thead><tbody>' +
            list.map(function(v) {
                return '<tr><td><span class="db-vname" title="' + esc(v.vehicle) + '">' + esc(v.vehicle) + '</span>' +
                    '<div class="db-vbar" title="' + esc(fmt(v.games / total * 100, 1) + '%') + '" style="width:' + Math.max(4, v.games / top * 100).toFixed(1) + '%;background:' + kdColor(v.kd) + '"></div></td>' +
                    '<td class="db-num">' + fmt(v.games) + '</td><td class="db-num ' + wrClass(v.win_rate) + '">' + pct(v.win_rate) +
                    '</td><td class="db-num ' + kdClass(v.kd) + '">' + fmt(v.kd, 2) + '</td><td class="db-num">' + fmt(v.kps, 2) + '</td></tr>';
            }).join('') + '</tbody></table>';
        return card(7, T('vehicles'), '', body);
    }

    function maps(d) {
        var list = d.maps.list || [];
        var body = list.length
            ? '<div class="db-maps">' + list.map(function(r) {
                return '<div class="db-maprow" data-map="' + esc(r.map) + '">' +
                    '<div class="db-map-top"><span class="db-map-name">' + esc(r.map) + '</span>' +
                    '<span class="db-num"><span class="' + wrClass(r.win_rate) + '">' + pct(r.win_rate) + '</span> <span class="db-wrlabel">' + 'WR</span></span></div>' +
                    '<div class="db-map-sub db-num"><span>' + fmt(r.games) + ' ' + esc(T('games').toLowerCase()) + '</span><span>' + esc(T('kd')) + ' ' + fmt(r.kd, 2) + '</span></div>' +
                    '<div class="db-meter"><span style="width:' + Math.max(3, r.win_rate || 0) + '%;background:' + kdColor(r.kd) + '"></span></div></div>';
            }).join('') + '</div>'
            : '<p class="db-dim text-sm">' + esc(T('noData')) + '</p>';
        return card(5, T('maps'), esc(T('mapsHint').replace('{n}', d.maps.min_games)), body);
    }

    // Map art is large: load it only when the rows scroll into view, as small copies.
    function loadMapArt() {
        var rows = document.querySelectorAll('.db-maprow');
        var set = function(row) {
            row.style.setProperty('--bg', "url('/api/match/background/" + encodeURIComponent(row.getAttribute('data-map')) + "?thumb=1')");
            row.classList.add('has-art');
        };
        if (!('IntersectionObserver' in window)) { rows.forEach(set); return; }
        var io = new IntersectionObserver(function(entries) {
            entries.forEach(function(en) { if (en.isIntersecting) { set(en.target); io.unobserve(en.target); } });
        }, { rootMargin: '200px' });
        rows.forEach(function(r) { io.observe(r); });
    }

    function activity(d) {
        // Shift the UTC hours to the visitor's clock.
        var shift = Math.round(-new Date().getTimezoneOffset() / 60);
        var hours = [];
        for (var h = 0; h < 24; h++) hours.push(d.activity.hours[((h - shift) % 24 + 24) % 24]);
        var max = Math.max.apply(null, hours.map(function(x) { return x[0]; })) || 1;
        var busiest = 0, best = -1, bestRate = -1;
        hours.forEach(function(x, i) {
            if (x[0] > hours[busiest][0]) busiest = i;
            var rate = x[0] >= 10 ? x[1] / x[0] : -1;
            if (rate > bestRate) { bestRate = rate; best = i; }
        });
        var hh = function(i) { return String(i).padStart(2, '0') + ':00'; };
        var body = '<div class="db-hours">' + hours.map(function(x, i) {
            var wr = x[0] ? Math.round(x[1] / x[0] * 100) : 0;
            return '<span title="' + esc(hh(i) + ' · ' + x[0] + ' ' + T('games').toLowerCase() + (x[0] ? ' · ' + wr + '%' : '')) + '" style="height:' +
                Math.round(x[0] / max * 100) + '%;opacity:' + (x[0] ? 0.35 + 0.65 * (x[0] / max) : 0.15) + '"></span>';
        }).join('') + '</div><div class="db-hours-axis"><span>00</span><span>06</span><span>12</span><span>18</span></div>' +
            '<div class="db-list" style="margin-top:.9rem">' +
            '<div class="db-list-row"><span>' + esc(T('busiestHour')) + '</span><span class="db-num">' + hh(busiest) + '</span></div>' +
            (best >= 0 ? '<div class="db-list-row"><span>' + esc(T('bestHour')) + '</span><span class="db-num">' + hh(best) + ' · <span class="' + wrClass(bestRate * 100) + '">' + pct(bestRate * 100) + '</span></span></div>' : '') +
            '</div>';
        return card(4, T('activity'), esc(T('activityHint')), body);
    }

    function bests(d) {
        var b = d.bests, s = d.streaks, cells = [];
        if (b.most_kills) {
            cells.push('<a href="/games/' + encodeURIComponent(b.most_kills.session_id) + '">' +
                stat(T('mostKills'), fmt(b.most_kills.kills) + ' <span class="db-dim" style="font-size:12px;font-weight:500">' + esc(b.most_kills.vehicle) + '</span>') + '</a>');
        }
        if (b.best_day) cells.push(stat(T('bestDay'), fmt(b.best_day.wins) + ' ' + esc(T('wins')) + ' <span class="db-dim" style="font-size:12px;font-weight:500">' + esc(dayLabel(b.best_day.day, { day: 'numeric', month: 'short' })) + '</span>'));
        if (b.best_session_kd) cells.push(stat(T('bestSessionKd'), fmt(b.best_session_kd.kd, 2) + ' <span class="db-dim" style="font-size:12px;font-weight:500">' + esc(dateOf(b.best_session_kd.start, { day: 'numeric', month: 'short' })) + '</span>', kdClass(b.best_session_kd.kd)));
        if (b.longest_session) cells.push(stat(T('longestSession'), fmt(b.longest_session.games) + ' <span class="db-dim" style="font-size:12px;font-weight:500">' + esc(T('games').toLowerCase()) + '</span>'));
        cells.push(stat(T('bestDayStreak'), fmt(s.best_day_streak) + ' <span class="db-dim" style="font-size:12px;font-weight:500">' + esc(T(s.best_day_streak === 1 ? 'day' : 'days')) + '</span>'));
        cells.push(stat(T('bestWinStreak'), fmt(s.best_win), 'db-pos'));
        cells.push(stat(T('worstLossStreak'), fmt(s.worst_loss), 'db-neg'));
        return card(8, T('bests'), '', '<div class="db-best">' + cells.map(function(c) { return '<div>' + c + '</div>'; }).join('') + '</div>');
    }

    // ── Trends chart ───────────────────────────────────────────────────

    var METRICS = ['kps', 'kd', 'cp', 'games'];
    var RANGES = ['days', 'weeks', 'months', 'all'];
    var state = { metric: 'kps', range: 'weeks' };

    function monthStart(day) { var d = new Date(day * DAY * 1000); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1) / 1000 / DAY; }
    function weekStart(day) { return day - ((day + 3) % 7); } // day 0 was a Thursday; weeks start Monday
    function nextMonth(day) { var d = new Date(day * DAY * 1000); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1) / 1000 / DAY; }

    // Buckets of [startDay, endDay) covering the range, newest last.
    function buckets(range, daily) {
        // Ranges end on the last day played, so a break does not empty them;
        // the axis labels carry the dates.
        var today = daily.length ? daily[daily.length - 1][0] : Math.floor(Date.now() / 1000 / DAY);
        var first = daily.length ? daily[0][0] : today;
        var out = [], i, s;
        if (range === 'days') {
            for (i = 13; i >= 0; i--) out.push([today - i, today - i + 1]);
        } else if (range === 'weeks') {
            s = weekStart(today);
            for (i = 11; i >= 0; i--) out.push([s - i * 7, s - i * 7 + 7]);
        } else {
            var start;
            if (range === 'months') {
                start = monthStart(today);
                for (i = 0; i < 11; i++) start = monthStart(start - 1);
            } else {
                start = monthStart(first);
                if (today - first < 120) { // short history: weeks read better than 3 bars
                    for (s = weekStart(first); s <= today; s += 7) out.push([s, s + 7]);
                    return out;
                }
            }
            for (s = start; s <= today; s = nextMonth(s)) out.push([s, nextMonth(s)]);
        }
        return out;
    }

    function series(d) {
        var bs = buckets(state.range, d.daily);
        var lastCp = null, j = 0;
        // Points before the first bucket carry into it.
        while (j < d.daily.length && d.daily[j][0] < bs[0][0]) { if (d.daily[j][5] != null) lastCp = d.daily[j][5]; j++; }
        return bs.map(function(b) {
            var g = 0, w = 0, k = 0, de = 0;
            while (j < d.daily.length && d.daily[j][0] < b[1]) {
                var r = d.daily[j];
                g += r[1]; w += r[2]; k += r[3]; de += r[4];
                if (r[5] != null) lastCp = r[5];
                j++;
            }
            return {
                start: b[0], end: b[1], games: g, wins: w, kills: k, deaths: de,
                kps: g ? k / g : null, kd: g ? (de ? k / de : k) : null, cp: lastCp,
            };
        });
    }

    // Buckets are UTC days, so their labels are too.
    function dayLabel(day, opts) { opts.timeZone = 'UTC'; return dateOf(day * DAY, opts); }
    function bucketLabel(p, long) {
        if (state.range === 'days') return dayLabel(p.start, long ? { weekday: 'short', day: 'numeric', month: 'short' } : { day: 'numeric', month: 'short' });
        if (state.range === 'weeks' || p.end - p.start === 7) return dayLabel(p.start, { day: 'numeric', month: 'short' });
        return dayLabel(p.start, { month: 'short', year: long ? 'numeric' : '2-digit' });
    }

    var GRAD = '<defs><linearGradient id="dbFill" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="#90EE90" stop-opacity=".22"/><stop offset="1" stop-color="#90EE90" stop-opacity="0"/></linearGradient></defs>';
    var A = window.ChartAnim;
    var DUR = A.DUR, clamp01 = A.clamp01, ease = A.ease, fade = A.fade;
    // q: one [x, y] per bucket, or null for a bucket without data (breaks the line).
    function lineMarkup(q, base) {
        var path = '', area = '', run = [];
        var flush = function() {
            if (!run.length) return;
            var pts = run.map(function(r) { return r[0].toFixed(1) + ',' + r[1].toFixed(1); }).join('L');
            path += 'M' + pts;
            area += 'M' + run[0][0].toFixed(1) + ',' + base.toFixed(1) + 'L' + pts + 'L' + run[run.length - 1][0].toFixed(1) + ',' + base.toFixed(1) + 'Z';
            run = [];
        };
        q.forEach(function(p) { if (p) run.push(p); else flush(); });
        flush();
        return GRAD + '<path d="' + area + '" fill="url(#dbFill)"/>' +
            '<path d="' + path + '" fill="none" stroke="#90EE90" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
    }
    function dotsMarkup(q) {
        return q.map(function(p) {
            return p ? '<circle cx="' + p[0].toFixed(1) + '" cy="' + p[1].toFixed(1) + '" r="2.5" fill="#1f1f1f" stroke="#90EE90" stroke-width="1.5"/>' : '';
        }).join('');
    }
    // One animation frame at progress t (0..1) from the previous chart to the next one.
    function frame(prev, next, t) {
        var out = next.grid;
        out += fade(prev.ylab, 1 - clamp01(t / 0.4)) + fade(next.ylab, clamp01((t - 0.5) / 0.5));
        out += prev.xlab === next.xlab ? next.xlab : fade(prev.xlab, 1 - clamp01(t / 0.4)) + fade(next.xlab, clamp01((t - 0.5) / 0.5));
        if (prev.kind === 'line' && next.kind === 'line' && prev.key === next.key) {
            // Same buckets, other metric: every point slides to its new height.
            var e = ease(t);
            var q = next.q.map(function(p, i) { var o = prev.q[i]; return p && o ? [p[0], o[1] + (p[1] - o[1]) * e] : p; });
            return out + lineMarkup(q, prev.base + (next.base - prev.base) * e) + dotsMarkup(q) + fade(next.ref, e);
        }
        var u = ease(clamp01((t - 0.25) / 0.75));
        out += fade(prev.data + prev.dots + prev.ref, 1 - clamp01(t / 0.4));
        // New data grows up from the baseline; the old one has faded by then.
        return out + '<g opacity="' + u.toFixed(3) + '" transform="translate(0,' + next.base + ') scale(1,' + (0.15 + 0.85 * u).toFixed(3) + ') translate(0,' + (-next.base) + ')">' +
            next.data + (next.kind === 'line' ? next.dots : '') + '</g>' + (next.kind === 'line' ? fade(next.ref, u) : '');
    }

    function drawChart(el, d, animate) {
        var pts = series(d);
        var m = state.metric;
        var W = el.clientWidth || 600, H = el.clientHeight || 230;
        var padL = 38, padR = 8, padT = 12, padB = 22;
        var vals = pts.map(function(p) { return p[m]; });
        var present = vals.filter(function(v) { return v != null; });
        var tip = el.querySelector('.db-tip');
        var svg;
        if (!present.length || (m === 'games' && !present.some(function(v) { return v > 0; }))) {
            el._frame = null;
            A.stop(el);
            el.onpointermove = null;
            el.onpointerleave = null;
            tip.style.display = 'none';
            el.querySelector('svg').removeAttribute('viewBox');
            el.querySelector('svg').innerHTML = '<text x="50%" y="50%" text-anchor="middle" class="axis" style="font-size:12px">' + esc(T('noData')) + '</text>';
            el.parentNode.querySelector('.db-chart-total').textContent = '';
            return;
        }
        var lo = m === 'cp' ? Math.min.apply(null, present) : 0;
        var hi = Math.max.apply(null, present);
        if (m === 'cp') { var padV = Math.max(10, (hi - lo) * 0.1); lo = Math.max(0, lo - padV); hi += padV; }
        if (hi === lo) hi = lo + 1;
        var n = pts.length;
        var bw = (W - padL - padR) / n;
        var x = function(i) { return padL + bw * (i + 0.5); };
        var y = function(v) { return padT + (H - padT - padB) * (1 - (v - lo) / (hi - lo)); };
        var digits = m === 'kps' || m === 'kd' ? 2 : 0;
        var parts = [], grid = '', ylab = '', xlab = '', dots = '', ref = '', lineQ = null;
        for (var g = 0; g <= 3; g++) {
            var gv = lo + (hi - lo) * g / 3;
            grid += '<line class="grid" x1="' + padL + '" x2="' + (W - padR) + '" y1="' + y(gv) + '" y2="' + y(gv) + '"/>';
            ylab += '<text class="axis" x="' + (padL - 6) + '" y="' + (y(gv) + 3) + '" text-anchor="end">' + fmt(gv, digits === 2 ? 1 : 0) + '</text>';
        }
        var every = Math.ceil(n / Math.max(2, Math.floor((W - padL) / 70)));
        pts.forEach(function(p, i) {
            if ((n - 1 - i) % every === 0) xlab += '<text class="axis" x="' + x(i) + '" y="' + (H - 6) + '" text-anchor="middle">' + esc(bucketLabel(p)) + '</text>';
        });
        if (m === 'games') {
            pts.forEach(function(p, i) {
                if (!p.games) return;
                var bwi = Math.max(2, Math.min(28, bw * 0.62));
                parts.push('<rect x="' + (x(i) - bwi / 2) + '" y="' + y(p.games) + '" width="' + bwi + '" height="' + (y(0) - y(p.games)) + '" rx="2" fill="rgba(245,245,220,.22)"/>' +
                    '<rect x="' + (x(i) - bwi / 2) + '" y="' + y(p.wins) + '" width="' + bwi + '" height="' + (y(0) - y(p.wins)) + '" rx="2" fill="#90EE90"/>');
            });
        } else {
            // One point per bucket; a bucket without games is a gap in the line.
            lineQ = pts.map(function(p, i) { return p[m] == null ? null : [x(i), y(p[m])]; });
            parts.push(lineMarkup(lineQ, y(lo)));
            dots = dotsMarkup(lineQ);
            if (m === 'kd') ref = '<line x1="' + padL + '" x2="' + (W - padR) + '" y1="' + y(1) + '" y2="' + y(1) + '" stroke="rgba(245,245,220,.25)" stroke-dasharray="3 4"/>';
        }
        var cursorMarkup = '<line class="db-cursor" x1="0" x2="0" y1="' + padT + '" y2="' + (H - padB) + '" stroke="rgba(255,255,255,.18)" style="display:none"/>';
        svg = el.querySelector('svg');
        svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
        var next = {
            grid: grid, ylab: ylab, xlab: xlab, data: parts.join(''), dots: dots, ref: ref, q: lineQ, kind: lineQ ? 'line' : 'bars',
            key: state.range + '|' + W + 'x' + H + '|' + n, base: y(lo), W: W, H: H,
        };
        var prev = el._frame;
        el._frame = next;
        A.stop(el);
        var finalMarkup = grid + ylab + xlab + next.data + dots + ref + cursorMarkup;
        if (animate && prev && !A.reduced()) {
            A.tween(el, DUR, function(t) { svg.innerHTML = frame(prev, next, t); }, function() { svg.innerHTML = finalMarkup; });
        } else {
            svg.innerHTML = finalMarkup;
        }

        el.onpointermove = function(ev) {
            var rect = el.getBoundingClientRect();
            var i = Math.floor((ev.clientX - rect.left - padL) / bw);
            if (i < 0 || i >= n) { el.onpointerleave(); return; }
            var p = pts[i];
            var text = bucketLabel(p, true) + ' · ' + fmt(p.games) + ' ' + T('games').toLowerCase();
            if (p.games) text += ' · ' + T('kps') + ' ' + fmt(p.kps, 2) + ' · ' + T('kd') + ' ' + fmt(p.kd, 2) + ' · ' + pct(p.wins / p.games * 100);
            if (p.cp != null) text += ' · ' + T('clanPoints') + ' ' + fmt(p.cp);
            tip.textContent = text;
            tip.style.display = 'block';
            var v = p[m] != null ? p[m] : lo;
            tip.style.left = Math.min(Math.max(x(i), 120), W - 120) + 'px';
            tip.style.top = y(m === 'games' ? p.games : v) + 'px';
            var cursor = svg.querySelector('.db-cursor');
            if (cursor) { cursor.setAttribute('x1', x(i)); cursor.setAttribute('x2', x(i)); cursor.style.display = ''; }
        };
        el.onpointerleave = function() { tip.style.display = 'none'; var c = svg.querySelector('.db-cursor'); if (c) c.style.display = 'none'; };

        var g2 = 0, k2 = 0, d2 = 0, w2 = 0;
        pts.forEach(function(p) { g2 += p.games; k2 += p.kills; d2 += p.deaths; w2 += p.wins; });
        el.parentNode.querySelector('.db-chart-total').textContent = fmt(g2) + ' ' + T('games').toLowerCase() +
            (g2 ? ' · ' + T('kps') + ' ' + fmt(k2 / g2, 2) + ' · ' + T('kd') + ' ' + fmt(d2 ? k2 / d2 : k2, 2) + ' · ' + T('winRate') + ' ' + pct(w2 / g2 * 100) : '');
    }

    function trends() {
        var labels = { kps: T('kps'), kd: T('kd'), cp: T('clanPoints'), games: T('games') };
        var rlabels = { days: T('rangeDays'), weeks: T('rangeWeeks'), months: T('rangeMonths'), all: T('rangeAll') };
        var seg = function(name, list, names, cur) {
            return '<div class="db-seg" role="group" data-seg="' + name + '">' + list.map(function(k) {
                return '<button type="button" data-val="' + k + '" aria-pressed="' + (k === cur) + '">' + esc(names[k]) + '</button>';
            }).join('') + '</div>';
        };
        var body = '<div class="db-chart-bar">' + seg('metric', METRICS, labels, state.metric) + seg('range', RANGES, rlabels, state.range) + '</div>' +
            '<div class="db-chart" id="dbChart"><svg role="img" aria-label="' + esc(T('trends')) + '" preserveAspectRatio="none"></svg><div class="db-tip"></div></div>' +
            '<div class="db-chart-total db-num"></div>';
        return card(12, T('trends'), '', body, ' id="dbTrends"');
    }

    function render(d) {
        root.removeAttribute('aria-busy');
        root.innerHTML = header(d) +
            '<div class="db-top"><div class="db-left">' + kpis(d) + '<div class="db-grid">' + session(d) + squadron(d) + '</div></div>' + trends() + '</div>' +
            '<div class="db-grid">' + stacks(d) + vehicles(d) + maps(d) + bests(d) + activity(d) + '</div>';
        var chart = document.getElementById('dbChart');
        var redraw = function(animate) { drawChart(chart, d, animate === true); };
        document.getElementById('dbTrends').addEventListener('click', function(ev) {
            var btn = ev.target.closest('button[data-val]');
            if (!btn) return;
            var group = btn.parentNode;
            state[group.getAttribute('data-seg')] = btn.getAttribute('data-val');
            Array.prototype.forEach.call(group.children, function(b) { b.setAttribute('aria-pressed', String(b === btn)); });
            redraw(true);
        });
        var pending = null;
        window.addEventListener('resize', function() {
            if (pending) cancelAnimationFrame(pending);
            pending = requestAnimationFrame(function() { redraw(false); });
        });
        redraw();
        loadMapArt();
    }

    function message(text, retry) {
        root.removeAttribute('aria-busy');
        root.innerHTML = '<div class="db-card db-state"><p>' + esc(text) + '</p>' +
            (retry ? '<button type="button" class="btn-primary mt-6 px-4 py-2.5 rounded-lg text-sm" id="dbRetry">' + esc(window.__t ? window.__t('common.retry') : 'Retry') + '</button>' : '') + '</div>';
        var btn = document.getElementById('dbRetry');
        if (btn) btn.addEventListener('click', load);
    }

    function load() {
        root.setAttribute('aria-busy', 'true');
        fetch('/api/dashboard', { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
            .then(function(r) {
                if (r.status === 401) { window.location.reload(); return null; }
                if (r.status === 404) { message(T('noGames')); return null; }
                if (!r.ok) throw new Error('status ' + r.status);
                return r.json();
            })
            .then(function(d) { if (d) render(d); })
            .catch(function(err) {
                console.warn('[DASHBOARD] load failed:', err);
                message(T('failed'), true);
            });
    }

    load();
})();
