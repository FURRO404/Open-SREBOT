// Vehicle names, types and translations from the bot's CACHE files.
const fs = require('fs');
const path = require('path');
const { config, log } = require('./core');

// Display names keep the country/event glyphs (◢ ▄ ◊ ␗). Only the Private
// Use Area goes: old variants stored sprite refs there that show as tofu.
function normalizeVehicleName(name) {
    if (!name) return name;
    return name.replace(/[-]/g, '').trim();
}

// unittags.blk type tags -> comp letter.
const TAG_TO_ABBREV = {
    type_spaa: 'AA',
    type_light_tank: 'L',
    type_heavy_tank: 'T', type_medium_tank: 'T', type_tank_destroyer: 'T',
    type_missile_tank: 'T', type_football_tank: 'T', tank: 'T',
    // type_assault is the attacker aircraft class (Ayit, Yak-130), not a tank.
    type_assault: 'F', type_fighter: 'F', type_jet_fighter: 'F', type_interceptor: 'F',
    type_aa_fighter: 'F', type_strike_aircraft: 'F', type_strike_ucav: 'F',
    type_bomber: 'B', type_jet_bomber: 'B', type_dive_bomber: 'B', type_light_bomber: 'B',
    type_frontline_bomber: 'B', type_longrange_bomber: 'B',
    type_attack_helicopter: 'H', type_utility_helicopter: 'H', type_helicopter: 'H', helicopter: 'H',
};

// Reload a JSON cache file when its mtime changes. The disk is checked at
// most once a minute: callers read it in tight loops.
function fileCache(candidates, build) {
    let value = null;
    let mtime = -1;
    let file = null;
    let checkedAt = 0;
    return () => {
        if (value && Date.now() - checkedAt < 60 * 1000) return value;
        checkedAt = Date.now();
        const target = candidates.map((c) => path.join(config.CACHE_PATH, c)).find((p) => fs.existsSync(p)) || null;
        if (!target) return value || build(null, null);
        const stat = fs.statSync(target);
        if (value && target === file && stat.mtimeMs === mtime) return value;
        try {
            value = build(JSON.parse(fs.readFileSync(target, 'utf-8')), path.basename(target));
            mtime = stat.mtimeMs;
            file = target;
        } catch (err) {
            log.error('Failed to read vehicle cache', err, { target });
            if (!value) value = build(null, null);
        }
        return value;
    };
}

const vehicleMeta = fileCache(['vehicle_data_cache_all.json', 'vehicle_data_cache.json'], (raw) => {
    const map = new Map();
    for (const entry of raw || []) {
        if (!Array.isArray(entry) || entry.length < 4) continue;
        const tags = entry[3] || {};
        let abbrev = '?';
        let fallback = null;
        for (const tag of Object.keys(tags)) {
            if (!(tag in TAG_TO_ABBREV)) continue;
            if (tag.startsWith('type_')) { abbrev = TAG_TO_ABBREV[tag]; break; }
            if (fallback == null) fallback = TAG_TO_ABBREV[tag];
        }
        if (abbrev === '?' && fallback) abbrev = fallback;
        map.set(String(entry[0]).toLowerCase(), { name: entry[1], type: abbrev, cdk: entry[0] });
    }
    return map;
});

function vehicleType(internal) {
    if (!internal) return '?';
    const hit = vehicleMeta().get(String(internal).toLowerCase());
    return hit ? hit.type : '?';
}

// Same order as the bot's /comp, so the notation matches.
const COMP_TYPE_ORDER = ['F', 'B', 'H', 'L', 'T', 'AA', '?'];

function compNotation(typeCounts, sep = ' ') {
    return COMP_TYPE_ORDER
        .filter((code) => (typeCounts[code] || 0) > 0)
        .map((code) => `${typeCounts[code]}${code}`)
        .join(sep);
}

const translationsMulti = fileCache(['vehicle_translations.json'], (raw) =>
    (raw ? { source: 'multilang', vehicles: raw } : null));

const translationsEnglish = fileCache(['vehicle_data_cache_all.json', 'vehicle_data_cache.json'], (raw) => {
    if (!raw) return { source: 'none', vehicles: {} };
    const vehicles = {};
    for (const entry of raw) {
        if (Array.isArray(entry) && entry.length >= 2) vehicles[entry[0]] = { en: entry[1] };
    }
    return { source: 'english_only', vehicles };
});

const byLang = new Map(); // `${lang}` -> { base, value }

// All languages, or one language when `lang` is set (a much smaller reply).
function translations(lang) {
    const base = translationsMulti() || translationsEnglish();
    if (!lang) return base;
    const hit = byLang.get(lang);
    if (hit && hit.base === base) return hit.value;
    const vehicles = {};
    for (const [id, names] of Object.entries(base.vehicles || {})) {
        const name = names && (names[lang] || names.en);
        if (name) vehicles[id] = { [lang]: name };
    }
    const value = { source: base.source, lang, vehicles };
    if (byLang.size >= 20) byLang.clear();
    byLang.set(lang, { base, value });
    return value;
}

module.exports = { normalizeVehicleName, vehicleMeta, vehicleType, compNotation, COMP_TYPE_ORDER, translations };
