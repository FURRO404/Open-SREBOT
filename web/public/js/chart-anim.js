// Small shared helpers for animated chart redraws (no dependencies).
// Same timing everywhere: 520 ms, ease-out cubic, nothing moves under
// prefers-reduced-motion.
(function() {
    var DUR = 520;
    function clamp01(v) { return v < 0 ? 0 : v > 1 ? 1 : v; }
    function ease(t) { return 1 - Math.pow(1 - t, 3); }
    function reduced() { return !!(window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches); }
    // SVG markup wrapped at opacity o; nothing once it has faded out.
    function fade(markup, o) { return o <= 0.001 || !markup ? '' : '<g opacity="' + o.toFixed(3) + '">' + markup + '</g>'; }

    // rAF loop over dur ms: onFrame(t) for t in [0, 1), then onDone().
    // One loop per owner; starting a new one cancels the old one.
    function tween(owner, dur, onFrame, onDone) {
        stop(owner);
        var t0 = null;
        var step = function(now) {
            if (t0 === null) t0 = now;
            var t = Math.min(1, (now - t0) / dur);
            if (t >= 1) { owner._caRaf = 0; if (onDone) onDone(); return; }
            onFrame(t);
            owner._caRaf = requestAnimationFrame(step);
        };
        owner._caRaf = requestAnimationFrame(step);
    }
    function stop(owner) {
        if (owner && owner._caRaf) { cancelAnimationFrame(owner._caRaf); owner._caRaf = 0; }
    }

    // ── Chart.js ────────────────────────────────────────────────────────
    // prep() adds two named transitions to a config before new Chart().
    // A chart built with animation: false keeps drawing and hovering
    // instantly; only the redraws below animate.
    function prep(cfg) {
        var o = cfg.options = cfg.options || {};
        if (o.animation === false) {
            o.animation = { duration: 0 };
            o.transitions = o.transitions || {};
            o.transitions.active = { animation: { duration: 0 } };
        }
        o.transitions = o.transitions || {};
        o.transitions.caMorph = { animation: { duration: DUR, easing: 'easeOutCubic' } };
        o.transitions.caGrow = { animation: { duration: Math.round(DUR * 0.6), easing: 'easeOutCubic' } };
        return cfg;
    }

    // Copy a fresh config onto a live chart. Datasets are updated in place
    // so Chart.js keeps their elements and can move them.
    function assign(chart, cfg) {
        var ds = chart.data.datasets;
        cfg.data.datasets.forEach(function(d, i) { if (ds[i]) Object.assign(ds[i], d); else ds.push(d); });
        ds.length = cfg.data.datasets.length;
        if (cfg.data.labels) chart.data.labels = cfg.data.labels;
        chart.options = prep(cfg).options;
    }

    // New data grows up from the baseline.
    function grow(chart) {
        if (reduced()) return;
        chart.reset();
        chart.update('caGrow');
    }

    // Redraw a live chart. Same key as last time (same buckets, other
    // metric or scale): every point slides to its new place. Other key
    // (other range or filter): the old chart fades out, the new data
    // grows up from the baseline as it fades in.
    function update(chart, key, apply) {
        var prevKey = chart._caKey;
        chart._caKey = key;
        var cv = chart.canvas;
        stop(chart);
        if (cv) cv.style.opacity = '';
        if (reduced() || !cv) { apply(chart); chart.update('none'); return; }
        if (prevKey === key) { apply(chart); chart.update('caMorph'); return; }
        var swapped = false;
        var swap = function() {
            swapped = true;
            apply(chart);
            chart.update('none');
            chart.reset();
            chart.update('caGrow');
        };
        tween(chart, DUR, function(t) {
            if (!chart.canvas) { stop(chart); return; }
            if (t < 0.4) { cv.style.opacity = (1 - t / 0.4).toFixed(3); return; }
            if (!swapped) swap();
            cv.style.opacity = ease((t - 0.4) / 0.6).toFixed(3);
        }, function() {
            if (!swapped) swap();
            cv.style.opacity = '';
        });
    }

    // ── Plain HTML bars ─────────────────────────────────────────────────
    // Grow every bar inside root from zero. One custom property per frame
    // drives a scaleX on all of them.
    var styled = false;
    function bars(root, selector) {
        if (!root || reduced()) return;
        if (!styled) {
            styled = true;
            var st = document.createElement('style');
            st.textContent = '.ca-grow .micro-bar > span,.ca-grow .bar-fill,.ca-grow [data-ca-bar]{transform:scaleX(var(--ca-grow,1));transform-origin:left center}';
            document.head.appendChild(st);
        }
        if (selector && !root.querySelector(selector)) return;
        root.classList.add('ca-grow');
        root.style.setProperty('--ca-grow', '0');
        tween(root, DUR, function(t) {
            root.style.setProperty('--ca-grow', ease(t).toFixed(3));
        }, function() {
            root.classList.remove('ca-grow');
            root.style.removeProperty('--ca-grow');
        });
    }

    // Short fade-in for redraws where nothing can morph (heatmaps, grids).
    function fadeIn(el) {
        if (!el || reduced()) return;
        el.style.opacity = '0';
        tween(el, Math.round(DUR * 0.6), function(t) { el.style.opacity = ease(t).toFixed(3); }, function() { el.style.opacity = ''; });
    }

    window.ChartAnim = {
        DUR: DUR, clamp01: clamp01, ease: ease, fade: fade, reduced: reduced,
        tween: tween, stop: stop,
        prep: prep, assign: assign, grow: grow, update: update,
        bars: bars, fadeIn: fadeIn,
    };
})();
